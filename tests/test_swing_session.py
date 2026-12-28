"""Integration of prospective reads, selection, position conflicts and frozen labels."""
from datetime import timedelta
import json

import numpy as np
import pandas as pd
import pytest

from market_data.calendar import completed_sessions
from pipeline import swing_session as session, swing_inputs as inputs
from scoring.swing_ranking import rank
from web.db import connection
from web.services import swing_store as store

DAY = "2026-12-24"


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "swing.db")
    connection.init_db()
    with connection.get_db() as db:
        store.ensure_schema(db)


def prices(market, day, changes, cutoff):
    dates = completed_sessions(market, cutoff, 80)
    result = {"status": "available", "market": market, "session_date": day,
              "observed_at": store.iso(cutoff - timedelta(minutes=23)), "bars": {}, "members": []}
    for ticker, change in changes.items():
        scale = 10000 if market == "KRX" else 100
        price = np.r_[np.linspace(.90, 1., 60), np.linspace(1., 1. + change, 21)[1:]] * scale
        df = pd.DataFrame(dict(Close=price, Open=price, High=price*1.02, Low=price*.99,
                               Volume=1000000), index=pd.DatetimeIndex(dates))
        result["bars"][ticker] = df
        result["members"].append(dict(
            ticker=ticker, instrument_id=f"{market}-{ticker}", kind="common", name=ticker, eligible=True,
            board="NASDAQ" if market == "US" else "KOSPI", benchmark="^GSPC" if market == "US" else "^KS11",
            observed_at=result["observed_at"], benchmark_observed_at=result["observed_at"],
            as_of_session=dates[-1], close=float(price[-1]), ret20=change,
            index_ret20=.01, liquidity=scale * 1_000_000, price_source="fixture",
        ))
    return result


class E:
    def evaluate(self, market, ticker, frame, **kwargs):
        return dict(score=.82, buy_consensus=True, sell_consensus=ticker == "LMT", details={})


def fixture_input(monkeypatch, market, changes, *, fail_optional=False):
    cutoff = inputs.clocks(market, DAY)[0]
    data = prices(market, DAY, changes, cutoff)
    monkeypatch.setattr(inputs, "policy", lambda m: ("v-" + m, {"watchlist": list(changes), "model": "lite"}, E()))
    monkeypatch.setattr(inputs.swing_universe, "prepare", lambda *a, **k: data)
    monkeypatch.setattr(inputs.swing_universe, "refresh_master", lambda m: {"status": "available"})

    def supplement(*args):
        if fail_optional:
            raise RuntimeError("no optional data")
    monkeypatch.setattr(inputs, "_enrich", supplement)
    report = inputs.prepare(market, DAY, clock=lambda: cutoff - timedelta(minutes=20))
    assert report["status"] == "available"
    return cutoff


def test_clock_and_conflict_do_not_replace_frozen_candidates(book, monkeypatch):
    cutoff = fixture_input(monkeypatch, "US", {"LMT": .20, "TSLA": .12, "NVDA": .11, "MSFT": .04},
                           fail_optional=True)
    with pytest.raises(ValueError):
        session.freeze("US", DAY, clock=lambda: cutoff - timedelta(seconds=1))
    first = session.freeze("US", DAY, clock=lambda: cutoff)
    assert first["status"] == "complete" and first["observations"] == 2
    assert session.freeze("US", DAY, clock=lambda: cutoff + timedelta(minutes=20))["replay"]
    ranked = store.latest_actions(as_of=cutoff)
    assert [(x["ticker"], x["action"]) for x in ranked] == [
        ("LMT", "HOLD_OFF"), ("TSLA", "OBSERVE"), ("NVDA", "OBSERVE")]
    assert not store.latest_actions(as_of=cutoff + timedelta(hours=5))
    assert all(not x["entry_allowed"] for x in ranked)
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_runs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM swing_members WHERE news IS NULL").fetchone()[0] == 4
        assert db.execute("SELECT count(*) FROM swing_ranks WHERE arm='A' AND selected").fetchone()[0] == 4
        assert db.execute("""SELECT count(*) FROM swing_ranks k JOIN swing_members m ON m.id=k.member_id
            WHERE m.ticker='LMT' AND k.arm='E'""").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM decision_events").fetchone()[0] == 0


def test_ineligible_stale_and_no_candidate_are_distinct(book, monkeypatch):
    cutoff = fixture_input(monkeypatch, "KRX", {"0126Z0": -.06, "052670": .15})
    with connection.get_db() as db:
        snapshot = inputs.read_preparation(db, "KRX", DAY, "v-KRX", cutoff)
    snapshot["members"][1]["as_of_session"] = "2026-02-20"
    assert inputs.save_preparation("KRX", DAY, "v-KRX", snapshot, cutoff, cutoff)
    assert not inputs.save_preparation("KRX", DAY, "v-KRX", snapshot, cutoff + timedelta(seconds=1), cutoff)
    result = session.freeze("KRX", DAY, clock=lambda: cutoff)
    assert result["status"] == "complete" and result["observations"] == 0 and result["eligible"] == 1
    with connection.get_db() as db:
        actions = {r[0]: r[1] for r in db.execute("""SELECT m.ticker,d.action FROM swing_decisions d
            JOIN swing_members m ON d.member_id=m.id""")}
    assert actions == {"0126Z0": "WATCH", "052670": "UNAVAILABLE"}


def test_late_decision_never_scored_as_cash(book, monkeypatch):
    cutoff = fixture_input(monkeypatch, "US", {"MSFT": .17})
    result = session.freeze("US", DAY, clock=lambda: cutoff + timedelta(minutes=15))
    assert result["status"] == "unavailable" and result["eligible"] == 0
    assert result["reason"] == "missed_premarket_decision"
    with connection.get_db() as db:
        assert not db.execute("SELECT 1 FROM swing_ranks").fetchone()


def test_optional_does_not_create_members_or_lift_unverified_issuer(book, monkeypatch):
    cutoff = fixture_input(monkeypatch, "US", {"GOLD": .02, "AAA": .03, "BBB": -.1})
    news = {"status": "available", "model": "lite", "by_ticker": {
        "GOLD": {"instrument_id": "US-Barrick", "direction": 1, "events": [{"title": "wrong"}]},
        "BBB": {"instrument_id": "US-BBB", "direction": 1, "events": []},
        "ZZZ": {"instrument_id": "US-ZZZ", "direction": 1, "events": []}}}
    monkeypatch.setattr(session.swing_news, "window", lambda *a: news)
    session.freeze("US", DAY, clock=lambda: cutoff)
    with connection.get_db() as db:
        assert {r[0]: r[1] for r in db.execute("SELECT ticker,news FROM swing_members")} == {
            "GOLD": None, "AAA": 0, "BBB": 1}
        assert db.execute("SELECT count(*) FROM swing_ranks WHERE arm='D'").fetchone()[0] == 2
        details = json.loads(store.latest_run(db, "US")["details_json"])
        assert [r["ticker"] for r in details["discovery"]] == ["ZZZ"]


def test_failure_of_risk_service_never_becomes_a_clean_observation(book, monkeypatch):
    def failed():
        raise RuntimeError()
    monkeypatch.setattr(session, "EntryRiskScorer", failed)
    cutoff = fixture_input(monkeypatch, "US", {"MSFT": .17})
    assert session.freeze("US", DAY, clock=lambda: cutoff)["observations"] == 0
    assert store.latest_actions(as_of=cutoff)[0]["action"] == "UNAVAILABLE"


def test_ranking_is_deterministic_and_secondary_cohort_follows_price_filter():
    data = [dict(ticker=t, instrument_id=t, liquidity=amount, ret20=change, index_ret20=.01,
                 eligible=True, flow=None, news=None, legacy_score=.65, buy_consensus=True)
            for t, amount, change in (("Z", 16, .08), ("C", 12, .08), ("B", 12, .08), ("A", 15, .079),
                                       ("D", 999, .01), ("E", 999, -.1))]
    for market, auxiliary in (("KRX", "C"), ("US", "D")):
        records = rank(market, data)
        assert records == rank(market, data[::-1])
        for arm in ("B", auxiliary):
            assert [r.ticker for r in records if r.arm == arm and r.selected] == ["Z", "B", "C"]
    data[3].update(news=1, flow=.35)
    data[0].update(news=-1, flow=-.1)
    for market, auxiliary in (("KRX", "C"), ("US", "D")):
        assert [r.ticker for r in rank(market, data) if r.arm == auxiliary and r.selected] == ["A", "B", "C"]


def test_prior_versions_and_absent_preparation_are_not_reused(book, monkeypatch):
    cutoff = fixture_input(monkeypatch, "US", {"KO": .15})
    monkeypatch.setattr(inputs, "policy", lambda m: ("new", {"model": "other"}, E()))
    result = session.freeze("US", DAY, clock=lambda: cutoff)
    assert result["status"] == "unavailable" and result["reason"] == "preparation_missing"


def test_news_budget_is_part_of_the_configuration_identity(book, monkeypatch):
    from llm.client import DEEPSEEK_FLASH

    monkeypatch.setattr(inputs, "openrouter_model", lambda config, alias: DEEPSEEK_FLASH)
    before = {m: inputs.configured_version(m) for m in ("KRX", "US")}
    for market in before:
        spec = inputs.policy(market)[1]
        assert spec["news"] == "swing_news_v3" and spec["news_max_tokens"] == 16_384
    monkeypatch.setattr(inputs.swing_news, "DEEPSEEK_NEWS_TOKENS", 6144)
    assert all(inputs.configured_version(m) != prior for m, prior in before.items())


def test_half_day_sampling_changes_only_the_us_policy_version(book, monkeypatch):
    before = {m: inputs.configured_version(m) for m in ("KRX", "US")}
    turnover = inputs.policy("US")[1]["turnover"]
    assert turnover["half_day_common_sample"] == 3 and turnover["half_day_volume_gap"] == .05
    assert turnover["half_day_close_usd"] == .005
    monkeypatch.setattr(inputs.swing_ranks, "HALF_DAY_VOLUME_GAP", .02)
    assert before["US"] != inputs.configured_version("US")
    assert before["KRX"] == inputs.configured_version("KRX")


def test_historical_half_day_checks_version_us_quotes_independently(book, monkeypatch):
    us, kr = (inputs.configured_version(m) for m in ("US", "KRX"))
    assert inputs.policy("US")[1]["regular_close"] == inputs.US_CLOSE_BASIS
    monkeypatch.setattr(inputs, "US_CLOSE_BASIS", "revised")
    assert inputs.configured_version("US") != us and inputs.configured_version("KRX") == kr


def test_first_trade_sources_only_version_the_us_policy(book, monkeypatch):
    us, kr = (inputs.configured_version(m) for m in ("US", "KRX"))
    assert inputs.policy("US")[1]["issuer_starts"]
    monkeypatch.setattr(inputs, "US_ISSUER_STARTS", {})
    assert inputs.configured_version("US") != us and inputs.configured_version("KRX") == kr


def test_optional_comparator_init_failure_does_not_change_price_policy(book, monkeypatch):
    version, spec, comparator = inputs.policy("US")
    assert comparator and spec["comparator"] == comparator.policy_digest
    def failed(*args, **kwargs):
        raise RuntimeError("local scorer unavailable")
    monkeypatch.setattr(inputs, "LegacyComparator", failed)
    assert inputs.policy("US") == (version, spec, None)


@pytest.mark.parametrize("change,expected", [
    (None, None), ("model", "model_changed"), ("prompt", "prompt_changed"),
    ("wrong_market", "prompt_changed"), ("article", "news_batch_unverified"),
])
def test_all_news_batches_must_match_the_frozen_model_and_prompt(book, change, expected):
    from tests.test_swing_news import CUTOFF, SESSION, Model, article, collect
    from llm.client import DEEPSEEK_FLASH
    first = Model(model="previous" if change == "model" else DEEPSEEK_FLASH)
    collect([article(f"Topic number {i} improved earnings", f"https://news{i%2}.com/{i}") for i in range(17)], first)
    last = Model()
    collect([article(f"Other {i} indicators", f"https://apnews.com/story/{i}", hours=-1) for i in range(3)], last)
    assert len(first.prompts) == len(last.prompts) == 1
    spec = {"prompt": inputs.prompt_digest("KRX" if change == "wrong_market" else "US"),
            "news": session.swing_news.VERSION, "model": DEEPSEEK_FLASH}
    with connection.get_db() as db:
        if change == "prompt":
            db.execute("UPDATE swing_news_analyses SET messages_json='[]' WHERE id=1")
        if change == "article":
            db.execute("UPDATE swing_news_analysis_articles SET prompt_ref='A24' WHERE analysis_id=1 AND prompt_ref='A7'")
        result = session.read_news(db, "US", SESSION, CUTOFF, spec)
    assert result["model_calls"] == 2 and result["article_count"] == 20
    if expected:
        assert result["status"] == "missing" and result["reason"] == expected
        assert result["by_ticker"] == {}
    else:
        assert result["status"] == "available"


@pytest.mark.parametrize("interrupted,rejected,minutes,expected", [
    (True, False, 16, True), (False, False, 16, False), (True, True, 16, False), (True, False, 15, False),
])
def test_only_an_interrupted_unconfirmed_krx_batch_can_request_a_delayed_recheck(
        book, monkeypatch, interrupted, rejected, minutes, expected):
    cutoff = inputs.clocks("KRX", DAY)[0]
    monkeypatch.setattr(inputs, "policy", lambda m: ("early", {"watchlist": [], "model": "lite"}, E()))
    monkeypatch.setattr(inputs.swing_universe, "refresh_master", lambda m: {"status": "available"})
    payload = {"status": "partial", "reason": "weekly_turnover_unconfirmed", "members": [],
               "krx_quote_batch": {"interrupted": interrupted, "rejected": rejected,
                                   "provisional": [{"ticker": "0126Z0"}]}}
    monkeypatch.setattr(inputs.swing_universe, "prepare", lambda *a, **kw: payload)
    result = inputs.prepare("KRX", DAY, clock=lambda: cutoff-timedelta(minutes=minutes))
    assert bool(result.get("recheck_prices")) == expected

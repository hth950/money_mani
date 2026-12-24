"""Venue clocks, real ledger scoping and side-effect safety."""
from datetime import datetime, timedelta
import json
import sqlite3

import numpy as np
import pandas as pd
import pytest

from market_data.calendar import completed_sessions, schedule
from pipeline import swing_clock, swing_disclosures, swing_holdings as holdings
from web.db import connection
from web.services import swing_store as store

DAY = "2026-12-24"


def stamp(s):
    return datetime.fromisoformat(s)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "holdings.db")
    connection.init_db()
    with connection.get_db() as db:
        store.ensure_schema(db)
        holdings.universe.ensure_schema(db)
        db.execute("""INSERT INTO swing_listing_history
            VALUES('US','LMT','2026-11-01T00:00:00.000000+00:00',NULL,'USLMT',?)""",
            (json.dumps({"instrument_id": "USLMT", "ticker": "LMT", "board": "NASDAQ"}),))


def test_exchange_relative_jobs_adjust_for_dst_early_closes_and_year_end():
    for market, expected, start in (
        ("US", DAY, "2026-12-24T13:30Z"),
        ("US", "2026-06-16", "2026-06-16T12:30Z"),
        ("KRX", DAY, "2026-12-23T23:00Z"),
        ("KRX", "2027-01-04", "2027-01-04T00:00Z"),
    ):
        for group, offset in [("prepare", 0), ("news", 30), ("freeze", 45)]:
            at = stamp(start) + timedelta(minutes=offset)
            assert swing_clock.due(market, group, at - timedelta(seconds=1)) is None
            assert swing_clock.due(market, group, at) == (expected, group)
        assert swing_clock.due(market, "freeze", stamp(start) + timedelta(hours=1)) is None
    assert swing_clock.due("KRX", "prepare", stamp("2026-12-30T23:00Z")) is None
    assert swing_clock.due("US", "holdings", stamp("2026-12-24T18:10Z")) is None
    assert swing_clock.due("US", "filings", stamp("2026-12-24T18:40Z")) is None
    assert swing_clock.due("US", "settle", stamp("2026-12-24T18:45Z")) == (DAY, "settle")
    assert swing_clock.due("US", "news", stamp("2026-12-25T14:00Z")) is None


def test_scheduler_claims_once_and_manual_call_cannot_change_decision(ledger, monkeypatch):
    calls = []
    monkeypatch.setattr(swing_clock, "_execute",
                        lambda *args: calls.append(args[:3]) or {"status": "complete"})
    for _ in range(2):
        for group in swing_clock.GROUPS:
            swing_clock.tick("US", group, clock=lambda: stamp("2026-12-24T14:15:10Z"))
    assert calls == [("US", DAY, "freeze")]
    monkeypatch.setenv("MONEY_MANI_SWING_PAUSED", "1")
    for group in swing_clock.GROUPS:
        swing_clock.tick("US", group, clock=lambda: stamp("2026-12-24T14:40:10Z"))
    assert calls[-1] == ("US", DAY, "holdings")
    assert len(calls) == 2


def seed():
    with connection.get_db() as db:
        db.execute("""INSERT INTO positions
            (ticker,market,strategy_name,entry_price,entry_date)
            VALUES ('LMT','US','demo',100,'2026-12-14')""")
        db.execute("""INSERT INTO paper_positions
            (ticker,ticker_name,market,quantity,avg_price,remaining_cost,opened_at)
            VALUES ('LMT','LMT','US',2,100,200,'2026-12-14 15:50:00')""")


def daily(market, ticker, start, end, **kwargs):
    sessions = schedule(market).loc[start:end].index
    pct = np.linspace(100., 90., len(sessions))
    return pd.DataFrame({"Open": pct, "Close": pct, "High": pct+2., "Low": pct-1.,
                         "Volume": 500000, "Stock Splits": 0.}, index=sessions)


def test_separate_books_get_marks_exit_priority_once_and_avoided_loss(ledger):
    seed()
    notifications = []
    def send(**kwargs):
        notifications.append(kwargs["content"])
        return True
    for minute in (16, 17):
        result = holdings.refresh("US", DAY, clock=lambda: stamp(f"2026-12-24T14:{minute}Z"),
                                  fetch=daily, send=send)
        assert result["actions"] == {"EXIT_REVIEW": 2}
    assert len(notifications) == 2 and all("청산 검토" in msg for msg in notifications)
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_holding_events").fetchone()[0] == 4
        assert db.execute("SELECT count(*) FROM paper_position_marks").fetchone()[0] == 2
        assert db.execute("SELECT status FROM positions").fetchone()[0] == "open"
        assert not db.execute("SELECT 1 FROM paper_trades").fetchone()
    received = stamp("2027-02-10T20:00:04Z")
    result = holdings.refresh_exit_labels("US", now=stamp("2027-02-10T20:00Z"), fetch=daily, clock=lambda: received)
    assert result == {"measured": 6, "missing": 0}
    assert holdings.refresh_exit_labels("US", now=stamp("2027-02-10T20:00Z"), fetch=daily)["measured"] == 0
    with connection.get_db() as db:
        effects = db.execute("SELECT exit_date,avoided_loss_pct,observed_at FROM swing_exit_labels").fetchall()
        assert all(row[0] == DAY and row[1] > 0 for row in effects)
        assert all(stamp(r["observed_at"]) == received for r in effects)


def test_stale_price_never_becomes_a_fresh_mark_and_sell_still_warns(ledger):
    seed()
    when = stamp("2026-12-24T14:16Z")
    def stale(*args, **kwargs):
        return daily(*args, **kwargs).iloc[:-1]
    with connection.get_db() as db:
        rid = db.execute("""INSERT INTO swing_runs
            (market,session_date,version,cutoff_at,decided_at,state)
            VALUES ('US',?,'v1',?,?,'complete')""", (DAY, store.iso(when), store.iso(when))).lastrowid
        db.execute("""INSERT INTO swing_members(run_id,ticker,instrument_id,eligible,features_json)
            VALUES (?,'LMT','USLMT',1,?)""", (rid, json.dumps({"sell_consensus": True})))
    r = holdings.refresh("US", DAY, clock=lambda: when, fetch=stale, send=lambda **k: True)
    assert r["actions"] == {"EXIT_REVIEW": 2}
    with connection.get_db() as db:
        assert not db.execute("SELECT 1 FROM paper_position_marks").fetchone()
        assert db.execute("SELECT last_refresh_error FROM paper_positions").fetchone()[0]
    r = holdings.refresh("US", "2026-12-28", clock=lambda: stamp("2026-12-28T14:15Z"),
                         fetch=stale, send=lambda **k: True)
    assert r["actions"] == {"UNAVAILABLE": 2}


def test_intraday_requires_fresh_regular_session_timestamp(monkeypatch):
    now = stamp("2026-12-24T16:45Z")
    payload = {"meta": {"symbol": "LMT", "regularMarketTime": int((now - timedelta(days=1)).timestamp()),
                        "exchangeTimezoneName": "America/New_York"}}
    class Response:
        def json(self):
            return {"chart": {"result": [payload]}}
    monkeypatch.setattr(holdings, "get", lambda *a, **kw: Response())
    with pytest.raises(ValueError, match="unverified_intraday_price"):
        holdings.live_bar("US", "LMT", "NASDAQ", stamp("2026-12-24T14:30Z"), now)


@pytest.mark.parametrize("trade,received,valid", [
    ("14:40:02", "14:40:03", True), ("14:40:04", "14:40:03", False),
    ("14:40:02", "15:00:03", False), ("17:59:59", "18:00:00", False),
])
def test_intraday_mark_is_bounded_by_receipt_and_early_close(monkeypatch, trade, received, valid):
    opening = stamp(DAY + "T14:30Z")
    transaction = stamp(DAY + "T" + trade + "Z")
    clock = lambda: stamp(DAY + "T" + received + "Z")
    args = ("US", "LMT", "NASDAQ", opening, stamp(DAY + "T14:40Z"))
    payload = {"meta": {"symbol": "LMT", "regularMarketTime": int(transaction.timestamp()),
                        "exchangeTimezoneName": "America/New_York", "regularMarketPrice": 102.,
                        "regularMarketVolume": 5000},
               "timestamp": [int(opening.timestamp())],
               "indicators": {"quote": [{"open": [100.], "low": [99.], "high": [104.]}]}}

    class Response:
        def json(self):
            return {"chart": {"result": [payload]}}

    monkeypatch.setattr(holdings, "get", lambda *a, **kw: Response())
    if not valid:
        with pytest.raises(ValueError, match="unverified_intraday_price"):
            holdings.live_bar(*args, clock=clock)
    else:
        quote, at = holdings.live_bar(*args, clock=clock)
        assert quote["Close"] == 102 and at == transaction and at < clock()


@pytest.mark.parametrize("state,expected", [
    ("available", "available"), ("partial", "partial"), ("missing", "missing"),
])
def test_company_filing_coverage_keeps_etfs_and_partial_responses_separate(ledger, monkeypatch, state, expected):
    now = stamp("2026-12-24T14:40Z")
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_listing_history
            VALUES('US','VOO','2026-11-01T00:00:00.000000+00:00',NULL,'USVOO',?)""",
            (json.dumps(dict(ticker="VOO", board="NYSE", kind="etf", instrument_id="USVOO")),))
    seen = []

    def feed(source, market, ticker, clock, **kwargs):
        seen.append(ticker)
        return dict(status=state, provider="sec", observed_at=clock().isoformat(),
                    details={"events": [], "reason": "no_sec_cik" if state == "missing" else None})

    monkeypatch.setattr(swing_disclosures.inputs, "disclosure", feed)
    monkeypatch.setattr(swing_disclosures.inputs, "watchlist", lambda m: ["LMT", "VOO"])
    result = swing_disclosures.check("US", DAY, clock=lambda: now)
    assert seen == ["LMT"] and result["status"] == expected
    assert result["total"] == 2 and result["etf_excluded"] == result["applicable"] == 1
    assert result["available"] == (state == "available") and result["partial"] == (state == "partial")
    assert sum(result["issues"].values()) == (state != "available")
    monkeypatch.setattr(swing_disclosures.inputs, "watchlist", lambda m: ["VOO", "UNKNOWN"])
    result = swing_disclosures.check("US", DAY, clock=lambda: now)
    assert result["issues"] == {"listing_unresolved": 1} and result["status"] == "missing"
    monkeypatch.setattr(swing_disclosures.inputs, "watchlist", lambda m: ["VOO"])
    assert swing_disclosures.check("US", DAY, clock=lambda: now)["status"] == "not_applicable"


def test_disclosure_first_seen_is_immutable_and_time_precision_is_honest(ledger):
    observed = {"status": "available", "observed_at": "2026-12-24T01:00:00+00:00",
                "provider": "dart", "details": {"disclosure_type": "B", "events": [
                    {"id": "20261224000123", "receipt_date": "20261224", "title": "주요사항 보고서"},
                    {"id": "20261225000123", "receipt_date": "20261225", "title": "미래 공시"}]}}
    row, = swing_disclosures.record("KRX", "0126Z0", "KR123", observed)
    assert row[1:3] == ("2026-12-24", "date")
    assert not swing_disclosures.record("KRX", "0126Z0", "KR123", observed)
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_disclosures").fetchone()[0] == 1


def test_strategy_entry_time_normalized_and_malformed_position_isolated(ledger):
    seed()
    with connection.get_db() as db:
        db.execute("UPDATE positions SET entry_date='2026-12-15T02:10:15Z',max_holding_days=1")
        db.execute("UPDATE paper_positions SET opened_at='bad clock'")
        rows = {r['ledger']: r for r in holdings.open_rows(db, "US")}
        assert rows["strategy"]["entry_date"] == "2026-12-14"
        assert rows["paper"]["entry_date"] is None
    result = holdings.refresh("US", DAY, clock=lambda: stamp("2026-12-24T14:16Z"),
                              fetch=daily, send=lambda **kw: True)
    assert result["actions"] == {"EXIT_REVIEW": 1, "UNAVAILABLE": 1}
    with connection.get_db() as db:
        assert db.execute("SELECT json_extract(details_json,'$.expired') FROM swing_holding_events "
                          "WHERE ledger='strategy'").fetchone()[0] == 1


def test_identity_reuse_cannot_revalue_positions_or_fill_sale(ledger, monkeypatch):
    from web.services.paper_quote_service import PaperQuoteService, PaperQuoteUnavailable

    seed()
    now = stamp("2026-12-24T14:16Z")
    monkeypatch.setattr(holdings, "utc_now", lambda: now)
    monkeypatch.setattr(holdings.universe, "fetch_history", daily)
    holdings.refresh("US", DAY, clock=lambda: now - timedelta(minutes=1), fetch=daily, send=lambda **kw: True)
    with connection.get_db() as db:
        db.execute("UPDATE swing_listing_history SET valid_to='2026-12-24T14:15:30.000000+00:00'")
        db.execute("""INSERT INTO swing_listing_history
            VALUES('US','LMT','2026-12-24T14:15:30.000000+00:00',NULL,'NEW',?)""",
            (json.dumps({"instrument_id": "NEW", "ticker": "LMT", "board": "NASDAQ"}),))
    with pytest.raises(PaperQuoteUnavailable):
        PaperQuoteService().get_quote("US", "LMT")
    result = holdings.refresh("US", DAY, clock=lambda: now, fetch=daily, send=lambda **kw: True)
    assert result["actions"] == {"UNAVAILABLE": 2}
    assert holdings.refresh_exit_labels("US", now=stamp("2027-02-10T20:00Z"), fetch=daily) == {
        "measured": 0, "missing": 6}


def test_only_verified_delayed_close_can_value_and_sell_paper_on_holiday(ledger, monkeypatch):
    from web.services.paper_trading_service import PaperTradingService
    from web.services.paper_quote_service import PaperQuoteUnavailable

    seed()
    now = stamp("2026-12-25T16:00Z")
    monkeypatch.setattr(holdings, "utc_now", lambda: now)
    monkeypatch.setattr(holdings.universe, "fetch_history", daily)
    service = PaperTradingService()
    sell = dict(market="US", ticker="LMT", side="SELL", quantity=1, idempotency_key="holiday-close")
    quote = service.preview_order(sell)
    assert quote["is_delayed"] and quote["estimated_price"] == 90
    assert stamp(quote["price_at"]) == stamp("2026-12-24T18:00Z")
    assert "_bars" not in quote
    assert holdings.mark_paper_positions(service, "manual", clock=lambda: now)["succeeded"] == 1
    with connection.get_db() as db:
        assert db.execute("SELECT ledger FROM swing_holding_events").fetchone()[0] == "paper"
        assert db.execute("SELECT score_decision FROM paper_position_marks").fetchone()[0] == "WATCH"
    assert service.place_order(sell)["position"]["quantity"] == 1
    monkeypatch.setattr(holdings.universe, "fetch_history", lambda *a, **k: daily(*a, **k).iloc[:-1])
    with pytest.raises(PaperQuoteUnavailable):
        service.preview_order(sell)
    with pytest.raises(PaperQuoteUnavailable):
        service.place_order({**sell, "idempotency_key": "stale-close"})
    assert len(service.list_trades()["items"]) == 1


def test_flag_cannot_restart_legacy_monitor_during_observation():
    from web.services.monitor_service import get_realtime_policy
    assert not get_realtime_policy({"realtime": {"enabled": True}})["enabled"]


def test_transient_recovery_bounded_and_paid_news_not_repeated(ledger, monkeypatch):
    attempts = []
    def fail(*args):
        attempts.append(args[2])
        raise TimeoutError()
    monkeypatch.setattr(swing_clock, "_execute", fail)
    for step in [0, 1, 5, 10, 12]:
        now = stamp("2026-12-24T14:00Z") + timedelta(minutes=step)
        swing_clock.tick("US", "prepare", clock=lambda: now)
        swing_clock.tick("US", "news", clock=lambda: now)
    assert attempts.count("prepare") == 3 and attempts.count("news") == 1
    for when in ["14:30", "14:40"]:
        now = stamp("2026-12-24T" + when + "Z")
        assert swing_clock.tick("US", "freeze", clock=lambda: now) is None
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_runs").fetchone()[0] == 1
        run = store.latest_run(db, "US")
        assert run["state"] == "unavailable" and run["reason"] == "missed_premarket_decision"
        assert stamp(run["decided_at"]) == stamp("2026-12-24T14:30Z")
        assert not db.execute("SELECT 1 FROM swing_decisions").fetchone()


def test_no_phantom_first_day_or_off_clock_manual_news(ledger, monkeypatch):
    from web.services.market_intel_service import MarketIntelService
    from pipeline import swing_news
    when = stamp("2026-12-24T14:40Z")
    swing_clock.tick("US", "freeze", clock=lambda: when)
    with connection.get_db() as db:
        assert store.latest_run(db, "US") is None
    monkeypatch.setenv("MONEY_MANI_SWING_PAUSED", "1")
    monkeypatch.setattr(swing_news, "collect", lambda *a, **kw: pytest.fail("unexpected manual cost"))
    assert MarketIntelService().run_scan_now("us_midday")["status"] == "skipped"


def test_dated_vix_checks_exact_session_and_valid_prices(monkeypatch):
    from pipeline import swing_inputs as inputs
    class Response:
        text = "DATE,OPEN,HIGH,LOW,CLOSE\n12/22/2026,18,19,16,17\n"
    c = inputs.MacroCollector()
    c._config["enabled"] = True
    monkeypatch.setattr(inputs, "MacroCollector", lambda: c)
    monkeypatch.setattr(inputs, "get", lambda *args: Response)
    def at():
        return stamp("2026-12-24T14:00Z")
    assert inputs.dated_vix(at)["status"] == "missing"
    Response.text += "12/23/2026,17,18,15,15.68\n"
    result = inputs.dated_vix(at)
    assert result["details"]["session"] == "2026-12-23"
    assert result["details"]["vix"] == 15.68
    Response.text = Response.text.replace("15.68", "100")
    assert inputs.dated_vix(at)["status"] == "invalid"


def test_sec_mapping_must_match_the_issuer_at_preparation():
    from pipeline.swing_inputs import disclosure
    class SEC:
        def sec(self, ticker, at):
            return {"status": "available", "details": {"cik": 4000, "events": []}}
    now = lambda: stamp("2026-12-24T14:15Z")
    assert disclosure(SEC(), "US", "GOLD", now, issuer_id="004000")["status"] == "available"
    assert disclosure(SEC(), "US", "GOLD", now, issuer_id="5000")["status"] == "invalid"
    assert disclosure(SEC(), "US", "GOLD", now)["status"] == "invalid"


def test_stage_pauses_never_disable_holding_checks_or_unlock_entry(ledger):
    from pipeline.swing_controls import paused
    from web.services.paper_trading_service import PaperTradingConflict, PaperTradingService
    directory = connection.DB_PATH.parent
    (directory / ".pause-swing-news").touch()
    assert paused("news") and not paused("freeze") and not paused("settle")
    (directory / ".pause-swing").touch()
    assert paused("freeze") and paused("prepare") and not paused("settle")
    (directory / ".pause-swing-performance").touch()
    assert paused("settle") and not paused("holdings")
    with pytest.raises(PaperTradingConflict):
        PaperTradingService().preview_order({"market": "US", "ticker": "LMT", "quantity": 1, "side": "BUY"})


def test_half_day_pending_rank_retries_once_at_the_usual_publication_time(ledger, monkeypatch):
    calls = []

    def execute(market, day, group, clock):
        calls.append((market, day, group, clock()))
        return {"status": "partial" if len(calls) == 1 else "available"}

    monkeypatch.setattr(swing_clock, "_execute", execute)
    for time in ("18:30", "18:31", "18:36", "19:29", "20:59", "21:00", "21:29"):
        swing_clock.tick("US", "turnover", clock=lambda: stamp(DAY + "T" + time + "Z"))
    assert len(calls) == 1
    with connection.get_db() as db:
        assert tuple(db.execute("SELECT state,attempts FROM swing_jobs").fetchone()) == ("deferred", 1)
    for time in ("21:30", "21:31", "21:45", "22:30", "23:00"):
        now = stamp(DAY + "T" + time + "Z")
        swing_clock.tick("US", "turnover", clock=lambda: now)
        assert swing_clock.due("US", "holdings", now) is None
    assert calls == [("US", DAY, "turnover", stamp(DAY + "T" + t + "Z")) for t in ("18:30", "21:30")]
    assert swing_clock.due("US", "turnover", stamp(DAY + "T23:00Z")) is None
    with connection.get_db() as db:
        assert tuple(db.execute("SELECT phase,state,attempts FROM swing_jobs").fetchone()) == ("turnover", "done", 2)


def test_half_day_publication_respects_daylight_time_and_never_schedules_a_holiday():
    from market_data.calendar import us_half_day_turnover_retry

    assert us_half_day_turnover_retry("2025-07-03", stamp("2025-07-03T17:30Z")) == stamp("2025-07-03T20:30Z")
    assert us_half_day_turnover_retry("2025-07-03", stamp("2025-07-03T20:30Z")) == stamp("2025-07-03T21:30Z")
    assert us_half_day_turnover_retry("2025-07-03", stamp("2025-07-03T21:30Z")) is None
    assert us_half_day_turnover_retry("2025-07-04", stamp("2025-07-04T17:30Z")) is None
    assert us_half_day_turnover_retry("2025-07-07", stamp("2025-07-07T20:30Z")) is None


@pytest.mark.parametrize("last_status", ["available", "partial"])
def test_half_day_reserves_last_turnover_check_until_after_extended_trading(ledger, monkeypatch, last_status):
    from web.services.swing_board import _closing_jobs

    calls = []

    def execute(market, day, group, clock):
        calls.append(clock().isoformat())
        return {"status": last_status if len(calls) == 3 else "partial",
                "counts": {"NYSE": 60}, "ranking_sources": {
                    "NASDAQ": {"rejected": {"kis_trade_pbmn": "unverified KIS ranking session"}}}}

    monkeypatch.setattr(swing_clock, "_execute", execute)
    for time in ("18:30", "21:30", "21:35", "21:56", "22:00", "22:29"):
        now = stamp(DAY + "T" + time + "Z")
        swing_clock.tick("US", "turnover", clock=lambda: now)
    assert len(calls) == 2
    with connection.get_db() as db:
        item = _closing_jobs(db, "US", DAY, now)["turnover"]
        assert item["state"] == "deferred" and item["retry"] == "12.25 07:30"
        assert item["attempts"] == 2 and item["counts"] == {"NYSE": 60}
    for time in ("22:30", "22:35", "22:59", "23:00"):
        now = stamp(DAY + "T" + time + "Z")
        swing_clock.tick("US", "turnover", clock=lambda: now)
    assert len(calls) == 3 and calls[-1] == DAY + "T22:30:00+00:00"
    with connection.get_db() as db:
        item = _closing_jobs(db, "US", DAY, now)["turnover"]
        assert item["state"] == ("done" if last_status == "available" else "error")
        assert item["attempts"] == 3 and "retry" not in item
        assert "history" not in item
        past = _closing_jobs(db, "US", DAY, stamp(DAY + "T21:35Z"), owner=True)["turnover"]
        assert past["state"] == "deferred" and past["retry"] == "12.25 07:30"
        assert [v["attempt"] for v in past["history"]] == [1, 2]
        assert [tuple(r) for r in db.execute(
            "SELECT attempts,state FROM swing_turnover_checks ORDER BY attempts"
        )] == [(1, "deferred"), (2, "deferred"), (3, item["state"])]
        for sql in ("DELETE FROM swing_turnover_checks", "UPDATE swing_turnover_checks SET attempts=10"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(sql)


def test_retry_retains_pre_upgrade_check_without_fabricating_earlier_attempts(ledger, monkeypatch):
    previous = stamp(DAY + "T21:30Z")
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_jobs(market,session_date,phase,claimed_at,finished_at,state,attempts,result_json)
                   VALUES ('US',?,'turnover',?,?,'deferred',2,'{"status":"partial"}')""",
                   (DAY, store.iso(previous), store.iso(previous + timedelta(seconds=3))))
    monkeypatch.setattr(swing_clock, "_execute", lambda *a: {"status": "available"})
    swing_clock.tick("US", "turnover", clock=lambda: stamp(DAY + "T22:30Z"))
    with connection.get_db() as db:
        rows = db.execute("SELECT attempts, result_json FROM swing_turnover_checks ORDER BY attempts")
        assert [(n, json.loads(payload)["status"]) for n, payload in rows] == [(2, "partial"), (3, "available")]


def test_stale_completion_does_not_create_a_turnover_check(ledger, monkeypatch):
    at = stamp(DAY + "T18:30Z")

    def resume(market, day, group, clock):
        assert swing_clock._claim(market, day, group, at + timedelta(minutes=26))
        return {"status": "available"}

    monkeypatch.setattr(swing_clock, "_execute", resume)
    swing_clock.tick("US", "turnover", clock=lambda: at)
    with connection.get_db() as db:
        assert not db.execute("SELECT * FROM swing_turnover_checks").fetchall()
        assert tuple(db.execute("SELECT state,attempts FROM swing_jobs").fetchone()) == ("running", 2)


def test_us_partial_board_retries_missing_side_without_changing_the_successful_venue(ledger, monkeypatch):
    from market_data import swing_universe as universe

    calls = []
    start = stamp("2026-12-23T21:30Z")
    now = start

    def fake_rank(market, session, boards):
        calls.append(boards)
        board = "NASDAQ" if len(calls) == 1 else "NYSE"
        data = {"board": board, "session": session, "observed_at": store.iso(now), "rows": []}
        return {board: data}, ["delayed"] if len(calls) == 1 else [], {board: {"source": "example"}}

    monkeypatch.setattr(universe, "utc_now", lambda: now)
    monkeypatch.setattr(universe, "fetch_ranks", fake_rank)
    for minute in (0, 1, 4, 5, 15):
        now = start + timedelta(minutes=minute)
        swing_clock.tick("US", "turnover", clock=lambda: now)
    assert calls == [["NASDAQ", "NYSE"], ["NYSE"]]
    with connection.get_db() as db:
        assert tuple(db.execute("SELECT state,attempts FROM swing_jobs").fetchone()) == ("done", 2)
        assert db.execute("SELECT COUNT(*) FROM swing_turnover_screens").fetchone()[0] == 2


def test_delayed_report_defers_without_consuming_another_session_or_budget(ledger, monkeypatch):
    missing = {"status": "missing", "ranking_sources": {"KOSPI": {
        "rejected": {"dated_krx_report": "KRX report not published after close"}}}}
    jobs = iter([missing, {"status": "available"}])
    monkeypatch.setattr(swing_clock, "_execute", lambda *a: next(jobs))
    tick = lambda time: swing_clock.tick("KRX", "turnover", clock=lambda: stamp(DAY + "T" + time + "Z"))
    assert tick("07:00") == missing
    assert tick("07:05") is None and tick("12:29") is None
    assert tick("12:30")["status"] == "available" and tick("12:31") is None
    with connection.get_db() as db:
        assert list(map(tuple, db.execute("SELECT phase, state, attempts FROM swing_jobs ORDER BY claimed_at"))) == [
            ("turnover", "deferred", 1), ("turnover:evening", "done", 1)]
    assert swing_clock.due("US", "turnover", stamp("2026-12-25T00:30Z")) is None


@pytest.mark.parametrize("ready", [0, 3, 4, None])
def test_evening_krx_uses_full_publication_window_without_burst_or_second_collection(ledger, monkeypatch, ready):
    jobs = []
    missing = {"status": "missing", "ranking_sources": {"KOSPI": {
        "rejected": {"dated_krx_report": "KRX report not published after close"}}}}
    def execute(market, day, group, clock):
        jobs.append(clock())
        return {"status": "available"} if ready == len(jobs)-1 else missing
    monkeypatch.setattr(swing_clock, "_execute", execute)
    start = stamp(DAY + "T12:30Z")
    for minute in range(151):
        now = start + timedelta(minutes=minute, seconds=minute % 2)
        swing_clock.tick("KRX", "turnover", clock=lambda: now)
    assert jobs == [start + timedelta(minutes=i*30) for i in range(5 if ready is None else ready+1)]
    with connection.get_db() as db:
        row = db.execute("SELECT phase,state,attempts FROM swing_jobs").fetchone()
        assert tuple(row) == ("turnover:evening", "deferred" if ready is None else "done", len(jobs))
        assert db.execute("SELECT count(*) FROM swing_turnover_checks WHERE phase='turnover:evening'").fetchone()[0] == len(jobs)
    assert not swing_clock.due("US", "turnover", start)


def test_krx_reports_failed_final_validation_as_error(ledger, monkeypatch):
    rejected = {"dated_krx_report": "KRX report not published after close",
                "kis_krx_turnover": "KRX ranking totals mismatch"}
    missing = {"status": "missing", "ranking_sources": {"KOSPI": {"rejected": rejected}}}
    monkeypatch.setattr(swing_clock, "_execute", lambda *args: missing)
    swing_clock.tick("KRX", "turnover", clock=lambda: stamp(DAY + "T14:30Z"))
    with connection.get_db() as db:
        assert db.execute("SELECT state FROM swing_jobs WHERE phase='turnover:evening'").fetchone()[0] == "error"


@pytest.mark.parametrize("code,retry", [
    ("HTTPError", True), ("provider_5xx", True), ("provider_connection_failed", True),
    ("KRX ranking totals mismatch", False), ("provider_http_rejected", False),
])
def test_evening_can_recover_after_network_failure_before_midnight_only(ledger, monkeypatch, code, retry):
    result = dict(status="missing", ranking_sources={
        b: {"rejected": {"kis_krx_turnover": code}} for b in ("KOSPI", "KOSDAQ")
    })
    jobs = iter([result, dict(status="available")])
    monkeypatch.setattr(swing_clock, "_execute", lambda *args: next(jobs))
    start = stamp(DAY + "T14:42Z")

    def tick(minutes):
        return swing_clock.tick("KRX", "turnover", clock=lambda: start + timedelta(minutes=minutes))

    assert tick(0) == result
    assert tick(6) is None
    assert tick(7) == ({"status": "available"} if retry else None)
    assert tick(14) is None and tick(18) is None


def test_evening_resumes_at_next_half_hour_after_previous_retry_limit(ledger, monkeypatch):
    claimed = stamp(DAY + "T12:42:00.100Z")
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_jobs(market,session_date,phase,state,attempts,claimed_at)
                      VALUES('KRX',?,'turnover:evening','error',3,?)""", (DAY, claimed.isoformat()))
    monkeypatch.setattr(swing_clock, "_execute", lambda *args: {"status": "available"})
    for minute in (43, 71, 72, 102):
        now = stamp(DAY + "T12:00Z") + timedelta(minutes=minute)
        result = swing_clock.tick("KRX", "turnover", clock=lambda: now)
        assert (result is not None) == (minute == 72)
    with connection.get_db() as db:
        assert tuple(db.execute("SELECT state,attempts FROM swing_jobs").fetchone()) == ("done", 4)


@pytest.mark.parametrize("market,begin", [("KRX", "2026-12-27T23:00:00Z"), ("US", "2026-12-28T13:30:00Z")])
@pytest.mark.parametrize("resume", [True, False])
def test_interrupted_preparation_gets_at_most_one_delayed_recheck(ledger, monkeypatch, resume, market, begin):
    calls = []

    def execute(market, day, group, clock):
        calls.append((market, day, group, clock()))
        return {"status": "partial", "recheck_prices": resume}

    monkeypatch.setattr(swing_clock, "_execute", execute)
    start = stamp(begin)
    for minutes in (0, 1, 9, 10, 11, 20, 35, 40, 44):
        swing_clock.tick(market, "prepare", clock=lambda: start+timedelta(minutes=minutes))
    assert [row[-1] for row in calls] == ([start, start+timedelta(minutes=10)] if resume else [start])
    with connection.get_db() as db:
        row = db.execute("SELECT state,attempts FROM swing_jobs WHERE market=? AND phase='prepare'", (market,)).fetchone()
        assert tuple(row) == ("done", len(calls))


@pytest.mark.parametrize("failure,expect", [
    ("provider_5xx", True), ("provider_connection_failed", True),
    ("provider_http_rejected", False), ("KIS half-day reference mismatch", False),
])
def test_us_preparation_retries_only_incomplete_screens_after_a_transport_error(failure, expect):
    from pipeline.swing_inputs import _us_rank_interrupted

    source = {"source": None, "rejected": {"kis_trade_pbmn": failure}}
    data = {"status": "partial", "ranking_sources": {"NASDAQ": source, "NYSE": {"source": "ok"}}}
    assert _us_rank_interrupted(data) is expect
    assert not _us_rank_interrupted({**data, "weekly_screen": {"complete": True}})
    assert not _us_rank_interrupted({**data, "status": "available"})
    source["rejected"]["naver_priceTop_usd"] = "provider_http_rejected"
    assert not _us_rank_interrupted(data)


def test_interrupted_krx_batch_never_restarts_near_freeze(ledger, monkeypatch):
    monkeypatch.setattr(swing_clock, "_execute", lambda *_: {"status": "partial", "recheck_prices": True})
    start = stamp("2026-12-27T23:00:00Z")
    assert swing_clock.tick("KRX", "prepare", clock=lambda: start)
    assert swing_clock.tick("KRX", "prepare", clock=lambda: start+timedelta(minutes=40)) is None


@pytest.mark.parametrize("final_status", ["available", "missing"])
def test_half_day_uses_one_post_settlement_slot_only_for_a_provisional_tape(ledger, monkeypatch, final_status):
    from market_data.calendar import us_half_day_turnover_retry
    from web.services.swing_board import _closing_jobs

    assert us_half_day_turnover_retry("2025-07-03", stamp("2025-07-03T21:30Z"), provisional=True) == stamp(
        "2025-07-04T00:45Z")
    assert swing_clock.due("US", "turnover", stamp("2025-07-04T00:45Z")) == ("2025-07-03", "turnover")
    assert swing_clock.due("US", "turnover", stamp("2025-07-04T01:00Z")) is None
    assert swing_clock.due("US", "turnover", stamp("2026-12-24T01:45Z")) is None  # prior normal day
    assert swing_clock.due("US", "turnover", stamp("2026-12-26T01:45Z")) is None  # prior holiday
    calls = []

    def execute(market, day, group, clock):
        assert (market, day, group) == ("US", DAY, "turnover")
        calls.append(clock())
        return {"status": final_status if len(calls) == 4 else "missing", "ranking_sources": {
            "NASDAQ": {"source": None, "rejected": {"kis_trade_pbmn": "KIS half-day reference mismatch"}}}}

    monkeypatch.setattr(swing_clock, "_execute", execute)
    late = stamp("2026-12-25T01:45Z")
    # The post-settlement window by itself can never start a new daily series.
    assert swing_clock.tick("US", "turnover", clock=lambda: late) is None
    for at in ("18:30", "21:30", "22:30", "22:31", "22:59", "23:45"):
        swing_clock.tick("US", "turnover", clock=lambda: stamp(DAY+"T"+at+"Z"))
    assert len(calls) == 3
    with connection.get_db() as db:
        pending = _closing_jobs(db, "US", DAY, late-timedelta(seconds=1), owner=True)["turnover"]
        assert pending["state"] == "deferred" and pending["retry"] == "12.25 10:45"
        assert pending["attempts"] == 3
    for minutes in (-1, 0, 1, 6, 14, 15):
        swing_clock.tick("US", "turnover", clock=lambda: late+timedelta(minutes=minutes))
    assert len(calls) == 4 and calls[-1] == late
    with connection.get_db() as db:
        ended = _closing_jobs(db, "US", DAY, late+timedelta(minutes=1), owner=True)["turnover"]
        assert ended["state"] == ("done" if final_status == "available" else "error")
        assert "retry" not in ended and [r["attempt"] for r in ended["history"]] == [1, 2, 3, 4]
        assert db.execute("SELECT count(*) FROM swing_jobs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM swing_notices").fetchone()[0] == 0


def test_late_half_day_comparison_does_not_override_provider_rejection():
    assert not swing_clock._provisional_tape({"ranking_sources": "unknown"})
    assert not swing_clock._provisional_tape({"ranking_sources": {"NASDAQ": {"rejected": []}}})
    def rejected(reason):
        return {"source": None, "rejected": {"kis_trade_pbmn": reason}}
    one = rejected("KIS half-day reference mismatch")
    other = rejected("provider_http_rejected")
    assert not swing_clock._provisional_tape({"ranking_sources": {"NASDAQ": one, "NYSE": other}})
    assert not swing_clock._provisional_tape({"ranking_sources": {
        "NASDAQ": {**one, "source": "naver_priceTop_usd"}, "NYSE": rejected("unverified KIS ranking session")
    }})

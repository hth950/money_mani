"""Daily guidance must never become an order, a label or a rewrite of an existing observation."""

from datetime import timedelta
import json

import pytest
from fastapi.testclient import TestClient

from market_data.calendar import completed_sessions
from pipeline import swing_alerts, swing_inputs, swing_session
from scoring import swing_recommendations as guidance
from scoring.swing_ranking import Rank
from tests.test_swing_board import app_for_test, demo_db
from tests.test_swing_session import DAY, E, prices
from web.db import connection
from web.services import swing_board, swing_store as store

CUTOFF, OPEN, CLOSE = swing_inputs.clocks("US", DAY)
PROOF = {"weekly_complete": True, "weekly_selected": 30, "coverage_pct": 90.0}


def filing(market, cutoff):
    return {
        "provider": "sec" if market == "US" else "dart",
        "status": "available",
        "observed_at": store.iso(cutoff - timedelta(minutes=12)),
        "details": {"window_days": 7, "event_count": 0, "events": []},
    }


def article(direction, cutoff=CUTOFF):
    return {
        "direction": direction,
        "published_at": store.iso(cutoff - timedelta(hours=1)),
        "available_at": store.iso(cutoff - timedelta(minutes=5)),
    }


def sample(market="US"):
    return dict(
        ticker="AAA",
        instrument_id="sample",
        eligible=True,
        close=100.0,
        ret20=0.11,
        index_ret20=0.03,
        action="OBSERVE",
        direction="LONG",
        close_history=[90.0] * 20 + [100.0],
        buy_consensus=True,
        sell_consensus=False,
        comparison={"status": "available"},
        news=1,
        events=[article(1)],
        flow=0.02,
        filings=filing(market, CUTOFF),
        risk={
            "status": "available",
            "risk_score": 30,
            "risk_level": "LOW",
            "axes": {"macro": 0.6, "technical": 0.5, "rsi": 58},
            "volatility": {"atr_pct": 0.04},
        },
    )


def score(m=None, *, proof=PROOF, market="US"):
    return guidance.freeze(market, [m or sample()], [Rank("AAA", "B", 0.5, 1, True)], proof, CUTOFF)[
        "items"
    ].get("AAA")


@pytest.mark.parametrize(
    ("market", "news", "flow", "expected"),
    [
        ("US", 1, None, "BUY"),
        ("US", 0, None, "CONDITIONAL"),
        ("US", -1, None, "HOLD_OFF"),
        ("US", None, 0.3, "UNAVAILABLE"),
        ("KRX", 0, 0.02, "BUY"),
        ("KRX", None, 0.03, "CONDITIONAL"),
        ("KRX", 0, -0.04, "CONDITIONAL"),
        ("KRX", 0, None, "UNAVAILABLE"),
    ],
)
def test_market_inputs(market, news, flow, expected):
    m = sample(market)
    m.update(news=news, flow=flow, events=[article(news)] if news else [])
    result = score(m, market=market)
    assert result["tier"] == expected
    if expected not in guidance.ACTIONABLE:
        assert all(result[k] is None for k in ("low", "high", "stop", "target"))


def test_levels_are_inward_and_ordered():
    assert guidance.levels("US", 100, 0.04, "BUY") == {
        "low": 98.0,
        "high": 101.0,
        "stop": 94.0,
        "target": 108.0,
    }
    assert guidance.levels("KRX", 10_000, 0.04, "CONDITIONAL") == {
        "low": 9700,
        "high": 10000,
        "stop": 9400,
        "target": 10800,
    }
    assert guidance.levels("US", 10.25, 0.03, "BUY") == {
        "low": 10.10,
        "high": 10.32,
        "stop": 9.79,
        "target": 10.86,
    }
    for atr in (0.0501, 0.0, float("nan"), True, None):
        assert guidance.levels("US", 100, atr, "BUY") is None
    assert guidance.levels("KRX", 1_000, 0.00002, "BUY") is None


@pytest.mark.parametrize(
    "events",
    [
        [],
        [article(-1)],
        [dict(article(1), available_at=store.iso(CUTOFF + timedelta(microseconds=1)))],
        [dict(article(1), published_at=store.iso(CUTOFF))],
        [dict(article(1), direction=True)],
        [dict(article(1), published_at="2026-12-24")],
        [article(-1), article(1)],
    ],
)
def test_positive_signal_requires_consistent_cutoff_events(events):
    assert score(dict(sample(), events=events))["tier"] == "UNAVAILABLE"


def test_exact_clock_and_risk_boundaries():
    m = sample()
    m["filings"]["observed_at"] = store.iso(CUTOFF - timedelta(hours=1))
    m["events"][0]["available_at"] = store.iso(CUTOFF)
    m["risk"].update(risk_score=35, volatility={"atr_pct": 0.05})
    assert score(m)["tier"] == "BUY"
    m["risk"]["risk_score"] = 60
    assert score(m)["tier"] == "CONDITIONAL"
    m["risk"]["volatility"]["atr_pct"] = 0.05000001
    assert score(m)["tier"] == "HOLD_OFF"


@pytest.mark.parametrize(
    ("path", "value", "tier"),
    [
        ("action", "WATCH", "INTEREST"),
        ("action", "HOLD_OFF", "HOLD_OFF"),
        ("direction", "CONFLICT", "UNAVAILABLE"),
        ("sell_consensus", True, "HOLD_OFF"),
        ("comparison.status", "missing", "UNAVAILABLE"),
        ("risk.risk_score", float("nan"), "UNAVAILABLE"),
        ("risk.risk_score", 61, "HOLD_OFF"),
        ("risk.risk_level", "VERY_HIGH", "HOLD_OFF"),
        ("risk.risk_score", 36, "CONDITIONAL"),
        ("risk.hard_block_reason", "check", "UNAVAILABLE"),
        ("risk.axes.macro", None, "UNAVAILABLE"),
        ("risk.axes.macro", 0.2, "HOLD_OFF"),
        ("risk.axes.rsi", 70, "CONDITIONAL"),
        ("risk.axes.rsi", 80, "HOLD_OFF"),
        ("index_ret20", 0, "CONDITIONAL"),
        ("ret20", 0, "UNAVAILABLE"),
        ("risk.volatility.atr_pct", 0.06, "HOLD_OFF"),
        ("risk.volatility.atr_pct", 0, "UNAVAILABLE"),
        ("close_history", [103.0] * 20 + [100.0], "INTEREST"),
        ("filings.status", "partial", "UNAVAILABLE"),
        ("filings.observed_at", store.iso(CUTOFF + timedelta(seconds=1)), "UNAVAILABLE"),
        ("filings.observed_at", store.iso(CUTOFF - timedelta(days=1)), "UNAVAILABLE"),
        ("filings.details", {"window_days": 7, "event_count": 1, "events": [{}]}, "INTEREST"),
    ],
)
def test_veto_and_validation_before_guidance(path, value, tier):
    m = sample()
    branch = m
    *parents, field = path.split(".")
    for name in parents:
        branch = branch[name]
    branch[field] = value
    assert score(m)["tier"] == tier


def test_no_silent_upgrade_or_incomplete_screen():
    for bad in (
        {"weekly_complete": False},
        {"weekly_selected": 29},
        {"coverage_pct": 89.999},
        {"coverage_pct": True},
        {"coverage_pct": float("nan")},
    ):
        assert score(proof={**PROOF, **bad}) is None
    assert score(dict(sample(), news=0, events=[], buy_consensus=False))["tier"] == "INTEREST"
    assert guidance.freeze("US", [sample()], [Rank("AAA", "D", 0.8, 1, True)], PROOF, CUTOFF)["items"] == {}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "fixture.db")
    demo_db()


def seed(monkeypatch, market="US", *, day=DAY, opening_miss=False, empty=False, screen_complete=True):
    """Use the real freeze, volatility and scorer. Only external market data is synthetic."""
    cutoff, opening, _ = swing_inputs.clocks(market, day)
    codes = ["AAA", "BBB", "LMT"] if market == "US" else ["123456", "123457", "123458"]
    changes = {code: (-0.04 if empty else change) for code, change in zip(codes, [0.12, 0.11, 0.10])}
    changes.update({f"T{i:02}": -0.02 for i in range(27)})
    p = prices(market, day, changes, cutoff)
    p.update(
        weekly_screen={"complete": screen_complete, "resolved": 120 if screen_complete else 99, "expected": 120},
        weekly_observed_at=p["observed_at"],
        weekly_turnover={"confirmed": True, "method": "reported_krw_v1", "unconfirmed": 0},
        macro={
            "status": "available",
            "provider": "cboe_daily",
            "score": 0.8,
            "observed_at": p["observed_at"],
            "details": {"session": completed_sessions("US", cutoff, 1)[0]},
        },
    )
    for m in p["members"]:
        t = m["ticker"]
        m.update(
            in_weekly_universe=True,
            liquidity_method="reported_traded_amount",
            filings=filing(market, cutoff),
            flow_input={
                "status": "available",
                "observed_at": p["observed_at"],
                "provider": "kis",
                "details": {
                    "sessions": completed_sessions(market, cutoff, 5),
                    "unit": "KRW",
                    "krx_flow_5d": 0.02 if t == codes[0] else -0.02,
                },
            },
        )
        # Keep twenty-day and current prices fixed but avoid constructing an all-up RSI.
        frame = p["bars"][t]
        for j in (-2, -4, -6, -8, -10, -12):
            frame.iloc[j, frame.columns.get_indexer(["Open", "High", "Low", "Close"])] *= 1.035
    p["prices"] = {t: swing_inputs.encode_bars(df) for t, df in p.pop("bars").items()}
    assert swing_inputs.save_preparation(market, day, "test", p, cutoff - timedelta(minutes=6), cutoff)
    monkeypatch.setattr(swing_inputs, "policy", lambda m: ("test", {"model": "demo"}, E()))
    monkeypatch.setattr(
        swing_session.swing_news,
        "window",
        lambda *a: {
            "status": "available",
            "model": "demo",
            "article_count": 4,
            "domain_count": 2,
            "by_ticker": {
                codes[0]: {
                    "direction": 1,
                    "instrument_id": market + "-" + codes[0],
                    "events": [
                        {
                            "title": "테스트 뉴스",
                            **article(1, cutoff),
                            "publisher": "test",
                            "url": "https://example.org/demo",
                        }
                    ],
                }
            },
        },
    )
    monkeypatch.setattr(swing_board, "_configured_version", lambda _: "test")
    result = swing_session.freeze(market, day, clock=lambda: opening if opening_miss else cutoff)
    return result["run_id"]


def test_real_freeze_board_notice_and_owner_history(isolated, monkeypatch):
    rid = seed(monkeypatch)
    current = CUTOFF + timedelta(minutes=1)
    b = swing_board.board(now=current)
    us = b["markets"][1]
    assert b["entry_allowed"] is False
    assert [m["action"] for m in us["observations"]] == ["OBSERVE", "OBSERVE", "HOLD_OFF"]
    assert [m["recommendation_tier"] for m in us["observations"]] == ["BUY", "CONDITIONAL", "HOLD_OFF"]
    assert all(m["entry_allowed"] is False and "portfolios" not in m["risk"] for m in us["observations"])
    assert us["recommendations"]["counts"]["BUY"] == 1
    assert [m["recommendation_tier"] for m in store.latest_actions(as_of=current)] == [
        "BUY",
        "CONDITIONAL",
        "HOLD_OFF",
    ]
    old_board = swing_board.board
    monkeypatch.setattr(swing_board, "board", lambda **kw: b)
    client = TestClient(app_for_test("viewer"))
    html = client.get("/signals").text
    assert "매수 추천 1 · 조건부 추천 1" in html
    assert "$109.44 ~ $113.28" in html and "$122.25" in html and "$104.31" in html
    assert "진입 보류" in html and "기존 전략 매수 합의" in html
    assert "추천 성과 ↗" not in html and "/api/paper-trading/orders" not in html
    assert "portfolios" not in client.get("/api/swing").text
    assert client.get("/api/swing/validation?market=US").status_code == 403
    assert "추천 성과 ↗" in TestClient(app_for_test("owner")).get("/signals").text
    results = swing_board.validation("US", now=current)["recommendations"]
    assert results["sessions"]["picked"] == 1 and len(results["recent"]) == 2
    assert {r["entry"] for r in results["recent"]} == {"unknown"}
    assert results["tiers"][0]["count"] == 1
    actual = swing_board.validation
    monkeypatch.setattr(
        swing_board, "validation", lambda market, version: actual(market, version, now=current)
    )
    owner = TestClient(app_for_test("owner"))
    api = owner.get("/api/swing/validation?market=US&version=test")
    assert api.status_code == 200 and api.json()["recommendations"] == results
    rendered = owner.get("/validation?venue=US&period=10&version=test")
    assert rendered.status_code == 200 and 'id="recommendations-title"' in rendered.text
    assert "$109.44" in rendered.text and "$113.28" in rendered.text
    notices = []

    def send(**kw):
        notices.append(kw["content"])
        return True

    assert swing_alerts.observations(rid, send=send, now=current) == "sent"
    assert swing_alerts.observations(rid, send=send, now=current) == "duplicate"
    assert len(notices) == 1
    assert "매수 추천 · AAA" in notices[0] and "조건부 추천 · BBB" in notices[0]
    assert "LMT" not in notices[0] and "$109.44~$113.28" in notices[0]
    assert "자동 주문 없음" in notices[0]
    # A replay never calls the model, re-ranks, promotes or sends another message.
    monkeypatch.setattr(guidance, "freeze", lambda *a: pytest.fail("re-evaluated frozen run"))
    assert swing_session.freeze("US", DAY, clock=lambda: current)["replay"]
    assert old_board(now=current)["markets"][1]["recommendations"] == us["recommendations"]
    assert old_board(now=CLOSE)["markets"][1]["observations"] == []
    assert swing_alerts.observations(rid, send=send, now=CLOSE) == "unavailable"
    assert len(notices) == 1


def test_krx_and_late_notification(isolated, monkeypatch):
    rid = seed(monkeypatch, "KRX")
    _, opening, _ = swing_inputs.clocks("KRX", DAY)
    b = swing_board.board(now=opening, owner=True)
    obs = b["markets"][0]["observations"]
    assert obs[0]["recommendation_tier"] == "BUY"
    assert obs[1]["recommendation_tier"] == "CONDITIONAL"
    monkeypatch.setattr(swing_board, "board", lambda **kw: b)
    html = TestClient(app_for_test("owner")).get("/signals").text
    assert "시가 조건 종료" in html
    assert "10,944원 ~ 11,328원" in html
    messages = []
    assert (
        swing_alerts.observations(rid, send=lambda **kw: messages.append(kw["content"]) or True, now=opening)
        == "sent"
    )
    assert "장전 관찰 목록" in messages[0] and "추천" not in messages[0] and "목표" not in messages[0]


def test_explicit_no_picks_day_distinct_from_unavailable(isolated, monkeypatch):
    rid = seed(monkeypatch, empty=True)
    assert swing_board.validation("US", now=CUTOFF)["recommendations"]["sessions"]["no_pick"] == 1
    messages = []
    assert (
        swing_alerts.observations(rid, send=lambda **kw: messages.append(kw["content"]) or True, now=CUTOFF)
        == "sent"
    )
    assert "오늘 추천 없음" in messages[0]
    b = swing_board.board(now=CUTOFF)
    assert b["markets"][1]["recommendations"]["status"] == "ready"
    monkeypatch.setattr(swing_board, "board", lambda **kw: b)
    assert "오늘 추천 없음" in TestClient(app_for_test("viewer")).get("/signals").text


def test_past_and_corrupt_inputs_never_turn_into_recommendations(isolated, monkeypatch):
    rid = seed(monkeypatch)
    with connection.get_db() as db:
        run = db.execute("SELECT * FROM swing_runs WHERE id=?", (rid,)).fetchone()

        def check(details):
            rows = store.observations(db, rid)
            res = store.recommendations(run, details, rows)
            assert all(m["recommendation_tier"] is None for m in rows)
            return res["status"]

        assert check({}) == "legacy"
        for k, v in [
            ("tier", "TYPO"),
            ("high", 99999),
            ("reasons", None),
            ("reference", 300),
            ("target", False),
        ]:
            details = json.loads(run["details_json"])
            details["recommendations"]["items"]["BBB"][k] = v
            assert check(details) == "unavailable"
        details = json.loads(run["details_json"])
        details["recommendations"]["items"]["LMT"] = details["recommendations"]["items"]["AAA"]
        assert check(details) == "unavailable"
        details = json.loads(run["details_json"])
        details["recommendations"]["version"] = "old"
        assert check(details) == "unavailable"


def test_failure_isolated_from_frozen_basket(isolated, monkeypatch):
    def fail(*args):
        raise ValueError("mock")

    monkeypatch.setattr(guidance, "freeze", fail)
    seed(monkeypatch)
    us = swing_board.board(now=CUTOFF)["markets"][1]
    assert us["recommendations"]["status"] == "unavailable"
    assert us["count"] == 2 and len(us["observations"]) == 3
    assert not any(m["recommendation"] for m in us["observations"])


def test_decision_finishing_at_open_is_not_eligible(isolated, monkeypatch):
    rid = seed(monkeypatch, opening_miss=True)
    with connection.get_db() as db:
        row = db.execute("SELECT * FROM swing_runs WHERE id=?", (rid,)).fetchone()
        assert row["state"] == "unavailable" and "recommendations" not in json.loads(row["details_json"])
    assert swing_alerts.observations(rid, send=lambda **kw: pytest.fail("late"), now=OPEN) == "unavailable"


@pytest.mark.parametrize(("market", "index"), [("KRX", 0), ("US", 1)])
def test_closed_cards_survive_the_weekend_until_publication(isolated, monkeypatch, market, index):
    rid = seed(monkeypatch, market)
    _, _, close = swing_inputs.clocks(market, DAY)
    next_day = "2026-12-28"
    cutoff, opening, next_close = swing_inputs.clocks(market, next_day)

    def venue(now):
        return swing_board.board(now=now)["markets"][index]

    live = venue(close - timedelta(microseconds=1))
    assert live["active"] and live["last_closed"] is None
    for now in (
        close,
        close + timedelta(days=1),
        opening - timedelta(hours=1),
        opening - timedelta(minutes=30),
        cutoff,
        cutoff + timedelta(seconds=2),
    ):
        current = venue(now)
        assert current["session"] == next_day and not current["active"]
        assert current["recommendations"] == {"status": "waiting"}
        assert not current["observations"] and current["count"] == 0
        closed = current["last_closed"]
        assert closed["session"] == DAY and closed["closing"] == live["closing"]
        assert not closed["active"] and not closed["entry_allowed"]
        assert closed["observations"] == live["observations"]
        assert closed["recommendations"] == live["recommendations"]
        assert not store.latest_actions(as_of=now)
    assert (
        swing_alerts.observations(rid, send=lambda **kw: pytest.fail("stale alert"), now=close)
        == "unavailable"
    )

    # A genuine no-pick day replaces the list. Never search back for a more attractive result.
    seed(monkeypatch, market, day=next_day, empty=True)
    assert venue(cutoff - timedelta(seconds=1))["last_closed"]["session"] == DAY
    published = venue(cutoff)
    assert published["active"] and published["last_closed"] is None
    assert published["recommendations"]["status"] == "ready" and not published["observations"]
    latest = venue(next_close)["last_closed"]
    assert latest["session"] == next_day and not latest["observations"]
    assert not any(latest["recommendations"]["counts"].values())


def test_failed_freeze_keeps_dated_cards_without_exposing_owner_data(isolated, monkeypatch):
    seed(monkeypatch)
    day = "2026-12-28"
    _, opening, close = swing_inputs.clocks("US", day)
    seed(monkeypatch, day=day, opening_miss=True)
    original = swing_board.board
    for when in (opening, close):
        monkeypatch.setattr(swing_board, "board", lambda **kw: original(now=when, **kw))
        viewer = TestClient(app_for_test("viewer"))
        api = viewer.get("/api/swing")
        assert "portfolios" not in api.text
        us = api.json()["markets"][1]
        assert not us["active"] and not us["observations"] and us["state"] == "unavailable"
        assert us["latest_session"] == day and us["last_closed"]["session"] == DAY
        for url in ("/", "/signals"):
            html = viewer.get(url).text
            assert f"{day} 추천 확정 실패" in html and "지난 추천 · 장 마감" in html
            assert "당시 매수 추천" in html and "$109.44 ~ $113.28" in html and "테스트 뉴스" in html
            assert "추천 성과 ↗" not in html and "data-open-market" not in html
        assert not store.latest_actions(as_of=when)


@pytest.mark.parametrize("payload", [{}, {"recommendations": {"status": "ready", "version": "invalid"}}])
def test_closed_cards_never_promote_legacy_or_invalid_records(isolated, monkeypatch, payload):
    seed(monkeypatch)
    with connection.get_db() as db:
        frozen = store.latest_run(db, "US", CLOSE)["details_json"]
    read = store.read_object
    monkeypatch.setattr(store, "read_object", lambda raw: payload if raw == frozen else read(raw))
    assert swing_board.board(now=CLOSE)["markets"][1]["last_closed"] is None


def test_market_rollovers_are_independent(isolated, monkeypatch):
    seed(monkeypatch, "KRX")
    seed(monkeypatch, "US")
    day = "2026-12-28"
    seed(monkeypatch, "KRX", day=day)
    kr_cutoff, _, kr_close = swing_inputs.clocks("KRX", day)
    kr, us = swing_board.board(now=kr_cutoff)["markets"]
    assert kr["active"] and kr["session"] == day and not kr["last_closed"]
    assert not us["active"] and us["last_closed"]["session"] == DAY
    kr, us = swing_board.board(now=kr_close)["markets"]
    assert [m["last_closed"]["session"] for m in (kr, us)] == [day, DAY]
    assert all(not m["active"] and not m["observations"] for m in (kr, us))
    assert [m["last_closed"]["observations"][0]["ticker"] for m in (kr, us)] == ["123456", "AAA"]


def test_incomplete_recommendations_and_repeated_misses_keep_last_confirmation(isolated, monkeypatch):
    seed(monkeypatch)
    day = "2026-12-28"
    seed(monkeypatch, day=day, screen_complete=False)
    cutoff, _, close = swing_inputs.clocks("US", day)
    board = swing_board.board
    for when in (cutoff, close):
        monkeypatch.setattr(swing_board, "board", lambda **kw: board(now=when, **kw))
        us = swing_board.board()["markets"][1]
        assert us["state"] == "complete" and not us["quality"]["price_evidence"]["weekly_complete"]
        assert us["last_closed"]["session"] == DAY
        assert us["active"] == (when == cutoff)
        assert all(row["recommendation"] is None for row in us["observations"])
        html = TestClient(app_for_test("viewer")).get("/signals").text
        assert f"{day} 추천 확정 실패" in html and "당시 매수 추천" in html
        assert (f"{day} 관찰 목록 · 추천 미확정" in html) == (when == cutoff)
    for day in ("2026-12-29", "2026-12-30"):
        seed(monkeypatch, day=day, opening_miss=True)
        _, _, close = swing_inputs.clocks("US", day)
        us = board(now=close)["markets"][1]
        assert us["state"] == "unavailable" and us["latest_session"] == day
        assert us["last_closed"]["session"] == DAY and not us["observations"]


def test_missing_run_still_warns_after_close(isolated, monkeypatch):
    seed(monkeypatch)
    _, _, close = swing_inputs.clocks("US", "2026-12-28")
    board = swing_board.board(now=close)
    monkeypatch.setattr(swing_board, "board", lambda **kw: board)
    html = TestClient(app_for_test("viewer")).get("/signals").text
    assert "2026-12-28 추천 미확정" in html and "당시 매수 추천" in html
    assert "다음 확정 예정 12.29 23:15" in html

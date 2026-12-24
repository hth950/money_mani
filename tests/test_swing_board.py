"""HTTP read paths share the frozen store. The board never queries a broker."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pipeline import swing_inputs as inputs, swing_session, swing_alerts
from web.db import connection
from web.db.migrate import run_schema_migrations
from web.routers.pages import router
from web.services import swing_board
from tests.test_swing_session import prices, DAY, E


def demo_db():
    connection.init_db()
    run_schema_migrations()
    with connection.get_db() as db:
        db.execute("""INSERT INTO positions (ticker,market,strategy_name,entry_price,entry_date,ticker_name)
                    VALUES ('AMZN','US','demo',100,'2026-11-23','테스트 보유 종목')""")


def app_for_test(role):
    app = FastAPI()

    @app.middleware("http")
    async def principal(request, call_next):
        request.state.user = SimpleNamespace(role=role, username="테스트")
        request.state.csrf_token = "test"
        return await call_next(request)

    app.include_router(router)
    return app


def seed_market(market, changes, monkeypatch):
    version = "test-" + market
    cutoff = inputs.clocks(market, DAY)[0]
    prepared = prices(market, DAY, changes, cutoff)
    prepared["prices"] = {t: inputs.encode_bars(df) for t, df in prepared.pop("bars").items()}
    inputs.save_preparation(market, DAY, version, prepared, cutoff - timedelta(minutes=12), cutoff)
    monkeypatch.setattr(inputs, "policy", lambda m: ("test-" + m, {"model": "demo"}, E()))
    monkeypatch.setattr(swing_session.swing_news, "window", lambda *a: dict(
        status="available", parse_rate=1., fresh_24h_ratio=1., model="demo", model_calls=1,
        usage_reported_calls=1, cost_usd=0., article_count=4, domain_count=2,
        by_ticker={"NVDA": {"direction": 1, "instrument_id": "US-NVDA", "events": [
            dict(article_id="x", title="실적 발표 원문 (테스트)", publisher="example.org",
                 published_at="2026-12-24T12:34:00+00:00", url="https://example.org/release")]}},
    ))
    return swing_session.freeze(market, DAY, clock=lambda: cutoff)


@pytest.fixture
def board_db(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "board.db")
    demo_db()
    run_schema_migrations()
    return connection.DB_PATH


def test_board_renders_empty_and_does_not_query_kis_or_news(board_db, monkeypatch):
    monkeypatch.setattr(swing_session.swing_news, "collect", lambda *a: pytest.fail("paid call"))
    monkeypatch.setattr(inputs.swing_universe, "fetch_history", lambda *a: pytest.fail("price call"))
    owner = TestClient(app_for_test("owner"))
    for path in ("/", "/signals", "/validation", "/validation?venue=US&period=20"):
        result = owner.get(path)
        assert result.status_code == 200
        assert "/api/paper-trading/orders" not in result.text
    assert owner.get("/api/swing").json()["entry_allowed"] is False
    assert owner.get("/api/swing/validation?market=US&version=bogus").status_code == 404
    assert owner.get("/api/swing/validation?market=OTHER").status_code == 422
    guest = TestClient(app_for_test("viewer"))
    assert "테스트 보유 종목" not in guest.get("/signals").text
    assert guest.get("/api/swing").json()["holdings"] == []


def test_new_board_links_only_active_evidence_and_never_sends_twice(board_db, monkeypatch):
    seed_market("KRX", {"0126Z0": .12}, monkeypatch)
    first = seed_market("US", {"NVDA": .18, "LMT": .17, "TSLA": .12, "AMD": -.02}, monkeypatch)
    now = datetime(2026,12,24,15,tzinfo=timezone.utc)
    from web.services import decision_label_service
    # Advance only the synthetic clock. Production rejects future report inputs.
    monkeypatch.setattr(decision_label_service, "observation_cutoff", lambda value: min(now, value))
    board = swing_board.board(now=now, owner=True)
    kr, us = board["markets"]
    assert not kr["observations"] and kr["latest_session"] == DAY and kr["session"] == "2026-12-28"
    assert us["count"] == 2 and len(us["observations"]) == 3
    assert us["validation"]["window"]["recorded"] == 1
    assert us["quality"]["coverage"]["news"] == 4
    monkeypatch.setattr(swing_board, "board", lambda **k: board)
    owner = TestClient(app_for_test("owner"))
    html = owner.get("/").text
    assert "실적 발표 원문 (테스트)" in html and "https://example.org/release" in html
    assert "주간 심사 확인" in html and "주간 종목 범위 미확인" in html and "성과 비교 제외" in html
    assert "0.00000" in html and "테스트 보유 종목" in html and "진입 보류" in html
    notices = []
    def sender(**kw):
        notices.append(kw["content"])
        return True
    assert swing_alerts.observations(first["run_id"], send=sender, now=now) == "sent"
    assert swing_alerts.observations(first["run_id"], send=sender, now=now) == "duplicate"
    assert len(notices) == 1 and "NVDA" in notices[0] and "LMT" not in notices[0]
    assert "매수" not in notices[0]


def test_owner_sees_per_instrument_sensitivity_table(board_db, monkeypatch):
    base = swing_board.validation("US")
    row = {"ticker": "GOLD (2026-02-03)", "passed": False, "days": {"basket": 58},
           "mean_pct": {"net": 2.2, "index": .12, "basket": -.41, "price": .05}}
    base["horizons"]["10"]["D"]["leave_one_out"] = {
        "tested": 1, "failed": [row["ticker"]], "worst_mean_pct": {"basket": -.41}, "rows": [row],
    }
    monkeypatch.setattr(swing_board, "validation", lambda *a: base)
    screen = TestClient(app_for_test("owner")).get("/validation?venue=US&period=10")
    assert screen.status_code == 200
    assert "GOLD (2026-02-03)" in screen.text and "58일" in screen.text
    assert "현금일에도 전체 적격" in screen.text and "제외 종목" in screen.text

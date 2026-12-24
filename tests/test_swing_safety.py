"""Operational observation-mode invariants, with the actual order policy."""
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scoring.swing_policy import Action, Snapshot, decide
from web.db import connection
from web.routers import paper_trading
from web.services.paper_trading_service import PaperTradingConflict, PaperTradingService
from web.services.position_service import PositionService
from web.services.signal_service import SignalService
from web.services.swing_store import ensure_schema


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "safety.db")
    connection.init_db()
    with connection.get_db() as db:
        ensure_schema(db)
        ensure_schema(db)
        db.execute("""INSERT INTO scoring_results(market,ticker,scan_date,decision,
                      recommendation_tier,composite_score,source)
                      VALUES ('US','LMT','2026-12-24','EXECUTE','BUY_READY',0.9,'live')""")
    return connection.DB_PATH


def test_legacy_scores_cannot_authorize_buy_or_trigger_prices(ledger, monkeypatch):
    service = PaperTradingService()
    monkeypatch.setattr(service.quote_service, "get_quote", lambda *_: pytest.fail("quote before lock"))
    monkeypatch.setattr(paper_trading, "service", service)
    app = FastAPI()
    app.include_router(paper_trading.router)
    client = TestClient(app)
    order = dict(market="US", ticker="LMT", side="buy", quantity=1,
                 risk_acknowledged=True, risk_snapshot_hash="a" * 64,
                 idempotency_key="never-fill", preview_price=200)
    for suffix in ("/preview", ""):
        response = client.post("/api/paper-trading/orders" + suffix, json=order)
        assert response.status_code == 409
        assert "잠겨" in response.json()["detail"]
    with pytest.raises(PaperTradingConflict):
        service.place_order(order)
    with pytest.raises(PermissionError):
        PositionService().open_position("foo", "LMT", "LMT", "US", 200, "2026-12-24")
    assert service.get_overview()["buy_recommendations"] == []
    assert SignalService().get_actions() == []
    with connection.get_db() as db:
        for table in ("positions", "paper_trades", "paper_positions", "paper_position_marks"):
            assert not db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_pre_lock_receipt_replays_and_existing_position_is_sellable(ledger, monkeypatch):
    service = PaperTradingService()
    order = dict(market="US", ticker="LMT", side="BUY", quantity=2,
                 idempotency_key="old-trade", preview_price=200)
    with connection.get_db() as db:
        pid = db.execute("""INSERT INTO paper_positions(market,ticker,ticker_name,quantity,
             avg_price,remaining_cost) VALUES ('US','LMT','LMT',2,200,400)""").lastrowid
        quote = {"price": 200, "source": "test", "price_at": "2026-12-23T14:30:00Z",
                 "is_delayed": False}
        normalized = service._normalize_order(order)
        service._insert_trade(db, pid, normalized, {}, quote, 400, 0,
                              "old-trade", service._request_hash(normalized), None, None)
    monkeypatch.setattr(service.quote_service, "get_quote", lambda *_: pytest.fail("replay fetched a quote"))
    assert service.place_order(order)["idempotent_replay"] is True
    with pytest.raises(PaperTradingConflict):
        service.place_order({**order, "idempotency_key": "new-trade"})
    monkeypatch.setattr(service.quote_service, "get_quote", lambda *_: quote)
    monkeypatch.setattr(service.quote_service, "get_ohlcv", lambda *_: None)
    sell = {**order, "side": "SELL", "idempotency_key": "exit-order", "quantity": 1}
    assert service.preview_order(sell)["estimated_price"] == 200
    assert service.place_order(sell)["position"]["quantity"] == 1
    assert len(service.list_trades()["items"]) == 2


def test_conflict_is_one_exit_or_hold_off_and_missing_inputs_never_admit():
    values = dict(eligible=True, selected=True, buy_signal=True, sell_signal=True,
                  risk_ok=True, price=123)
    assert decide(Snapshot(**values)).action == Action.HOLD_OFF
    assert decide(Snapshot(**values, held=True)).action == Action.EXIT_REVIEW
    assert decide(Snapshot(held=True, exit_warning="warning")).action == Action.EXIT_REVIEW
    assert decide(Snapshot(eligible=True, selected=True, price=123)).action == Action.UNAVAILABLE
    assert decide(Snapshot(eligible=True, price=float("nan"), risk_ok=True)).action == Action.UNAVAILABLE


def test_calendar_handles_exchange_specific_holidays_and_delays():
    from market_data.calendar import KRXCalendar, NYSECalendar
    assert not KRXCalendar().is_trading_day(date(2026, 12, 31))
    assert NYSECalendar().is_trading_day(date(2026, 12, 31))
    for cal in (KRXCalendar(), NYSECalendar()):
        assert not cal.is_trading_day(date(2027, 1, 1))
        assert cal.next_trading_day(date(2026, 12, 31)) == date(2027, 1, 4)


def test_missing_inputs_and_risk_exceptions_are_visible():
    from pipeline.daily_scan import DailyScan
    from scoring.entry_risk_scorer import EntryRiskScorer

    sig = dict(price=150, composite_score=.9, ticker="0126Z0", market="KRX")
    snapshot = DailyScan._assess_entry_risk(EntryRiskScorer(), sig, positions=[],
                                             sector="", legacy_soft_reason=None)
    missing = snapshot["risk_breakdown"]["data_quality"]["inputs"]["unavailable"]
    assert set(missing) == {"fundamentals_available", "flow_available", "intel_available"}

    class Broken:
        def assess(self, **kwargs):
            raise RuntimeError()

    blocked = DailyScan._assess_entry_risk(Broken(), sig, positions=[], sector="", legacy_soft_reason=None)
    assert blocked["recommendation_tier"] == "UNAVAILABLE" and blocked["hard_block_reason"]


def test_shortened_session_expires_on_time_and_fails_closed():
    from datetime import datetime
    from web.services.swing_store import is_current
    run = dict(market="US", session_date="2026-12-24", state="complete",
               decided_at="2026-12-24T14:15:15+00:00", cutoff_at="2026-12-24T14:15:00+00:00")
    assert is_current(run, datetime.fromisoformat("2026-12-24T17:59:59Z"))
    for stamp in ("2026-12-24T14:15:00Z", "2026-12-24T18:00:00Z", "2026-12-28T15:00Z"):
        assert not is_current(run, datetime.fromisoformat(stamp))

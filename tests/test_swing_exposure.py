"""The candidate universe and the two simulated books have distinct membership."""
from datetime import timedelta
import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from market_data.calendar import completed_sessions, session_times
from pipeline import swing_exposure as exposure, swing_inputs as inputs, swing_session
from scoring.entry_risk_scorer import EntryRiskScorer
from tests.test_swing_board import app_for_test
from tests.test_swing_session import DAY, E, prices
from web.db import connection
from web.db.migrate import run_schema_migrations
from web.services import swing_board, swing_store as store


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "exposure.db")
    connection.init_db()
    run_schema_migrations()
    return connection.DB_PATH


CUTOFF = inputs.clocks("US", DAY)[0]
SESSION = "2026-12-23"
BEFORE = CUTOFF - timedelta(minutes=10)


def observation(ticker, sector, received=BEFORE):
    stamp = store.iso(received)
    return {"status": "partial", "provider": "fundamentals", "observed_at": stamp, "details": {
        "sector": sector, "board": "NASDAQ", "instrument_id": "US-" + ticker, "reference_session": SESSION,
        "quote_checks": {"yfinance": {"status": "available", "sector": sector, "observed_at": stamp}},
    }}


def member(ticker, sector):
    return {"market": "US", "ticker": ticker, "eligible": True, "instrument_id": "US-" + ticker,
            "board": "NASDAQ", "as_of_session": SESSION, "fundamental": observation(ticker, sector)}


@pytest.mark.parametrize("defect", ["late", "different_issuer", "date", "board", "status", "bad_quote", "unknown"])
def test_sector_does_not_survive_an_invalid_listing_or_time(defect):
    m = member("ABC", "Tech")
    assert exposure.verified_sector(m, SESSION, CUTOFF) == "Tech"
    f = m["fundamental"]
    if defect == "late":
        f["observed_at"] = store.iso(CUTOFF + timedelta(microseconds=1))
    elif defect == "different_issuer":
        m["instrument_id"] = "OTHER"
    elif defect == "date":
        f["details"]["reference_session"] = "2026-12-22"
    elif defect == "board":
        m["board"] = "NYSE"
    elif defect == "status":
        f["status"] = "stale"
    elif defect == "bad_quote":
        f["details"]["quote_checks"]["yfinance"]["status"] = "invalid"
    else:
        f["details"]["quote_checks"]["yfinance"]["sector"] = "Unknown"
    assert exposure.verified_sector(m, SESSION, CUTOFF) is None


def test_portfolio_sectors_are_venue_and_book_specific_and_do_not_assume_missing_is_safe():
    universe = [member("ABC", "Technology"), member("XYZ", "Energy")]
    held = [{"market": "US", "ticker": t, "instrument_id": "US-" + t, "ledger": b}
            for t, b in (("ABC", "strategy"), ("ABC", "strategy"), ("XYZ", "paper"), ("OUT", "strategy"))]
    held.append({"market": "KRX", "ticker": "ABC", "instrument_id": "US-ABC", "ledger": "paper"})
    p = exposure.books(held, universe, {}, "US", SESSION, CUTOFF)
    assert len(p["strategy"]) == 2 and len(p["paper"]) == 1
    check = exposure.assess_books(EntryRiskScorer(), p, sector="Technology", market="US",
                                  opportunity_score=None, ticker="NEW", data_quality={"price_available": True})
    strategy, paper = check["portfolios"]["strategy"], check["portfolios"]["paper"]
    assert strategy["unknown_sector_positions"] == strategy["same_sector_positions"] == 1
    assert strategy["expected_sector_weight"] is None and strategy["known_sector_weight"] == .4
    assert paper["expected_sector_weight"] == .2 and paper["same_sector_positions"] == 0
    assert check["risk_score"] == strategy["risk_score"] > paper["risk_score"]
    held[0]["instrument_id"] = held[1]["instrument_id"] = "OLD-ABC"
    assert exposure.books(held, universe, {}, "US", SESSION, CUTOFF)["strategy"][0]["sector"] is None


def insert_held(db, ticker):
    item = {"instrument_id": "US-" + ticker, "ticker": ticker, "board": "NASDAQ", "kind": "common"}
    db.execute("""INSERT INTO swing_listing_history
        VALUES('US',?,'2026-11-01T00:00:00.000000+00:00',NULL,?,?)""",
               (ticker, item["instrument_id"], json.dumps(item)))
    db.execute("""INSERT INTO positions (ticker,market,strategy_name,entry_price,entry_date,ticker_name)
                VALUES (?,'US','demo',100,'2026-11-23',?)""", (ticker, ticker))


def test_extra_equity_sector_never_adds_a_candidate_and_requires_a_verified_dated_close(db_path, monkeypatch):
    with connection.get_db() as db:
        for t in ("HELD", "OUT", "STALE"):
            insert_held(db, t)
    days = completed_sessions("US", BEFORE, 60)
    calls = []

    def history(m, ticker, start, end, board):
        assert end == SESSION and board == "NASDAQ"
        calls.append(ticker)
        return pd.DataFrame({"Open": 101, "High": 102, "Low": 99, "Close": 100, "Volume": 1000,
                             "Stock Splits": 0}, index=pd.DatetimeIndex(days))

    def quote(ticker):
        return {"quoteType": "EQUITY", "currency": "USD", "exchange": "NMS", "symbol": ticker,
                "regularMarketTime": session_times("US", SESSION)[1].timestamp(), "regularMarketPrice": 100,
                "sector": "Technology", "trailingPE": 12}

    monkeypatch.setattr(exposure.swing_universe, "fetch_history", history)
    monkeypatch.setattr(exposure.swing_valuation, "_yahoo_info", lambda t:
                        {**quote(t), "regularMarketPrice": 88} if t == "STALE" else quote(t))
    pool = [member("HELD", "Utilities")]
    data = {"market": "US", "members": pool}
    exposure.supplement(data, lambda: BEFORE, CUTOFF)
    assert calls == ["OUT", "STALE"] and len(data["members"]) == 1
    with connection.get_db() as db:
        positions = exposure.held_rows(db, "US", CUTOFF)
    assert [p["sector"] for p in exposure.books(positions, pool, data, "US", SESSION, CUTOFF)["strategy"]] == [
        "Utilities", "Technology", None]
    data["holding_sectors"]["US-OUT"]["observed_at"] = store.iso(CUTOFF + timedelta(seconds=1))
    assert exposure.books(positions, pool, data, "US", SESSION, CUTOFF)["strategy"][1]["sector"] is None


def test_frozen_risk_and_owner_view_share_evidence_without_public_portfolio_details(db_path, monkeypatch):
    with connection.get_db() as db:
        insert_held(db, "HELD")
    prepared = prices("US", DAY, {"TOP": .20, "HELD": .15, "ZZZ": .05}, CUTOFF)
    prepared["prices"] = {t: inputs.encode_bars(df) for t, df in prepared.pop("bars").items()}
    for m in prepared["members"]:
        m["fundamental"] = observation(m["ticker"], "Technology")
    inputs.save_preparation("US", DAY, "test", prepared, BEFORE, CUTOFF)
    monkeypatch.setattr(inputs, "policy", lambda m: ("test", {"model": "demo"}, E()))
    monkeypatch.setattr(swing_session.swing_news, "window", lambda *args: {"status": "missing"})
    assert swing_session.freeze("US", DAY, clock=lambda: CUTOFF)["observations"] == 2
    from web.services import decision_label_service
    monkeypatch.setattr(decision_label_service, "observation_cutoff", lambda value: min(CUTOFF, value))
    owner = swing_board.board(owner=True, now=CUTOFF)
    guest = swing_board.board(owner=False, now=CUTOFF)
    active = lambda b: next(v for v in b["markets"] if v["market"] == "US")
    o, g = active(owner), active(guest)
    assert [r["ticker"] for r in o["observations"]] == [r["ticker"] for r in g["observations"]]
    portfolio = o["observations"][0]["risk"]["portfolios"]["strategy"]
    assert portfolio["same_sector_positions"] == 1 and portfolio["expected_sector_weight"] == .4
    assert "positions_count" not in json.dumps(guest) and "duplicate_ticker" not in json.dumps(guest)
    assert "보유 중인 종목" not in json.dumps(guest, ensure_ascii=False) and guest["holdings"] == []
    monkeypatch.setattr(swing_board, "board", lambda **kw: owner if kw.get("owner") else guest)
    body = TestClient(app_for_test("owner")).get("/signals").text
    assert "후보 포함 추정 40%" in body and "업종 기준 30% 초과" in body
    assert "후보 포함 추정" not in TestClient(app_for_test("viewer")).get("/signals").text


def test_duplicate_held_candidate_does_not_add_a_second_sector_slot():
    check = exposure.assess_books(
        EntryRiskScorer(), {"paper": [{"ticker": "NEW", "market": "US", "sector": "Technology"}]},
        sector="Technology", market="US", ticker="NEW", opportunity_score=None,
    )
    p = check["portfolios"]["paper"]
    assert p["duplicate_ticker"] and p["same_sector_positions"] == 1
    assert p["expected_sector_weight"] == .2 and p["risk_score"] >= 36


def risk_input(market="US"):
    cutoff = inputs.clocks(market, DAY)[0]
    data = prices(market, DAY, {"A": .26, "B": .15, "C": .11, "D": .1}, cutoff)
    data["prices"] = {t: inputs.encode_bars(df) for t, df in data.pop("bars").items()}
    data["macro"] = {"provider": "cboe_daily", "status": "available", "score": .7,
                     "details": {"session": completed_sessions("US", cutoff, 1)[-1]},
                     "observed_at": store.iso(cutoff)}
    if market == "US":
        fund = observation("A", "Technology")
        fund.update(status="available", score=.8)
        fund["details"]["metric_sources"] = {"per": "yfinance"}
        data["members"][0]["fundamental"] = fund
    return data


def test_real_technical_axis_in_frozen_risk_when_e_unavailable():
    data = risk_input()
    members, ranks = swing_session.assess(data, {"status": "available"}, "US", CUTOFF, None, [], EntryRiskScorer())
    risk = members[0]["risk"]
    assert risk["status"] == "available" and members[0]["comparison"]["status"] == "missing"
    assert risk["quality"]["technical_available"] and risk["quality"]["fundamentals_available"]
    assert risk["axes"]["rsi"] > 70 and risk["axes"]["intel"] == .5
    assert risk["risk_breakdown"]["timing"]["inputs"]["rsi"] == risk["axes"]["rsi"]
    assert risk["risk_breakdown"]["disagreement"]["inputs"]["axis_scores"] == [
        round(risk["axes"]["technical"] * 100, 2), 80, 50, 70]
    assert [r.ticker for r in ranks if r.arm == "B" and r.selected] == ["A", "B", "C"]


@pytest.mark.parametrize("defect", ["issuer", "quote", "received", "nonfinite", "invalid_type", "bad_status"])
def test_partial_outage_cannot_become_clean_or_override_price_selection(monkeypatch, defect):
    data = risk_input()
    fund = data["members"][0]["fundamental"]
    late = store.iso(CUTOFF + timedelta(microseconds=1))
    data["macro"]["observed_at"] = late
    if defect == "issuer":
        fund["details"]["instrument_id"] = "US-OTHER"
    elif defect == "quote":
        fund["details"]["quote_checks"]["yfinance"]["observed_at"] = late
    elif defect == "received":
        fund["observed_at"] = late
    elif defect == "nonfinite":
        fund["score"] = float("nan")
    elif defect == "invalid_type":
        data["members"][0]["fundamental"] = ["oops"]
    else:
        fund["details"]["quote_checks"]["yfinance"] = None
    monkeypatch.setattr(swing_session.TechnicalScorer, "score",
                        lambda *a: {"score": .5, "details": {"error": "not_available"}})
    members, ranks = swing_session.assess(data, {}, "US", CUTOFF, E(), [], EntryRiskScorer())
    risk = members[0]["risk"]
    assert risk["axes"] == {}
    assert not risk["quality"]["fundamentals_available"] and not risk["quality"]["technical_available"]
    assert risk["risk_breakdown"]["data_quality"]["score"] == 80
    assert risk["risk_breakdown"]["disagreement"]["inputs"]["axis_scores"] == []
    assert [r.ticker for r in ranks if r.arm == "B" and r.selected] == ["A", "B", "C"]


def test_krx_uses_signed_net_flow_and_only_observed_news():
    data = risk_input("KRX")
    cutoff = inputs.clocks("KRX", DAY)[0]
    data["members"][0]["flow_input"] = {
        "provider": "kis", "observed_at": store.iso(cutoff), "status": "available",
        "details": {"unit": "KRW", "sessions": completed_sessions("KRX", cutoff, 5), "krx_flow_5d": -.3},
    }
    news = {"status": "available", "by_ticker": {"A": {"direction": -1, "instrument_id": "KRX-A", "events": []}}}
    members, _ = swing_session.assess(data, news, "KRX", cutoff, E(), [], EntryRiskScorer())
    axes = members[0]["risk"]["axes"]
    assert axes["flow"] == .35 and axes["intel"] == 0
    assert "flow" not in members[1]["risk"]["axes"]


@pytest.mark.parametrize("index,value", [(0, 0), (1, .01), (2, 9999999), (3, None), (4, 0)])
def test_recheck_frozen_ohlcv_before_technical_indicators(index, value):
    data = risk_input()
    data["prices"]["A"]["data"][-50][index] = value
    members, ranks = swing_session.assess(data, {}, "US", CUTOFF, E(), [], EntryRiskScorer())
    assert members[0]["action"] == "UNAVAILABLE" and members[0]["reason"] == "invalid_price"
    assert [r.ticker for r in ranks if r.arm == "B" and r.selected] == ["B", "C", "D"]


def test_risk_settings_separate_cohorts(db_path, monkeypatch):
    version, spec, _ = inputs.policy("US")
    monkeypatch.setattr(inputs, "load_entry_risk_config", lambda: {**spec["risk"], "max_sector_weight": .4})
    assert inputs.policy("US")[0] != version

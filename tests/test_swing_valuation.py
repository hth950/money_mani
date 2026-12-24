"""Listing, time and unit checks for the legacy fundamental axis."""
from datetime import datetime

import pytest

from market_data import swing_valuation as valuation
from pipeline.swing_inputs import observe
from scoring.data_collectors import FundamentalCollector


def stamp(iso):
    return datetime.fromisoformat(iso)


def clock():
    return stamp("2026-12-24T13:31:00+00:00")


def source(market):
    us = market == "US"
    return {
        "symbol": "BRK-B" if us else "0126Z0.KQ",
        "exchange": "NYQ" if us else "KOE",
        "currency": "USD" if us else "KRW", "quoteType": "EQUITY",
        "regularMarketTime": stamp("2026-12-23T21:00:00Z" if us else "2026-12-24T06:30:00Z").timestamp(),
        "regularMarketPrice": 1500, "returnOnEquity": 0.23, "dividendYield": 3.1, "dividendRate": 45,
        "profitMargins": 0.1, "sector": "Technology",
    }


def quote():
    return {
        "stck_shrn_iscd": "0126Z0", "stck_prpr": "1500", "acml_vol": "30000",
        "per": "12.50", "eps": "120.00", "pbr": "1.20", "bps": "1250.00", "temp_stop_yn": "N",
    }


def evaluate(monkeypatch, market, info, kis=None, change=None):
    ticker, board, session = (("BRK-B", "NYSE", "2026-12-23") if market == "US"
                              else ("0126Z0", "KOSDAQ", "2026-12-24"))
    member = dict(ticker=ticker, board=board, instrument_id="stable", close=1500, as_of_session=session)
    bars = {"days": [session], "data": [[1490, 1510, 1450, 1500, 30000]]}
    member.update(change or {})
    calls = []

    def fetch(code):
        calls.append(code)
        return info

    def request(path, code, params):
        calls.append(code)
        assert path.endswith("/quotations/inquire-price")
        assert params == {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker}
        if kis is None:
            raise RuntimeError("down")
        return {"output": kis}

    monkeypatch.setattr(valuation, "_yahoo_info", fetch)
    monkeypatch.setattr(valuation, "kis_quote", request)
    result = observe(lambda: valuation.snapshot(
        FundamentalCollector(), market, member, bars, clock), "fundamentals", clock)
    return result, calls


def test_verified_korean_multiples_are_bound_to_the_same_daily_quote(monkeypatch):
    r, calls = evaluate(monkeypatch, "KRX", source("KRX"), quote())
    assert calls == ["0126Z0.KQ", "FHKST01010100"]
    d = r["details"]
    assert r["status"] == "available" and d["roe"] == 0.23 and d["div"] == pytest.approx(3)
    assert d["per"] == 12.5 and d["pbr"] == 1.2
    assert d["metric_sources"] == {"per": "kis", "pbr": "kis", "roe": "yfinance", "div": "yfinance"}
    assert d["quote_checks"]["kis"]["time_precision"] == "observation_only"
    assert not d["period_verified"] and d["reference_session"] == "2026-12-24"


@pytest.mark.parametrize("change", [
    {"stck_shrn_iscd": "005930"}, {"stck_prpr": "1501"}, {"acml_vol": "29999"}, {"temp_stop_yn": "Y"},
])
def test_no_blending_other_session_or_issue(monkeypatch, change):
    r, _ = evaluate(monkeypatch, "KRX", source("KRX"), {**quote(), **change})
    assert r["status"] == "partial"
    assert r["details"]["quote_checks"]["kis"]["reason"] == "kis_dated_bar_mismatch"
    assert set(r["details"]["missing_metrics"]) == {"per", "pbr"}


def test_multiples_require_usable_denominators_and_leave_yahoo_untouched(monkeypatch):
    info = {**source("KRX"), "trailingPE": 14.1}
    r, _ = evaluate(monkeypatch, "KRX", info, {**quote(), "bps": "10"})
    assert r["status"] == "partial" and r["details"]["per"] == 14.1 and r["details"]["pbr"] is None
    assert r["details"]["quote_checks"]["kis"]["checks"]["pbr"] == "ratio_mismatch"
    r, _ = evaluate(monkeypatch, "KRX", source("KRX"), {**quote(), "eps": "0", "bps": "nan"})
    assert set(r["details"]["missing_metrics"]) == {"per", "pbr"}
    r, calls = evaluate(monkeypatch, "KRX", {**info, "priceToBook": 1.8})
    assert r["status"] == "available" and calls == ["0126Z0.KQ"]


def test_us_reuses_existing_score_and_preserves_yield_in_percentage_points(monkeypatch):
    info = {**source("US"), "trailingPE": 16.2, "priceToBook": 1.2}
    r, calls = evaluate(monkeypatch, "US", info)
    assert calls == ["BRK-B"]
    assert r["status"] == "available" and r["details"]["div"] == 3.1
    assert r["details"]["div_score"] == pytest.approx(0.62)
    assert r["details"]["profit_margin"] == 0.1


@pytest.mark.parametrize("changed", [
    {"quoteType": "ETF"}, {"symbol": "BRK-A"}, {"exchange": "NMS"}, {"currency": "CAD"},
    {"regularMarketPrice": 1600}, {"regularMarketTime": None},
    {"regularMarketTime": stamp("2026-12-24T21:00Z").timestamp()},
    {"regularMarketTime": stamp("2026-12-22T21:00Z").timestamp()},
    {"regularMarketTime": stamp("2026-12-23T20:50Z").timestamp()},
])
def test_unconfirmed_us_listing_and_stale_fundamentals_never_score(monkeypatch, changed):
    r, calls = evaluate(monkeypatch, "US", {**source("US"), **changed})
    assert calls == ["BRK-B"] and r["status"] in {"invalid", "stale"} and r["score"] is None
    assert not r["details"]["metric_sources"]


def test_bar_mismatch_stops_before_provider_requests(monkeypatch):
    for changed in ({"close": 1501}, {"as_of_session": "2026-12-23"}, {"instrument_id": None}):
        r, calls = evaluate(monkeypatch, "KRX", source("KRX"), quote(), changed)
        assert r["status"] == "invalid" and not calls


def test_quote_outage_preserves_partial_metrics_only(monkeypatch):
    r, _ = evaluate(monkeypatch, "KRX", source("KRX"))
    assert r["status"] == "partial" and r["details"]["quote_checks"]["kis"]["status"] == "error"
    r, _ = evaluate(monkeypatch, "KRX", {}, quote())
    assert r["status"] == "partial" and r["details"]["source"] == "kis"
    assert set(r["details"]["missing_metrics"]) == {"roe", "div"}

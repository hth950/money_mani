"""Listing, time and unit checks for the legacy fundamental axis."""
from datetime import datetime

import pandas as pd
import pytest

from market_data import swing_valuation as valuation
from pipeline.swing_inputs import encode_bars, observe, policy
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


def evaluate(monkeypatch, market, info, kis=None, change=None, *, encoded=None):
    ticker, board, session = (("BRK-B", "NYSE", "2026-12-23") if market == "US"
                              else ("0126Z0", "KOSDAQ", "2026-12-24"))
    member = dict(ticker=ticker, board=board, instrument_id="stable", close=1500, as_of_session=session)
    bars = encoded or {"days": [session], "data": [[1490, 1510, 1450, 1500, 30000]]}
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


def reconciled_quote(**attrs):
    candle = pd.DataFrame({"Open": [1490], "High": [1510], "Low": [1450], "Close": [1500],
                           "Volume": [30000]}, index=pd.to_datetime(["2026-12-24"]))
    candle.attrs.update(source="kis_daily_raw", last_close_source="naver_krx_regular",
                        last_close_session="2026-12-24", reported_close=1509, later_close=1509, evidence_id=42,
                        krx_close_basis=valuation.KRX_CLOSE_BASIS)
    candle.attrs.update(attrs)
    member = dict(price_source="kis_daily_raw", close_source="naver_krx_regular",
                  close_corrected=True, quote_evidence_id=42)
    kis = dict(quote(), stck_oprc="1490", stck_hgpr="1510", stck_lwpr="1450",
               stck_prpr="1509", per="12.58", pbr="1.21")
    return member, encode_bars(candle), kis


def test_recalculate_only_after_matching_undated_quote_to_verified_after_market_bar(monkeypatch):
    member, bars, kis = reconciled_quote()
    r, calls = evaluate(monkeypatch, "KRX", source("KRX"), kis, member, encoded=bars)
    details = r["details"]
    assert r["status"] == "available" and calls == ["0126Z0.KQ", "FHKST01010100"]
    assert details["per"] == 1500 / 120 and details["pbr"] == 1500 / 1250
    assert details["recalculated_metrics"] == ["per", "pbr"]
    check = details["quote_checks"]["kis"]
    assert check["price"] == 1500 and check["quoted_price"] == 1509 and check["quote_evidence_id"] == 42
    assert check["reported"] == {"per": 12.58, "eps": 120, "pbr": 1.21, "bps": 1250,
                                  "stck_oprc": 1490, "stck_hgpr": 1510, "stck_lwpr": 1450}
    assert check["basis"] == "regular_close_recalculated" and not details["period_verified"]


@pytest.mark.parametrize("attrs,change,raw", [
    ({"source": "yahoo_chart"}, {}, {}), ({"last_close_error": "unverified"}, {}, {}),
    ({"last_close_source": "kis_yahoo_agreement"}, {}, {}), ({"last_close_session": "2026-12-23"}, {}, {}),
    ({"krx_close_basis": "earlier"}, {}, {}), ({"reported_close": None}, {}, {}),
    ({"reported_close": 1508}, {}, {}), ({"later_close": 1508}, {}, {}),
    ({"evidence_id": 41}, {}, {}), ({}, {"quote_evidence_id": None}, {}),
    ({"evidence_id": True}, {"quote_evidence_id": 1}, {}),
    ({}, {"close_corrected": False}, {}), ({}, {"close_error": "unknown"}, {}),
    ({}, {"close_source": "missing"}, {}), ({}, {"price_source": "yahoo_chart"}, {}),
    ({}, {}, {"stck_shrn_iscd": "005930"}), ({}, {}, {"acml_vol": "29999"}),
    ({}, {}, {"temp_stop_yn": "Y"}), ({}, {}, {"stck_oprc": ""}),
    ({}, {}, {"stck_hgpr": 1511}), ({}, {}, {"stck_lwpr": 1449}),
    ({}, {}, {"stck_prpr": "1508"}), ({}, {}, {"stck_prpr": "nan"}),
])
def test_repricing_rejects_unproved_close_or_wrong_ohlcv(monkeypatch, attrs, change, raw):
    member, bars, kis = reconciled_quote(**attrs)
    r, _ = evaluate(monkeypatch, "KRX", source("KRX"), {**kis, **raw}, {**member, **change}, encoded=bars)
    assert r["status"] == "partial"
    assert r["details"]["quote_checks"]["kis"]["reason"] == "kis_dated_bar_mismatch"
    assert "recalculated_metrics" not in r["details"]


def test_quote_that_has_reverted_to_the_regular_close_requires_no_repricing(monkeypatch):
    member, bars, _ = reconciled_quote()
    r, _ = evaluate(monkeypatch, "KRX", source("KRX"), quote(), member, encoded=bars)
    assert r["status"] == "available"
    assert r["details"]["quote_checks"]["kis"]["basis"] == "matched_dated_close_and_volume"
    assert "recalculated_metrics" not in r["details"]


@pytest.mark.parametrize("bad", [{"eps": -120, "per": -12.58}, {"eps": "0"}, {"per": "12.50"}])
def test_krx_uses_only_positive_denominators_confirmed_at_the_reported_price(monkeypatch, bad):
    member, bars, kis = reconciled_quote()
    r, _ = evaluate(monkeypatch, "KRX", source("KRX"), {**kis, **bad}, member, encoded=bars)
    assert r["status"] == "partial" and r["details"]["missing_metrics"] == ["per"]
    assert r["details"]["recalculated_metrics"] == ["pbr"]


def test_krx_repricing_keeps_independent_observations(monkeypatch):
    member, bars, kis = reconciled_quote()
    r, _ = evaluate(monkeypatch, "KRX", dict(source("KRX"), trailingPE=14.1), kis, member, encoded=bars)
    assert r["details"]["per"] == 14.1 and r["details"]["recalculated_metrics"] == ["pbr"]


def test_multiple_basis_changes_only_the_korean_cohort(monkeypatch):
    before = {market: policy(market)[0] for market in ("KRX", "US")}
    monkeypatch.setattr(valuation, "KRX_MULTIPLES", "prospective")
    assert policy("KRX")[0] != before["KRX"] and policy("US")[0] == before["US"]

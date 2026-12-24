from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from market_data import swing_prices as prices
from market_data import swing_universe as universe


def test_kis_rejects_non_mapping_before_reading_provider_status(monkeypatch):
    monkeypatch.setattr(prices, "_kis", lambda: SimpleNamespace(_get=lambda *a: ["unknown"]))
    monkeypatch.setattr(prices, "_next_kis", 0)
    monkeypatch.setattr(prices, "_kis_failed_until", 0)
    with pytest.raises(ValueError, match="KIS quotation error"):
        prices.kis_quote("path", "id", {})


def test_yahoo_converts_split_adjusted_ohlcv_to_as_traded_even_after_range(monkeypatch):
    t = pd.to_datetime(["2020-08-28T13:30:00Z", "2020-08-31T13:30:00Z", "2020-09-01T13:30:00Z"])
    stamps = [int(v.timestamp()) for v in t]
    quote = {
        "open": [125, 127, 131],
        "high": [126, 130, 134],
        "low": [123, 126, 129],
        "close": [125, 129, 132],
        "volume": [160000, 200000, 190000],
    }
    payload = {
        "meta": {"symbol": "AAPL", "exchangeTimezoneName": "America/New_York"},
        "timestamp": stamps,
        "indicators": {"quote": [quote]},
        "events": {"splits": {"event": {"date": stamps[1], "numerator": 4, "denominator": 1}}},
    }
    monkeypatch.setattr(
        prices, "get", lambda *a, **kw: SimpleNamespace(json=lambda: {"chart": {"result": [payload]}})
    )
    full = prices._yahoo("US", "AAPL", "2020-08-28", "2020-08-31", "NASDAQ")
    assert list(full.Close) == [500, 129] and list(full.Volume) == [40000, 200000]
    assert list(full["Stock Splits"]) == [0, 4]
    short = prices._yahoo("US", "AAPL", "2020-08-28", "2020-08-28", "NASDAQ")
    assert short.Close.iloc[0] == 500 and str(short.index.tz) == "America/New_York"


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("duplicate", "duplicate_or_unordered_bars"),
        ("stale", "latest_completed_bar_missing"),
        ("gap", "missing_or_unexpected_sessions"),
        ("split", "recent_split"),
        ("volume", "halted_or_invalid_volume"),
        ("ohlc", "inconsistent_ohlc"),
        ("unknown", "corporate_action_status_unknown"),
        ("mismatch", "price_provider_disagreement"),
    ],
)
def test_session_aligned_quality(defect, reason):
    dates = pd.bdate_range("2025-01-01", periods=65)
    sessions = dates.strftime("%Y-%m-%d").tolist()
    bars = pd.DataFrame(
        {"Open": 11.0, "High": 12.0, "Low": 9.0, "Close": 10.0, "Volume": 100.0, "Stock Splits": 0.0},
        index=dates,
    )
    if defect == "duplicate":
        bars = pd.concat([bars, bars.tail(1)])
    elif defect == "stale":
        bars = bars.iloc[:-1]
    elif defect == "gap":
        bars = bars.drop(dates[-4])
    else:
        col, value = {
            "split": ("Stock Splits", 2.0),
            "volume": ("Volume", 0.0),
            "ohlc": ("Low", 13.0),
            "unknown": ("Stock Splits", np.nan),
            "mismatch": ("Provider Mismatch", True),
        }[defect]
        bars.loc[dates[-2], col] = value
    assert universe._quality(bars, sessions) == reason


def test_kis_raw_krx_and_missing_actions(monkeypatch):
    def request(path, tr, params):
        assert params["FID_ORG_ADJ_PRC"] == "1"
        assert tr == "FHKST03010100" and params["FID_INPUT_ISCD"] == "0126Z0"
        return {
            "output1": {"stck_shrn_iscd": "0126Z0"},
            "output2": [
                {
                    "stck_bsop_date": "20261223",
                    "stck_oprc": "1000",
                    "stck_hgpr": "1100",
                    "stck_lwpr": "900",
                    "stck_clpr": "1020",
                    "acml_vol": "1200",
                    "acml_tr_pbmn": "1201000",
                }
            ],
        }

    monkeypatch.setattr(prices, "kis_quote", request)
    frame = prices._kis_history("KRX", "0126Z0", "2026-12-23", "2026-12-23", "KOSPI")
    assert frame.Close.iloc[0] == 1020 and frame.Amount.iloc[0] == 1201000
    assert "Corporate Action" not in frame


def test_naver_replaces_after_hours_close_with_regular_market_and_checks_reference(monkeypatch):
    info = {
        "2026-12-21": {"regularMarketClosingPrice": "100", "tradingVolume": "99", "basePrice": "99"},
        "2026-12-22": {"regularMarketClosingPrice": "102", "tradingVolume": "101", "basePrice": "100"},
    }
    rows = [
        {"localTradedAt": day, "openPrice": "100", "highPrice": "103", "lowPrice": "98", "closePrice": "1"}
        for day in reversed(info)
    ]
    monkeypatch.setattr(prices, "_naver_regular", lambda *args: info)
    monkeypatch.setattr(
        prices, "get", lambda url, params: SimpleNamespace(json=lambda: rows if params["page"] == 1 else [])
    )
    frame = prices._naver_raw("005930", "2026-12-22", "2026-12-22")
    assert list(frame.Close) == [102] and not frame["Corporate Action"].iloc[-1]


def test_latest_missing_yahoo_close_can_use_matching_dated_us_daily_quote(monkeypatch):
    last = pd.Timestamp("2026-12-23", tz="America/New_York")
    frame = pd.DataFrame(
        {"Open": 100.0, "High": 105.0, "Low": 97.0, "Close": np.nan, "Volume": 1000.0}, index=[last]
    )
    daily = {
        "stockExchangeType": {"name": "NYSE"},
        "localTradedAt": "2026-12-23T16:00:00-05:00",
        "openPrice": "100.00",
        "highPrice": "105",
        "lowPrice": "97",
        "closePrice": "102",
    }
    monkeypatch.setattr(prices, "get", lambda *a, **kw: SimpleNamespace(json=lambda: [daily]))
    prices._verify_last_close(frame, "US", "BRK-B", "NYSE")
    assert frame.Close.iloc[0] == 102 and frame.attrs["last_close_source"] == "naver_us_regular"
    frame["Close"] = np.nan
    daily["localTradedAt"] = "2026-12-23T20:01:00-05:00"
    prices._verify_last_close(frame, "US", "BRK-B", "NYSE")
    assert pd.isna(frame.Close.iloc[0])


def test_legacy_kis_flow_never_maps_missing_quantities_to_zero(monkeypatch):
    from market_data.kis_data_client import KisDataClient

    client = KisDataClient()

    def request(*args, **kwargs):
        return {
            "output": [
                {
                    "stck_bsop_date": "20261223",
                    "frgn_ntby_qty": "0",
                    "orgn_ntby_qty": "-10",
                    "prsn_ntby_qty": "10",
                },
                {"stck_bsop_date": "20261222", "frgn_ntby_qty": "0", "orgn_ntby_qty": ""},
            ]
        }

    monkeypatch.setattr(client, "_get", request)
    flow = client.get_investor_flow("0126Z0", "2026-12-22", "2026-12-23")
    assert flow.attrs == {"source": "kis", "unit": "shares"}
    assert flow.index.strftime("%Y-%m-%d").tolist() == ["2026-12-23"]
    assert flow["외국인합계"].tolist() == [0]


@pytest.mark.parametrize("quote_at,kept", [
    (None, False), ("2026-12-24T06:20:00Z", False), ("2026-12-24T06:30:00Z", True),
    ("2026-12-24T07:00:00Z", False),
])
def test_lagged_daily_chart_cannot_supply_the_session_close(monkeypatch, quote_at, kept):
    timestamp = lambda iso: int(pd.Timestamp(iso).timestamp())
    info = {"symbol": "005930.KS", "exchangeTimezoneName": "Asia/Seoul"}
    if quote_at:
        info["regularMarketTime"] = timestamp(quote_at)
    payload = {
        "meta": info,
        "timestamp": [timestamp("2026-12-23T00:00Z"), timestamp("2026-12-24T00:00Z")],
        "indicators": {"quote": [{k: [100, 105] for k in ("open", "high", "low", "close", "volume")}]},
    }
    monkeypatch.setattr(prices, "get", lambda *a, **kw: SimpleNamespace(json=lambda: {"chart": {"result": [payload]}}))
    monkeypatch.setattr(prices, "utc_now", lambda: pd.Timestamp("2026-12-24T06:47Z").to_pydatetime())
    bars = prices._yahoo("KRX", "005930", "2026-12-23", "2026-12-24", "KOSPI")
    assert len(bars) == 1 + int(kept)
    assert bars.index[0].date().isoformat() == "2026-12-23"
    if not kept:
        assert bars.attrs["withheld_unfinalized_session"] == "2026-12-24"


@pytest.mark.parametrize("ticker,board,regular,later", [
    ("005930", "KOSPI", 183700., 183900.), ("0158J0", "KOSDAQ", 22850., 24250.)
])
def test_krx_regular_close_replaces_identified_after_market_print_and_preserves_amount(
        monkeypatch, ticker, board, regular, later):
    day = "2026-12-24"
    times = pd.to_datetime(["2026-12-23", day]).tz_localize("Asia/Seoul")
    kis = pd.DataFrame(dict(Open=regular, High=regular+100, Low=regular-300, Close=[regular, later],
                            Volume=1_000_000., Amount=1_000_000.*regular, **{"Corporate Action": False}), index=times)
    kis.attrs.update(source="kis_daily_raw", observed_at="2026-12-24T12:00:00+00:00")
    chart = kis[prices.FIELDS].copy()
    chart["Close"] = regular
    chart["Stock Splits"] = 0.
    chart.attrs.update(source="yahoo_chart", observed_at="2026-12-24T12:01:00+00:00")
    monkeypatch.setattr(prices, "_kis_history", lambda *a: kis.copy())
    monkeypatch.setattr(prices, "_yahoo", lambda *a: chart.copy())
    calls = []

    def corroborate(t, start, end):
        calls.append((t, start, end))
        return {day: {"regularMarketClosingPrice": str(regular), "closingPrice": str(later)}}

    monkeypatch.setattr(prices, "_naver_regular", corroborate)
    frame = prices.fetch_history("KRX", ticker, "2026-12-23", day, board=board)
    assert calls == [(ticker, day, day)]
    assert frame.Close.tolist() == [regular, regular] and not frame["Provider Mismatch"].any()
    pd.testing.assert_frame_equal(frame[["Volume", "Amount"]], kis[["Volume", "Amount"]])
    assert frame.attrs["last_close_source"] == "naver_krx_regular"
    assert frame.attrs["reported_close"] == frame.attrs["later_close"] == later
    assert frame.attrs["krx_close_basis"] == prices.KRX_CLOSE_BASIS
    assert frame.attrs["primary_observed_at"] == kis.attrs["observed_at"]

    chart.loc[times[-1], "High"] *= 1.2
    mismatch = prices.fetch_history("KRX", ticker, "2026-12-23", day, board=board)
    assert mismatch["Provider Mismatch"].iloc[-1]


@pytest.mark.parametrize("reason", ["wrong_later", "wrong_regular", "missing", "outside_range", "no_yahoo",
                                    "missing_regular", "agreement", "single_confirmed", "legacy_yahoo"])
def test_one_percent_never_excuses_a_krx_close_disagreement(reason, monkeypatch):
    day = "2026-12-24"
    price = 183700.
    primary = (price if reason in ("agreement", "single_confirmed") else
               np.nan if reason == "legacy_yahoo" else 183900.)
    raw = pd.DataFrame(dict(Open=[price], High=[184000.], Low=[180000.], Close=[primary],
                            Volume=[12500.]), index=pd.to_datetime([day]).tz_localize("Asia/Seoul"))
    other = raw.copy()
    other["Close"] = 183600. if reason == "wrong_regular" else price
    if reason in ("no_yahoo", "single_confirmed", "legacy_yahoo"):
        other = None

    def naver(*_):
        assert reason != "agreement"
        if reason == "missing":
            raise ValueError("no feed")
        return {day: {"closingPrice": 183800. if reason == "wrong_later" else 183900.,
                      "regularMarketClosingPrice": (185000. if reason == "outside_range" else
                                                    None if reason == "missing_regular" else price)}}

    monkeypatch.setattr(prices, "_naver_regular", naver)
    result = prices._krx_regular_close(raw, "005930", other)
    if reason in ("agreement", "single_confirmed", "legacy_yahoo"):
        assert result.Close.iloc[-1] == price and "last_close_error" not in result.attrs
    else:
        assert result["Provider Mismatch"].iloc[-1]
        assert result.attrs["last_close_error"] and result.Close.iloc[-1] == primary

def test_new_krx_basis_refreshes_cached_closes_without_rewriting_history(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from web.db import connection

    monkeypatch.setattr(connection, "DB_PATH", tmp_path/"price-evidence.db")
    connection.init_db()
    with connection.get_db() as db:
        universe.ensure_schema(db)
    first = datetime(2026, 12, 24, 13, tzinfo=timezone.utc)
    when = [first]
    dates = pd.bdate_range(end="2026-12-24", periods=60, tz="Asia/Seoul", name="Date")
    days = dates.strftime("%Y-%m-%d").tolist()
    frame = pd.DataFrame(dict(Open=183700., High=185000., Low=180000., Close=183900.,
                              Volume=12000., Amount=2200000000., **{"Corporate Action": False}), index=dates)
    frame.attrs["source"] = "kis_daily_raw"
    monkeypatch.setattr(universe, "utc_now", lambda: when[0])
    monkeypatch.setattr(universe, "fetch_history", lambda *a, **kw: frame.copy())
    item = dict(ticker="005930", board="KOSPI", instrument_id="KR7005930003")
    first_value = universe._frame_for("KRX", item, days, first, True)
    frame.loc[dates[-1],"Close"] = 183700.
    frame.attrs.update(krx_close_basis=prices.KRX_CLOSE_BASIS,
                       last_close_source="naver_krx_regular", reported_close=183900.)
    when[0] += timedelta(seconds=10)
    second = universe._frame_for("KRX", item, days, when[0], True)
    assert second.Close.iloc[-1] == 183700. and second.attrs["evidence_id"] != first_value.attrs["evidence_id"]
    monkeypatch.setattr(universe, "fetch_history", lambda *a, **kw: pytest.fail("repeated request"))
    assert universe._frame_for("KRX", item, days, first, False).Close.iloc[-1] == 183900.
    last = universe._frame_for("KRX", item, days, when[0], True)
    assert last.Close.iloc[-1] == 183700. and last.attrs["reported_close"] == 183900.
    assert last.attrs["evidence_id"] == second.attrs["evidence_id"]


def test_regular_close_method_changes_only_the_krx_observation_version(monkeypatch):
    from pipeline import swing_inputs
    versions = {m: swing_inputs.policy(m)[0] for m in ("KRX","US")}
    assert swing_inputs.policy("US")[1]["regular_close"] != swing_inputs.KRX_CLOSE_BASIS
    assert swing_inputs.policy("KRX")[1]["regular_close"] == swing_inputs.KRX_CLOSE_BASIS
    monkeypatch.setattr(swing_inputs, "KRX_CLOSE_BASIS", "prospective_change")
    assert swing_inputs.policy("KRX")[0] != versions["KRX"]
    assert swing_inputs.policy("US")[0] == versions["US"]

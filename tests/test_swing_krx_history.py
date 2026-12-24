"""Historical cash events and stale KRX comparison bars require corroboration."""
from datetime import datetime, timezone

import pandas as pd
import pytest

from market_data import swing_indicators as units, swing_krx_history as history, swing_universe as universe


def test_krw_cash_events_reject_wrong_market_time_units_and_ambiguity():
    when = datetime(2026, 12, 25, tzinfo=timezone.utc)
    date = int(datetime(2026, 9, 29, tzinfo=timezone.utc).timestamp())
    meta = {"exchangeName": "KSC", "currency": "KRW"}
    event = {"date": date, "amount": 4601}
    payload = {"meta": meta, "events": {"dividends": {"a": event}}}
    assert history.payouts(payload, "KOSPI", when) == {"2026-09-29": 4601.}
    assert history.payouts(payload, "KOSDAQ", when) == {}
    for defect in [dict(date=int(when.timestamp())+1), dict(amount=0), dict(amount="nan"),
                   dict(currency="USD"), dict(date=None), dict(amount=-1)]:
        payload["events"]["dividends"] = {"a": {**event, **defect}}
        assert history.payouts(payload, "KOSPI", when) == {}
    payload["events"]["dividends"] = {"a": event, "b": event}
    assert history.payouts(payload, "KOSPI", when) == {}


def sample(n):
    index = pd.bdate_range(end="2026-12-24", periods=80, tz="Asia/Seoul")
    kis = pd.DataFrame({"Open": 71000., "High": 72000., "Low": 69000., "Close": 70800., "Volume": 1322621.,
                        "KIS ex code": "00", "KIS split rate": "0.00", "Corporate Action": False,
                        "Stock Splits": 0., "Provider Mismatch": False}, index=index)
    previous, day = index[n-1], index[n]
    kis.loc[previous, ["Open", "High", "Low", "Close"]] = 58600.
    y = kis[["Open", "High", "Low", "Close", "Volume", "Stock Splits"]].copy()
    ref = {previous.strftime("%Y-%m-%d"): {"regularMarketClosingPrice": "58600"},
           day.strftime("%Y-%m-%d"): {"basePrice": "58600", "regularMarketClosingPrice": "70800",
                                      "tradingVolume": "1322621"}}
    return kis, y, day, ref


@pytest.mark.parametrize("defect", [
    "", "quarterly", "rights", "nonzero", "no_payout", "other_close", "mismatch", "new", "recent_start",
    "bad_base", "bad_volume", "bad_prior", "split", "unknown", "cash_and_flat",
])
def test_cash_does_not_rebase_history_or_clear_a_recent_or_ambiguous_ex_date(defect):
    n = {"new": -2, "recent_start": -21}.get(defect, -22)
    kis, y, day, ref = sample(n)
    label = day.strftime("%Y-%m-%d")
    days = list(kis.index.strftime("%Y-%m-%d"))
    kis.loc[day, "KIS ex code"] = {"rights": "04", "quarterly": "05", "unknown": ""}.get(defect, "02")
    kis.loc[day, "Corporate Action"] = True
    if defect != "no_payout":
        y.attrs["krx_cash_events"] = {label: 500.}
    if defect == "bad_base":
        ref[label]["basePrice"] = "57500"
    if defect == "bad_prior":
        ref[days[n-1]]["regularMarketClosingPrice"] = "56500"
    if defect == "bad_volume":
        ref[label]["tradingVolume"] = "1"
    if defect == "nonzero":
        kis.loc[day, "KIS split rate"] = "-0.77"
    if defect == "split":
        y.loc[day, "Stock Splits"] = 2.
    if defect == "other_close":
        y.loc[day, "Close"] -= 100.
    if defect == "mismatch":
        kis.loc[day, "Provider Mismatch"] = True
    if defect == "cash_and_flat":
        y.loc[day, "Close"] = 58600.
        kis.loc[day, "Provider Mismatch"] = True

    original = kis.copy()
    history.verify(kis, y, "005930", regular=lambda *a: ref, daily=lambda *a: pytest.fail("unexpected"))
    pd.testing.assert_frame_equal(kis, original)
    actions = units.action_evidence(kis)
    if defect in ("", "quarterly"):
        assert kis.attrs["krx_history_checks"][label]["cash_krw"] == 500
        assert not actions
        bars, summary = units.for_indicators(kis, actions, days)
        assert summary["trimmed"] == 0 and bars.Close.tolist() == kis.Close.tolist()
        assert bars.Volume.tolist() == kis.Volume.tolist()
    else:
        assert label in actions and not kis.attrs.get("krx_history_checks")
    if n in (-21, -2):
        assert universe._quality(kis, days) == "recent_corporate_action"
        with pytest.raises(ValueError, match="unverified_recent_history"):
            units.for_indicators(kis, actions, days)


@pytest.mark.parametrize("kind,defect", [
    ("flat", ""), ("prior_close", ""), ("flat", "wrong_ohlc"), ("flat", "reference"),
    ("flat", "volume"), ("flat", "missing"), ("prior_close", "different"), ("prior_close", "cash"),
    ("prior_close", "volume"), ("prior_close", "wrong_ohlc"), ("prior_close", "last"), ("flat", "last"),
])
def test_previous_price_placeholder_needs_contemporaneous_krx_evidence(kind, defect):
    kis, y, day, ref = sample(-1 if defect == "last" else -5)
    key = day.date().isoformat()
    kis.loc[day, "Provider Mismatch"] = True
    y.loc[day, "Close"] = 58600.
    confirmed = kis.loc[[day]].copy()
    confirmed["Reference"] = 58600.
    if kind == "flat":
        y.loc[day, ["Open", "High", "Low"]] = 58600.
        y.loc[day, "Volume"] = 0
    if defect == "wrong_ohlc":
        (confirmed if kind == "flat" else y).loc[day, "High"] += 100.
    if defect == "volume":
        (confirmed if kind == "flat" else y).loc[day, "Volume"] += 1.
    if defect == "reference":
        confirmed.loc[day, "Reference"] = 50000.
    if defect == "missing":
        confirmed = confirmed.iloc[0:0]
    if defect == "different":
        y.loc[day, "Close"] = 63200.
    if defect == "cash":
        y.attrs["krx_cash_events"] = {key: 10.}
    original = kis.copy()
    history.verify(kis, y, "448900", regular=lambda *a: ref, daily=lambda *a: confirmed)
    assert bool(kis.loc[day, "Provider Mismatch"]) == bool(defect)
    assert kis.attrs.get("krx_history_checks", {}).get(key, {}).get("kind") == (None if defect else kind)
    pd.testing.assert_frame_equal(kis.drop(columns="Provider Mismatch"), original.drop(columns="Provider Mismatch"))

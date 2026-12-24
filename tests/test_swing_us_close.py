"""Time-sensitive US daily quotes. The exchange and quote clocks are independent."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from market_data import swing_prices as prices
from market_data.calendar import completed_sessions, session_times
from pipeline import swing_holdings as holdings
from web.services import swing_labels as labels

DAY = "2026-12-24"
END = datetime.fromisoformat(DAY + "T18:30Z")
OPEN, CLOSE = session_times("US", DAY)


def feed(monkeypatch, *, board="NASDAQ", broker=99.74, broker_volume=10000., delay=1, first_label=False):
    days = completed_sessions("US", END, 140)
    index = pd.DatetimeIndex(days, tz="America/New_York", name="Date")
    ohlcv = {"open": [99.] * len(days), "high": [102.] * len(days), "low": [98.] * len(days),
             "close": [100.] * len(days), "volume": [10000.] * len(days)}
    inst = "ETF" if board == "NYSE_ARCA" else "EQUITY"
    symbol = "VOO" if board == "NYSE_ARCA" else "TEST"
    venue = {"NASDAQ": "NMS", "NYSE": "NYQ", "NYSE_ARCA": "PCX"}[board]
    when = int(CLOSE.timestamp()) + delay
    payload = dict(
        meta=dict(symbol=symbol, exchangeTimezoneName="America/New_York", exchangeName=venue,
                  currency="USD", instrumentType=inst, regularMarketPrice=100., regularMarketDayLow=98.,
                  regularMarketDayHigh=102., regularMarketVolume=10000., dataGranularity="1d",
                  regularMarketTime=when, currentTradingPeriod={"regular": {
                      "start": int(OPEN.timestamp()), "end": int(CLOSE.timestamp())}}),
        timestamp=[int(t.timestamp()) for t in index + pd.Timedelta(hours=9, minutes=30)],
        indicators={"quote": [ohlcv]},
    )
    if not first_label:
        payload["timestamp"][-1] = when
    monkeypatch.setattr(prices, "utc_now", lambda: END)
    monkeypatch.setattr(prices, "get", lambda *a, **kw: SimpleNamespace(json=lambda: {"chart": {"result": [payload]}}))
    raw = pd.DataFrame({f: ohlcv[f.lower()] for f in prices.FIELDS}, index=index)
    raw["Amount"] = 990000.
    raw.attrs.update(source="kis_daily_raw", observed_at=END.isoformat())
    if broker is not None:
        raw.loc[index[-1], ["Close", "Volume"]] = [broker, broker_volume]
    monkeypatch.setattr(prices, "_kis_history", lambda *args: raw.copy() if broker is not None else pd.DataFrame())

    def fetch(mark=False):
        return prices.fetch_history("US", symbol, days[0], DAY, board=board, holding_mark=mark)

    return days, payload, fetch


@pytest.mark.parametrize("board,broker,delay,open_label", [
    ("NASDAQ", 99.74, 1, False), ("NYSE", 100.11, 160, True), ("NYSE_ARCA", None, 0, True),
    ("NASDAQ", None, -1, True),
])
def test_an_unconfirmed_close_can_mark_a_holding_but_cannot_finalize_a_return(
        monkeypatch, board, broker, delay, open_label):
    days, _, fetch = feed(monkeypatch, board=board, broker=broker, broker_volume=7585.,
                          delay=delay, first_label=open_label)
    mark, labels_frame = fetch(True), fetch()
    assert mark.index[-1].date().isoformat() == DAY and mark.Close.iloc[-1] == 100
    assert mark.Volume.iloc[-1] == 10000 and not mark.attrs["us_regular_print"]["kis_confirmed"]
    if broker is not None:
        assert pd.isna(mark.Amount.iloc[-1]) and mark.Amount.iloc[-2] == 990000.
        assert mark.attrs["us_regular_print"]["kis_close"] == broker
    assert labels_frame.attrs["withheld_unfinalized_session"] == DAY
    assert labels.History(labels_frame).prices(labels.Plan(tuple(days[-5:]), "", ""))[0] is None
    assert labels.History(labels_frame).prices(labels.Plan(tuple(days[-6:-1]), "", ""))[0] == (99., 100.)


@pytest.mark.parametrize("broker,confirmed", [(99.994, False), (99.995, True), (100., True), (100.005, True), (100.006, False)])
def test_unrounded_half_cent_limit_and_earlier_observations(monkeypatch, broker, confirmed):
    days, _, fetch = feed(monkeypatch, broker=broker)
    history = fetch()
    assert len(history) == len(days) - (not confirmed)
    if confirmed:
        assert history.Close.iloc[-1] == broker
    assert fetch(True).attrs["us_regular_print"]["kis_confirmed"] is confirmed


@pytest.mark.parametrize("defect", [
    "future", "delayed", "later", "market", "symbol", "currency", "wrong_type", "wrong_zone",
    "absent_session", "wrong_start", "wrong_end", "interval", "mismatched_bar", "price", "range",
    "volume", "bad_volume", "bad_bar", "no_metadata",
])
def test_missing_regular_proof_rejects_even_an_agreeing_dated_kis_row(monkeypatch, defect):
    days, payload, fetch = feed(monkeypatch, broker=100.)
    meta = payload["meta"]
    if defect in ("future", "delayed", "later"):
        meta["regularMarketTime"] = int(CLOSE.timestamp()) + {"future": 1805, "delayed": -61, "later": 301}[defect]
        payload["timestamp"][-1] = meta["regularMarketTime"]
    elif defect == "absent_session":
        del meta["currentTradingPeriod"]
    elif defect in ("wrong_start", "wrong_end"):
        meta["currentTradingPeriod"]["regular"][defect.split("_")[1]] += 10800
    elif defect == "mismatched_bar":
        payload["timestamp"][-1] -= 800
    elif defect == "bad_bar":
        payload["indicators"]["quote"][0]["open"][-1] = 103
    elif defect == "no_metadata":
        del meta["regularMarketPrice"]
    else:
        key, value = {
            "market": ("exchangeName", "NYQ"), "symbol": ("symbol", "OTHER"),
            "currency": ("currency", "EUR"), "wrong_type": ("instrumentType", "ETF"),
            "wrong_zone": ("exchangeTimezoneName", "UTC"), "interval": ("dataGranularity", "5m"),
            "price": ("regularMarketPrice", 100.1), "range": ("regularMarketDayLow", 99.),
            "volume": ("regularMarketVolume", 0), "bad_volume": ("regularMarketVolume", "broken"),
        }[defect]
        meta[key] = value
    for mark in (True, False):
        history = fetch(mark)
        assert history.empty or history.index[-1].date().isoformat() == days[-2]


def test_holdings_and_paper_marks_use_verified_regular_print_with_a_separate_raw_timestamp(monkeypatch):
    days, _, _ = feed(monkeypatch, broker=99.8, delay=44)
    row = dict(ticker="TEST", entry_date=days[-11])
    df, mark = holdings._bars("US", DAY, row, {"board": "NASDAQ"}, END, holdings._mark_history)
    assert mark["source"] == "yahoo_us_regular_close" and mark["price"] == df.Close.iloc[-1] == 100.
    assert datetime.fromisoformat(mark["price_at"]) == CLOSE and mark["is_delayed"]
    assert datetime.fromisoformat(mark["regular_print"]["at"]) == CLOSE + timedelta(seconds=44)
    assert mark["regular_print"]["kis_close"] == 99.8 and not mark["regular_print"]["kis_confirmed"]


@pytest.mark.parametrize("split", [True, False])
def test_verified_print_does_not_clear_actions_or_price_disagreement(monkeypatch, split):
    days, payload, fetch = feed(monkeypatch, broker=100. if split else 98.5)
    if split:
        payload["events"] = {"splits": {"s": {"date": int(OPEN.timestamp()), "numerator": 1, "denominator": 1}}}
    mark = fetch(True)
    assert labels.History(mark).prices(labels.Plan(tuple(days[-5:]), "", ""))[0] is None


def test_same_day_gate_is_us_local_and_leaves_later_dated_corrections_available(monkeypatch):
    days, payload, fetch = feed(monkeypatch, broker=99.87)
    monkeypatch.setattr(prices, "utc_now", lambda: datetime.fromisoformat("2026-12-25T01:10Z"))
    assert len(fetch()) == len(days) - 1
    payload["indicators"]["quote"][0]["close"][-1] = 99.87
    monkeypatch.setattr(prices, "utc_now", lambda: datetime.fromisoformat("2026-12-25T11:10Z"))
    assert labels.History(fetch()).prices(labels.Plan(tuple(days[-5:]), "", ""))[0] == (99., 99.87)


@pytest.mark.parametrize("value,passes", [(9499, False), (9500, True), (10500, True), (10501, False)])
def test_half_day_volume_is_checked_for_settlement_but_not_for_regular_marks(monkeypatch, value, passes):
    days, _, fetch = feed(monkeypatch, broker=100., broker_volume=value)
    mark = fetch(True)
    assert mark.attrs["us_regular_print"]["kis_confirmed"] and mark.Volume.iloc[-1] == 10000
    assert len(fetch()) == len(days) - (not passes)
    monkeypatch.setattr(prices, "utc_now", lambda: datetime.fromisoformat("2026-12-25T05:10Z"))
    history = labels.History(fetch())
    assert (history.rows[DAY][2] is None) is passes
    assert history.rows[days[-2]][2] is None


@pytest.mark.parametrize("column,value", [("open", 99.006), ("close", 100.01), ("volume", 12350.),
                                           ("volume", 10000.1), ("volume", float("nan"))])
def test_previous_half_day_blocks_only_intersecting_plans_even_on_a_later_mark(monkeypatch, column, value):
    days, payload, fetch = feed(monkeypatch, broker=100.)
    i = days.index("2026-11-27")
    bars = payload["indicators"]["quote"][0][column]
    bars[i] = bars[i + 1] = value
    for mark in (False, True):
        history = labels.History(fetch(mark))
        assert history.prices(labels.Plan(tuple(days[i:i+5]), "", "")) == (None, "halt_stale_or_provider_mismatch")
        assert history.prices(labels.Plan(tuple(days[i+1:i+6]), "", ""))[0] == (99., 100.)
        assert history.rows[DAY][2] is None


def test_replaying_provisional_quotes_after_midnight_does_not_confirm_them(monkeypatch):
    days, payload, fetch = feed(monkeypatch, broker=99.87, broker_volume=7585.)
    monkeypatch.setattr(prices, "utc_now", lambda: datetime.fromisoformat("2026-12-25T05:10Z"))
    assert labels.History(fetch()).rows[DAY][2] == "halt_stale_or_provider_mismatch"
    payload["indicators"]["quote"][0]["close"][-1] = 99.87
    assert labels.History(fetch()).rows[DAY][2] == "halt_stale_or_provider_mismatch"
    payload["indicators"]["quote"][0]["volume"][-1] = 7585.
    assert labels.History(fetch()).prices(labels.Plan(tuple(days[-5:]), "", ""))[0] == (99., 99.87)

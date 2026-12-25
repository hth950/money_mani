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


@pytest.mark.parametrize("defect", [None, "period", "range", "high", "volume", "fractional", "clock", "foreign",
                                    "identity", "early", "present", "nonfinite", "absent_price"])
def test_long_us_chart_only_repairs_an_explicit_null_with_a_matching_regular_quote(monkeypatch, defect):
    days, payload, fetch = feed(monkeypatch, broker=100., first_label=True)
    quote = payload["indicators"]["quote"][0]
    meta = payload["meta"]
    quote["close"][-1] = None
    if defect == "period":
        meta["currentTradingPeriod"]["regular"]["end"] += 10800
    elif defect == "range":
        meta["regularMarketPrice"] = 102.01
    elif defect == "high":
        meta["regularMarketDayHigh"] += .01
    elif defect == "volume":
        meta["regularMarketVolume"] += 1
    elif defect == "fractional":
        quote["volume"][-1] = meta["regularMarketVolume"] = 10000.5
    elif defect == "clock":
        meta["regularMarketTime"] += 301
    elif defect == "foreign":
        meta["currency"] = "CAD"
    elif defect == "identity":
        meta["exchangeName"] = "NYQ"
    elif defect == "early":
        monkeypatch.setattr(prices, "utc_now", lambda: CLOSE - timedelta(seconds=1))
    elif defect == "present":
        quote["close"][-1] = 100.009
    elif defect == "nonfinite":
        quote["close"][-1] = float("nan")
    elif defect == "absent_price":
        del meta["regularMarketPrice"]
    frame = fetch()
    if defect:
        assert frame.index[-1].date().isoformat() == days[-2]
        assert "us_close_reference" not in frame.attrs
    else:
        assert frame.Close.iloc[-1] == 100.
        assert frame.attrs["us_close_reference"]["daily_close_missing"]
        assert labels.History(frame).rows[DAY] == (99., 100., None)
        assert fetch(True).attrs["us_regular_print"]["daily_close_missing"]


@pytest.mark.parametrize("field,price,encoded", [
    ("High", 101.99, 101.98999786376953), ("Low", 98.01, 98.01000213623047),
])
@pytest.mark.parametrize("next_day", [False, True])
def test_null_close_at_an_exact_float32_extreme_keeps_original_quote(
        monkeypatch, field, price, encoded, next_day):
    days, payload, fetch = feed(monkeypatch, board="NYSE", broker=price, first_label=True)
    daily = payload["indicators"]["quote"][0]
    daily["close"][-1] = None
    daily[field.lower()][-1] = encoded
    payload["meta"]["regularMarketDay" + field] = payload["meta"]["regularMarketPrice"] = price
    if next_day:
        monkeypatch.setattr(prices, "utc_now", lambda: END + timedelta(hours=12))
    result = fetch()
    assert len(result) == len(days) and result.Close.iloc[-1] == price
    assert result.High.iloc[-1] == 102. and result.Low.iloc[-1] == 98.  # KIS is untouched.
    assert not result["Provider Mismatch"].iloc[-1]
    proof = result.attrs["us_close_reference"]
    assert proof["price"] == price and proof[field.lower()] == price
    assert proof["chart_boundary"] == {"field": field, "original": encoded}
    assert daily[field.lower()][-1] == encoded and daily["close"][-1] is None


@pytest.mark.parametrize("defect", [
    "nearby", "different_endpoint", "subcent", "broken_open", "bad_volume", "present", "coarse",
])
def test_explicit_null_endpoint_repair_does_not_widen_price_or_volume_tolerances(monkeypatch, defect):
    days, payload, fetch = feed(monkeypatch, board="NYSE", broker=101.99, first_label=True)
    daily, meta = payload["indicators"]["quote"][0], payload["meta"]
    daily["close"][-1] = None
    daily["high"][-1] = 101.98999786376953
    meta["regularMarketDayHigh"] = meta["regularMarketPrice"] = 101.99
    if defect == "nearby":
        daily["high"][-1] -= 1.e-9
    elif defect == "different_endpoint":
        meta["regularMarketDayHigh"] += .000001
    elif defect == "subcent":
        meta["regularMarketPrice"] = meta["regularMarketDayHigh"] = 101.990001
    elif defect == "broken_open":
        daily["low"][-1] = meta["regularMarketDayLow"] = 99.41
    elif defect == "bad_volume":
        meta["regularMarketVolume"] += 1
    elif defect == "present":
        daily["close"][-1] = 101.99
    elif defect == "coarse":
        daily["high"][-1] = 524288.
        meta["regularMarketPrice"] = meta["regularMarketDayHigh"] = 524288.01
    assert fetch().index[-1].date().isoformat() == days[-2]
    rejected = prices._yahoo("US", "TEST", days[0], DAY, "NYSE")
    assert "us_regular_print" not in rejected.attrs
    assert rejected.High.iloc[-1] == daily["high"][-1]
    assert pd.isna(rejected.Close.iloc[-1]) if defect != "present" else rejected.Close.iloc[-1] == 101.99


def _add_opening_reference(monkeypatch, payload, *, venue="NASDAQ", ric="TEST.O"):
    row = dict(localDate="20261224", openPrice=99., highPrice=102., lowPrice=98., closePrice=100.,
               accumulatedTradingVolume=10000)
    chart = dict(code=ric, stockExchangeType=venue, infoType="item", hasVolume=True,
                 periodType="dayCandle", priceInfos=[row])
    daily = payload["indicators"]["quote"][0]
    daily["close"][-1] = None
    daily["open"][-1] = 99.09
    calls = []

    def retrieve(url, **kwargs):
        if "finance.yahoo.com" in url:
            return SimpleNamespace(json=lambda: {"chart": {"result": [payload]}})
        assert "api.stock.naver.com/chart/foreign/item/" in url and kwargs["params"] == {"periodType": "dayCandle"}
        calls.append(url.split("/")[-1])
        return SimpleNamespace(json=lambda: {} if ric.endswith(".K") and calls[-1] == "TEST" else chart)

    monkeypatch.setattr(prices, "get", retrieve)
    return daily, chart, row, calls


@pytest.mark.parametrize("venue,ric,expected", [("NASDAQ", "TEST.O", ["TEST.O"]),
                                               ("NYSE", "TEST.K", ["TEST", "TEST.K"])])
def test_date_only_chart_can_confirm_the_broker_open_and_preserves_each_observation(monkeypatch, venue, ric, expected):
    days, payload, fetch = feed(monkeypatch, board=venue, broker=100.)
    _, _, _, calls = _add_opening_reference(monkeypatch, payload, venue=venue, ric=ric)
    f = fetch()
    assert calls == expected and f.attrs["us_close_reference"]["daily_close_missing"]
    assert f.attrs["us_close_basis"] == prices.US_CLOSE_BASIS
    assert f.attrs["us_close_reference"]["volume"] == 10000
    proof = f.attrs["us_open_checks"][DAY]
    assert proof["code"] == ric and proof["ohlc"] == [99., 102., 98., 100.] and proof["volume"] == 10000
    assert proof["yahoo_open"] == 99.09 and proof["kis_open"] == 99.
    assert datetime.fromisoformat(proof["observed_at"]) == END
    assert labels.History(f).prices(labels.Plan(tuple(days[-5:]), "", ""))[0] == (99., 100.)
    assert labels.History(f).rows[DAY] == (99., 100., None)
    monkeypatch.setattr(prices, "utc_now", lambda: datetime.fromisoformat("2026-12-25T05:10Z"))
    assert labels.History(fetch()).rows[DAY] == (99., 100., None)


@pytest.mark.parametrize("fault", ["ticker", "exchange", "kind", "interval", "date", "ambiguous", "missing",
                                   "open", "close", "high", "low", "quantity", "fraction", "nonfinite",
                                   "bad_type", "no_volume", "bad_payload"])
def test_dated_opening_reference_rejects_wrong_or_inconsistent_rows(monkeypatch, fault):
    days, payload, fetch = feed(monkeypatch, broker=100.)
    _, chart, row, calls = _add_opening_reference(monkeypatch, payload)
    header = {"ticker": ("code", "ALIEN.O"), "exchange": ("stockExchangeType", "NYSE"),
              "kind": ("infoType", "index"), "interval": ("periodType", "minuteCandle"),
              "no_volume": ("hasVolume", False), "bad_payload": ("priceInfos", {})}
    if fault in header:
        k, v = header[fault]
        chart[k] = v
    elif fault == "ambiguous":
        chart["priceInfos"].append(row.copy())
    elif fault == "missing":
        del row["openPrice"]
    else:
        k, v = {"date": ("localDate", "20261223"), "open": ("openPrice", 99.09),
                "close": ("closePrice", 100.01), "high": ("highPrice", 102.01), "low": ("lowPrice", 98.01),
                "quantity": ("accumulatedTradingVolume", 9000), "fraction": ("accumulatedTradingVolume", 9999.7),
                "nonfinite": ("openPrice", float("inf")), "bad_type": ("openPrice", True)}[fault]
        row[k] = v
    f = fetch()
    assert calls == ["TEST.O"] and "us_open_checks" not in f.attrs
    assert f.index[-1].date().isoformat() == days[-2]


@pytest.mark.parametrize("defect", ["agree", "split", "broker_volume", "broker_close", "wide", "hold"])
def test_a_dated_open_never_overrides_core_disagreements_or_supplies_a_holding_mark(monkeypatch, defect):
    _, payload, fetch = feed(monkeypatch, broker=99.90 if defect == "broker_close" else 100.,
                             broker_volume=9999. if defect == "broker_volume" else 10000.)
    quote, _, _, calls = _add_opening_reference(monkeypatch, payload)
    if defect == "agree":
        quote["open"][-1] = 99.
    elif defect == "wide":
        quote["open"][-1] = 100.75
    elif defect == "split":
        payload["events"] = {"splits": {"s": {"date": int(OPEN.timestamp()), "numerator": 1, "denominator": 1}}}
    f = fetch(defect == "hold")
    assert not calls and "us_open_checks" not in f.attrs
    assert (f.index[-1].date().isoformat() == DAY) == (defect in ("agree", "hold"))


def test_current_us_chart_checks_refresh_only_the_live_cache(tmp_path, monkeypatch):
    from market_data import swing_universe as universe
    from web.db import connection

    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "chart-test.db")
    connection.init_db()
    with connection.get_db() as db:
        universe.ensure_schema(db)
    days, payload, _ = feed(monkeypatch, broker=100.)
    _add_opening_reference(monkeypatch, payload)
    clock = [END]
    monkeypatch.setattr(universe, "utc_now", lambda: clock[0])
    item = dict(ticker="TEST", board="NASDAQ", instrument_id="US:TEST")
    with monkeypatch.context() as old:
        old.setattr(prices, "US_CLOSE_BASIS", "prior_version")
        first = universe._frame_for("US", item, days, END, True)
    clock[0] += timedelta(seconds=15)
    second = universe._frame_for("US", item, days, clock[0], True)
    assert first.attrs["evidence_id"] != second.attrs["evidence_id"]
    monkeypatch.setattr(universe, "fetch_history", lambda *a, **kw: pytest.fail("unexpected network"))
    saved = universe._frame_for("US", item, days, END, False)
    assert saved.attrs["us_close_basis"] == "prior_version"
    latest = universe._frame_for("US", item, days, clock[0], True)
    assert latest.attrs["evidence_id"] == second.attrs["evidence_id"]
    assert latest.attrs["us_open_checks"][DAY]["code"] == "TEST.O"
    assert latest.attrs["us_close_reference"]["daily_close_missing"] is True

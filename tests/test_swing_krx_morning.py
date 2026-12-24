"""KRX morning prices must survive midnight data rollovers without ranking estimates."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from market_data import swing_prices as prices, swing_universe as universe
from pipeline.swing_session import price_evidence

DAY = "2026-12-24"
CLOSE = datetime(2026, 12, 24, 6, 30, tzinfo=timezone.utc)
NOW = CLOSE + timedelta(hours=9)


@pytest.mark.parametrize("fault", [
    "", "wrong_board", "foreign_currency", "stale", "late", "future", "high", "low", "no_price",
    "invalid", "daily_disagrees", "naver_disagrees", "naver_missing", "wrong_after", "no_kis", "both_missing",
])
def test_missing_krx_daily_close_requires_dated_metadata_and_regular_confirmation(fault, monkeypatch):
    chart = {"open": [184100.], "high": [185000.], "low": [181600.],
             "close": [183800. if fault == "daily_disagrees" else None], "volume": [13599728]}
    ts = CLOSE + timedelta(seconds={"stale": -91, "late": 75, "future": 36000}.get(fault, 3))
    meta = {"symbol": "005930.KS", "exchangeTimezoneName": "Asia/Seoul",
            "currency": "USD" if fault == "foreign_currency" else "KRW",
            "exchangeName": "KOE" if fault == "wrong_board" else "KSC",
            "regularMarketPrice": None if fault in ("no_price", "both_missing") else
                                  "bad" if fault == "invalid" else 183700.,
            "regularMarketTime": int(ts.timestamp()),
            "regularMarketDayHigh": 185100. if fault == "high" else 185000.,
            "regularMarketDayLow": 181500. if fault == "low" else 181600.}
    payload = {"meta": meta, "timestamp": [int(CLOSE.replace(hour=0, minute=0).timestamp())],
               "indicators": {"quote": [chart]}}
    monkeypatch.setattr(prices, "utc_now", lambda: NOW)
    monkeypatch.setattr(prices, "get", lambda *a, **k: SimpleNamespace(json=lambda: {"chart": {"result": [payload]}}))
    original = pd.DataFrame(dict(Open=[184100.], High=[185000.], Low=[181600.], Close=[183900.],
                                 Volume=[12222643], Amount=[2242978098700]),
                            index=pd.to_datetime([DAY]).tz_localize("Asia/Seoul"))
    original.attrs.update(source="kis_daily_raw", observed_at=NOW.isoformat())
    monkeypatch.setattr(prices, "_kis_history", lambda *a: (
        pd.DataFrame() if fault in ("no_kis", "both_missing") else original.copy()))
    calls = []

    def regular(ticker, start, end):
        calls.append((ticker, start, end))
        if fault == "naver_missing":
            raise requests.Timeout()
        return {DAY: {"regularMarketClosingPrice": 183600. if fault == "naver_disagrees" else 183700.,
                      "closingPrice": 183800. if fault == "wrong_after" else 183900.}}

    monkeypatch.setattr(prices, "_naver_regular", regular)
    frame = prices.fetch_history("KRX", "005930", DAY, DAY, board="KOSPI")
    assert calls == [("005930", DAY, DAY)]
    if fault in ("", "no_kis"):
        assert frame.Close.iloc[0] == 183700.
        assert frame.attrs["regular_quote"] == {"price": 183700., "at": ts.isoformat(), "daily_close": None}
        assert frame.attrs["last_close_source"] == "naver_krx_regular"
        if not fault:
            assert frame.attrs["reported_close"] == 183900.
            assert (frame.Volume.iloc[0], frame.Amount.iloc[0]) == (12222643, 2242978098700)
            assert not frame["Provider Mismatch"].iloc[0]
    else:
        assert frame.attrs["last_close_error"]
        assert frame["Provider Mismatch"].iloc[0]
        if fault == "daily_disagrees":
            assert "regular_quote" not in frame.attrs


def test_header_cannot_replace_a_present_krx_price():
    f = pd.DataFrame({"Open": [1000.], "Close": [990.], "High": [1200.], "Low": [900.]})
    meta = {"currency": "KRW", "exchangeName": "KOE", "regularMarketPrice": 1111,
            "regularMarketDayHigh": 1200., "regularMarketDayLow": 900.}
    prices._regular_quote(f, meta, "KOSDAQ", CLOSE, CLOSE)
    assert f.Close.iloc[-1] == 990. and "regular_quote" not in f.attrs


@pytest.mark.parametrize("fault", ["transport", "auth", "throttle", "later", "expired", "short", "repeated"])
def test_price_batch_has_a_shared_retry_budget_and_preserves_the_page(fault, monkeypatch):
    offset = [0.]
    calls = []
    monkeypatch.setattr(prices.time, "monotonic", lambda: offset[0])
    monkeypatch.setattr(prices.time, "sleep", lambda s: offset.__setitem__(0, offset[0]+s))
    monkeypatch.setattr(prices, "utc_now", lambda: NOW+timedelta(seconds=offset[0]))
    def fake_get(path, tr_id, params):
        calls.append((params.copy(), offset[0]))
        if fault in ("throttle", "auth", "later"):
            resp = requests.Response()
            resp.status_code = {"throttle": 429, "auth": 403, "later": 503}[fault]
            if fault == "later":
                resp.headers["Retry-After"] = "300"
            raise requests.HTTPError(response=resp)
        if fault == "repeated" or len(calls)==1:
            raise requests.ConnectionError()
        return {"ok": True}

    monkeypatch.setattr(prices, "kis_quote", fake_get)
    deadline = NOW + timedelta(seconds={"expired": 0, "short": 65}.get(fault, 600))
    batch = prices.KrxHistoryRequests(deadline)
    args = {"FID_INPUT_ISCD": "005930", "FID_INPUT_DATE_2": "20261224"}
    if fault == "transport":
        assert batch("/data", "prices", args)["ok"]
        assert batch("/data", "prices", {**args, "FID_INPUT_ISCD": "000660"})["ok"]
        assert calls[0][0] == calls[1][0] == args
        assert calls[1][1] == 61.
        assert calls[2][1] - calls[1][1] == pytest.approx(1.05)
        assert len(batch.retries) == 1
    else:
        with pytest.raises(ValueError if fault == "expired" else requests.RequestException):
            batch("/data", "prices", args)
        assert batch.requests == len(calls) == {"repeated": 3, "expired": 0}.get(fault, 1)
        assert len(batch.retries) == (2 if fault == "repeated" else 0)
    assert batch.interrupted == (fault in ("repeated", "short"))
    assert batch.rejected == (fault in ("auth", "throttle", "later"))


@pytest.mark.parametrize("amount", [4_900_000_000., 5_100_000_000.])
def test_missing_amount_cannot_determine_either_side_of_the_floor(amount):
    index = pd.bdate_range(end=DAY, periods=60)
    bars = pd.DataFrame({"High": 10010., "Open": 10000., "Low": 9990., "Close": 10000.,
                         "Volume": amount/10000, "Stock Splits": 0.}, index=index)
    member = {"ticker": "0126Z0", "board": "KOSPI", "instrument_id": "ID", "kind": "common", "halted": False}
    v = universe._stock_stats(member, bars, list(index.strftime("%Y-%m-%d")), "KRX")
    assert v["reason"] == "reported_turnover_missing" and v["liquidity"] == amount
    assert not universe._top_members([v])


def test_krx_gate_checks_unselected_names_and_cannot_accept_a_proxy_from_an_old_cache():
    choices = [dict(ticker=f"{i:06}", instrument_id=str(i), eligible=True, reason=None,
                    liquidity=8e9, liquidity_method="reported_traded_amount", in_weekly_universe=True)
               for i in range(30)]
    other = dict(choices[2], ticker="OTHER", reason="below_turnover_floor", liquidity=4.99e9)
    data = {"market": "KRX", "weekly_observed_at": NOW.isoformat(),
            "weekly_screen": {"expected": 120, "resolved": 120, "complete": True}}
    assert not price_evidence(data, choices, [], NOW)["weekly_complete"]
    data["weekly_turnover"] = universe._krx_turnover([*choices, other])
    assert price_evidence(data, choices, [], NOW)["coverage_pct"] == 100.
    missing = dict(other, liquidity_method="close_times_shares_proxy")
    check = universe._krx_turnover([*choices, missing])
    assert not check["confirmed"] and check["unconfirmed"] == 1
    assert not price_evidence({**data, "weekly_turnover": check}, choices, [], NOW)["weekly_complete"]
    choices[-1]["liquidity_method"] = "close_times_shares_proxy"
    assert price_evidence(data, choices, [], NOW)["coverage_pct"] == 0.


@pytest.mark.parametrize("defect", ["amount", "prices"])
def test_krx_incomplete_screen_blocks_freeze_and_retry_reuses_other_prices(tmp_path, monkeypatch, defect):
    """Simulate an outage at the bottom of a complete 120-name screen, then recover."""
    from market_data import swing_master
    from web.db import connection

    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "morning.db")
    clock = [datetime(2026, 12, 27, 23, tzinfo=timezone.utc)]
    monkeypatch.setattr(universe, "utc_now", lambda: clock[0])
    boards = {}
    for i, b in enumerate(("KOSPI", "KOSDAQ")):
        boards[b] = [dict(ticker=f"{j:06}", instrument_id=f"KRX:{j}", issuer_id=f"ID{j}",
                          kind="common", board=b, halted=False, name=str(j), aliases=[])
                     for j in range(1+60*i,61+60*i)]
    with connection.get_db() as db:
        universe.ensure_schema(db)
        swing_master._save_master(db, "KRX", boards, [], swing_master.stamp(clock[0]-timedelta(minutes=1)))
    def screen(market, day, missing):
        assert day == DAY and market == "KRX"
        return ({b: dict(rows=[dict(ticker=r["ticker"], isin=r["issuer_id"]) for r in rows],
                         session=day, observed_at=swing_master.stamp(clock[0])) for b, rows in boards.items()},
                [], {b: {"source": "fixture"} for b in boards})
    monkeypatch.setattr(universe, "fetch_ranks", screen)
    def delayed(*_):
        raise ValueError("delayed")

    monkeypatch.setattr(universe, "krx_daily_amounts", delayed)
    reads = []
    def prices_for(market, ticker, start, end, *, board, krx_batch=None):
        assert market == "KRX" and end == DAY
        index = universe.exchange_schedule(market).loc[start:end].index.tz_localize("Asia/Seoul")
        assert ticker.startswith("^") or krx_batch is not None
        volume = 1e6 if ticker.startswith("^") else 2e6 - int(ticker)*10000
        frame = pd.DataFrame({"Open": 10000., "High": 10100., "Low": 9900., "Close": 10000.,
                              "Volume": volume, "Stock Splits": 0.}, index=index)
        if defect == "prices" or ticker != "000120" or ticker in reads:
            frame["Amount"] = frame.Volume*10000
        if defect == "prices" and not ticker.startswith("^") and int(ticker) > 107 and ticker not in reads:
            frame["Provider Mismatch"] = True
        frame.attrs.update(source="fixture")
        reads.append(ticker)
        return frame
    monkeypatch.setattr(universe, "fetch_history", prices_for)
    def prepare():
        return universe.prepare("KRX", "2026-12-28", ["000001"], now=clock[0])

    pending = prepare()
    assert pending["weekly_turnover"]["unconfirmed"] == int(defect == "amount")
    provisional = pending["krx_quote_batch"]["provisional"]
    assert len(provisional) == 120 and provisional[-1]["ticker"] == "000120"
    expected = "reported_turnover_missing" if defect == "amount" else "price_provider_disagreement"
    assert provisional[-1]["reason"] == expected
    assert pending["weekly_screen"]["resolved"] == (119 if defect == "amount" else 107)
    assert not pending["weekly_screen"]["complete"]
    assert all(not m["in_weekly_universe"] for m in pending["members"])
    assert [m["ticker"] for m in pending["members"]] == ["000001"]
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_weekly_universe").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM swing_turnover_screens").fetchone()[0] == 2
    clock[0] += timedelta(minutes=11)
    final = prepare()
    assert reads.count("000001") == 1 and reads.count("000120") == 2
    assert final["weekly_turnover"]["checked"] == 120
    assert len(final["members"]) == 30 and all(r["eligible"] for r in final["members"])
    assert price_evidence(final, final["members"], ["000001"], clock[0])["coverage_pct"] == 100
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_weekly_universe").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM swing_quote_evidence WHERE ticker='000120'").fetchone()[0] == 2

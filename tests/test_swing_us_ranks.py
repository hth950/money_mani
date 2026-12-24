"""Guard the schedule against interrupted and moving US turnover totals."""
from datetime import datetime
import time

import pandas as pd
import pytest
import requests

from market_data import swing_ranks as ranks

DAY = "2026-12-24"
NOW = datetime.fromisoformat(DAY + "T22:30:00Z")


def directory():
    return {f"T{i}": dict(kind="common", halted=False, instrument_id=f"US:{i}") for i in range(60)}


def reference(market, ticker, start, end, board):
    assert (market, start, end, board) == ("US", DAY, DAY, "NASDAQ")
    frame = pd.DataFrame({"Volume": [4000-int(ticker[1:])], "Stock Splits": [0]},
                         index=pd.DatetimeIndex([DAY], tz="America/New_York"))
    frame.attrs.update(us_regular_print={"price": 25, "at": DAY+"T18:00:00Z", "session": DAY},
                       observed_at=NOW.isoformat())
    return frame


def board(monkeypatch, *, break_at=(), failure="server", changed=None, dated=False):
    waits, calls = [], []
    records = [dict(excd="NAS", rank=str(i+1), symb="T"+str(i), tvol=str(4000-i), tamt=str(100000-i),
                    xymd="20261224" if dated else "") for i in range(60)]

    def read(path, tr, params):
        symbol = params.get("SYMB")
        calls.append(symbol or "rank")
        if len(calls) in break_at:
            if failure == "connection":
                raise requests.Timeout("timed out")
            res = requests.Response()
            res.status_code = {"server": 500, "retry_later": 503, "quota": 429, "auth": 403}[failure]
            if failure == "retry_later":
                res.headers["Retry-After"] = "600"
            raise requests.HTTPError(response=res)
        if not symbol:
            assert tr == "HHDFS76320010" and params["EXCD"] == "NAS" and params["NDAY"] == "0"
            page = [r.copy() for r in records]
            if changed == "duplicate":
                page[-1]["symb"] = page[0]["symb"]
            if changed == "fraction":
                page[1]["tvol"] = "0.5"
            if changed == "moved" and calls.count("rank") > 1:
                page[-1]["tvol"] = str(int(page[-1]["tvol"])+1)
            return {"output2": page}
        assert tr == "HHDFS76240000" and params["BYMD"] == "20261224" and params["MODP"] == "0"
        r = records[int(symbol[1:])]
        row = dict(xymd="20261224", tvol=r["tvol"], tamt=r["tamt"],
                   clos="" if changed == "no_close" else "25.00")
        if changed == "volume":
            row["tvol"] = str(int(row["tvol"]) + 1)
        if changed == "date":
            row["xymd"] = "20261223"
        return {"output2": [row, row.copy()] if changed == "two_days" else [row]}

    monkeypatch.setattr(ranks, "kis_quote", read)
    monkeypatch.setattr(ranks, "ranking_directory", lambda *a: (directory(), DAY+"T13:30:00Z"))
    monkeypatch.setattr(ranks, "_yahoo", reference)
    monkeypatch.setattr(ranks, "get", lambda *a, **kw: pytest.fail("unexpected live fallback"))
    monkeypatch.setattr(ranks, "utc_now", lambda: NOW)
    monkeypatch.setattr(time, "sleep", waits.append)
    return waits, calls


@pytest.mark.parametrize("position,failure,stage", [
    (1, "server", "rank"), (18, "connection", "daily"), (62, "server", "rank"),
])
def test_retry_only_the_interrupted_request_and_validate_again(monkeypatch, position, failure, stage):
    waits, calls = board(monkeypatch, break_at=(position,), failure=failure)
    result, errors, detail = ranks.fetch_ranks("US", DAY, ["NASDAQ"])
    assert not errors and len(result["NASDAQ"]["rows"]) == 60
    assert calls[position - 1] == calls[position] and len(calls) == 63
    assert calls[0] == calls[-1] == "rank" and len(set(calls)) == 61
    assert waits.count(61) == 1 and len([w for w in waits if 0 < w <= 1.05]) == 62
    proof = result["NASDAQ"]
    assert proof["verified"] == 60 and proof["currency"] == "USD"
    assert proof["recovered_request"] == detail["NASDAQ"]["recovered_request"]
    assert proof["recovered_request"]["stage"] == stage
    assert all(r["checked_at"] <= proof["observed_at"] for r in proof["rows"])
    assert all(r["daily_last"] == 25.0 and r["daily_date"] == "20261224" for r in proof["rows"])
    assert all(r["daily_amount"] == r["amount"] and r["daily_volume"] == r["volume"] for r in proof["rows"])


@pytest.mark.parametrize("failure", ["auth", "quota", "retry_later", "server"])
def test_never_replay_a_rejection_or_retry_twice(monkeypatch, failure):
    waits, calls = board(monkeypatch, break_at=(4, 8), failure=failure)
    with pytest.raises(requests.HTTPError):
        ranks._kis_us("NASDAQ", DAY)
    assert len(calls) == (8 if failure == "server" else 4)
    assert waits.count(61) == int(failure == "server")


@pytest.mark.parametrize("changed", ["duplicate", "fraction", "volume", "date", "two_days", "moved"])
def test_refuse_malformed_or_mutating_ranking(monkeypatch, changed):
    waits, calls = board(monkeypatch, changed=changed)
    with pytest.raises(ValueError):
        ranks._kis_us("NASDAQ", DAY)
    assert 61 not in waits
    assert len(calls) == (62 if changed == "moved" else 1 if changed in ("duplicate", "fraction") else 2)


def test_dated_regular_day_skips_the_daily_fanout(monkeypatch):
    waits, calls = board(monkeypatch, dated=True)
    monkeypatch.setattr(ranks, "us_half_day_publication", lambda day: None)
    monkeypatch.setattr(ranks, "ranking_directory", lambda *a: pytest.fail("unexpected directory lookup"))
    monkeypatch.setattr(ranks, "_yahoo", lambda *a: pytest.fail("unexpected sample"))
    result = ranks._kis_us("NASDAQ", DAY)
    assert calls == ["rank"] and len(waits) == 1
    assert len(result["rows"]) == result["verified"] == 60
    assert not result["independent_checks"]


def test_fixed_sample_uses_first_three_listed_common_names_in_kis_order(monkeypatch):
    board(monkeypatch, dated=True)
    items = directory()
    items["T0"]["kind"] = "etf"
    items["T1"]["kind"] = "depositary_receipt"
    items["T3"]["halted"] = True
    del items["T5"]
    monkeypatch.setattr(ranks, "ranking_directory", lambda *a: (items, DAY+"T13:30:00Z"))
    results, errors, details = ranks.fetch_ranks("US", DAY, ["NASDAQ"])
    screen = results["NASDAQ"]
    assert not errors and screen["master_observed_at"] == DAY+"T13:30:00Z"
    assert screen["independent_checks"] == details["NASDAQ"]["independent_checks"] == 3
    checks = [r["regular_reference"] for r in screen["rows"] if "regular_reference" in r]
    assert [c["instrument_id"] for c in checks] == ["US:2", "US:4", "US:6"]
    assert [c["volume"] for c in checks] == [3998, 3996, 3994]


@pytest.mark.parametrize("defect", ["price", "volume", "no_close", "bad_day", "no_time", "split",
                                     "different_proof", "not_a_number", "timeout", "insufficient"])
def test_shared_kis_tape_is_not_enough_to_freeze_a_half_day(monkeypatch, defect):
    _, calls = board(monkeypatch, dated=True, changed="no_close" if defect == "no_close" else None)
    seen = []
    if defect == "insufficient":
        monkeypatch.setattr(ranks, "ranking_directory", lambda *a: ({"T0": directory()["T0"]}, DAY))

    def check(*args):
        seen.append(args[1])
        frame = reference(*args)
        if args[1] != "T2":
            return frame
        if defect == "price":
            frame.attrs["us_regular_print"]["price"] += .01
        if defect == "volume":
            frame.iloc[0, 0] = 5300
        if defect == "bad_day":
            frame.index -= pd.Timedelta(days=1)
        if defect == "no_time":
            del frame.attrs["us_regular_print"]
        if defect == "split":
            frame.iloc[0, 1] = 2
        if defect == "different_proof":
            frame.attrs["us_regular_print"]["session"] = "2026-12-23"
        if defect == "not_a_number":
            frame.iloc[0, 0] = float("nan")
        if defect == "timeout":
            raise requests.Timeout("sensitive")
        return frame

    monkeypatch.setattr(ranks, "_yahoo", check)
    with pytest.raises(ValueError) as caught:
        ranks._kis_us("NASDAQ", DAY)
    reason = ranks._rejection(caught.value)
    assert reason == ("insufficient US common shares" if defect == "insufficient" else
                      "KIS half-day reference mismatch" if defect in ("price", "volume", "no_close") else
                      "US regular print unavailable")
    assert seen == ([] if defect == "insufficient" else ["T0"] if defect == "no_close" else ["T0", "T1", "T2"])
    assert calls == ["rank", *seen]


def test_sample_tolerances_include_boundary_and_reject_above_it(monkeypatch):
    row = dict(ticker="T0", daily_volume=3800, daily_last=25.005)
    monkeypatch.setattr(ranks, "_yahoo", reference)
    assert ranks._half_day_reference(row, "NASDAQ", DAY, "id")["volume"] == 4000
    for field, outside in [("daily_volume", 3799), ("daily_volume", 4201), ("daily_last", 24.994)]:
        with pytest.raises(ValueError, match="reference mismatch"):
            ranks._half_day_reference({**row, field: outside}, "NASDAQ", DAY, "id")


@pytest.mark.parametrize("payload", [None, [], {"output2": [None]}, {"output2": ["bad"]}])
def test_reject_malformed_responses_without_exposing_a_provider_body(payload, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(time, "sleep", lambda delay: None)
    monkeypatch.setattr(ranks, "utc_now", lambda: NOW)
    monkeypatch.setattr(ranks, "kis_quote", lambda *a: payload)
    monkeypatch.setattr(ranks, "get", lambda *args, **kwargs: SimpleNamespace(json=lambda: {"stocks": [None]}))
    screens, errors, details = ranks.fetch_ranks("US", DAY, ["NASDAQ"])
    assert screens == {} and errors == ["nasdaq_dated_turnover_missing"]
    assert details["NASDAQ"]["rejected"] == {k: "invalid ranking payload"
                                             for k in ("kis_trade_pbmn", "naver_priceTop_usd")}


def test_us_master_is_cut_off_at_local_midnight_even_after_a_long_weekend(tmp_path, monkeypatch):
    import sqlite3
    import json
    from market_data import swing_master

    path = tmp_path / "us.db"
    monkeypatch.setattr(swing_master.connection, "DB_PATH", path)
    opening, _ = ranks.session_times("US", DAY)
    cutoff = datetime.fromisoformat("2026-12-28T13:30Z")
    observed = ranks.stamp(datetime.fromisoformat("2026-12-25T01:00Z"))  # 20:00 ET on Dec 24
    next_day = ranks.stamp(datetime.fromisoformat("2026-12-25T05:00Z"))
    with sqlite3.connect(path) as db:
        swing_master.ensure_master_schema(db)
        for at in (observed, next_day):
            db.execute("INSERT INTO swing_listing_refresh VALUES('US',?,'{}','[]')", (at,))
        for item, start, end in (("prior", observed, next_day), ("replacement", next_day, None)):
            entry = dict(source="nasdaqtrader", board="NASDAQ", ticker="NVDA", instrument_id=item)
            db.execute("INSERT INTO swing_listing_history VALUES('US','NVDA',?,?,?,?)",
                       (start, end, item, json.dumps(entry)))
    master, at = ranks.ranking_directory("US", "NASDAQ", opening, cutoff)
    assert master["NVDA"]["instrument_id"] == "prior" and at == observed
    with pytest.raises(ValueError, match="US master unavailable"):
        ranks.ranking_directory("US", "NASDAQ", opening, NOW)

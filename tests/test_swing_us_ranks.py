"""Guard the schedule against interrupted and moving US turnover totals."""
from datetime import datetime
import time

import pytest
import requests

from market_data import swing_ranks as ranks

DAY = "2026-12-24"
NOW = datetime.fromisoformat(DAY + "T22:30:00Z")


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
        row = dict(xymd="20261224", tvol=r["tvol"], tamt=r["tamt"], clos="25.00")
        if changed == "volume":
            row["tvol"] = str(int(row["tvol"]) + 1)
        if changed == "date":
            row["xymd"] = "20261223"
        return {"output2": [row, row.copy()] if changed == "two_days" else [row]}

    monkeypatch.setattr(ranks, "kis_quote", read)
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
    result = ranks._kis_us("NASDAQ", DAY)
    assert calls == ["rank"] and len(waits) == 1
    assert len(result["rows"]) == result["verified"] == 60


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

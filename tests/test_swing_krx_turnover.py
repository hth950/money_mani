"""The alternate KRX ranking must prove its cutoff and every retained amount."""
from datetime import datetime, timedelta, timezone
import random

import pandas as pd
import pytest
import requests

from market_data import swing_krx_turnover as kr
from market_data import swing_rank_requests as reads
from market_data import swing_ranks as ranks

DAY = "2026-12-24"
NOW = datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc)


def universe(seed=0, n=375):
    rng = random.Random(seed)
    rows = []
    for i in range(n):
        p = 10 * rng.randrange(100, 60000)
        vol = rng.randrange(1, 10_000_000)
        rows.append({"mksc_shrn_iscd": f"{i:06}" if i else "0158J0",
                     "stck_prpr": str(p), "acml_vol": str(vol), "acml_tr_pbmn": str(p*vol)})
    return sorted(rows, key=lambda r: -int(r["acml_tr_pbmn"]))


def backend(rows):
    def fetch(board, low, high):
        valid = [r for r in rows if low <= int(r["stck_prpr"]) <= (high or 10**10)]
        return [dict(r, data_rank=str(i)) for i,r in enumerate(valid[:30],1)]
    return fetch


@pytest.mark.parametrize("seed", range(8))
def test_bounded_search_returns_exact_leaders_and_certifies_every_unseen_row(seed, monkeypatch):
    rows = universe(seed)
    monkeypatch.setattr(kr, "_fetch", backend(rows))
    result, _, bounds = kr._leaders("KOSPI")
    assert [r["ticker"] for r in result] == [r["mksc_shrn_iscd"] for r in rows[:60]]
    assert max(b["upper_bound"] for b in bounds) < result[-1]["amount"]
    for raw in rows:
        assert sum(p["low"] <= int(raw["stck_prpr"]) <= (p["high"] or 10**10) for p in bounds) == 1


def test_ambiguous_ties_cannot_be_truncated(monkeypatch):
    rows = [dict(r, stck_prpr="20000") for r in universe()]
    monkeypatch.setattr(kr, "_fetch", backend(rows))
    with pytest.raises(ValueError, match="boundary"):
        kr._leaders("KOSDAQ")


@pytest.mark.parametrize("fault", ["duplicate", "misordered", "invalid", "price", "changed", "depth"])
def test_unreliable_or_insufficient_ranges_are_rejected(fault, monkeypatch):
    rows = universe(n=44 if fault == "depth" else 300)
    normal = backend(rows)
    def fetch(board, lo, hi):
        part = normal(board, lo, hi)
        if fault == "duplicate":
            part[10]["mksc_shrn_iscd"] = part[9]["mksc_shrn_iscd"]
        elif fault == "misordered":
            part[8]["acml_tr_pbmn"] = "1"
        elif fault == "invalid":
            part[9]["stck_prpr"] = "NaN"
        elif fault == "price" and hi:
            part[0]["stck_prpr"] = str(hi+1)
        elif fault == "changed" and lo:
            part[0]["acml_vol"] = "1"
        return part
    monkeypatch.setattr(kr, "_fetch", fetch)
    with pytest.raises(ValueError):
        kr._leaders("KOSPI")


@pytest.mark.parametrize("field", ["Close", "Amount", "Volume", "Date", None])
def test_kis_daily_bar_must_confirm_all_four_fields(field, monkeypatch):
    monkeypatch.setattr(reads.time, "sleep", lambda _: None)
    record = {"Close": 12500, "Amount": 525000000, "Volume": 42000}
    date = DAY
    if field == "Date":
        date = "2026-12-23"
    elif field:
        record[field] += 1
    def history(market, ticker, start, end, board):
        assert (market, ticker, start, end, board) == ("KRX", "0158J0", DAY, DAY, "KOSDAQ")
        return pd.DataFrame([record], index=pd.DatetimeIndex([date]))
    monkeypatch.setattr(kr, "_kis_history", history)
    observed = {"ticker":"0158J0", "close":12500, "amount":525000000, "volume":42000}
    if field:
        with pytest.raises(ValueError):
            kr._check_bar(observed, DAY, "KOSDAQ")
    else:
        kr._check_bar(observed, DAY, "KOSDAQ")


def test_short_requests_are_paced_while_slower_checks_do_not_wait_twice(monkeypatch):
    observed = iter((1., 1.25, 2., 3.3))
    waits = []
    monkeypatch.setattr(reads.time, "monotonic", lambda: next(observed))
    monkeypatch.setattr(reads.time, "sleep", waits.append)
    monkeypatch.setattr(kr, "kis_quote", lambda *args: {"output": ["page"]})
    assert kr._fetch("KOSPI", 0, None) == ["page"]
    assert reads.paced(lambda x: x, "daily") == "daily"
    assert waits == pytest.approx([0.8, 0.])


@pytest.mark.parametrize("status,delay,code", [(500, False, "provider_5xx"), (503, True, "provider_http_rejected"),
                                               (429, False, "provider_http_rejected"), (403, False, "provider_http_rejected")])
def test_upstream_error_exposes_only_retry_class(status, delay, code):
    response = requests.Response()
    response.status_code = status
    if delay:
        response.headers["Retry-After"] = "900"
    assert ranks._rejection(requests.HTTPError("body", response=response)) == code
    assert ranks._rejection(requests.Timeout("url")) == "provider_connection_failed"


@pytest.mark.parametrize("fault", ["daily", "rank", "repeat", "moved", "invalid", "auth", "retry_after"])
def test_only_one_read_recovers_per_board_and_final_anchor_remains_mandatory(monkeypatch, fault):
    rows = universe()
    normal = backend(rows)
    master = {r["mksc_shrn_iscd"]: {"issuer_id": "ISIN"+str(i), "board": "KOSPI", "kind": "common"}
              for i, r in enumerate(rows)}
    waits, requests_made, bars = [], [], []
    monkeypatch.setattr(reads.time, "sleep", waits.append)
    monkeypatch.setattr(kr, "utc_now", lambda: NOW)
    monkeypatch.setattr(kr, "ranking_directory", lambda *a: (master, NOW.isoformat()))

    def page(board, lo, hi):
        requests_made.append((lo, hi))
        if fault == "rank" and len(requests_made) == 2:
            raise requests.ConnectionError("transient")
        result = normal(board, lo, hi)
        if fault == "moved" and bars:
            result[0]["acml_vol"] = "999999"
        return result

    def check(row, day, board):
        bars.append(row["ticker"])
        if len(bars) == 17:
            if fault == "invalid":
                raise ValueError("KRX ranking day mismatch")
            if fault in ("auth", "retry_after"):
                res = requests.Response()
                res.status_code = 403 if fault == "auth" else 503
                if fault == "retry_after":
                    res.headers["Retry-After"] = "900"
                raise requests.HTTPError(response=res)
            if fault != "rank":
                raise requests.Timeout("dropped")
        if len(bars) == 23 and fault == "repeat":
            raise requests.ConnectionError("second")

    monkeypatch.setattr(kr, "_fetch", page)
    monkeypatch.setattr(kr, "_check_bar", check)
    if fault in ("invalid", "auth", "retry_after", "repeat", "moved"):
        err = ValueError if fault in ("invalid", "moved") else requests.RequestException
        with pytest.raises(err):
            kr.verified_ranking("KOSPI", DAY)
        assert waits == ([61] if fault in ("repeat", "moved") else [])
        return
    result = kr.verified_ranking("KOSPI", DAY)
    assert waits == [61] and result["recovered_request"]["stage"] == fault
    assert len(set(bars)) == result["verified"] == 60
    assert requests_made[0] == requests_made[-1] == (0, None)
    if fault == "daily":
        assert len(bars) == 61 and bars[16] == bars[17]
    else:
        assert len(bars) == 60 and requests_made[1] == requests_made[2]


def test_moving_leader_or_wrong_venue_is_never_saved(monkeypatch):
    rows = universe()
    normal = backend(rows)
    master = {r["mksc_shrn_iscd"]: {"issuer_id": "ISIN"+str(i), "board": "KOSDAQ", "kind": "common"}
              for i,r in enumerate(rows)}
    monkeypatch.setattr(kr, "utc_now", lambda: NOW)
    monkeypatch.setattr(kr, "ranking_directory", lambda *a:(master, NOW.isoformat()))
    monkeypatch.setattr(kr, "_fetch", normal)
    checked = []
    monkeypatch.setattr(kr, "_check_bar", lambda r, *_: checked.append(r["ticker"]))
    result = kr.verified_ranking("KOSDAQ", DAY)
    assert len(set(checked)) == result["verified"] == 60
    with pytest.raises(ValueError, match="listing mismatch"):
        kr.verified_ranking("KOSPI", DAY)
    checked.clear()
    def changing(board, lo, hi):
        page = normal(board, lo, hi)
        if checked:
            page[0]["acml_vol"] = "999999"
        return page
    monkeypatch.setattr(kr, "_fetch", changing)
    with pytest.raises(ValueError, match="changed"):
        kr.verified_ranking("KOSDAQ", DAY)
    with pytest.raises(ValueError, match="unfinished"):
        kr.verified_ranking("KOSDAQ", "2026-12-23")


def test_listing_snapshot_is_tied_to_session_and_check_time(tmp_path, monkeypatch):
    import sqlite3
    import json
    from market_data import swing_master

    path = tmp_path / "master.sqlite"
    monkeypatch.setattr(swing_master.connection, "DB_PATH", path)
    opening = kr.session_times("KRX", DAY)[0]
    with pytest.raises(ValueError, match="unavailable"):
        kr.ranking_directory("KRX", "KOSPI", opening, NOW)
    assert not path.exists()
    stale = kr.stamp(opening - timedelta(hours=3))
    usable = kr.stamp(opening)
    later = kr.stamp(NOW + timedelta(days=1))
    db = sqlite3.connect(path)
    try:
        swing_master.ensure_master_schema(db)
        for at in (stale, later):
            db.execute("INSERT INTO swing_listing_refresh VALUES('KRX',?,'{}','[]')", (at,))
        db.commit()
        with pytest.raises(ValueError, match="unavailable"):
            kr.ranking_directory("KRX", "KOSPI", opening, NOW)
        db.execute("INSERT INTO swing_listing_refresh VALUES('KRX',?,'{}','[]')", (usable,))
        for board, ticker, start, end in [("KOSPI", "0158J0", stale, later),
                                          ("KOSPI", "000001", stale, usable),
                                          ("KOSPI", "000002", later, None),
                                          ("KOSDAQ", "000003", usable, None)]:
            item = {"ticker": ticker, "board": board, "source": "kis_master"}
            db.execute("INSERT INTO swing_listing_history VALUES('KRX',?,?,?,?,?)",
                       (ticker, start, end, "id:" + ticker, json.dumps(item)))
        db.commit()
        stocks, at = kr.ranking_directory("KRX", "KOSPI", opening, NOW)
        assert at == usable and list(stocks) == ["0158J0"]
        # A holiday weekend and next-session refresh must not change a prior session's proof.
        assert kr.ranking_directory("KRX", "KOSPI", opening, NOW + timedelta(days=4)) == (stocks, at)
    finally:
        db.close()


def fake_screen(board, offset=0):
    return {"board": board, "session": DAY, "source": kr.SOURCE, "verified": 60,
            "rows": [{"ticker": f"{offset+i:06}", "amount": 1000-i} for i in range(60)],
            "observed_at": kr.stamp(NOW), "requested_at": kr.stamp(NOW),
            "master_observed_at": kr.stamp(NOW - timedelta(hours=6)),
            "bounds": [{"upper_bound": 300}], "venue": "J", "currency": "KRW"}


@pytest.mark.parametrize("scenario", ["primary", "early", "complete", "second_down", "duplicate", "stale", "short"])
def test_late_backup_is_atomic_and_only_after_publication_window(monkeypatch, scenario):
    calls = []
    def primary(day):
        if scenario == "primary":
            return {board: dict(fake_screen(board, n * 100), source="fdr_dated_krx")
                    for n, board in enumerate(kr.MARKETS)}
        raise ValueError("KRX report not published after close")

    def alternate(board, day):
        assert day == DAY
        calls.append(board)
        if board == "KOSPI":
            return fake_screen(board)
        if scenario == "second_down":
            raise ValueError("KRX ranking totals mismatch")
        result = fake_screen(board, 0 if scenario == "duplicate" else 100)
        if scenario == "stale":
            result["master_observed_at"] = kr.stamp(NOW - timedelta(days=1))
        if scenario == "short":
            result["rows"].pop()
        return result

    monkeypatch.setattr(ranks, "_krx", primary)
    monkeypatch.setattr(kr, "verified_ranking", alternate)
    monkeypatch.setattr(ranks, "utc_now", lambda: NOW - timedelta(seconds=int(scenario == "early")))
    result, errors, audit = ranks.fetch_ranks("KRX", DAY)
    if scenario == "primary":
        assert not calls and not errors and audit["KOSPI"]["source"] == "fdr_dated_krx"
        return
    assert audit["KOSDAQ"]["rejected"]["dated_krx_report"] == "KRX report not published after close"
    if scenario == "early":
        assert not result and not calls and errors
        return
    assert calls == ["KOSPI", "KOSDAQ"]
    if scenario == "complete":
        assert not errors and set(result) == set(kr.MARKETS)
        for board, detail in audit.items():
            assert detail["source"] == kr.SOURCE and detail["verified"] == 60
            assert detail["venue"] == "J" and detail["currency"] == "KRW"
            assert detail["bounds"] == result[board]["bounds"]
        return
    assert result == {} and errors == ["krx_dated_turnover_missing"]
    assert all("kis_krx_turnover" in info["rejected"] and info["source"] is None for info in audit.values())
    if scenario == "second_down":
        assert audit["KOSPI"]["rejected"]["kis_krx_turnover"] == "KRX ranking totals mismatch"


@pytest.mark.parametrize("seed,reason", [(0, "depth"), (1, "boundary")])
def test_short_subpage_with_unconfirmed_cutoff_is_not_treated_as_exhausted(monkeypatch, seed, reason):
    rows = universe(seed)
    normal = backend(rows)
    top = {r["mksc_shrn_iscd"] for r in rows[:30]}
    def truncated(board, lo, hi):
        page = normal(board, lo, hi)
        if not lo and hi:
            return [r for r in page if r["mksc_shrn_iscd"] in top]
        return page

    monkeypatch.setattr(kr, "_fetch", truncated)
    with pytest.raises(ValueError, match=reason):
        kr._leaders("KOSDAQ")


@pytest.mark.parametrize("board,code", [("KOSPI", "0001"), ("KOSDAQ", "1001")])
def test_turnover_uses_krx_only_won_value_and_price_range(monkeypatch, board, code):
    def quote(path, tr, params):
        assert tr == "FHPST01710000" and path.endswith("/volume-rank")
        assert params["FID_COND_MRKT_DIV_CODE"] == "J"
        assert params["FID_INPUT_ISCD"] == code and params["FID_BLNG_CLS_CODE"] == "3"
        assert (params["FID_INPUT_PRICE_1"], params["FID_INPUT_PRICE_2"]) == ("22001", "40000")
        return {"output": ["proof"]}

    monkeypatch.setattr(kr, "kis_quote", quote)
    assert kr._fetch(board, 22001, 40000) == ["proof"]

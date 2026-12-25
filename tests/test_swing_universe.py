import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from market_data import swing_master as master
from market_data import swing_ranks as ranks
from market_data import swing_universe as universe
from web.db import connection

UTC = timezone.utc


def _issuer(ticker, cik, name=None, board="NASDAQ"):
    return {
        "ticker": ticker,
        "name": name or ticker,
        "issuer_id": cik,
        "board": board,
        "kind": "common",
        "aliases": [name or ticker],
        "halted": False,
        "source": "nasdaqtrader",
        "listed_on": None,
    }


def test_listing_rename_class_reuse_and_dated_resolution():
    db = sqlite3.connect(":memory:")
    universe.ensure_schema(db)
    a = datetime(2026, 1, 1, tzinfo=UTC)
    records = {
        "NYSE": [_issuer("BRK-B", "1", "Berkshire", "NYSE"), _issuer("BRK-A", "1", "Berkshire", "NYSE")],
        "NASDAQ": [],
    }

    def save(boards, offset):
        master._save_master(db, "US", boards, [], master.stamp(a + timedelta(days=offset)))

    def get(t, offset):
        return universe.resolve_instrument(db, "US", t, a + timedelta(days=offset))

    save(records, 0)
    old = get("BRK.B", 0)["instrument_id"]
    assert old != get("BRK A", 0)["instrument_id"]
    assert get("BRK-B", -1) is None
    records["NYSE"][0] = _issuer("BRK-B", "1", "Renamed Issuer", "NYSE")
    save(records, 1)
    assert get("BRK/B", 1)["instrument_id"] == old
    assert get("BRK-B", 1)["aliases"] == ["Berkshire", "Renamed Issuer"]
    save({"NYSE": [], "NASDAQ": []}, 2)
    assert get("BRK-B", 2) is None
    records["NYSE"][0] = _issuer("BRK-B", "2", "Successor", "NYSE")
    save(records, 3)
    assert get("BRK-B", 3)["instrument_id"] != old
    assert get("BRK-B", 0)["name"] == "Berkshire"
    assert get("BRK-B", 3)["history_from"] == "2026-01-05"


@pytest.mark.parametrize("ticker,cik,first", [
    ("BEP", "2154631", "2026-12-24"), ("GOLD", "1591588", "2025-12-02"),
])
def test_first_snapshot_successor_respects_observation_time_and_prior_reuse(ticker, cik, first):
    db = sqlite3.connect(":memory:")
    universe.ensure_schema(db)
    proof = master.US_ISSUER_STARTS[f"NYSE:{ticker}:{cik}"]
    seen = datetime.fromisoformat(proof["verified_at"])
    previous = datetime.fromisoformat(first + "T13:30Z") - timedelta(days=1)
    row = {**_issuer(ticker, cik, board="NYSE"), "kind": "unclassified"}
    boards = {"NYSE": [row], "NASDAQ": []}
    master._save_master(db, "US", boards, [], master.stamp(previous))
    before = master.resolve_instrument(db, "US", ticker, seen - timedelta(microseconds=1))
    after = master.resolve_instrument(db, "US", ticker, seen)
    assert "history_from" not in before and "history_proof" not in before
    assert after["history_from"] == first and after["history_proof"] == proof
    assert before["kind"] == after["kind"] == "unclassified"
    assert before["instrument_id"] == after["instrument_id"]
    assert not master.continuous_listing(db, "US", ticker, after["instrument_id"], "NYSE", previous, seen)
    opened = datetime.fromisoformat(first + "T14:30Z")
    assert master.continuous_listing(db, "US", ticker, after["instrument_id"], "NYSE", opened, seen)
    master._save_master(db, "US", boards, [], master.stamp(seen))
    stored = json.loads(db.execute("SELECT details FROM swing_listing_history WHERE valid_to IS NULL").fetchone()[0])
    assert stored["history_proof"] == proof and stored["history_from"] == first
    assert "history_from" not in master.resolve_instrument(db, "US", ticker, previous)
    for mismatch in ({"issuer_id": "999"}, {"ticker": ticker + "-B"}, {"board": "NASDAQ"}, {"issuer_id": None}):
        assert "history_from" not in master._issuer_history({**row, **mismatch}, master.stamp(seen))
    later = {**row, "history_from": "2027-01-04"}
    assert master._issuer_history(later, master.stamp(seen))["history_from"] == "2027-01-04"


def test_successor_cannot_borrow_prices_from_the_previous_business(monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "dates.db")
    now = datetime.fromisoformat("2026-12-25T04:00Z")
    monkeypatch.setattr(universe, "utc_now", lambda: now)
    row = {**_issuer("BEP", "2154631", board="NYSE"), "kind": "unclassified"}
    with connection.get_db() as db:
        universe.ensure_schema(db)
        master._save_master(db, "US", {"NYSE": [row], "NASDAQ": []}, [], master.stamp(now))
        issue = master.resolve_instrument(db, "US", "BEP", now)
        sessions = universe.exchange_schedule("US").loc[:"2026-12-24"].tail(80).index
        candles = pd.DataFrame(dict(Open=32., High=35., Low=32., Close=34., Volume=1.e6,
                                    Amount=33.e6, **{"Stock Splits": 0.}), index=sessions)
        candles.index.name = "Date"
        db.execute("""INSERT INTO swing_quote_evidence
            (market,instrument_id,ticker,start_session,end_session,observed_at,attributes,bars_zlib)
            VALUES('US',?,'BEP',?,'2026-12-24',?,'{}',?)""",
            (issue["instrument_id"], str(sessions[0].date()), master.stamp(now), universe._encode(candles)))
    days = sessions.strftime("%Y-%m-%d").tolist()
    cached = universe._frame_for("US", issue, days, now, False)
    assert cached.index.strftime("%Y-%m-%d").tolist() == ["2026-12-24"]
    assert universe._quality(cached, days) == "insufficient_price_history"
    for n in (59, 60):
        sample = universe._frame_for("US", {**issue, "history_from": days[-n]}, days, now, False)
        assert len(sample) == n
        assert universe._quality(sample, days) == ("insufficient_price_history" if n == 59 else None)

    def unexpected(*args, **kwargs):
        pytest.fail("An issuer with one trading day cannot yet qualify")

    monkeypatch.setattr(universe, "fetch_ranks", lambda *args: ({}, [], {}))
    monkeypatch.setattr(universe.swing_security, "_fetch", unexpected)
    monkeypatch.setattr(universe, "fetch_history", unexpected)
    data = universe.prepare("US", "2026-12-28", ["BEP"], now=now)
    member, = data["members"]
    assert member["reason"] == "insufficient_price_history" and not member["eligible"]
    assert member["history_from"] == "2026-12-24" and member["kind"] == "unclassified"
    assert member["liquidity"] is None and member["quote_evidence_id"] is None


def test_krx_master_uses_bytes_isin_and_alphanumeric_ticker():
    def raw(ticker, isin, name, *, group=b"ST", halt=b"N", preferred=b"0", spac=b"N"):
        detail = bytearray(b" " * 227)
        detail[:2] = group
        detail[29:30], detail[60:61], detail[158:159] = spac, halt, preferred
        detail[105:113] = b"20251124"
        return ticker.encode().ljust(9) + isin.encode() + name.encode("cp949").ljust(40) + detail

    records = master.krx_listings(
        "KOSPI",
        [
            raw("0126Z0", "KR70126Z0002", "삼성에피스홀딩스"),
            raw("005935", "KR7005931001", "삼성전자우", preferred=b"1"),
            raw("123450", "KR7123450006", "테스트", group=b"EF", halt=b"Y"),
        ],
    )
    assert records[0]["ticker"] == "0126Z0" and records[0]["instrument_id"] == "KRX:KR70126Z0002"
    assert [r["kind"] for r in records] == ["common", "preferred", "etf"]
    assert records[-1]["halted"]


def test_us_common_whitelist_and_spac_units(monkeypatch):
    monkeypatch.setattr(master, "utc_now", lambda: datetime(2026, 12, 24, tzinfo=UTC))
    table = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
AAA|Alpha Inc. - Class A Common Stock|Q|N|N|100|N|N
BBB|Other Corporation - Class A Ordinary Share|G|N|N|100|N|N
BBBU|Other Corporation - Units consisting of one share and one warrant|G|N|N|100|N|N
CCC|Bank - American Depositary Shares, each representing common shares|G|N|N|100|N|N
DDD|ETF - Common Stock|G|N|N|100|Y|N
EEE|Foo - Preferred Stock|G|N|N|100|N|N
File Creation Time: 1223202611:00|||||||
"""
    rows = {r["ticker"]: r for r in master.us_listings("NASDAQ", table, {}, {})}
    assert rows["AAA"]["name"] == "Alpha Inc."
    assert rows["AAA"]["kind"] == "common"
    assert rows["BBB"]["kind"] == "spac"
    assert rows["CCC"]["kind"] == "depositary_receipt"
    assert rows["DDD"]["kind"] == "etf"
    assert rows["EEE"]["kind"] != "common"


def test_half_day_turnover_keeps_real_exchange_close_and_publication_time_separate(monkeypatch):
    from market_data.calendar import us_half_day_publication

    day = "2026-12-24"
    at = datetime.fromisoformat(day + "T18:30Z")
    assert us_half_day_publication(day) == datetime.fromisoformat(day + "T21:00Z")
    assert us_half_day_publication("2026-12-23") is None
    assert us_half_day_publication("2026-12-25") is None
    assert us_half_day_publication("2025-07-03") == datetime.fromisoformat("2025-07-03T20:00Z")
    monkeypatch.setattr(ranks, "utc_now", lambda: at)
    monkeypatch.setattr(ranks, "kis_quote", lambda *a: pytest.fail("premature undated ranking"))
    rows = [dict(stockExchangeType={"name": "NYSE"}, symbolCode=f"A{i}", marketStatus="CLOSE",
                 localTradedAt=day+"T13:00:00-05:00", currencyType={"code": "USD"},
                 accumulatedTradingValueRaw=1000-i) for i in range(60)]
    monkeypatch.setattr(ranks, "get", lambda *a, **kw: SimpleNamespace(json=lambda: {"stocks": rows}))
    screens, reasons, details = ranks.fetch_ranks("US", day, ["NYSE"])
    assert screens["NYSE"]["source"] == "naver_priceTop_usd" and not reasons
    assert details["NYSE"]["rejected"]["kis_trade_pbmn"] == "provisional KIS half-day totals"
    rows[-1]["marketStatus"] = "OPEN"
    assert not ranks.fetch_ranks("US", day, ["NYSE"])[0]
    rows[-1].update(marketStatus="CLOSE", localTradedAt=day+"T16:00:00-05:00")
    assert not ranks.fetch_ranks("US", day, ["NYSE"])[0]


@pytest.mark.parametrize("wrong", ["date", "order", "volume", "amount", None])
def test_late_half_day_kis_rank_requires_the_dated_values_even_if_day_is_set(monkeypatch, wrong):
    from market_data import swing_rank_requests as reads
    monkeypatch.setattr(ranks, "_half_day_sample", lambda *args: ({"A0": "US:0"}, "test"))
    monkeypatch.setattr(ranks, "_half_day_reference", lambda *args: {"source": "test"})
    monkeypatch.setattr(reads.time, "sleep", lambda _: None)
    monkeypatch.setattr(ranks, "utc_now", lambda: datetime.fromisoformat("2026-12-24T21:30Z"))
    rows = [dict(rank=i+1, symb=f"A{i}", excd="NYS", xymd="20261224", tamt=1000-i, tvol=50)
            for i in range(60)]
    if wrong == "date":
        rows[0]["xymd"] = "20261223"
    if wrong == "order":
        rows[1]["tamt"] = 1001

    def request(path, code, params):
        if code == "HHDFS76320010":
            return {"output2": rows}
        row = rows[int(params["SYMB"][1:])]
        assert code == "HHDFS76240000" and params["BYMD"] == "20261224"
        return {"output2": [dict(xymd="20261224", tvol=50 + (wrong == "volume"),
                                 tamt=row["tamt"] + (wrong == "amount"))]}

    monkeypatch.setattr(ranks, "kis_quote", request)
    if wrong:
        with pytest.raises(ValueError):
            ranks._kis_us("NYSE", "2026-12-24")
    else:
        result = ranks._kis_us("NYSE", "2026-12-24")
        assert len(result["rows"]) == 60 and result["session"] == "2026-12-24"


def test_prior_completed_us_rank_requires_dates_exchange_and_usd(monkeypatch):
    rows = [
        {
            "stockExchangeType": {"name": "NYSE"},
            "symbolCode": "BRK B" if i == 0 else f"A{i}",
            "marketStatus": "CLOSE",
            "localTradedAt": "2026-12-23T16:00:00-05:00",
            "currencyType": {"code": "USD"},
            "accumulatedTradingValueRaw": str(1000 - i),
        }
        for i in range(60)
    ]
    monkeypatch.setattr(ranks, "get", lambda *a, **kw: SimpleNamespace(json=lambda: {"stocks": rows}))
    ranked = ranks._naver_us("NYSE", "2026-12-23")
    assert len(ranked["rows"]) == 60 and ranked["rows"][0]["ticker"] == "BRK-B"
    rows[-1]["marketStatus"] = "OPEN"
    with pytest.raises(ValueError):
        ranks._naver_us("NYSE", "2026-12-23")
    rows[-1]["marketStatus"] = "CLOSE"
    rows[-1]["localTradedAt"] = "2026-12-23T13:04:00-05:00"
    with pytest.raises(ValueError):
        ranks._naver_us("NYSE", "2026-12-23")
    rows[-1]["localTradedAt"] = "2026-12-22T16:00:00-05:00"
    with pytest.raises(ValueError):
        ranks._naver_us("NYSE", "2026-12-23")


@pytest.mark.parametrize("amount", ["reported", "proxy", "recovered"])
def test_weekly_selection_persists_prior_to_open_and_replays(monkeypatch, tmp_path, amount):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "research.db")
    monday = datetime(2026, 12, 21, 13, 45, tzinfo=UTC)
    clock = [monday]
    monkeypatch.setattr(universe, "utc_now", lambda: clock[0])
    boards = {
        "NASDAQ": [_issuer(f"A{i:02}", str(i)) for i in range(31)],
        "NYSE": [_issuer("WATCH", "100", board="NYSE")],
    }
    for board, prefix in (("NASDAQ", "X"), ("NYSE", "Y")):
        boards[board].extend({**_issuer(f"{prefix}{i:02}", str(i+1000), board=board), "kind": "etf"}
                             for i in range(60 - len(boards[board])))
    boards["NASDAQ"][30]["kind"] = "unclassified"
    security_calls = []

    def filing(item, started):
        security_calls.append(item["ticker"])
        return {"status": "verified", "title": "Class A Common Stock", "form": "10-Q",
                "accepted_at": "2026-11-03T21:03:00+00:00"}

    monkeypatch.setattr(universe.swing_security, "utc_now", lambda: clock[0])
    monkeypatch.setattr(universe.swing_security, "_fetch", filing)
    with connection.get_db() as db:
        universe.ensure_schema(db)
        master._save_master(db, "US", boards, [], master.stamp(monday - timedelta(minutes=1)))
    screen_calls = []

    def screen(market, day, missing):
        assert day == "2026-12-18"
        screen_calls.append(day)
        return (
            {
                board: {
                    "rows": [{"ticker": r["ticker"]} for r in items],
                    "session": day,
                    "observed_at": master.stamp(clock[0]),
                }
                for board, items in boards.items()
            },
            [],
            {b: {"source": "fixture"} for b in boards},
        )

    monkeypatch.setattr(universe, "fetch_ranks", screen)
    hist_calls = []

    def history(market, ticker, start, end, *, board):
        hist_calls.append((ticker, end))
        index = universe.exchange_schedule(market).loc[start:end].index.tz_localize("America/New_York")
        n = int(ticker[1:]) if ticker.startswith("A") else 0
        frame = pd.DataFrame(
            {
                "Open": 98.0,
                "High": 102.0,
                "Low": 96.0,
                "Close": 100.0,
                "Volume": 400000.0 + n * 1000,
                "Stock Splits": 0.0,
            },
            index=index,
        )
        if amount == "reported":
            frame["Amount"] = frame.Volume * 100
        frame.attrs["source"] = "fixture"
        return frame

    monkeypatch.setattr(universe, "fetch_history", history)
    first = universe.prepare("US", "2026-12-21", ["WATCH"], now=monday)
    assert first["status"] == "available"
    assert first["weekly_screen"]["complete"] and first["weekly_screen"]["resolved"] == 120
    from pipeline.swing_session import price_evidence
    assert price_evidence(first, first["members"], ["WATCH"], monday)["coverage_pct"] == (
        100 if amount == "reported" else 0)
    tickers = {r["ticker"] for r in first["members"]}
    assert len(tickers) == 31 and "A00" not in tickers and "WATCH" in tickers
    assert all(r["eligible"] and r["as_of_session"] == "2026-12-18" for r in first["members"])
    assert set(first["bars"]) == tickers | {"^GSPC"}
    assert all(r["benchmark_evidence_id"] for r in first["members"])
    if amount == "recovered":
        from market_data import swing_us_turnover as us
        from pipeline import swing_clock as scheduler, swing_inputs as inputs
        from web.services import swing_store as store
        day = "2026-12-21"
        monkeypatch.setattr(inputs, "policy", lambda *args: ("v", {"watchlist": ["WATCH"]}, None))
        with connection.get_db() as db:
            store.ensure_schema(db)
            db.execute("""INSERT INTO swing_jobs(market,session_date,phase,state,claimed_at,finished_at)
                          VALUES('US',?,'prepare','done',?,?)""",
                       (day, master.stamp(monday - timedelta(minutes=5)), master.stamp(monday)))
        prior = {**first, "market": "US", "master": {}, "prices": {}}
        prior.pop("bars")
        assert inputs.save_preparation("US", day, "v", prior, monday, monday + timedelta(minutes=30))
        requests, added = [], []
        def daily(m, ticker, start, end, board):
            requests.append(ticker)
            raw = history(m, ticker, start, end, board=board)
            raw["Amount"] = raw.Volume * (101 if ticker == "A00" else 100)
            return raw
        monkeypatch.setattr(us, "_kis_history", daily)
        monkeypatch.setattr(us, "_page", lambda t, s, b: daily("US", t, s[-21], s[-1], b))
        monkeypatch.setattr(inputs, "_enrich", lambda d, rows, *args: added.extend(r["ticker"] for r in rows))
        tick = lambda: scheduler.tick("US", "prepare", clock=lambda: clock[0])
        assert tick() is None
        clock[0] = monday + timedelta(minutes=2)
        v = tick()
        assert v["status"] == "available" and v["confirmed"] == len(set(requests)) == 32
        assert v["added"] == added == ["A00"] and v["removed"] == ["A01"]
        assert tick() is None
        with connection.get_db() as db:
            old = inputs.read_preparation(db, "US", day, "v", monday)
            after = inputs.read_preparation(db, "US", day, "v", clock[0])
            assert old["weekly_turnover"]["confirmed"] is False and after["weekly_turnover"]["confirmed"]
            assert price_evidence(after, after["members"], ["WATCH"], clock[0])["coverage_pct"] == 100
            assert db.execute("SELECT COUNT(*) FROM swing_weekly_universe").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM swing_weekly_confirmations").fetchone()[0] == 1
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("DELETE FROM swing_weekly_confirmations")
        tickers = (tickers - {"A01"}) | {"A00"}
    n = len(hist_calls)
    clock[0] += timedelta(hours=4)
    replay = universe.prepare("US", "2026-12-21", ["WATCH"], now=monday + timedelta(seconds=1))
    assert len(hist_calls) == n and replay["members"] == first["members"]
    earlier = universe.prepare("US", "2026-12-21", ["WATCH"], now=monday - timedelta(days=1))
    assert earlier["status"] == "missing" and not earlier["bars"]
    clock[0] = monday + timedelta(days=1, minutes=-2)
    tuesday = universe.prepare("US", "2026-12-22", ["WATCH"], now=clock[0])
    assert {r["ticker"] for r in tuesday["members"]} == tickers
    assert tuesday["weekly_cutoff_session"] == "2026-12-18"
    assert tuesday["as_of_session"] == "2026-12-21"
    assert security_calls == ["A30"] and tuesday["weekly_screen"] == first["weekly_screen"]
    assert len(screen_calls) == 1
    with connection.get_db() as db:
        audited = json.loads(db.execute("SELECT screen_evidence FROM swing_weekly_universe").fetchone()[0])
        assert len(audited["candidates"]) == 120
        assert sum(r["quote_evidence_id"] is not None for r in audited["candidates"]) == 32
        assert [r["ticker"] for r in audited["candidates"] if r["security_proof"]] == ["A30"]


def test_capture_turnover_archives_each_board_once_when_other_provider_lags(monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "capture.db")
    clock = datetime(2026, 12, 23, 21, 35, tzinfo=UTC)
    monkeypatch.setattr(universe, "utc_now", lambda: clock)
    calls = []

    def fetch(market, session, boards):
        calls.append(boards)
        success = "NASDAQ" if len(calls) == 1 else "NYSE"
        ranking = {
            "rows": [{"ticker": str(i), "amount": 100 - i} for i in range(60)],
            "session": session,
            "observed_at": master.stamp(clock),
            "source": "public_dated",
        }
        diag = {
            b: {
                "source": "public_dated" if b == success else None,
                "rejected": {"kis_trade_pbmn": "unverified KIS ranking session"},
            }
            for b in boards
        }
        return {success: ranking}, (["nyse_dated_turnover_missing"] if len(calls) == 1 else []), diag

    monkeypatch.setattr(universe, "fetch_ranks", fetch)
    assert universe.capture_turnover("US", "2026-12-23")["status"] == "partial"
    captured = universe.capture_turnover("US", "2026-12-23")
    assert captured["status"] == "available" and captured["counts"] == {"NASDAQ": 60, "NYSE": 60}
    assert len(calls) == 2 and calls[1] == ["NYSE"]
    assert captured == universe.capture_turnover("US", "2026-12-23")
    assert len(calls) == 2


def test_reported_krx_amount_requires_matched_isin_for_all_20_sessions(monkeypatch):
    sessions = pd.bdate_range("2026-09-01", periods=60)
    dates = sessions.strftime("%Y-%m-%d").tolist()
    frame = pd.DataFrame(
        {
            "Close": 1000.0,
            "Open": 1000.0,
            "High": 1001.0,
            "Low": 999.0,
            "Volume": 8000000.0,
            "Stock Splits": 0.0,
        },
        index=sessions,
    )
    stock = {
        "ticker": "0126Z0",
        "board": "KOSPI",
        "issuer_id": "KR70126Z0002",
        "instrument_id": "ID",
        "halted": False,
        "kind": "common",
    }

    def report(day):
        return (
            {"0126Z0": {"board": "KOSPI", "isin": stock["issuer_id"], "amount": 7_990_000_000.0}},
            "fdr_dated_krx",
            "time",
        )

    monkeypatch.setattr(universe, "krx_daily_amounts", report)
    cache = {}
    universe._attach_krx_turnover(frame, stock, dates, cache)
    assert len(cache) == 20
    result = universe._stock_stats(stock, frame, dates, "KRX")
    assert result["liquidity_method"] == "reported_traded_amount" and result["liquidity"] == 7_990_000_000.0
    assert result["liquidity_unit"] == "KRW" and result["liquidity_source"] == "dated_krx_market_reports"
    incomplete = frame.drop(columns="Amount")
    universe._attach_krx_turnover(incomplete, {**stock, "issuer_id": "ANOTHER"}, dates, cache)
    assert "Amount" not in incomplete


def test_arca_etfs_resolve_for_existing_holdings_only(monkeypatch):
    monkeypatch.setattr(master, "utc_now", lambda: datetime(2026, 12, 24, 13, 0, tzinfo=UTC))
    source = ("ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
              "VOO|Vanguard S&P 500 ETF|P|VOO|Y|40|N|VOO\n"
              "LMT|Lockheed Martin Corporation Common Stock|N|LMT|N|40|N|LMT\n"
              "File Creation Time: 1223202616:10|||||||")
    arca = master.us_listings("NYSE_ARCA", source, {}, {})
    nyse = master.us_listings("NYSE", source, {}, {})
    assert [x["ticker"] for x in nyse] == ["LMT"]
    assert [(x["ticker"], x["kind"]) for x in arca] == [("VOO", "etf")]
    assert "NYSE_ARCA" not in master.BOARDS["US"]


def test_krx_dated_file_rejects_intraday_revision_and_pins_postclose_version(monkeypatch):
    day = "2026-12-24"
    now = datetime(2026, 12, 24, 12, 30, tzinfo=UTC)
    monkeypatch.setattr(ranks, "utc_now", lambda: now)
    revision = {"sha": "a" * 40, "commit": {"committer": {"date": "2026-12-24T04:51:37Z"}}}
    calls = []
    rows = ["Code,MarketId,Amount,ISU_CD"]
    rows.extend(f"{i:06d},{'STK' if i < 501 else 'KSQ'},{10000 + i},KR{i:010d}" for i in range(1, 1001))

    def get(url, **kwargs):
        calls.append(url)
        if "api.github.com" in url:
            assert kwargs["params"]["path"].endswith(day + ".csv")
            return SimpleNamespace(json=lambda: [revision])
        assert f'/{revision["sha"]}/' in url and "master" not in url
        return SimpleNamespace(content="\n".join(rows).encode())

    monkeypatch.setattr(ranks, "get", get)
    monkeypatch.setattr(ranks, "get_krx_report", lambda day: {})
    ranks.krx_daily_amounts.cache_clear()
    try:
        snapshots, errors, sources = ranks.fetch_ranks("KRX", day)
        assert not snapshots and errors and len(calls) == 1
        assert sources["KOSPI"]["rejected"]["dated_krx_report"] == "KRX report not published after close"
        revision["commit"]["committer"]["date"] = "2026-12-24T13:00:00Z"
        assert not ranks.fetch_ranks("KRX", day)[0]
        revision["commit"]["committer"]["date"] = "2026-12-24T11:53:30Z"
        snapshots, errors, sources = ranks.fetch_ranks("KRX", day)
        assert not errors and len(snapshots["KOSDAQ"]["rows"]) == 60
        assert sources["KOSPI"]["revision"] == "a" * 40
        assert sources["KOSPI"]["published_at"].startswith("2026-12-24T11:53:30")
        assert len(calls) == 4
    finally:
        ranks.krx_daily_amounts.cache_clear()


@pytest.mark.parametrize("defect", ["good", "missing_board", "unilateral", "stale", "duplicate",
                                     "wrong_issuer", "partial", "no_type"])
def test_weekly_coverage_includes_both_archived_screens_and_the_original_instruments(defect):
    from pipeline.swing_session import price_evidence

    session = "2026-12-23"
    cutoff = datetime(2026, 12, 24, 14, 15, tzinfo=UTC)
    rows = [{"ticker": f"A{i}", "instrument_id": str(i), "reason": None} for i in range(120)]
    chosen = [dict(r) for r in rows[:30]]
    audit = {"candidates": rows, "rankings": {
        "NASDAQ": {"rows": rows[:60], "session": session}, "NYSE": {"rows": rows[60:], "session": session}}}
    if defect == "wrong_issuer":
        chosen[-1]["instrument_id"] = "new"
    elif defect == "missing_board":
        del audit["rankings"]["NYSE"]
    elif defect == "unilateral":
        audit["rankings"]["NYSE"]["rows"] = rows[:60]
    elif defect == "stale":
        audit["rankings"]["NYSE"]["session"] = "2026-12-22"
    elif defect == "duplicate":
        audit["rankings"]["NYSE"]["rows"][0] = rows[-1]
    elif defect in ("partial", "no_type"):
        for r in rows[-12:]:
            r["reason"] = "price_history_missing" if defect == "partial" else "security_type_unverified"
    else:
        for r in rows[-20:]:
            r["reason"] = "not_common_stock"
    screen = universe._screen_summary("US", session, audit, chosen)
    data = {"weekly_screen": screen, "weekly_observed_at": master.stamp(cutoff)}
    final = [dict(r, in_weekly_universe=True, eligible=True) for r in chosen]
    proof = price_evidence(data, final, ["A1"], cutoff)
    ok = defect in ("good", "partial", "no_type")
    assert proof["weekly_complete"] == ok
    assert proof["coverage_pct"] == (100 if defect == "good" else 90 if ok else 0)
    if ok:
        for r in final[:6]:
            r.update(reason="benchmark_invalid_price", eligible=False)
        assert price_evidence(data, final, ["A1"], cutoff)["coverage_pct"] == 80
        assert price_evidence(data, final, ["ABSENT"], cutoff)["weekly_complete"] is False
        assert price_evidence(data, final, [], cutoff-timedelta(seconds=1))["weekly_complete"] is False


@pytest.mark.parametrize("problem", ["single_venue", "too_few", "coverage", "overlap", "boundary"])
def test_us_partial_screen_keeps_only_watchlist_until_both_venues_qualify(monkeypatch, tmp_path, problem):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "incomplete.db")
    now = [datetime(2026, 12, 28, 13, 30, tzinfo=UTC)]
    monkeypatch.setattr(universe, "utc_now", lambda: now[0])
    boards = {b: [_issuer(f"T{i:03}", str(i+1), board=b) for i in range(60*n, 60*n+60)]
              for n, b in enumerate(("NASDAQ", "NYSE"))}
    if problem == "too_few":
        for group in boards.values():
            for item in group:
                if int(item["ticker"][1:]) >= 29:
                    item["kind"] = "etf"
    with connection.get_db() as db:
        universe.ensure_schema(db)
        master._save_master(db, "US", boards, [], master.stamp(now[0]-timedelta(minutes=1)))
    reads = []

    def fetch(market, day, missing):
        assert day == "2026-12-24"
        reads.append(missing)
        available = ["NASDAQ"] if len(reads) == 1 and problem == "single_venue" else missing
        found = {b: dict(rows=[dict(ticker=r["ticker"]) for r in boards[b]],
                         session=day, observed_at=master.stamp(now[0])) for b in available}
        if problem == "overlap":
            found["NYSE"]["rows"][0]["ticker"] = "T000"
        return found, ([] if available == missing else ["nyse_dated_turnover_missing"]), {
            b: {"source": "test" if b in found else None} for b in missing}

    monkeypatch.setattr(universe, "fetch_ranks", fetch)
    index = universe.exchange_schedule("US").loc[:"2026-12-24"].index[-64:]
    fetched = []

    def prices(market, item, *a, **kw):
        ticker = item["ticker"]
        fetched.append(ticker)
        limit = {"coverage": 107, "boundary": 108}.get(problem, 120)
        if ticker.startswith("T") and int(ticker[1:]) >= limit:
            return pd.DataFrame()
        volume = 400_000 + (int(ticker[1:]) if ticker.startswith("T") else 0)
        frame = pd.DataFrame({"Open": 99., "High": 101., "Low": 97., "Close": 100.,
                              "Volume": volume, "Amount": volume * 100, "Stock Splits": 0.}, index=index)
        frame.attrs.update(source="test", observed_at=master.stamp(now[0]), evidence_id=len(fetched))
        return frame

    monkeypatch.setattr(universe, "_frame_for", prices)
    out = universe.prepare("US", "2026-12-28", ["T000"], now=now[0])
    if problem == "boundary":
        assert out["weekly_screen"]["resolved"] == 108 and out["weekly_screen"]["complete"]
        assert sum(m["in_weekly_universe"] for m in out["members"]) == 30
        return
    assert [r["ticker"] for r in out["members"]] == ["T000"]
    assert out["members"][0]["eligible"] and not out["members"][0]["in_weekly_universe"]
    assert out["status"] == "partial" and not out["weekly_screen"]["complete"]
    if problem == "coverage":
        assert out["weekly_screen"]["resolved"] == 107 and "weekly_price_coverage_low" in out["reason"]
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_weekly_universe").fetchone()[0] == 0
    if problem == "single_venue":
        assert sorted(fetched) == ["T000", "^GSPC"]
        now[0] += timedelta(minutes=2)
        second = universe.prepare("US", "2026-12-28", ["T000"], now=now[0])
        assert reads == [["NASDAQ", "NYSE"], ["NYSE"]]
        assert second["weekly_screen"]["complete"] and second["weekly_screen"]["resolved"] == 120
        assert sum(m["in_weekly_universe"] for m in second["members"]) == 30

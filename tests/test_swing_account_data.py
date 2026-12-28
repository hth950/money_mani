"""Causal replay of archived pre-open evidence. All prices and listings are fixtures."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from market_data import swing_universe as universe
from pipeline import swing_inputs, swing_session
from scoring.swing_accounts import VERSION
from scoring.swing_ranking import rank
from tests.test_swing_board import app_for_test, demo_db
from tests.test_swing_session import DAY, E, fixture_input, prices
from web.db import connection
from web.services import decision_label_service as calendar
from web.services import swing_account_data as data
from web.services import swing_accounts as accounts
from web.services import swing_board, swing_performance, swing_store as store

DAY_ONE = "2026-12-23"


@pytest.fixture
def dbfile(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "accounts.db")
    with connection.get_db() as db:
        universe.ensure_schema(db)
        store.ensure_schema(db)
        swing_performance.ensure_schema(db)
    return connection.DB_PATH


def insert_run(db, market="KRX", day=DAY_ONE, *, version="one", fault=None):
    schedule = calendar.exchange_schedule(market)
    pos = schedule.index.get_loc(day)
    dates = schedule.index[pos-60:pos]
    cutoff = schedule["open"].iloc[pos] - timedelta(minutes=15)
    if fault == "early":
        cutoff -= timedelta(minutes=5)
    decided = cutoff + timedelta(minutes=16 if fault == "late" else 1)
    proof = dict(weekly_complete=fault != "unverified", weekly_selected=30,
                 coverage_pct=89.999 if fault == "coverage" else 100.)
    rid = db.execute("""INSERT INTO swing_runs
        (market,session_date,version,cutoff_at,decided_at,state,details_json)
        VALUES (?,?,?,?,?,?,?)""", (market, day, version, store.iso(cutoff), store.iso(decided),
            "unavailable" if fault == "unavailable" else "complete",
            store.dumps({"price_evidence": proof}))).lastrowid

    def evidence(ticker, identity, rate):
        stamp = cutoff - timedelta(seconds=2)
        levels = [100. * (1 + rate)**i for i in range(60)]
        frame = pd.DataFrame({"Open": levels, "High": levels, "Low": levels, "Close": levels,
                              "Stock Splits": 0., "Volume": 1_000_000.}, index=dates)
        if ticker == "AAA":
            if fault == "wrong_id":
                identity = "former-listing"
            if fault == "stale":
                stamp = schedule["close"].iloc[pos-1] - timedelta(seconds=1)
            if fault == "future":
                stamp = cutoff + timedelta(microseconds=1)
            if fault == "action":
                frame.loc[dates[-3], "Stock Splits"] = 2
            if fault == "missing":
                frame = frame.drop(dates[-11])
            if fault == "mismatch":
                frame["Provider Mismatch"] = True
        if fault == "short" and ticker == "^KS11":
            frame = frame.tail(59)
        blob = b"bad" if fault == "corrupt" and ticker == "AAA" else universe._encode(frame)
        eid = db.execute("""INSERT INTO swing_quote_evidence
            (market,instrument_id,ticker,start_session,end_session,observed_at,attributes,bars_zlib)
            VALUES (?,?,?,?,?,?,?,?)""", (market, identity, ticker, str(dates[0].date()),
                str(dates[-1].date()), store.iso(stamp), "{}", blob)).lastrowid
        return eid, levels[-1] / levels[-21] - 1, levels[-1]

    boards = {"KOSPI": "^KS11", "KOSDAQ": "^KQ11"} if market == "KRX" else {"NASDAQ": "^GSPC"}
    benchmarks = {b: evidence(b, "INDEX:"+b, .009 if b == "^KQ11" else .001)
                  for b in boards.values()}
    ids, members = {}, []
    for i, ticker in enumerate(("AAA", "BBB", "CCC", "DDD", "EEE")):
        board = "KOSDAQ" if market == "KRX" and i == 0 else next(iter(boards))
        benchmark = boards[board]
        identity = market + ":" + ticker
        ref, change, last = evidence(ticker, identity, .006 - i * .001)
        index_ref, idx, _ = benchmarks[benchmark]
        if fault == "ret" and i == 0:
            change += .01
        features = {"quote_evidence_id": ref, "benchmark_evidence_id": index_ref}
        ids[ticker] = db.execute("""INSERT INTO swing_members
            (run_id,ticker,instrument_id,board,benchmark,eligible,close,ret20,index_ret20,liquidity,features_json)
            VALUES (?,?,?,?,?,1,?,?,?,?,?)""",
            (rid, ticker, identity, board, benchmark, last, change, idx, 1000-i, store.dumps(features))).lastrowid
        members.append(dict(eligible=True, ticker=ticker, instrument_id=identity, ret20=change,
                            index_ret20=idx, liquidity=1000-i))
    for r in rank(market, members):
        if r.arm == "B":
            selected = not r.selected if fault == "rank" else r.selected
            db.execute("INSERT INTO swing_ranks(run_id,member_id,arm,rank,selected) VALUES (?,?,?,?,?)",
                       (rid, ids[r.ticker], r.arm, r.rank, int(selected)))
    return rid


def get_report(db, market="KRX", version="one", as_of="2026-12-24T12:00:00Z"):
    return accounts.report(db, market, version, pd.Timestamp(as_of).to_pydatetime())


def test_existing_records_reconstructed_without_write_or_future_marks(dbfile, monkeypatch):
    monkeypatch.setattr(universe, "fetch_history", lambda *a, **k: pytest.fail("new history"))
    with connection.get_db() as db:
        insert_run(db)
        insert_run(db, day=DAY)
        insert_run(db, day=DAY, version="two")
        db.execute("PRAGMA query_only=ON")
        pre = get_report(db, as_of="2026-12-22T23:45:59.999999Z")
        assert pre["recorded"] == 0
        opened = get_report(db, as_of="2026-12-23T00:01:00Z")
        assert opened["last_inputs"] == "2026-12-22"
        assert opened["last_close"] is None
        assert opened["accounts"][0]["ranked"] == ["BBB", "CCC", "DDD"]
        assert opened["accounts"][0]["net_pct"] is None
        # T+1's quote cannot mark T until T+1 has been observed.
        before = get_report(db, as_of="2026-12-23T06:32:00Z")
        assert before["recorded"] == 1 and before["accounts"][0]["pending"]["day"] == DAY_ONE
        after = get_report(db)
        assert after["recorded"] == after["reconstructed"] == 2
        assert after["latest_reason"] is None and after["eligible"] == 5
        assert after["accounts"][0]["through"] == DAY_ONE
        assert after["accounts"][0]["net_pct"] == pytest.approx(10*(1/1.0031-1))
        assert after["accounts"][0]["holdings"][0]["due"] == "2027-01-08"
        assert after["accounts"][1]["ranked"] != after["common"]["ranked"]
        assert after["accounts"][1]["pending"]["day"] == DAY
        assert after["accounts"][0]["lag_pct"] is None
        assert after["accounts"][0]["double_pct"] < after["accounts"][0]["net_pct"]
        assert get_report(db, version="two")["recorded"] == 1
        assert db.execute("SELECT count(*) FROM swing_account_signals").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM swing_account_marks").fetchone()[0] == 0


@pytest.mark.parametrize("fault,reason", [
    ("early", "clock"), ("late", "clock"), ("unavailable", "incomplete"),
    ("unverified", "universe"), ("coverage", "universe"), ("wrong_id", "evidence"),
    ("future", "evidence"), ("stale", "evidence"), ("ret", "evidence"), ("rank", "rank"),
    ("missing", "evidence"), ("action", "evidence"), ("mismatch", "evidence"), ("corrupt", "evidence")
])
def test_invalid_evidence_is_not_a_flat_return(dbfile, fault, reason):
    with connection.get_db() as db:
        insert_run(db, fault=fault)
        result = get_report(db)
        assert result["latest_reason"] == reason
        assert all(a["net_pct"] is None and a["ranked"] is None for a in result["accounts"])


def test_short_history_only_disables_index_trend_rules(dbfile):
    with connection.get_db() as db:
        insert_run(db, fault="short")
        result = get_report(db)
        assert result["latest_reason"] == "trend_history"
        base, trend, low = result["accounts"]
        assert base["ranked"] and low["ranked"]
        assert trend["ranked"] is None and result["common"]["ranked"] is None


def test_immutable_capture_is_idempotent_and_isolated_by_rules_version(dbfile, monkeypatch):
    with connection.get_db() as db:
        rid = insert_run(db, market="US")
    data.capture(rid)
    data.capture(rid)
    with connection.get_db() as db:
        for table, expected in (("swing_account_signals", 1), ("swing_account_marks", 6)):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == expected
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"DELETE FROM {table}")
        cutoff = datetime.now(timezone.utc) + timedelta(days=10)
        when = max(cutoff, datetime(2026, 12, 25, tzinfo=timezone.utc))
        monkeypatch.setattr(data, "snapshot", lambda *args: pytest.fail("should use frozen rank"))
        monkeypatch.setattr(data, "_run", lambda *args: pytest.fail("unnecessary full archive read"))
        r = get_report(db, "US", as_of=when)
        assert r["reconstructed"] == 0 and not r["common"] and r["cost_pct"] == .04
        assert all(a["ranked"] == ["AAA", "BBB", "CCC"] for a in r["accounts"])
        monkeypatch.setattr(data, "VERSION", "another-version")
        assert get_report(db, "US", as_of=when)["latest_reason"] == "version"


def test_missing_post_close_and_wrong_stock_marks_cannot_resolve_a_position(dbfile):
    with connection.get_db() as db:
        insert_run(db, market="US")
        for instrument, ticker, stamp in [
            ("US:AAA", "REUSED", "2026-12-23T22:00:00Z"),
            ("US:OTHER", "AAA", "2026-12-23T22:00:00Z"),
            ("US:BBB", "BBB", "2026-12-23T20:00:00Z"),
            ("US:CCC", "CCC", "2026-12-24T13:00:00Z"),
            ("^GSPC", "^GSPC", "2026-12-23T22:00:00Z"),
        ]:
            data._marks(db, [("US", DAY_ONE, instrument, ticker, 100, 120, stamp, "label:7:5")])
        now = pd.Timestamp("2026-12-23T22:00:00Z")
        _, prices, _, _ = data.inputs(db, "US", "one", now, calendar.exchange_schedule("US"))
        assert set(prices[DAY_ONE]) == {"^GSPC"}
        assert get_report(db, "US", as_of=now)["accounts"][0]["net_pct"] is None


def test_freeze_survives_failed_account_io(dbfile, monkeypatch):
    connection.init_db()
    cutoff = fixture_input(monkeypatch, "US", {"AAA": .1})
    called = []

    def fail(*args):
        called.append(1)
        raise RuntimeError("research write error")
    monkeypatch.setattr(data, "capture", fail)
    original = swing_session.freeze("US", DAY, clock=lambda: cutoff)
    assert original["status"] == "complete"
    assert swing_session.freeze("US", DAY, clock=lambda: cutoff)["replay"]
    assert len(called) == 1
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_runs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM swing_account_signals").fetchone()[0] == 0


def test_owner_views_are_read_only_and_never_reach_the_observation_board(dbfile, monkeypatch):
    demo_db()
    with connection.get_db() as db:
        for day in (DAY_ONE, DAY, "2026-12-28"):
            insert_run(db, day=day)
    monkeypatch.setattr(universe, "fetch_history", lambda *a, **k: pytest.fail("price request"))
    monkeypatch.setattr(swing_session.swing_news, "collect", lambda *a, **k: pytest.fail("news request"))
    monkeypatch.setattr(swing_board, "_configured_version", lambda m: "one")
    report = swing_board.validation
    now = datetime(2026, 12, 28, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(swing_board, "validation", lambda m, v: report(m, v, now=now))
    viewer = TestClient(app_for_test("viewer"))
    api = "/api/swing/validation?market=KRX"
    assert viewer.get(api).status_code == viewer.get("/validation").status_code == 403
    owner = TestClient(app_for_test("owner"))
    doc = owner.get(api).json()
    section = doc["accounts"]
    assert section["rules_version"] == VERSION and section["applied"] is False
    assert len(section["accounts"]) == 3 and section["chart"]["end"] == DAY
    assert len(section["chart"]["lines"]) == 3
    assert section == owner.get(api).json()["accounts"]
    assert "accounts" not in owner.get("/api/swing").json()
    assert "accounts" not in viewer.get("/api/swing").json()
    page = owner.get("/validation?venue=KRX&period=20")
    assert page.status_code == 200
    for snippet in ("가상 계좌 비교", "매수 잠금", "추세 복합 5일", "저변동 20일",
                    "코스피 공통 기준", "누적 순수익률", "청산 예정일", "비용 2배", "하루 늦게 진입"):
        assert snippet in page.text
    assert "/api/paper-trading/orders" not in page.text
    assert "가상 계좌 비교" not in owner.get("/signals").text
    with connection.get_db() as db:
        for table in ("swing_account_signals", "swing_account_marks", "swing_labels", "decision_events"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    monkeypatch.setattr(accounts, "report", lambda *args: 1/0)
    failed = owner.get("/validation")
    assert failed.status_code == 200 and "계좌 계산을 마치지 못했습니다" in failed.text
    assert "실험군별 성과" in failed.text


def test_incomplete_trend_history_prevents_comparison_on_different_signals(dbfile):
    with connection.get_db() as db:
        insert_run(db, fault="short")
        insert_run(db, day=DAY)
        insert_run(db, day="2026-12-28")
        r = get_report(db, as_of="2026-12-28T02:00:00Z")
        base, trend, lowvol = r["accounts"]
        assert base["through"] == trend["through"] == lowvol["through"]
        assert trend["net_pct"] is not None and trend["missing"] == 1
        assert trend["vs_base_pct"] is None
        assert not r["aligned"] and r["chart"] is None
        assert lowvol["vs_base_pct"] is not None


@pytest.mark.parametrize("bad", [
    {"orders": {"base": [["US:AAA", "AAA", "^KS11"]]}},
    {"orders": {"base": [["US:AAA", "AAA", "^GSPC"]] * 2}},
    {"orders": {"base": {"a": "b"}}}, {"orders": {"extra": []}},
])
def test_malformed_snapshots_do_not_generate_buy_lists(dbfile, bad):
    with connection.get_db() as db:
        rid = insert_run(db, market="US")
        db.execute("INSERT INTO swing_account_signals VALUES(?,?,?,?)",
                   (rid, VERSION, "2026-12-23T14:20:00Z", json.dumps(bad)))
        result = get_report(db, "US")
        assert result["latest_reason"] == "evidence"
        assert not any(a["buys"] for a in result["accounts"])


def test_freeze_through_twenty_day_refresh_without_new_requests_or_duplicate_cashflows(dbfile, monkeypatch):
    """Real freeze and label writes on a temporary DB. No subsequent daily lists are supplied."""
    connection.init_db()
    day, market = "2026-08-03", "US"
    cutoff = swing_inputs.clocks(market, day)[0]
    changes = {f"T{i:02}": .2 - i*.01 for i in range(30)}
    prep = prices(market, day, {**changes, "^GSPC": .01}, cutoff)
    prep["members"].pop()
    frames = prep.pop("bars")
    prep.update(weekly_screen={"complete": True, "expected": 120, "resolved": 120},
                weekly_observed_at=prep["observed_at"], weekly_turnover={"confirmed": True})
    refs = {}
    with connection.get_db() as db:
        for ticker, frame in frames.items():
            frame["Stock Splits"] = 0.
            identity = "INDEX:^GSPC" if ticker == "^GSPC" else "US-" + ticker
            refs[ticker] = db.execute("""INSERT INTO swing_quote_evidence
                (market,instrument_id,ticker,start_session,end_session,observed_at,attributes,bars_zlib)
                VALUES (?,?,?,?,?,?,?,?)""", (market, identity, ticker, str(frame.index[0].date()),
                    str(frame.index[-1].date()), prep["observed_at"], "{}", universe._encode(frame))).lastrowid
        for member in prep["members"]:
            ticker = member["ticker"]
            member.update(in_weekly_universe=True, quote_evidence_id=refs[ticker],
                          benchmark_evidence_id=refs["^GSPC"])
            db.execute("""INSERT INTO swing_listing_history VALUES
                (?,?,'2025-01-01T00:00:00.000000+00:00',NULL,?,?)""",
                (market, ticker, member["instrument_id"], json.dumps({"board": "NASDAQ"})))
    prep["prices"] = {t: swing_inputs.encode_bars(frames[t]) for t in changes}
    swing_inputs.save_preparation(market, day, "one", prep, cutoff - timedelta(minutes=12), cutoff)
    monkeypatch.setattr(swing_inputs, "policy", lambda m: ("one", {"watchlist": [], "model": "demo"}, E()))
    monkeypatch.setattr(swing_session.swing_news, "window", lambda *a: {"status": "missing"})
    monkeypatch.setattr(universe, "fetch_history", lambda *a, **k: pytest.fail("extra network request"))
    monkeypatch.setattr(calendar, "observation_cutoff", lambda value: value)
    result = swing_session.freeze(market, day, clock=lambda: cutoff + timedelta(seconds=5))
    assert result["status"] == "complete" and result["eligible"] == 30
    assert swing_session.freeze(market, day, clock=lambda: cutoff + timedelta(seconds=6))["replay"]
    with connection.get_db() as db:
        saved = json.loads(db.execute("SELECT snapshot FROM swing_account_signals").fetchone()[0])
        assert [a[1] for a in saved["orders"]["base"][:3]] == ["T00", "T01", "T02"]
        assert db.execute("SELECT count(*) FROM swing_account_marks").fetchone()[0] == 31
        before = [tuple(row) for row in db.execute("SELECT * FROM swing_ranks ORDER BY arm,rank")]

    schedule = calendar.exchange_schedule(market).loc[day:].iloc[:20]
    observed = schedule["close"].iloc[-1].to_pydatetime() + timedelta(minutes=2)
    calls = []

    def fetch(market, ticker, start, end, *, board):
        calls.append(ticker)
        assert start == day and end == schedule.index[-1].date().isoformat()
        return pd.DataFrame({"Open": 100, "High": 130, "Low": 95,
                             "Close": 105 if ticker == "^GSPC" else 120,
                             "Stock Splits": 0., "Volume": 1_000_000}, index=schedule.index)

    assert swing_performance.refresh(as_of=observed, fetch=fetch)["inserted"] == 90
    assert swing_performance.refresh(as_of=observed, fetch=fetch)["inserted"] == 0
    assert sorted(calls) == sorted(frames)
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_account_signals").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM swing_account_marks").fetchone()[0] == 31*21
        assert db.execute("SELECT count(*) FROM decision_events").fetchone()[0] == 0
        assert [tuple(row) for row in db.execute("SELECT * FROM swing_ranks ORDER BY arm,rank")] == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        early = get_report(db, market, as_of=observed - timedelta(seconds=1))
        assert early["accounts"][0]["net_pct"] is None
        after = get_report(db, market, as_of=observed)
        assert after["paired"]["days"] == 1 and after["paired"]["trades"] == 3
        for a, fraction in zip(after["accounts"], (.1, .05, 1.), strict=True):
            assert a["closed"] == a["buys"] == 3 and a["entries"] == 1
            assert a["pending"] is None and a["holdings"] == []
            assert a["net_pct"] == pytest.approx(fraction * 100 * (1.2/1.0004 - 1))
            assert a["index_pct"] == pytest.approx(fraction * 100 * (1.05/1.0004 - 1))
        assert after == get_report(db, market, as_of=observed)


def test_old_policy_replay_is_bounded_even_when_new_policy_keeps_collecting(dbfile):
    schedule = calendar.exchange_schedule("US")
    dates = schedule.loc[DAY_ONE:].index.strftime("%Y-%m-%d").tolist()
    now = pd.Timestamp("2027-09-01T20:15:00Z")
    with connection.get_db() as db:
        insert_run(db, "US")
        insert_run(db, "US", day=dates[1], version="subsequent")
        data._marks(db, [("US", day, "US:AAA", "AAA", 100., 120., now.isoformat(), "fixture")
                         for day in (dates[20], dates[21], dates[70])])
        observations, marks, _, _ = data.inputs(db, "US", "one", now, schedule)
        assert list(observations) == [DAY_ONE]
        assert list(marks) == [dates[20]]
        assert get_report(db, "US", as_of=now)["last_close"] == dates[20]

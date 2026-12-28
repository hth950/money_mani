"""Forward outcomes use exact exchange sessions, frozen labels and complete local price paths."""

import json
import sqlite3

import pandas as pd
import pytest

from market_data.swing_master import ensure_master_schema
from web.db import connection
from web.services import decision_label_service as calendar
from web.services import swing_labels as labels
from web.services import swing_performance as performance
from web.services import swing_store


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "swing.sqlite"
    monkeypatch.setattr(connection, "DB_PATH", path)
    with connection.get_db() as db:
        ensure_master_schema(db)
        swing_store.ensure_schema(db)
        performance.ensure_schema(db)
    return path


def add_run(db, market, session, cutoff, decided, *, version="one", state="complete", details=None):
    if details is None:
        # Outcomes tests assume the independent universe check succeeded.
        details = {"price_evidence": {"weekly_complete": True, "coverage_pct": 100}}
    return db.execute("""
        INSERT INTO swing_runs(market,session_date,version,cutoff_at,decided_at,state,details_json)
        VALUES (?,?,?,?,?,?,?)
    """, (market, session, version, cutoff, decided, state, json.dumps(details))).lastrowid


def member(db, rid, ticker, board, bench, *, eligible=1, news=None):
    market = db.execute("SELECT market FROM swing_runs WHERE id=?", (rid,)).fetchone()[0]
    db.execute("""INSERT OR IGNORE INTO swing_listing_history
        VALUES(?,?,'2020-01-01T00:00:00.000000+00:00',NULL,?,?)""",
        (market, ticker, ticker, json.dumps({"board": board, "instrument_id": ticker})))
    return db.execute("""
        INSERT INTO swing_members(run_id,ticker,instrument_id,board,benchmark,eligible,news)
        VALUES (?,?,?,?,?,?,?)
    """, (rid, ticker, ticker, board, bench, eligible, news)).lastrowid


def bars(market, start, end, change):
    dates = calendar.exchange_schedule(market).loc[start:end].index
    return pd.DataFrame({"Open": 100, "High": 130, "Low": 85, "Close": 100 + change,
                         "Volume": 100, "Stock Splits": 0}, index=dates)


def test_clocks_strict_date_indices_cost_and_freeze(database):
    # July 17 is a KRX holiday. A decision at the July 20 open must use July 21.
    with connection.get_db() as db:
        rid = add_run(db, "KRX", "2026-07-16", "2026-07-19T23:55:00Z", "2026-07-20T00:00:00Z")
        member(db, rid, "AAA", "KOSPI", "^KS11")
        member(db, rid, "BBB", "KOSDAQ", "^KQ11")
        member(db, rid, "ZZZ", "KOSPI", "^KS11", eligible=0)
    calls = []

    def fetch(market, ticker, start, end, *, board):
        calls.append((ticker, start, end, board))
        return bars(market, start, end, {"AAA": 10, "BBB": 20, "^KS11": 2, "^KQ11": 5}[ticker])

    assert performance.refresh(as_of="2026-07-27T06:29:59Z", fetch=fetch)["inserted"] == 0
    assert calls == []
    assert performance.refresh(as_of="2026-07-27T06:30:00Z", fetch=fetch)["inserted"] == 2
    assert len(calls) == 4
    assert all(c[1:3] == ("2026-07-21", "2026-07-27") for c in calls)
    with connection.get_db() as db:
        rows = list(db.execute("SELECT * FROM swing_labels ORDER BY member_id"))
        assert [r["benchmark"] for r in rows] == ["^KS11", "^KQ11"]
        assert [r["net_pct"] for r in rows] == pytest.approx([9.69, 19.69])
        assert [r["double_cost_net_pct"] for r in rows] == pytest.approx([9.38, 19.38])
        assert [r["index_pct"] for r in rows] == pytest.approx([2, 5])
        marks = list(db.execute("SELECT * FROM swing_account_marks ORDER BY session_date,ticker"))
        assert len(marks) == 20  # 5 dates × 2 verified securities and their two benchmarks
        assert {r["ticker"] for r in marks} == {"AAA", "BBB", "^KS11", "^KQ11"}
        assert marks[0]["session_date"] == "2026-07-21" and marks[-1]["session_date"] == "2026-07-27"
        assert all(r["source"].startswith("label:") and r["opening"] == 100 for r in marks)
        for command in ("DELETE FROM swing_labels", "UPDATE swing_labels SET net_pct=999"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(command)
    assert performance.refresh(as_of="2026-07-28T07:00:00Z", fetch=fetch)["inserted"] == 0
    assert len(calls) == 4


@pytest.mark.parametrize("fault,reason", [
    ("duplicate", "duplicate_session"), ("gap", "missing_session"),
    ("halt", "nontrading_session"), ("ohlc", "inconsistent_ohlc"),
    ("nan", "invalid_bar"), ("split", "split_or_unknown_action"),
    ("absent action history", "split_history_unavailable"),
    ("unresolved action", "corporate_action"),
    ("stale", "halt_stale_or_provider_mismatch"), ("jump", "unverified_price_discontinuity"),
])
def test_no_substitute_for_bad_middle_bar(fault, reason):
    frame = bars("US", "2025-06-02", "2025-06-06", 1)
    mid = frame.index[2]
    plan = labels.Plan(tuple(s.date().isoformat() for s in frame.index), "", "")
    if fault == "duplicate":
        frame = pd.concat([frame, frame.loc[[mid]]])
    elif fault == "gap":
        frame = frame.drop(mid)
    elif fault == "halt":
        frame.loc[mid, "Volume"] = 0
    elif fault == "ohlc":
        frame.loc[mid, "High"] = 99
    elif fault == "nan":
        frame.loc[mid, "Volume"] = float("nan")
    elif fault == "split":
        frame.loc[mid, "Stock Splits"] = 2.0
    elif fault == "absent action history":
        frame = frame.drop(columns="Stock Splits")
    elif fault == "unresolved action":
        frame["Corporate Action"] = False
        frame.loc[mid, "Corporate Action"] = True
    elif fault == "stale":
        frame["Stale"] = False
        frame.loc[mid, "Stale"] = True
    elif fault == "jump":
        frame.loc[mid, ["Open", "High", "Low", "Close"]] = [310, 330, 300, 310]
    assert labels.History(frame).prices(plan) == (None, reason)


def test_live_labels_and_failures_are_not_visible_before_the_response(database, monkeypatch):
    from datetime import datetime, timedelta
    from market_data import swing_universe

    with connection.get_db() as db:
        rid = add_run(db, "US", "2026-07-20", "2026-07-20T13:15Z", "2026-07-20T13:15Z")
        member(db, rid, "AAA", "NASDAQ", "^GSPC")
        member(db, rid, "BBB", "NASDAQ", "^GSPC")
    at = datetime.fromisoformat("2026-08-28T20:45Z")
    arrivals = {}

    def fetch(market, ticker, start, end, *, board):
        frame = bars(market, start, end, 1) if ticker != "BBB" else pd.DataFrame()
        arrivals[ticker] = at + timedelta(seconds=len(arrivals) + 1)
        return frame

    monkeypatch.setattr(swing_universe, "fetch_history", fetch)
    monkeypatch.setattr(calendar, "observation_cutoff", lambda value=None: value or max(arrivals.values(), default=at))
    result = performance.refresh(as_of=at)
    assert result["inserted"] == result["unavailable"] == 3
    with connection.get_db() as db:
        for table, ticker in (("swing_labels", "AAA"), ("swing_label_failures", "BBB")):
            observed = [datetime.fromisoformat(r[0]) for r in db.execute(f"SELECT observed_at FROM {table}")]
            assert min(observed) >= max(arrivals[ticker], arrivals["^GSPC"]) > at


def test_us_holiday_retry_missing_index_no_future_or_version_leak(database):
    with connection.get_db() as db:
        for day, version, decision in [("2025-11-26", "one", "2025-11-26T21:00:00Z"),
                                       ("2025-11-28", "two", "2025-11-28T18:00:00Z")]:
            rid = add_run(db, "US", day, decision, decision, version=version)
            mid = member(db, rid, "T", "NASDAQ", "^GSPC")
            db.execute("INSERT INTO swing_ranks VALUES(?,?,'B',1,1,1)", (rid, mid))
    broken = True
    calls = []

    def fetch(market, ticker, start, end, *, board):
        calls.append(ticker)
        frame = bars(market, start, end, 2 if ticker == "T" else 1)
        if broken and ticker.startswith("^"):
            frame = frame.iloc[1:]
        return frame

    cutoff = "2025-12-04T21:00:00Z"
    assert performance.refresh(as_of=cutoff, fetch=fetch)["reasons"] == {"benchmark_missing_session": 1}
    assert performance.refresh(as_of=cutoff, fetch=fetch)["inserted"] == 0
    assert len(calls) == 2
    broken = False
    assert performance.refresh(as_of="2025-12-05T22:00:00Z", fetch=fetch)["inserted"] == 2
    assert len(calls) == 4  # both runs/versions share one fetch per instrument
    with connection.get_db() as db:
        old = performance.report(db, "US", "one", as_of=cutoff)
        assert old["horizons"]["5"]["B"]["valid_days"] == 0
        new = performance.report(db, "US", "two", as_of="2025-12-05T22:00:00Z")
        assert new["window"]["start"] == "2025-11-28"
        stats = new["horizons"]["5"]["B"]
        assert stats["avg_net_pct"] == pytest.approx(1.96)
        assert stats["avg_index_spread_pct"] == pytest.approx(.96)
        assert stats["avg_double_cost_net_pct"] == pytest.approx(1.92)
        assert new["gates"]["B"]["status"] == "collecting"
        assert db.execute("SELECT MIN(entry_date) FROM swing_labels").fetchone()[0] == "2025-11-28"
        json.dumps(new, allow_nan=False)


@pytest.mark.parametrize("new_id,exchange,gap,expected", [
    ("gold-v2", "NYSE", False, 0), ("GOLD", "NASDAQ", False, 0),
    ("GOLD", "NYSE", True, 0), ("GOLD", "NYSE", False, 1),
])
def test_listing_reuse_gap_or_board_change_cannot_cross_label(new_id, exchange, gap, expected, database):
    with connection.get_db() as db:
        rid = add_run(db, "US", "2025-06-02", "2025-06-02T13:15Z", "2025-06-02T13:16Z")
        member(db, rid, "GOLD", "NYSE", "^GSPC")
        db.execute("UPDATE swing_listing_history SET valid_to='2025-06-03T10:00:00.000000+00:00'")
        db.execute("""INSERT INTO swing_listing_history VALUES ('US','GOLD',?,NULL,?,?)""",
                   ("2025-06-0" + ("4" if gap else "3") + "T10:00:00.000000+00:00", new_id,
                    json.dumps({"board": exchange, "instrument_id": new_id})))
    def fetch(market, ticker, start, end, **kw):
        assert expected
        return bars(market, start, end, 1)
    result = performance.refresh(as_of="2025-06-06T21:01Z", fetch=fetch)
    assert result["inserted"] == expected
    assert result["reasons"] == ({} if expected else {"unverified_issuer_history": 1})


@pytest.mark.parametrize("failing_stage", ["label_marks", "save_label_marks"])
def test_research_failures_never_roll_back_labels(database, monkeypatch, failing_stage):
    from web.services import swing_account_data

    with connection.get_db() as db:
        rid = add_run(db, "US", "2026-07-20", "2026-07-20T13:15:00Z", "2026-07-20T13:15:01Z")
        member(db, rid, "AAA", "NASDAQ", "^GSPC")

    def raise_error(*args):
        raise RuntimeError("research failure")

    monkeypatch.setattr(swing_account_data, failing_stage, raise_error)
    calls = []

    def fetch(market, ticker, start, end, *, board):
        calls.append(ticker)
        return bars(market, start, end, 5)

    result = performance.refresh(as_of="2026-07-24T21:00:00Z", fetch=fetch)
    assert result["inserted"] == 1 and result["unavailable"] == 0
    assert sorted(calls) == ["AAA", "^GSPC"]
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM swing_labels").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM swing_account_marks").fetchone()[0] == 0

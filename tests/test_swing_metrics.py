"""Equal-weight portfolios, never-imputed missing days, and a single immutable adjudication."""

import json
import sqlite3

import pandas as pd
import pytest

from tests.test_swing_performance import add_run, bars, database, member
from web.db import connection
from web.services import decision_label_service as calendar
from web.services import swing_labels as labels
from web.services import swing_metrics as metrics
from web.services import swing_performance as performance


def _insert_label(db, mid, schedule, i, horizon, net, benchmark="^GSPC"):
    start, end = i + 1, i + horizon
    db.execute("""
        INSERT INTO swing_labels VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (mid, horizon, labels.VERSION, schedule.index[start].date().isoformat(),
          schedule.index[end].date().isoformat(), schedule["open"].iloc[start].isoformat(),
          schedule["close"].iloc[end].isoformat(), benchmark, 100, 100 + net + .04,
          100, 101, net, net - .04, 1.0, schedule["close"].iloc[end].isoformat()))


def test_unobserved_run_unavailable_cash_and_partial_baseline(database):
    schedule = calendar.exchange_schedule("US").loc["2025-02-03":]
    with connection.get_db() as db:
        for i, state in [(0, "complete"), (2, "complete"), (3, "unavailable"), (4, "complete")]:
            stamp = schedule["close"].iloc[i].isoformat()
            rid = add_run(db, "US", schedule.index[i].date().isoformat(), stamp, stamp, state=state)
            if state == "unavailable":
                continue
            for j in range(3):
                mid = member(db, rid, str(j), "NASDAQ", "^GSPC")
                if i != 2 and not (i == 4 and j == 2):
                    _insert_label(db, mid, schedule, i, 5, [3, -3, 6][j])
                if i != 2 and (i == 0 or j == 0):
                    db.execute("INSERT INTO swing_ranks VALUES(?,?,'B',1,?,1)", (rid, mid, j + 1))
        result = performance.report(db, "US", "one", as_of=schedule["close"].iloc[9])
    stats = result["horizons"]["5"]["B"]
    assert stats["planned_days"] == 6
    assert stats["valid_days"] == 3
    assert stats["picked_days"] == 2
    assert stats["cash_days"] == 1
    assert stats["missing_days"] == 3
    assert stats["avg_net_pct"] == pytest.approx((2 + 0 + 3) / 3)
    assert stats["avg_index_spread_pct"] == pytest.approx((1 + 2) / 2)
    assert stats["coverage_pct"] == 50.0
    # Day 2 lacks index and baseline. The last day lacks one baseline member.
    assert stats["vs_basket"]["days"] == 1
    assert stats["vs_basket"]["mean_pct"] == 0
    assert stats["turnover_pct"] is None  # adjacent holdings unavailable on both sides of each gap
    assert result["horizons"]["5"]["A"]["valid_days"] == 1
    assert result["gates"]["B"]["status"] == "collecting"
    assert result["gates"]["A"]["status"] == "reference"


def test_date_blocks_preserve_gaps_and_ci_reproducible():
    deltas = [None] * 5 + [-1] * 20 + [None] * 2 + [3] * 33
    stats = metrics._comparison(deltas, 10)
    assert stats == metrics._comparison(deltas, 10)
    assert stats["days"] == 53
    assert stats["ci_low_pct"] < stats["mean_pct"] < stats["ci_high_pct"]
    assert metrics._comparison([2] * 19, 10)["ci_low_pct"] is None
    assert metrics._comparison([2] * 20, 10)["ci_low_pct"] == 2


def test_leave_one_symbol_out_replaces_removed_pick():
    # All picks come from the frozen full ranking. Replacing A with D reveals a fragile edge.
    day = metrics.Day("day", 1, True)
    day.eligible = [0, 1, 2, 3, 4]
    day.symbols = dict(enumerate("ABCDE"))
    day.ranks["B"] = day.eligible
    day.selected["B"] = [0, 1, 2]
    day.outcomes[10] = {idx: (ret, ret, 0) for idx, ret in enumerate([14, 1, 1, -13, -20])}
    stats = metrics._summarize([day], [metrics.Basket.from_day(day, 10)], 10, "B", True)
    assert stats["avg_net_pct"] > 0
    assert stats["leave_one_out"]["failed"] == ["A"]
    assert stats["leave_one_out"]["worst_mean_pct"]["net"] == pytest.approx(-11 / 3)


def test_gate_frozen_only_after_last_twentieth_close_and_keeps_axis_failure(database):
    schedule = calendar.exchange_schedule("US").loc["2025-01-02":]
    ticks = ["P1", "P2", "P3", "P4", "N1", "N2", "N3", "N4", "L1", "L2", "L3", "L4"]
    returns = [4, 4, 4, 4, 9, 9, 9, 9, -18, -18, -18, -18]
    with connection.get_db() as db:
        # Include a 61st, extremely poor day to catch accidental rolling adjudication.
        for i in range(61):
            stamp = schedule["close"].iloc[i].isoformat()
            rid = add_run(db, "US", schedule.index[i].date().isoformat(), stamp, stamp)
            ids = []
            for number, ticker in enumerate(ticks):
                mid = member(db, rid, ticker, "NASDAQ", "^GSPC", news=0 if number < 6 else None)
                ids.append(mid)
                for horizon in labels.HORIZONS:
                    _insert_label(db, mid, schedule, i, horizon, returns[number] if i < 60 else -90)
            for arm, order in [("B", [0, 1, 2, 3]), ("D", [4, 5, 6, 7])]:
                for rank, index in enumerate(order, start=1):
                    db.execute("INSERT INTO swing_ranks VALUES(?,?,?,?,?,?)",
                               (rid, ids[index], arm, 10 - rank, rank, int(rank <= 3)))
    def no_fetch(*args, **kwargs):
        pytest.fail("Already labelled data should never be fetched")
    maturity = schedule["close"].iloc[79]
    before = maturity - pd.Timedelta(seconds=1)
    assert performance.refresh(as_of=before, fetch=no_fetch)["adjudicated"] == 0
    with connection.get_db() as db:
        assert performance.report(db, "US", "one", as_of=before)["window"]["mode"] == "rolling"
        assert performance.report(db, "US", "one", as_of=maturity)["gates"]["D"]["status"] == "awaiting_review"
        assert db.execute("SELECT COUNT(*) FROM swing_adjudications").fetchone()[0] == 0
    assert performance.refresh(as_of=maturity, fetch=no_fetch)["adjudicated"] == 1
    assert performance.refresh(as_of=maturity, fetch=no_fetch)["adjudicated"] == 0
    with connection.get_db() as db:
        first = performance.report(db, "US", "one", as_of=maturity)
        assert first["window"]["mode"] == "fixed"
        assert first["gates"]["B"]["status"] == "pass"
        assert first["gates"]["D"]["status"] == "fail"
        assert first["gates"]["D"]["checks"]["price_ci_lower_positive"]
        assert not first["gates"]["D"]["checks"]["axis_coverage_90pct"]
        assert first["gates"]["A"]["status"] == first["gates"]["E"]["status"] == "reference"
        assert first["axis_coverage_pct"] == 50.0
        assert first["horizons"]["10"]["B"]["avg_net_pct"] == 4.0
        assert first["gate_evidence"]["arms"]["B"]["nonoverlap"][0]["valid_days"] == 6
        assert first["horizons"]["10"]["D"]["turnover_pct"] == 0
        assert first["horizons"]["10"]["D"]["concentration_pct"] == pytest.approx(100 / 3)
        assert first["horizons"]["10"]["D"]["distinct_tickers"] == 3
        # Later sessions cannot shift the fixed window or change the adjudication.
        later = performance.report(db, "US", "one", as_of=schedule["close"].iloc[90])
        assert later["axis_coverage_pct"] == 50
        assert later["gate_evidence"]["axis_coverage_pct"] == 50
        assert later["gates"] == first["gates"]
        assert later["gate_as_of"] == maturity.isoformat()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE swing_adjudications SET gates_json='{}'")
        json.dumps(later, allow_nan=False)


@pytest.mark.parametrize("timing", ["in_time", "after_deadline", "crossing_deadline"])
def test_only_a_repair_inside_fixed_grace_can_change_gate(database, timing):
    schedule = calendar.exchange_schedule("US").loc["2025-01-02":]
    with connection.get_db() as db:
        for i in range(60):
            stamp = schedule["close"].iloc[i].isoformat()
            rid = add_run(db, "US", schedule.index[i].date().isoformat(), stamp, stamp)
            for j in range(6):
                mid = member(db, rid, f"P{j}", "NASDAQ", "^GSPC")
                if j < 4:
                    db.execute("INSERT INTO swing_ranks VALUES(?,?,'B',1,?,?)",
                               (rid, mid, j + 1, int(j < 3)))
                for h in labels.HORIZONS:
                    if i < 7 and j == 0 and h == 10:
                        continue
                    _insert_label(db, mid, schedule, i, h, 4 if j < 4 else -8)
    maturity = schedule["close"].iloc[79]
    def broken(*args, **kwargs):
        return pd.DataFrame()
    assert performance.refresh(as_of=maturity, fetch=broken)["adjudicated"] == 0
    with connection.get_db() as db:
        pending = performance.report(db, "US", "one", as_of=maturity)
        assert pending["gates"]["B"]["status"] == "awaiting_review"
        assert pending["horizons"]["10"]["B"]["valid_days"] == 53
        assert pending["label_failures"] == {"missing_history": 7}
    deadline = schedule["close"].iloc[81] + pd.Timedelta(hours=4)
    if timing == "after_deadline":
        assert performance.refresh(as_of=deadline, fetch=broken)["adjudicated"] == 1
        with connection.get_db() as db:
            frozen = performance.report(db, "US", "one", as_of=deadline)
            assert frozen["gates"]["B"]["status"] == "fail"
    def recovered(market, ticker, start, end, *, board):
        return bars(market, start, end, 1 if ticker.startswith("^") else 4.04)
    later = schedule["close"].iloc[82 if timing == "after_deadline" else 80]
    if timing == "crossing_deadline":
        later = deadline + pd.Timedelta(seconds=2)
        repair = performance.refresh(as_of=deadline - pd.Timedelta(seconds=1),
                                     fetch=recovered, clock=lambda: later)
        with connection.get_db() as db:
            before = performance.report(db, "US", "one", as_of=deadline)
            assert not before["gate_as_of"] and before["horizons"]["10"]["B"]["valid_days"] == 53
    else:
        repair = performance.refresh(as_of=later, fetch=recovered)
    assert repair["inserted"] == 7 and repair["adjudicated"] == int(timing != "after_deadline")
    with connection.get_db() as db:
        updated = performance.report(db, "US", "one", as_of=later)
        assert updated["horizons"]["10"]["B"]["valid_days"] == 60
        assert updated["gate_evidence"]["arms"]["B"]["valid_days"] == (60 if timing == "in_time" else 53)
        assert updated["label_failures"] == {}
        if timing == "after_deadline":
            assert updated["gates"]["B"] == frozen["gates"]["B"]
        elif timing == "crossing_deadline":
            assert updated["gates"]["B"]["status"] == "fail"
            assert updated["gate_evidence"]["evidence_at"] == deadline.isoformat()
            assert updated["gate_as_of"] == later.isoformat()
        else:
            assert updated["gates"]["B"]["status"] == "pass"


def test_cash_day_is_still_compared_to_actual_equal_weight_and_index():
    day = metrics.Day("day", 0, True, symbols={1: "A"}, eligible=[1])
    day.outcomes[10] = {1: (5, 4.96, 2)}
    stats = metrics._summarize([day], [metrics.Basket.from_day(day, 10)], 10, "B", False)
    assert stats["avg_net_pct"] == 0 and stats["cash_days"] == 1
    assert stats["vs_basket"]["mean_pct"] == -5 and stats["avg_index_spread_pct"] == -2


def test_comparator_outage_is_missing_not_uninvested_cash(database):
    with connection.get_db() as db:
        rid = add_run(db, "US", "2025-06-02", "2025-06-02T13:15Z", "2025-06-02T13:16Z")
        member(db, rid, "GOLD", "NYSE", "^GSPC")
        report = performance.report(db, "US", "one", as_of="2025-06-06T21:01Z")
        arms = report["horizons"]["5"]
        assert arms["B"]["cash_days"] == 1 and arms["E"]["cash_days"] == 0
        assert arms["E"]["missing_days"] == 1


def test_reused_ticker_counts_as_new_security_but_verified_rename_does_not(database):
    schedule = calendar.exchange_schedule("US").loc["2025-02-03":]
    dates = schedule.index[:3].strftime("%Y-%m-%d").tolist()
    with connection.get_db() as db:
        for i, (ticker, stable_id) in enumerate([("GOLD", "old"), ("GOLD", "new"), ("RENAMED", "new")]):
            stamp = schedule["close"].iloc[i].isoformat()
            rid = add_run(db, "US", dates[i], stamp, stamp)
            mid = db.execute("""INSERT INTO swing_members(run_id,ticker,instrument_id,board,benchmark,eligible)
                VALUES(?,?,?,'NYSE','^GSPC',1)""", (rid, ticker, stable_id)).lastrowid
            db.execute("INSERT INTO swing_ranks VALUES(?,?,'B',10,1,1)", (rid, mid))
            _insert_label(db, mid, schedule, i, 10, 2)
            other = member(db, rid, "ALWAYS", "NYSE", "^GSPC")
            _insert_label(db, other, schedule, i, 10, 1)
        days = metrics._read_days(db, "US", "one", schedule, dates, schedule["close"].iloc[15])
    baskets = [metrics.Basket.from_day(day, 10) for day in days]
    result = metrics._summarize(days, baskets, 10, "B", True)
    assert result["distinct_tickers"] == 2
    assert result["concentration_pct"] == pytest.approx(200 / 3)
    assert result["turnover_pct"] == 50
    assert result["most_selected_ticker"] == f"GOLD → RENAMED ({dates[1]})"
    exclusions = result["leave_one_out"]
    assert exclusions["tested"] == 3 and len(exclusions["rows"]) == 3
    assert {r["ticker"] for r in exclusions["rows"]} == {
        "ALWAYS", f"GOLD ({dates[0]})", f"GOLD → RENAMED ({dates[1]})"}
    assert all(r["days"]["basket"] == 3 for r in exclusions["rows"])
    assert all("net" in r["mean_pct"] for r in exclusions["rows"])


@pytest.mark.parametrize("lost,pct,passes", [(0, 89.9, False), (0, 90, True), (6, 100, True), (7, 100, False),
                                             (60, 100, False)])
def test_weekly_screen_loss_cannot_masquerade_as_complete_outcomes(database, lost, pct, passes):
    """All six survivors have attractive 10-day labels even on a screen outage."""
    schedule = calendar.exchange_schedule("US").loc["2025-01-02":]
    with connection.get_db() as db:
        for i in range(60):
            stamp = schedule["close"].iloc[i].isoformat()
            details = {"price_evidence": {"weekly_complete": i >= lost, "coverage_pct": pct}}
            rid = add_run(db, "US", schedule.index[i].date().isoformat(), stamp, stamp, details=details)
            for n in range(6):
                mid = member(db, rid, f"P{n}", "NASDAQ", "^GSPC", news=0)
                _insert_label(db, mid, schedule, i, 10, 4 if n < 4 else -9)
                if n < 4:
                    db.execute("INSERT INTO swing_ranks VALUES(?,?,'B',?,?,?)", (rid, mid, 10-n, n+1, int(n<3)))
        r = metrics.build_report(db, "US", "one", schedule["close"].iloc[79], adjudicating=True)
        assert (r["gates"]["B"]["status"] == "pass") == passes
        assert r["gates"]["B"]["checks"]["price_coverage_90pct"] == passes
        assert r["price_coverage_pct"] == pytest.approx(pct * (60-lost) / 60)
        assert r["horizons"]["10"]["B"]["missing_days"] == lost
        assert r["horizons"]["10"]["B"]["cash_days"] == 0
        assert r["horizons"]["10"]["A"]["valid_days"] == 60-lost
        assert db.execute("SELECT COUNT(*) FROM swing_labels").fetchone()[0] == 360

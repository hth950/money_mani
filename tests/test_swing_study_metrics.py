"""Frozen additional evidence must never alter a live label, gate or selection."""
from datetime import timedelta

import pytest

from scoring import swing_study as study
from tests.test_swing_metrics import _insert_label
from tests.test_swing_performance import add_run, database, member
from web.db import connection
from web.services import decision_label_service as calendar, swing_study as research
from web.services import swing_metrics, swing_performance
from web.services.swing_labels import HORIZONS


def run(db, schedule, i, *, order=None, weekly=True, skip=None, tag=study.VERSION,
        missing=False, late=False, after_deadline=False):
    day = str(schedule.index[i].date())
    stamp = schedule["open"].iloc[i] - timedelta(minutes=15)
    order = order if order is not None else list("FEDCBA")
    checks = dict(expected=6, covered=6, state="ready")
    trials = {"eps": {**checks, "order": order}, "curve": {**checks, "order": []},
              "finra": {**checks, "order": list("ABCDEF")}}
    header = {
        "market": "US", "session": day, "version": tag, "trials": trials, "shared": {},
        "coverage": {k: {} for k in study.PER_MEMBER["US"]},
        "checkpoint_at": (stamp + timedelta(minutes=1 if late else -2)).isoformat(),
    }
    details = {"price_evidence": {"weekly_complete": weekly, "coverage_pct": 100}}
    if not missing:
        details["study"] = header
    rid = add_run(db, "US", day, stamp.isoformat(), stamp.isoformat(), details=details)
    for j, ticker in enumerate("ABCDEF"):
        mid = member(db, rid, ticker, "NASDAQ", "^GSPC")
        db.execute("INSERT INTO swing_ranks VALUES(?,?,'B',1,?,?)", (rid, mid, j + 1, j < 3))
        if ticker == skip:
            continue
        for horizon in HORIZONS:
            # One issuer whose result was first observed outside the repair deadline.
            if after_deadline and ticker == "F":
                db.execute("""INSERT INTO swing_labels VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (mid, horizon, swing_metrics.labels.VERSION, day, str(schedule.index[i+horizon-1].date()),
                     schedule["open"].iloc[i].isoformat(), schedule["close"].iloc[i+horizon-1].isoformat(),
                     "^GSPC", 100, 104.04, 100, 101, 4., 3.96, 1., schedule["close"].iloc[95].isoformat()))
            else:
                _insert_label(db, mid, schedule, i - 1, horizon, 4. if j >= 3 else 0.)


def test_only_mature_entries_and_real_prices_count(database):
    schedule = calendar.exchange_schedule("US").loc["2025-02-03":]
    with connection.get_db() as db:
        run(db, schedule, 1, tag="old")
        run(db, schedule, 2)
        run(db, schedule, 3, missing=True)
        run(db, schedule, 4, weekly=False)
        run(db, schedule, 5, skip="F")
        run(db, schedule, 6, late=True)
        run(db, schedule, 7, skip="A")
        run(db, schedule, 8, order=list("AAAAAA"))
        run(db, schedule, 10)
        assert research.report(db, "US", "one", schedule["close"].iloc[1])["latest"] is None
        assert research.report(db, "US", "other", schedule["close"].iloc[11])["latest"] is None
        before = research.report(db, "US", "one", schedule["close"].iloc[6] - timedelta(seconds=1))
        assert before["experiments"]["eps"]["horizons"]["5"]["planned_days"] == 0
        result = research.report(db, "US", "one", schedule["close"].iloc[14])
    assert result["window"]["start"] == str(schedule.index[2].date())
    assert result["window"]["observations"] == 6
    assert not result["window"]["mature"] and not result["applied"]
    eps = result["experiments"]["eps"]
    five = eps["horizons"]["5"]
    assert five["planned_days"] == 9 and five["valid_days"] == 3 and five["missing_days"] == 6
    assert five["cash_days"] == 0 and five["changed_days"] == 2
    assert five["vs_price"]["mean_pct"] == 4 and five["vs_price"]["days"] == 2
    assert five["double_vs_price_pct"] == pytest.approx(4)
    assert eps["horizons"]["20"]["vs_price"]["days"] == 0
    assert eps["gate"]["status"] == "collecting"
    assert result["experiments"]["curve"]["horizons"]["5"]["cash_days"] == 5
    assert result["experiments"]["sec"]["horizons"]["5"]["cash_days"] == 0


@pytest.mark.parametrize("order", [
    None, [1], ["C", "A", "A"], ["A", "B", "unknown"], ["A", "B"], [], "ABC",
])
def test_bad_order_or_unverified_cash_cannot_generate_a_result(order):
    day = swing_metrics.Day("2025-01-07", 0, True, {1: "A", 2: "B", 3: "C"}, [1, 2, 3])
    day.ranks["B"] = day.selected["B"] = day.eligible
    trial = dict(state="ready", expected=3, covered=3, order=order)
    assert not research._project(day, trial, "eps").complete
    assert day.picks("B") == [1, 2, 3]


def test_fixed_sixty_session_review_keeps_newer_runs_and_late_repairs_out(database):
    schedule = calendar.exchange_schedule("US").loc["2025-02-03":]
    with connection.get_db() as db:
        for i in range(1, 62):
            run(db, schedule, i, after_deadline=i == 1)
        as_of = schedule["close"].iloc[101]
        initial = swing_performance.report(db, "US", "one", as_of=as_of)
        interim = research.report(db, "US", "one", schedule["close"].iloc[81])
        assert not interim["window"]["mature"]
        start_changes = db.total_changes
        report = research.report(db, "US", "one", as_of)
        assert db.total_changes == start_changes
        assert not db.execute("SELECT count(*) FROM swing_adjudications").fetchone()[0]
        assert initial == swing_performance.report(db, "US", "one", as_of=as_of)
    assert report["latest"]["session"] == str(schedule.index[61].date())
    assert report["window"]["end"] == str(schedule.index[60].date())
    assert report["window"]["mature"] and not report["applied"]
    experiment = report["experiments"]["eps"]
    assert experiment["gate"]["status"] == "review"
    assert all(experiment["gate"]["checks"].values())
    assert report["experiments"]["finra"]["gate"]["status"] == "fail"
    for h in ("5", "10", "20"):
        stats = experiment["horizons"][h]
        assert stats["vs_price"]["ci_low_pct"] == 4 and stats["vs_price"]["ci_high_pct"] == 4
        assert stats["planned_days"] == 60 and stats["valid_days"] == 59
        assert stats["vs_price"]["days"] == 59 and stats["changed_days"] == 59
        assert stats["double_vs_price_pct"] == pytest.approx(4)
    check = experiment["horizons"]["10"]["leave_one_out"]
    assert check["passed"] and check["tested"] == 6 and check["worst_mean_pct"]["price"] > 0


def test_partial_future_calendar_preserves_already_due_windows(database, monkeypatch):
    schedule = calendar.exchange_schedule("US").loc["2025-02-03":].iloc[:30]
    monkeypatch.setattr(calendar, "exchange_schedule", lambda m: schedule)
    with connection.get_db() as db:
        run(db, schedule, 1)
        report = research.report(db, "US", "one", schedule["close"].iloc[8])
    assert report["window"]["deadline"] is None and not report["window"]["mature"]
    assert report["window"]["planned"] == 60 and report["window"]["end"] is None
    assert report["experiments"]["eps"]["horizons"]["5"]["vs_price"]["days"] == 1
    assert report["experiments"]["eps"]["horizons"]["10"]["vs_price"]["days"] == 0

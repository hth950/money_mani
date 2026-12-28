"""Forward-only swing label refresh and the fixed-window research report."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
import json
import logging

from market_data.swing_master import continuous_listing, ensure_master_schema
from web.db.connection import get_db
from web.services import decision_label_service as calendar
from web.services import swing_labels as labels

log = logging.getLogger(__name__)


def ensure_schema(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS swing_labels (
            member_id INTEGER NOT NULL REFERENCES swing_members(id),
            horizon INTEGER NOT NULL CHECK(horizon IN (5,10,20)),
            label_version TEXT NOT NULL,
            entry_date TEXT NOT NULL, exit_date TEXT NOT NULL,
            entry_at TEXT NOT NULL, exit_at TEXT NOT NULL,
            benchmark TEXT NOT NULL, entry_price REAL NOT NULL, exit_price REAL NOT NULL,
            benchmark_entry REAL NOT NULL, benchmark_exit REAL NOT NULL,
            net_pct REAL NOT NULL, double_cost_net_pct REAL NOT NULL, index_pct REAL NOT NULL,
            observed_at TEXT NOT NULL,
            PRIMARY KEY(member_id,horizon,label_version)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS swing_adjudications (
            market TEXT NOT NULL, version TEXT NOT NULL, label_version TEXT NOT NULL,
            observed_at TEXT NOT NULL, window_start TEXT NOT NULL, window_end TEXT NOT NULL,
            gates_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
            PRIMARY KEY(market,version,label_version)
        )
    """)
    for table in ("swing_labels", "swing_adjudications"):
        for mode in ("UPDATE", "DELETE"):
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_no_{mode.lower()}
                BEFORE {mode} ON {table} BEGIN
                    SELECT RAISE(ABORT, 'swing evidence is immutable');
                END
            """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS swing_label_failures (
            member_id INTEGER NOT NULL REFERENCES swing_members(id),
            horizon INTEGER NOT NULL, label_version TEXT NOT NULL, reason TEXT NOT NULL,
            observed_at TEXT NOT NULL, attempted_at TEXT, PRIMARY KEY(member_id,horizon,label_version)
        )
    """)
    if not any(col[1] == "attempted_at" for col in db.execute("PRAGMA table_info(swing_label_failures)")):
        db.execute("ALTER TABLE swing_label_failures ADD COLUMN attempted_at TEXT")


def _pending(db, as_of):
    jobs = defaultdict(list)
    plans = {}
    verified = {}
    rows = db.execute("""
        SELECT r.id run_id,r.market,r.cutoff_at,r.decided_at,m.id,m.ticker,m.board,
               m.instrument_id,m.benchmark,h.horizon
        FROM swing_runs r JOIN swing_members m ON m.run_id=r.id
        CROSS JOIN (SELECT 5 horizon UNION ALL SELECT 10 UNION ALL SELECT 20) h
        LEFT JOIN swing_labels l ON l.member_id=m.id AND l.label_version=? AND l.horizon=h.horizon
        LEFT JOIN swing_label_failures f ON f.member_id=m.id AND f.label_version=? AND f.horizon=h.horizon
        WHERE r.state='complete' AND m.eligible=1 AND l.member_id IS NULL
          AND (f.member_id IS NULL OR julianday(COALESCE(f.attempted_at,f.observed_at)) <= julianday(?))
    """, (labels.VERSION, labels.VERSION, (as_of - timedelta(hours=6)).isoformat()))
    bad = []
    for row in rows:
        market = row["market"]
        horizon = row["horizon"]
        key = (row["run_id"], horizon)
        if key not in plans:
            schedule = calendar.exchange_schedule(market)
            pos = labels.entry_position(schedule, row)
            if pos is None or pos + horizon > len(schedule):
                plans[key] = "invalid_clocks_or_calendar"
            elif schedule["close"].iloc[pos + horizon - 1] > as_of:
                plans[key] = None
            else:
                plans[key] = labels.plan_for(schedule, pos, horizon)
        plan = plans[key]
        if plan is None:
            continue
        benchmark = labels.benchmark_for(market, row["board"])
        reason = plan if isinstance(plan, str) else None
        if not benchmark or row["benchmark"] != benchmark:
            reason = "invalid_benchmark"
        if not reason and row["id"] not in verified:
            verified[row["id"]] = continuous_listing(
                db, market, row["ticker"], row["instrument_id"], row["board"],
                labels.utc_timestamp(row["cutoff_at"]), as_of)
        if not reason and not verified[row["id"]]:
            reason = "unverified_issuer_history"
        if reason:
            bad.append((row["id"], horizon, labels.VERSION, reason))
            continue
        # Bound each instrument fetch to a quarter plus at most one holding period.
        quarter = date.fromisoformat(plan.dates[0]).toordinal() // 90
        jobs[market, quarter].append((row, plan))
    return jobs, bad


def _history(fetch, market, ticker, board, start, end, index=False):
    try:
        frame = fetch(market, ticker, start, end, board=board)
    except Exception:
        log.warning("Swing history unavailable for %s %s", market, ticker, exc_info=True)
        frame = None
    return labels.History(frame, index=index)


def _save(measured, failures):
    if not (measured or failures):
        return 0
    with get_db() as db:
        inserted = db.executemany("""
            INSERT INTO swing_labels
                (member_id,horizon,label_version,entry_date,exit_date,entry_at,exit_at,benchmark,
                 entry_price,exit_price,benchmark_entry,benchmark_exit,net_pct,double_cost_net_pct,
                 index_pct,observed_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(member_id,horizon,label_version) DO NOTHING
        """, measured).rowcount
        db.executemany("""
            INSERT INTO swing_label_failures(member_id,horizon,label_version,reason,observed_at)
            VALUES (?,?,?,?,?) ON CONFLICT(member_id,horizon,label_version) DO UPDATE
            SET attempted_at=excluded.observed_at
            WHERE julianday(COALESCE(swing_label_failures.attempted_at,swing_label_failures.observed_at))
                    < julianday(excluded.observed_at)
        """, failures)
    return inserted


def refresh(*, as_of=None, fetch=None, clock=None):
    """Fill only mature, unmeasured member horizons. Provider calls run outside write transactions."""
    # With an injected history and an explicit replay time the input is
    # already known at that time. Live calls cannot predate their responses.
    if clock is None and (fetch is None or as_of is None):
        clock = calendar.observation_cutoff
    if fetch is None:
        from market_data.swing_universe import fetch_history as fetch
    from web.services import swing_store

    as_of = calendar.observation_cutoff(as_of)
    with get_db() as db:
        swing_store.ensure_schema(db)
        ensure_master_schema(db)
        ensure_schema(db)
        jobs, bad = _pending(db, as_of)
    if bad:
        checked_at = labels.recorded_at(as_of, clock).isoformat()
        bad = [(*row, checked_at) for row in bad]
    measured = _save([], bad)
    reasons = Counter(row[3] for row in bad)
    for (market, _), batch in jobs.items():
        account_marks = {}
        start = min(plan.dates[0] for _, plan in batch)
        end = max(plan.dates[-1] for _, plan in batch)
        indices = {row["benchmark"] for row, _ in batch}
        benchmarks = {index: _history(fetch, market, index, None, start, end, index=True)
                      for index in indices}
        instruments = defaultdict(list)
        for row, plan in batch:
            instruments[row["instrument_id"], row["ticker"], row["board"]].append((row, plan))
        for (_, ticker, board), tasks in instruments.items():
            prices = _history(fetch, market, ticker, board, start, end)
            observed = labels.recorded_at(as_of, clock).isoformat()
            results, failures, verified = [], [], []
            for row, plan in tasks:
                benchmark = row["benchmark"]
                values, reason = labels.measure(plan, prices, benchmarks[benchmark], labels.COST_PCT[market])
                key = (row["id"], row["horizon"], labels.VERSION)
                if reason:
                    failures.append((*key, reason, observed))
                    reasons[reason] += 1
                else:
                    results.append((*key, plan.dates[0], plan.dates[-1], plan.entry_at,
                                    plan.exit_at, benchmark, *values, observed))
                    verified.append((row, plan))
            measured += _save(results, failures)
            if verified:
                # Keep research failures outside the immutable label transaction.
                try:
                    from web.services import swing_account_data
                    for row, plan in verified:
                        for mark in swing_account_data.label_marks(
                                market, row, plan, prices, benchmarks[row["benchmark"]], observed):
                            account_marks.setdefault(mark[:3], mark)
                except Exception as exc:
                    log.warning("Account mark extraction failed for %s (%s)", ticker, type(exc).__name__)
        if account_marks:
            try:
                swing_account_data.save_label_marks(account_marks.values())
            except Exception as exc:
                log.warning("Account mark storage failed for %s (%s)", market, type(exc).__name__)
    adjudications = _adjudicate_due(as_of, clock=clock)
    return {"label_version": labels.VERSION, "inserted": measured, "adjudicated": adjudications,
            "unavailable": sum(reasons.values()), "reasons": dict(reasons)}


def _adjudicate_due(as_of, *, clock=None):
    from web.services import swing_metrics

    # Only decide cohorts already due when the batch started. Use the last
    # response time for the evidence, capped by the original repair deadline.
    completed = labels.recorded_at(as_of, clock)
    with get_db() as db:
        runs = list(db.execute("""
            SELECT r.market,r.version,MIN(r.session_date) start FROM swing_runs r
            LEFT JOIN swing_adjudications a ON a.market=r.market AND a.version=r.version
                AND a.label_version=?
            WHERE a.market IS NULL AND julianday(r.decided_at)<=julianday(?)
            GROUP BY r.market,r.version
        """, (labels.VERSION, as_of.isoformat())))
    count = 0
    for row in runs:
        market, version, start = row
        with get_db() as db:
            schedule = calendar.exchange_schedule(market)
            _, maturity = swing_metrics.fixed_window(schedule, start, db, market, version, as_of)
            if maturity is None or maturity > as_of:
                continue
            # Do not irrevocably fail an otherwise valid study on a provider outage.
            # Only label repairs are allowed in this fixed grace period. No new
            # sessions can enter the cohort, and a later recovery cannot flip a gate.
            deadline = swing_metrics.repair_deadline(schedule, maturity)
            evidence_at = min(completed, deadline)
            result = swing_metrics.build_report(db, market, version, evidence_at, adjudicating=True)
            if result["label_failures"] and completed < deadline:
                continue
        primary = result["horizons"][str(swing_metrics.PRIMARY)]
        evidence = {"primary_horizon": swing_metrics.PRIMARY, "axis_coverage_pct": result["axis_coverage_pct"],
                    "price_coverage_pct": result["price_coverage_pct"],
                    "evidence_at": evidence_at.isoformat(), "repair_deadline": deadline.isoformat(),
                    "arms": primary, "label_failures": result["label_failures"],
                    "conflicting_entries": result["conflicting_entries"]}
        with get_db() as db:
            decided = labels.recorded_at(completed, clock).isoformat()
            count += db.execute("""
                INSERT INTO swing_adjudications VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(market,version,label_version) DO NOTHING
            """, (market, version, labels.VERSION, decided, result["window"]["start"],
                  result["window"]["end"], json.dumps(result["gates"], allow_nan=False),
                  json.dumps(evidence, allow_nan=False))).rowcount
    return count


def report(db, market: str, version: str, *, as_of=None):
    from web.services.swing_metrics import build_report

    return build_report(db, market, version, calendar.observation_cutoff(as_of))

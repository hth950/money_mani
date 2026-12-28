"""Additive SQLite tables for prospective swing observations.

The original audit/event ledger stays readable. Only this experiment's frozen
runs can surface candidates. Never infer direction from a legacy score.
"""
import json
from datetime import datetime, timezone

from web.db.connection import get_db


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def iso(stamp: datetime) -> str:
    if stamp.tzinfo is None:
        raise ValueError("Timezone required")
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


DDL = (
    """CREATE TABLE IF NOT EXISTS swing_runs (
        id INTEGER PRIMARY KEY, market TEXT NOT NULL CHECK(market IN ('KRX','US')),
        session_date TEXT NOT NULL, version TEXT NOT NULL,
        cutoff_at TEXT NOT NULL, decided_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('complete','unavailable')),
        reason TEXT NOT NULL DEFAULT '', details_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(market,session_date,version)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_members (
        id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES swing_runs(id),
        ticker TEXT NOT NULL, instrument_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
        board TEXT, benchmark TEXT, eligible INTEGER NOT NULL CHECK(eligible IN (0,1)),
        reason TEXT NOT NULL DEFAULT '', close REAL, ret20 REAL, index_ret20 REAL,
        liquidity REAL, flow REAL, news REAL, legacy_score REAL, features_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(run_id,instrument_id), UNIQUE(run_id,ticker), UNIQUE(run_id,id)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_ranks (
        run_id INTEGER NOT NULL, member_id INTEGER NOT NULL,
        arm TEXT NOT NULL CHECK(arm IN ('A','B','C','D','E')),
        score REAL, rank INTEGER NOT NULL, selected INTEGER NOT NULL CHECK(selected IN (0,1)),
        FOREIGN KEY(run_id,member_id) REFERENCES swing_members(run_id,id),
        PRIMARY KEY(run_id,arm,member_id), UNIQUE(run_id,arm,rank)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_decisions (
        id INTEGER PRIMARY KEY, member_id INTEGER NOT NULL UNIQUE REFERENCES swing_members(id),
        direction TEXT NOT NULL CHECK(direction IN ('LONG','FLAT','CONFLICT')),
        action TEXT NOT NULL CHECK(action IN ('OBSERVE','WATCH','HOLD_OFF','EXCLUDED','UNAVAILABLE')),
        reason TEXT NOT NULL, risk_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS swing_preparations (
        id INTEGER PRIMARY KEY, market TEXT NOT NULL, session_date TEXT NOT NULL,
        version TEXT NOT NULL, observed_at TEXT NOT NULL, state TEXT NOT NULL,
        payload BLOB NOT NULL, UNIQUE(market,session_date,version,observed_at)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_jobs (
        market TEXT NOT NULL, session_date TEXT NOT NULL, phase TEXT NOT NULL,
        claimed_at TEXT NOT NULL, state TEXT NOT NULL, finished_at TEXT, result_json TEXT,
        attempts INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(market,session_date,phase)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_turnover_checks (
        market TEXT NOT NULL CHECK(market IN ('KRX','US')), session_date TEXT NOT NULL,
        phase TEXT NOT NULL CHECK(phase IN ('turnover','turnover:evening')),
        attempts INTEGER NOT NULL CHECK(attempts>0), claimed_at TEXT NOT NULL, finished_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('deferred','error','done')), result_json TEXT,
        PRIMARY KEY(market,session_date,phase,attempts)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_holding_events (
        id INTEGER PRIMARY KEY, market TEXT NOT NULL, ticker TEXT NOT NULL,
        instrument_id TEXT NOT NULL, ledger TEXT NOT NULL CHECK(ledger IN ('strategy','paper')),
        position_id INTEGER NOT NULL, observed_at TEXT NOT NULL, session_date TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('EXIT_REVIEW','WATCH','UNAVAILABLE')),
        reason TEXT NOT NULL, details_json TEXT NOT NULL,
        UNIQUE(ledger,position_id,observed_at)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_exit_labels (
        event_id INTEGER NOT NULL REFERENCES swing_holding_events(id),
        horizon INTEGER NOT NULL CHECK(horizon IN (5,10,20)), label_version TEXT NOT NULL,
        exit_date TEXT NOT NULL, review_date TEXT NOT NULL, exit_open REAL NOT NULL,
        hold_close REAL NOT NULL, avoided_loss_pct REAL NOT NULL, observed_at TEXT NOT NULL,
        PRIMARY KEY(event_id,horizon,label_version)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_disclosures (
        id INTEGER PRIMARY KEY, market TEXT NOT NULL, ticker TEXT NOT NULL, instrument_id TEXT NOT NULL,
        provider TEXT NOT NULL, filing_id TEXT NOT NULL, first_seen_at TEXT NOT NULL,
        original_at TEXT NOT NULL, precision TEXT NOT NULL, url TEXT NOT NULL, description TEXT NOT NULL,
        UNIQUE(market,provider,filing_id,instrument_id)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_notices (
        market TEXT NOT NULL, session_date TEXT NOT NULL, notice_key TEXT NOT NULL,
        created_at TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY(market,session_date,notice_key)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_swing_holding_latest
       ON swing_holding_events(ledger,position_id,observed_at DESC)""",
    """CREATE TABLE IF NOT EXISTS swing_account_signals (
        run_id INTEGER NOT NULL REFERENCES swing_runs(id),
        rules_version TEXT NOT NULL, captured_at TEXT NOT NULL, snapshot TEXT NOT NULL,
        PRIMARY KEY(run_id,rules_version)
    )""",
    """CREATE TABLE IF NOT EXISTS swing_account_marks (
        market TEXT NOT NULL, session_date TEXT NOT NULL, instrument_id TEXT NOT NULL,
        ticker TEXT NOT NULL, opening REAL NOT NULL, closing REAL NOT NULL,
        observed_at TEXT NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(market,session_date,instrument_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_swing_runs_version
       ON swing_runs(market,version,session_date)""",
)


def ensure_schema(db):
    for statement in DDL:
        db.execute(statement)
    if not any(row[1] == "attempts" for row in db.execute("PRAGMA table_info(swing_jobs)")):
        db.execute("ALTER TABLE swing_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1")
    for table in ("swing_runs", "swing_members", "swing_ranks", "swing_decisions",
                  "swing_preparations", "swing_holding_events", "swing_exit_labels", "swing_disclosures",
                  "swing_turnover_checks", "swing_account_signals", "swing_account_marks"):
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()}
                BEFORE {operation} ON {table} BEGIN
                    SELECT RAISE(ABORT, 'frozen observation is immutable');
                END""")


def record_turnover_check(db, market, day, phase):
    """Archive only a finished turnover attempt within the scheduler's write transaction."""
    if phase not in ("turnover", "turnover:evening"):
        return
    db.execute("""INSERT INTO swing_turnover_checks
        (market,session_date,phase,attempts,claimed_at,finished_at,state,result_json)
        SELECT market,session_date,phase,attempts,claimed_at,finished_at,state,result_json FROM swing_jobs
        WHERE market=? AND session_date=? AND phase=? AND finished_at IS NOT NULL
        AND state IN ('deferred','error','done')
        ON CONFLICT(market,session_date,phase,attempts) DO NOTHING""", (market, day, phase))


def latest_run(db, market, as_of=None):
    return db.execute(
        """SELECT * FROM swing_runs WHERE market=?
           AND julianday(decided_at)<=julianday(?)
           ORDER BY session_date DESC, decided_at DESC, id DESC LIMIT 1""",
        (market, iso(as_of) if as_of is not None else "9999-12-31"),
    ).fetchone()


def observations(db, run_id, *, owner=False):
    rows = db.execute(
        """SELECT d.id,d.action,d.reason,d.direction,d.risk_json,
                  m.ticker,m.name AS ticker_name,m.instrument_id,m.board,m.benchmark,
                  m.ret20,m.index_ret20,m.liquidity,m.close,m.features_json,
                  r.market,r.session_date,r.decided_at,r.cutoff_at,k.rank
           FROM swing_runs r JOIN swing_members m ON m.run_id=r.id
           JOIN swing_decisions d ON d.member_id=m.id
           JOIN swing_ranks k ON k.run_id=m.run_id AND k.member_id=m.id
           WHERE r.id=? AND r.state='complete' AND k.arm='B' AND k.selected=1
           ORDER BY k.rank""", (run_id,),
    )
    result = []
    for row in rows:
        item = dict(row)
        item["risk"] = json.loads(item.pop("risk_json"))
        if not owner:
            # Portfolio sizes, sector limits and duplicate holdings are specific
            # to the owner's ledgers. Keep public observations on the same rank.
            item["risk"].pop("portfolios", None)
            item["risk"].get("risk_breakdown", {}).pop("portfolio", None)
            if item["action"] == "WATCH":
                item["reason"] = "장전 관찰을 보류합니다."
        features = json.loads(item.pop("features_json"))
        item["events"] = features.get("events", [])
        item["close_history"] = features.get("close_history", [])
        item["price_source"] = features.get("price_source")
        item["as_of_session"] = features.get("as_of_session")
        item["recommendation_tier"] = item["action"]
        item["entry_allowed"] = False
        result.append(item)
    return result


def is_current(run, now):
    """A board expires at its own exchange close, including shortened sessions."""
    from market_data.calendar import session_times

    if not run or run["state"] != "complete" or not now.tzinfo:
        return False
    times = session_times(run["market"], run["session_date"])
    return bool(times and datetime.fromisoformat(run["cutoff_at"]) <=
                datetime.fromisoformat(run["decided_at"]) <= now < times[1])


def latest_actions(*, as_of=None):
    now = as_of or datetime.now(timezone.utc)
    with get_db() as db:
        ensure_schema(db)
        actions = []
        for market in ("KRX", "US"):
            run = latest_run(db, market, now)
            if is_current(run, now):
                actions.extend(observations(db, run["id"]))
        return actions

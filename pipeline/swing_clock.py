"""Small exchange-local scheduler. All deadlines and SQLite claims use UTC."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from zoneinfo import ZoneInfo

from market_data.calendar import (
    session_times, us_half_day_publication, us_half_day_settlement_window, us_half_day_turnover_retry,
)
from pipeline.swing_controls import paused
from utils.config_loader import load_config
from web.db.connection import get_db
from web.services import swing_openings, swing_store as store

log = logging.getLogger(__name__)
ZONES = {"KRX": ZoneInfo("Asia/Seoul"), "US": ZoneInfo("America/New_York")}
GROUPS = ("prepare", "news", "freeze", "opening", "holdings", "filings", "turnover", "settle")


def utc_now():
    return datetime.now(timezone.utc)


def due(market: str, group: str, now: datetime):
    if not now.tzinfo or group not in GROUPS:
        raise ValueError("Expected a timezone-aware time and a known task")
    day = now.astimezone(ZONES[market]).date().isoformat()
    times = session_times(market, day)
    if not times:
        return None
    opening, closing = times
    minute = int((now - opening).total_seconds() // 60)
    after = int((now - closing).total_seconds() // 60)
    if group == "opening" and now < closing and swing_openings.slot(opening, now):
        return day, group
    if market == "US" and group == "turnover" and after >= 180:
        publication = us_half_day_publication(day)
        if publication and timedelta(minutes=30) <= now - publication < timedelta(hours=2):
            return day, "turnover"
        if us_half_day_settlement_window(day, now):
            return day, "turnover"
    if market == "KRX" and group == "turnover" and 360 <= after < 510:
        # Publication of the closing revision can slip past 23:00 KST.
        # The lease backs off on delays and stops immediately on success.
        return day, "turnover:evening"
    if ((group == "prepare" and -60 <= minute < -15)
            or (group == "news" and -30 <= minute < -15)
            or (group == "freeze" and -15 <= minute < 0)
            or (group == "turnover" and 30 <= after < 180)
            or (group == "settle" and 45 <= after < 240)):
        return day, group
    if group == "holdings":
        if -12 <= minute < 0:
            return day, "holdings:pre"
        if 30 <= after < 150:
            return day, "holdings:close"
    if group in ("holdings", "filings") and minute >= 10 and after < 0:
        interval = 30 if group == "holdings" else 60
        slot = 10 + (minute - 10) // interval * interval
        if minute - slot < 10:
            return day, f"{group}:{slot}"
    return None


def _retryable_krx_failure(row):
    """Only retry interrupted transport. A failed data check is conclusive for this slot."""
    if row["state"] != "error" or not row["finished_at"]:
        return False
    try:
        result = json.loads(row["result_json"] or "{}")
        sources = result.get("ranking_sources", {})
        reasons = {s.get("rejected", {}).get("kis_krx_turnover") for s in sources.values()}
    except (TypeError, ValueError, AttributeError):
        return False
    # HTTPError is the undifferentiated code on older workers. New workers
    # never shorten the backoff on 4xx responses or an explicit Retry-After.
    return bool(reasons) and reasons <= {"HTTPError", "provider_5xx", "provider_connection_failed"}


def _provisional_tape(result):
    """A declared price/volume disagreement can clear when historical quotes replace the live tape."""
    sources = result.get("ranking_sources") if isinstance(result, dict) else None
    if not isinstance(sources, dict):
        return False
    rejected = [s["rejected"] for board, s in sources.items() if board in ("NYSE", "NASDAQ")
                and isinstance(s, dict) and not s.get("source") and isinstance(s.get("rejected"), dict)]
    return (any(s.get("kis_trade_pbmn") == "KIS half-day reference mismatch" for s in rejected)
            and all("provider_http_rejected" not in s.values() for s in rejected))


def _claim(market, day, phase, now):
    with get_db() as db:
        store.ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT state,claimed_at,finished_at,attempts,result_json FROM swing_jobs
            WHERE market=? AND session_date=? AND phase=?""", (market, day, phase)).fetchone()
        late_window = market == "US" and phase == "turnover" and us_half_day_settlement_window(day, now)
        if late_window and (not row or row["state"] != "deferred"
                            or not _provisional_tape(json.loads(row["result_json"] or "{}"))):
            return False
        if row and phase == "opening":
            # A slot is spent on claim, including a crash. Later slots only read missing names.
            bell = session_times(market, day)[0]
            prior = swing_openings.slot(bell, datetime.fromisoformat(row["claimed_at"]))
            current = swing_openings.slot(bell, now)
            if row["state"] == "done" or not prior or not current or prior >= current:
                return False
            db.execute("""UPDATE swing_jobs SET claimed_at=?,attempts=attempts+1,
                          state='running',finished_at=NULL,result_json=NULL
                          WHERE market=? AND session_date=? AND phase=?""", (store.iso(now), market, day, phase))
            return True
        if row:
            evening = market == "KRX" and phase == "turnover:evening"
            recheck = phase == "prepare" and row["state"] == "deferred"
            late_us = market == "US" and phase == "turnover" and row["state"] == "deferred"
            if late_us:
                retry = us_half_day_turnover_retry(day, datetime.fromisoformat(row["claimed_at"]),
                                                  provisional=late_window)
                if not retry or now < retry:
                    return False
            if (row["state"] not in ("running", "error")
                    and not (late_us or recheck or (evening and row["state"] == "deferred"))):
                return False
            if not evening and row["attempts"] >= (4 if late_window else 3):
                return False
            # A crashed scheduler must not burn a second news budget or publish
            # a second alert. Only deterministic, idempotent work can resume.
            if phase not in ("prepare", "prepare:amounts", "freeze", "turnover", "turnover:evening", "settle"):
                return False
            if evening:
                # Publication delays keep the half-hour cadence. The alternate
                # source runs only in the last half hour before midnight.
                since = datetime.fromisoformat(row["claimed_at"]).replace(second=0, microsecond=0)
                ttl = 30
                if since >= datetime.fromisoformat(day + "T23:30:00+09:00") and _retryable_krx_failure(row):
                    since, ttl = datetime.fromisoformat(row["finished_at"]), 7
            elif recheck:
                # Only after exhausted connection retries. Keep the good pages
                # and wait for incomplete quotes to be refreshable.
                if row["attempts"] != 1 or now >= session_times(market, day)[0] - timedelta(minutes=20):
                    return False
                since, ttl = datetime.fromisoformat(row["finished_at"]), 10
            elif row["state"] == "error" or late_us:
                since = datetime.fromisoformat(row["finished_at"] or row["claimed_at"])
                ttl = 1 if phase == "freeze" else 5
            else:
                since = datetime.fromisoformat(row["claimed_at"])
                ttl = 5 if phase == "freeze" else 25
            if now - since < timedelta(minutes=ttl):
                return False
            # Include the last completed attempt of a pre-upgrade scheduler.
            store.record_turnover_check(db, market, day, phase)
            db.execute("""UPDATE swing_jobs SET claimed_at=?,attempts=attempts+1,
                state='running',finished_at=NULL,result_json=NULL
                WHERE market=? AND session_date=? AND phase=?""", (store.iso(now), market, day, phase))
        else:
            db.execute("""INSERT INTO swing_jobs (market,session_date,phase,claimed_at,state)
                VALUES (?,?,?,?,'running')""", (market, day, phase, store.iso(now)))
    return True


def _execute(market, day, group, clock):
    if group == "prepare:amounts":
        from pipeline.swing_inputs import prepare
        return prepare(market, day, clock=clock, confirm=True)
    if group == "prepare":
        from pipeline.swing_inputs import prepare
        return prepare(market, day, clock=clock)
    if group == "news":
        if not load_config().get("market_intel", {}).get("enabled", True):
            return {"status": "missing", "reason": "disabled"}
        from pipeline.swing_news import collect
        result = collect(market, clock=clock)
        window = result.pop("window", {})
        # Finish the real analysis first. Never let an auxiliary search change
        # the call budget or the outcome of the exchange's one news job.
        if window and not paused("supplement") and not paused("news"):
            try:
                from pipeline import swing_candidate_news
                result["candidate_news"] = swing_candidate_news.collect(market, day, window, clock=clock)
            except Exception as exc:
                log.warning("Candidate news unavailable for %s (%s)", market, type(exc).__name__)
                result["candidate_news"] = {"status": "error"}
        return {**result, **{k: window.get(k) for k in (
            "article_count", "domain_count", "parse_rate", "model", "cost_usd", "sources",
            "llm_parse_rate", "fresh_24h_ratio", "model_calls", "usage_reported_calls",
            "length_limited_calls", "unconfirmed_calls",
            "discarded_results", "result_count", "rejected_events", "usable_article_count")}}
    if group == "freeze":
        from pipeline.swing_session import freeze
        from pipeline.swing_alerts import observations
        result = freeze(market, day, clock=clock)
        if result["status"] == "complete":
            result["notice"] = observations(result["run_id"], now=clock())
        return result
    if group == "opening":
        from pipeline.swing_opening import capture
        return capture(market, day, clock=clock)
    if group == "holdings":
        from pipeline.swing_holdings import refresh
        return refresh(market, day, clock=clock)
    if group == "filings":
        from pipeline.swing_disclosures import check
        return check(market, day, clock=clock)
    if group == "turnover":
        from market_data.swing_universe import capture_turnover
        return capture_turnover(market, day)
    if group == "settle":
        from pipeline.swing_holdings import refresh_exit_labels
        from web.services.swing_performance import refresh
        return {"entries": refresh(as_of=clock(), clock=clock),
                "exits": refresh_exit_labels(market, now=clock(), clock=clock)}
    raise ValueError("Unknown task")


def _record_missed_freeze(market, now):
    """A scheduler restart after the open may record a failure, never backdate a pick."""
    day = now.astimezone(ZONES[market]).date().isoformat()
    times = session_times(market, day)
    if not times or not times[0] <= now <= times[1] + timedelta(hours=4):
        return
    with get_db() as db:
        store.ensure_schema(db)
        if db.execute("SELECT 1 FROM swing_runs WHERE market=? AND session_date=?", (market, day)).fetchone():
            return
        if not db.execute("""SELECT 1 FROM swing_jobs WHERE market=? AND session_date=?
                              AND phase IN ('prepare','news','freeze')""", (market, day)).fetchone():
            # Do not manufacture an observation on launch or a paused day.
            return
        prior = db.execute("""SELECT version FROM swing_preparations WHERE market=? AND session_date=?
                             ORDER BY observed_at DESC LIMIT 1""", (market, day)).fetchone()
    from pipeline import swing_inputs, swing_session
    version = prior["version"] if prior else swing_inputs.policy(market)[0]
    swing_session._save(market, day, version, times[0] - timedelta(minutes=15), now,
                        "unavailable", "missed_premarket_decision", {}, [], [])


def _pending_amounts(day, now):
    from market_data import swing_universe, swing_us_turnover
    opening = session_times("US", day)[0]
    if not timedelta(minutes=25) < opening - now <= timedelta(minutes=45):
        return False
    with get_db() as db:
        done = db.execute("""SELECT finished_at FROM swing_jobs WHERE market='US' AND session_date=?
                          AND phase='prepare' AND state='done'""", (day,)).fetchone()
        if not done or not done[0] or now - datetime.fromisoformat(done[0]) < timedelta(seconds=90):
            return False
        swing_universe.ensure_schema(db)
        return bool(swing_us_turnover.pending(db, day, now))


def tick(market, group, *, clock=utc_now):
    now = clock()
    if paused(group):
        return None
    slot = due(market, group, now)
    if not slot:
        if group == "freeze" and now.minute % 10 == 0:
            _record_missed_freeze(market, now)
        return None
    day, phase = slot
    if not _claim(market, day, phase, now):
        if market != "US" or group != "prepare" or not _pending_amounts(day, now):
            return None
        phase = "prepare:amounts"
        if not _claim(market, day, phase, now):
            return None
    try:
        result = _execute(market, day, phase if phase == "prepare:amounts" else group, clock)
        payload = store.dumps(result)
        # A successful venue is already archived. Retry the missing venue only.
        incomplete = (group == "prepare" and result.get("status") == "missing") or (
            group == "turnover" and result.get("status") in ("missing", "partial")
        )
        state = "error" if incomplete else "done"
        if group == "opening" and result.get("pending") and (
                swing_openings.slot(session_times(market, day)[0], now) != swing_openings.CHECK_MINUTES[-1]):
            state = "deferred"
        if market == "KRX" and phase in ("turnover", "turnover:evening") and state == "error" and any(
            src.get("rejected", {}).get("dated_krx_report") == "KRX report not published after close"
            and "kis_krx_turnover" not in src.get("rejected", {})
            for src in result.get("ranking_sources", {}).values()
        ):
            state = "deferred"
        log.info("Swing %s %s %s %s", market, day, phase, payload[:900])
    except Exception as exc:
        log.exception("Swing %s %s %s failed", market, day, phase)
        result = {"status": "error", "reason": type(exc).__name__}
        payload = json.dumps(result)
        state = "error"
    with get_db() as db:
        recheck_prices = phase == "prepare" and result.get("recheck_prices")
        provisional = (market == "US" and phase == "turnover" and _provisional_tape(result)
                       and us_half_day_turnover_retry(day, now) is None)
        delayed_rank = (market == "US" and phase == "turnover" and result.get("status") in ("missing", "partial")
                        and us_half_day_turnover_retry(day, now, provisional=provisional) is not None)
        if recheck_prices or delayed_rank:
            attempt = db.execute("""SELECT attempts FROM swing_jobs WHERE market=? AND session_date=?
                                    AND phase=? AND claimed_at=?""", (market, day, phase, store.iso(now))).fetchone()
            limit = (4 if provisional else 3) if delayed_rank else 2
            if attempt and attempt[0] < limit:
                state = "deferred"
        finished = db.execute("""UPDATE swing_jobs SET state=?,finished_at=?,result_json=?
            WHERE market=? AND session_date=? AND phase=? AND claimed_at=?""",
                   (state, store.iso(clock()), payload, market, day, phase, store.iso(now)))
        if finished.rowcount == 1:
            store.record_turnover_check(db, market, day, phase)
    return result


def manual():
    """User refreshes may join a scheduled pre-open job, never invent another cohort."""
    active = []
    for market in ZONES:
        for group in ("prepare", "news", "freeze"):
            if tick(market, group) is not None and market not in active:
                active.append(market)
    rows = store.latest_actions()
    return {"date": utc_now().astimezone(ZONES["KRX"]).date().isoformat(), "markets_open": active,
            "signals": rows, "skipped": not active, "entry_allowed": False}

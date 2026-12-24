"""Confirm estimated US turnover before the first decision of a week.

The first screen is immutable. A single independently dated supplement can
supersede it, together with a matching, complete pre-open preparation.
"""
from __future__ import annotations

from datetime import date, timedelta
import json
import time

import numpy as np
import pandas as pd

from market_data.calendar import completed_sessions, session_times
from market_data.swing_master import resolve_instrument, stamp
from market_data.swing_prices import _kis_history, FIELDS, us_half_day_mismatches
from web.db.connection import get_db

PROXY = "close_times_shares_proxy"
SOURCE = "kis_daily_usd_confirmation"


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS swing_weekly_confirmations (
        market TEXT NOT NULL, week_start TEXT NOT NULL, session_date TEXT NOT NULL,
        original_at TEXT NOT NULL, observed_at TEXT NOT NULL, evidence TEXT NOT NULL,
        PRIMARY KEY (market, week_start),
        FOREIGN KEY (market, week_start) REFERENCES swing_weekly_universe(market, week_start))""")
    db.execute("""CREATE TABLE IF NOT EXISTS swing_us_amount_checks (
        session_date TEXT NOT NULL, original_at TEXT NOT NULL, ticker TEXT NOT NULL,
        observed_at TEXT NOT NULL, proof TEXT NOT NULL,
        PRIMARY KEY (session_date,original_at,ticker))""")
    for op in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS swing_confirmation_no_{op.lower()}
            BEFORE {op} ON swing_weekly_confirmations BEGIN
            SELECT RAISE(ABORT, 'frozen confirmation is immutable'); END""")


def monday(day):
    value = date.fromisoformat(day)
    return (value - timedelta(days=value.weekday())).isoformat()


def pending(db, day, now):
    """Only the original session's full screen, before any decision or correction."""
    week = monday(day)
    times = session_times("US", day)
    if not times or not times[0] - timedelta(hours=1) <= now < times[0] - timedelta(minutes=15):
        return None
    prior = completed_sessions("US", now, 1)
    if not prior:
        return None
    row = db.execute("""SELECT w.observed_at,w.screen_evidence,w.members FROM swing_weekly_universe w
              WHERE w.market='US' AND w.week_start=? AND w.cutoff_session=? AND w.observed_at<=?
                AND w.status='available'
                AND NOT EXISTS (SELECT 1 FROM swing_weekly_confirmations c
                                WHERE c.market=w.market AND c.week_start=w.week_start)
                AND NOT EXISTS (SELECT 1 FROM swing_runs r
                                WHERE r.market=w.market AND r.session_date BETWEEN ? AND ?)""",
                     (week, prior[0], stamp(now), week, day)).fetchone()
    if row:
        audit = json.loads(row[1])
        if any(c.get("liquidity_method") == PROXY and c.get("reason") in (None, "below_turnover_floor")
               for c in audit["candidates"]):
            return row[0], audit, json.loads(row[2])
    return None


def confirm_frame(frame, raw, sessions):
    """The dated page must agree with the archived prices and use actual traded USD."""
    days = sessions[-21:]
    if (len(days) != 21 or len(raw) != 21 or raw.index.strftime("%Y-%m-%d").tolist() != days
            or frame.tail(21).index.strftime("%Y-%m-%d").tolist() != days):
        raise ValueError("confirmation_session_mismatch")
    cols = FIELDS + ["Amount"]
    values = raw[cols].to_numpy(dtype=float)
    old = frame.tail(21)[FIELDS].to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values <= 0).any() or not np.isfinite(old).all() or (old <= 0).any():
        raise ValueError("invalid_confirmation")
    op, high, low, close, volume, amount = values.T
    if (np.any(low > np.minimum(op, close)) or np.any(high < np.maximum(op, close))
            or np.any(amount / volume < close * .4) or np.any(amount / volume > close * 2.5)):
        raise ValueError("invalid_confirmation_units")
    gap = float(np.max(abs(values[:, :4] / old[:, :4] - 1)))
    if gap > .01 or us_half_day_mismatches(days, values, old).any():
        raise ValueError("confirmation_price_disagreement")
    return {"source": SOURCE, "currency": "USD", "sessions": days, "values": values.tolist(),
            "max_ohlc_difference": gap}


def sensitivity(frame, proof=None):
    """Stress atypical daily values with both vendors' low/high times volume.

    The provider's turnover tape can differ from the regular OHLCV tape.
    Retain reported USD, record the discrepancy and test the membership
    under the endpoint values as well. This is a sensitivity test.
    """
    old = frame.tail(20)[FIELDS].to_numpy(dtype=float)
    raw = (np.asarray(proof["values"][-20:], dtype=float) if proof
           else frame.tail(20)[FIELDS + ["Amount"]].to_numpy(dtype=float))
    _, high, low, _, volume, amount = raw.T
    outside = (amount < low * volume) | (amount > high * volume)
    bottom = np.minimum.reduce([amount, low * volume, old[:, 2] * old[:, 4]])
    top = np.maximum.reduce([amount, high * volume, old[:, 1] * old[:, 4]])
    return {"lower": float(np.median(np.where(outside, bottom, amount))),
            "upper": float(np.median(np.where(outside, top, amount))),
            "outside": int(outside.sum())}


def boundary(candidates, members):
    names = {r["ticker"] for r in members}
    pool = [c for c in candidates if c.get("reason") in (None, "below_turnover_floor")]
    missing = sum(not c.get("turnover_range") for c in pool)
    if missing or len(names) != 30:
        return {"confirmed": False, "unconfirmed": missing}
    lower = min(c["turnover_range"]["lower"] for c in pool if c["ticker"] in names)
    upper = max((c["turnover_range"]["upper"] for c in pool if c["ticker"] not in names), default=0)
    return {"confirmed": lower > upper and lower >= 20_000_000, "unconfirmed": 0,
            "method": "reported_usd_range_check_v1",
            "lower": lower, "upper": upper, "checked": len(pool),
            "outside": sum(c["turnover_range"]["outside"] for c in pool)}


def attach(frame, item, proof):
    """Attach only to the exact security, quote and dates that were checked."""
    if (item["instrument_id"] != proof["instrument_id"]
            or frame.attrs.get("evidence_id") != proof["quote_evidence_id"]
            or frame.tail(21).index.strftime("%Y-%m-%d").tolist() != proof["sessions"]):
        raise ValueError("confirmation_identity_mismatch")
    frame.loc[frame.index[-21:], "Amount"] = [r[5] for r in proof["values"]]
    frame.attrs.update(amount_source=SOURCE, amount_observed_at=proof["observed_at"],
                       observed_at=max(frame.attrs["observed_at"], proof["observed_at"]))


def _page(ticker, sessions, board):
    # Do not consume the quote client's full burst rate during bulk recovery.
    # A slow page already paid the spacing cost.
    started = time.monotonic()
    raw = _kis_history("US", ticker, sessions[-21], sessions[-1], board)
    time.sleep(max(0, 1.05 - (time.monotonic() - started)))
    return raw


def _proof(key, c, frame, sessions, board, clock, deadline):
    """Resume a bulk check without publishing any of its intermediate rankings."""
    day, original, ticker = key
    with get_db() as db:
        saved = db.execute("""SELECT observed_at,proof FROM swing_us_amount_checks
                  WHERE session_date=? AND original_at=? AND ticker=?""", key).fetchone()
    if saved:
        proof = json.loads(saved[1])
        if (not original <= saved[0] <= stamp(clock()) < stamp(deadline)
                or proof["observed_at"] != saved[0] or proof["board"] != board
                or proof["instrument_id"] != c["instrument_id"] or proof["ticker"] != ticker
                or proof["quote_evidence_id"] != c["quote_evidence_id"]
                or proof["source"] != SOURCE or proof["currency"] != "USD"):
            raise ValueError("confirmation_identity_mismatch")
        raw = pd.DataFrame(proof["values"], columns=FIELDS + ["Amount"],
                           index=pd.DatetimeIndex(proof["sessions"]))
        confirm_frame(frame, raw, sessions)
        return proof
    proof = confirm_frame(frame, _page(ticker, sessions, board), sessions)
    observed = clock()
    if not original <= stamp(observed) < stamp(deadline):
        raise ValueError("late_confirmation")
    proof.update(instrument_id=c["instrument_id"], quote_evidence_id=c["quote_evidence_id"],
                 ticker=ticker, board=board, observed_at=stamp(observed))
    with get_db() as db:
        db.execute("INSERT INTO swing_us_amount_checks VALUES(?,?,?,?,?)",
                   (*key, proof["observed_at"], json.dumps(proof, allow_nan=False, separators=(",", ":"))))
    return proof


def build(day, prior, *, clock, deadline):
    """Build the entire revision in memory. A partial recovery cannot change the pool."""
    from market_data import swing_universe as universe

    started = clock()
    with get_db() as db:
        before = pending(db, day, started)
    if not before or before[0] != prior.get("weekly_observed_at"):
        raise ValueError("confirmation_source_changed")
    original, audit, selected = before
    sessions = completed_sessions("US", started, 60)
    last = sessions[-1]
    if (prior.get("as_of_session") != last or prior.get("weekly_cutoff_session") != last
            or not universe._screen_summary("US", last, audit, selected)["complete"]):
        raise ValueError("confirmation_source_incomplete")
    venues = {r["ticker"]: board for board, batch in audit["rankings"].items() for r in batch["rows"]}
    if (len(audit["candidates"]) != 120 or set(venues) != {r["ticker"] for r in audit["candidates"]}):
        raise ValueError("confirmation_source_incomplete")
    evidence = {}
    for c in audit["candidates"]:
        if c.get("reason") not in (None, "below_turnover_floor"):
            continue
        if clock() >= deadline:
            raise ValueError("late_confirmation")
        ticker = c["ticker"]
        with get_db() as db:
            item = resolve_instrument(db, "US", ticker, started)
            stored = db.execute("""SELECT bars_zlib,attributes FROM swing_quote_evidence WHERE id=?
                    AND market='US' AND ticker=? AND instrument_id=? AND end_session=? AND observed_at<=?""",
                                (c["quote_evidence_id"], ticker, c["instrument_id"], last, original)).fetchone()
        if (not stored or not item or not item.get("instrument_id") or item["instrument_id"] != c["instrument_id"]
                or item["board"] != venues[ticker] or item["halted"]):
            raise ValueError("confirmation_identity_mismatch")
        if item["kind"] != "common":
            item = universe.swing_security.resolve(item, c.get("security_proof"), started, fetch=False)
        frame = universe._decode(stored[0], stored[1], "US")
        frame.attrs["evidence_id"] = c["quote_evidence_id"]
        old = universe._stock_stats(item, frame, sessions, "US")
        if (old["reason"] != c["reason"] or old.get("liquidity_method") != c.get("liquidity_method")
                or not np.isclose(old["liquidity"], c["liquidity"], rtol=1e-10, atol=0)):
            raise ValueError("confirmation_source_changed")
        if old["liquidity_method"] == "reported_traded_amount":
            c["turnover_range"] = sensitivity(frame)
            continue
        proof = _proof((day, original, ticker), c, frame, sessions, venues[ticker], clock, deadline)
        attach(frame, item, proof)
        computed = universe._stock_stats(item, frame, sessions, "US")
        if computed.get("liquidity_method") != "reported_traded_amount":
            raise ValueError("invalid_confirmation_units")
        evidence[ticker] = proof
        c["turnover_range"] = sensitivity(frame, proof)
        c.update({k: computed[k] for k in ("liquidity", "liquidity_method", "reason")})
    if not evidence or clock() >= deadline:
        raise ValueError("late_confirmation")
    revision = universe._top_members(audit["candidates"])
    audit["turnover"] = boundary(audit["candidates"], revision)
    if not audit["turnover"]["confirmed"]:
        raise ValueError("confirmation_boundary_uncertain")
    screen = universe._screen_summary("US", last, audit, revision)
    if not screen["complete"] or screen["resolved"] != 120:
        raise ValueError("confirmation_source_incomplete")
    audit["amounts"] = evidence
    return {"original_at": original, "observed_at": stamp(clock()), "audit": audit, "members": revision,
            "initial": [r["ticker"] for r in selected]}


def persist(db, day, revision, observed_at):
    base = pending(db, day, observed_at)
    if not base or base[0] != revision["original_at"]:
        raise ValueError("confirmation_source_changed")
    db.execute("""INSERT INTO swing_weekly_confirmations VALUES ('US',?,?,?,?,?)""",
               (monday(day), day, base[0], stamp(observed_at),
                json.dumps(revision, allow_nan=False, separators=(",", ":"))))

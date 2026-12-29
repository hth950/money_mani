"""Record the first usable opening print for each frozen actionable recommendation."""

from __future__ import annotations

from collections import Counter

from market_data import swing_opening as feed
from market_data.calendar import session_times
from scoring.swing_recommendations import ACTIONABLE, comparable_price
from web.db.connection import get_db
from web.services import swing_openings as checks, swing_store as store


def _pending(db, run, rows):
    # Resolve to the immutable member, not the id of its decision and not a later ticker match.
    members = db.execute(
        """
        SELECT m.id,m.ticker,m.instrument_id,o.opening
        FROM swing_members m LEFT JOIN swing_opening_checks o ON o.member_id=m.id
        WHERE m.run_id=?""",
        (run["id"],),
    )
    indexed = {(r["ticker"], r["instrument_id"]): r for r in members}
    return [
        (indexed[row["ticker"], row["instrument_id"]], row)
        for row in rows
        if row["recommendation_tier"] in ACTIONABLE
    ]


def capture(market, day, *, clock, fetch=None):
    fetch = fetch or feed.fetch
    times = session_times(market, day)
    now = clock()
    if not times or not checks.slot(times[0], now):
        return {"status": "skipped", "reason": "outside_window"}
    bell = times[0]
    with get_db() as db:
        run = store.latest_run(db, market, now)
        if not run or run["session_date"] != day or not store.is_current(run, now):
            return {"status": "skipped", "reason": "no_current_run"}
        rows = store.observations(db, run["id"])
        packet = store.recommendations(run, store.read_object(run["details_json"]), rows)
        if packet["status"] != "ready":
            return {"status": "skipped", "reason": "unverified_packet"}
        picks = _pending(db, run, rows)
    if not picks:
        return {"status": "empty", "total": 0}
    reasons = Counter()
    for member, row in picks:
        if member["opening"] is not None:
            continue
        requested = clock()
        if not checks.slot(bell, requested):
            reasons["window_closed"] += 1
            continue
        try:
            quote = fetch(market, day, row["ticker"], row["board"])
            received = clock()
            price = comparable_price(market, quote.price)
            if not checks.valid(
                market,
                bell,
                row["close"],
                requested,
                received,
                quote.source,
                price,
                quote.volume,
                quote.quote_at,
            ):
                reasons["unverified_quote"] += 1
                continue
        except feed.UnsafeBasis:
            reasons["corporate_action"] += 1
            continue
        except feed.OpeningConflict:
            reasons["opening_disagreement"] += 1
            continue
        except Exception:
            # One missing ticker must not discard verified siblings or log raw provider errors.
            reasons["missing_quote"] += 1
            continue
        with get_db() as db:
            db.execute(
                """INSERT INTO swing_opening_checks
                       (member_id,run_id,session_date,ticker,instrument_id,source,opening,volume,quote_at,
                        requested_at,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(member_id) DO NOTHING""",
                (
                    member["id"],
                    run["id"],
                    day,
                    row["ticker"],
                    row["instrument_id"],
                    quote.source,
                    quote.price,
                    quote.volume,
                    store.iso(quote.quote_at) if quote.quote_at else None,
                    store.iso(requested),
                    store.iso(received),
                ),
            )
    with get_db() as db:
        observations = checks.observations(db, market, [run["id"]], clock())
    matched = 0
    sources = Counter()
    for _, row in picks:
        result = checks.check(market, row["recommendation"], observations.get((run["id"], row["ticker"])))
        if result:
            sources[result["source"]] += 1
            matched += result["status"] == "inside"
    count = sum(sources.values())
    return {
        "status": "available" if count == len(picks) else "partial" if count else "missing",
        "total": len(picks),
        "inside": matched,
        "outside": count - matched,
        "pending": len(picks) - count,
        "sources": dict(sources),
        "reasons": dict(reasons),
    }

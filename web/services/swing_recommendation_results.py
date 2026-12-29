"""Owner-only results of recommendations exactly as they were frozen before the open.

Nothing here upgrades an older observation, recomputes a level or writes a row.
The caller supplies one connection, ideally inside a read transaction.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
import json
from math import isclose, isfinite
from statistics import fmean

from scoring import swing_recommendations as guidance
from web.services import decision_label_service as calendar
from web.services import swing_labels as labels
from web.services import swing_metrics as metrics
from web.services import swing_openings

RECENT = 20
PICKS = 3
OBSERVED = ("INTEREST", "HOLD_OFF")
INTERVAL_SESSIONS = 250
INTERVAL_DAYS = 30
INTERVAL_WINDOWS = 3


def _price(value):
    # Bounds also reject NaN, infinities and oversized JSON integers.
    return type(value) in (int, float) and 0 < value < 1e12


def _same(a, b):
    return isclose(a, b, rel_tol=1e-6)


def _mean(values):
    values = list(values)
    return float(fmean(values)) if values else None


def _runs(db, market, version, now):
    """Extract two small objects. A run's details can hold a large evidence archive."""
    return db.execute("""
        SELECT id,session_date,cutoff_at,decided_at,state,
               json_type(details,'$.recommendations') AS kind,
               json_extract(details,'$.recommendations') AS frozen,
               json_extract(details,'$.recommendations.version') AS policy,
               COALESCE(json_type(details,'$.price_evidence.weekly_complete')='true'
                    AND json_type(details,'$.price_evidence.weekly_selected')='integer'
                    AND json_extract(details,'$.price_evidence.weekly_selected')=30
                    AND json_type(details,'$.price_evidence.coverage_pct') IN ('integer','real')
                    AND json_extract(details,'$.price_evidence.coverage_pct') BETWEEN 90 AND 100, 0) AS proven
        FROM (SELECT id,session_date,cutoff_at,decided_at,state,
                     CASE WHEN json_valid(details_json) THEN details_json ELSE '{}' END AS details
              FROM swing_runs WHERE market=? AND version=? AND julianday(decided_at)<=julianday(?))
        ORDER BY session_date""", (market, version, now.isoformat()))


def _position(schedule, run):
    """The input cutoff is exactly 15 minutes before this session's open. The decision sits between."""
    pos = labels.entry_position(schedule, run)
    # Every horizon needs a scheduled exit, so the last sessions of the calendar are unusable.
    if pos is None or pos + max(labels.HORIZONS) > len(schedule) or schedule.index[pos].date().isoformat() != run["session_date"]:
        return None
    cutoff, decided = (labels.utc_timestamp(run[k]) for k in ("cutoff_at", "decided_at"))
    opening = schedule["open"].iloc[pos]
    return pos if cutoff == opening - timedelta(minutes=15) and cutoff <= decided < opening else None


def _items(run):
    """An empty dict is an explicit no-pick record. None is an unusable one."""
    try:
        frozen = json.loads(run["frozen"])
    except (ValueError, RecursionError):
        return None
    items = frozen.get("items")
    return items if frozen.get("status") == "ready" and isinstance(items, dict) and run["proven"] else None


def _levels(item):
    """Validate the frozen long setup without repairing any part of it."""
    levels = {key: item.get(key) for key in ("reference", "low", "high", "stop", "target")}
    horizon = item.get("horizon")
    if (not all(map(_price, levels.values()))
            or not levels["stop"] < levels["low"] <= levels["high"] < levels["target"]
            or type(horizon) is not int or horizon != guidance.HORIZON):
        return None
    return {**levels, "horizon": horizon, "reasons": item["reasons"]}


def _grades(items, members):
    """Accept the whole packet or none, as the board does. A rejected day never showed a pick."""
    if len(members) > PICKS or items.keys() != {m["ticker"] for m in members}:
        return None
    grades = []
    for member in members:
        item = items[member["ticker"]]
        if not isinstance(item, dict) or item.get("tier") not in tuple(guidance.TITLES):
            return None
        reasons, levels = item.get("reasons"), None
        if not isinstance(reasons, list) or not reasons or not all(isinstance(r, str) and r for r in reasons):
            return None
        if item["tier"] in guidance.ACTIONABLE:
            levels = _levels(item)
            if (levels is None or levels["reference"] != member["close"] or member["eligible"] != 1
                    or member["action"] != "OBSERVE" or member["direction"] != "LONG"):
                return None
        grades.append((member, item["tier"], levels))
    return grades


def _selected(db, run_ids):
    """Read only B's top three, after checking that its frozen list is complete and in order."""
    wanted = json.dumps(run_ids)
    broken = {row[0] for row in db.execute("""
        SELECT k.run_id FROM json_each(?) j JOIN swing_ranks k ON k.run_id=j.value AND k.arm='B'
        GROUP BY k.run_id HAVING MIN(k.rank)<>1 OR MAX(k.rank)<>COUNT(*) OR SUM(k.selected<>(k.rank<=?))>0
    """, (wanted, PICKS))}
    chosen = {rid: [] for rid in run_ids if rid not in broken}
    for row in db.execute("""
        SELECT m.run_id,m.id,m.ticker,m.name,m.instrument_id,m.board,m.benchmark,m.eligible,m.close,
               d.action,d.direction,k.rank
        FROM json_each(?) j
        JOIN swing_ranks k ON k.run_id=j.value AND k.arm='B' AND k.selected=1
        JOIN swing_members m ON m.id=k.member_id AND m.run_id=k.run_id
        LEFT JOIN swing_decisions d ON d.member_id=m.id ORDER BY m.run_id,k.rank
    """, (wanted,)):
        if row["run_id"] in chosen:
            chosen[row["run_id"]].append(dict(row))
    return chosen


def _verified(row, member, plan, market, now):
    """Match a label to its member, session, benchmark, clocks and stored arithmetic."""
    exit_at, observed = labels.utc_timestamp(plan.exit_at), labels.utc_timestamp(row["observed_at"])
    benchmark = labels.benchmark_for(market, member["board"])
    if (observed is None or not exit_at <= observed <= now
            or (row["entry_date"], row["exit_date"]) != (plan.dates[0], plan.dates[-1])
            or labels.utc_timestamp(row["entry_at"]) != labels.utc_timestamp(plan.entry_at)
            or labels.utc_timestamp(row["exit_at"]) != exit_at
            or not benchmark or not benchmark == member["benchmark"] == row["benchmark"]
            or not all(_price(row[k]) for k in (
                "entry_price", "exit_price", "benchmark_entry", "benchmark_exit"))
            or not all(type(row[k]) in (int, float) and isfinite(row[k]) for k in ("net_pct", "index_pct"))):
        return False
    net = (row["exit_price"] / row["entry_price"] - 1) * 100 - labels.COST_PCT[market]
    index = (row["benchmark_exit"] / row["benchmark_entry"] - 1) * 100
    return isclose(net, row["net_pct"], abs_tol=1e-6) and isclose(index, row["index_pct"], abs_tol=1e-6)


def _labels(db, market, members, plans, now):
    outcomes = defaultdict(dict)
    for row in db.execute("""SELECT l.* FROM json_each(?) j JOIN swing_labels l ON l.member_id=j.value
            WHERE l.label_version=?""", (json.dumps(list(members)), labels.VERSION)):
        member = members[row["member_id"]]
        plan = plans[member["run_id"]].get(row["horizon"])
        if plan and _verified(row, member, plan, market, now):
            outcomes[row["member_id"]][row["horizon"]] = row
    return outcomes


def _marks(db, market, schedule, instruments, first, last, now):
    closings = {d.date().isoformat(): t for d, t in schedule.loc[first:last, "close"].items()}
    marks = {}
    for row in db.execute("""SELECT session_date,instrument_id,ticker,opening,closing,observed_at
            FROM swing_account_marks WHERE market=? AND session_date BETWEEN ? AND ?
            AND instrument_id IN (SELECT value FROM json_each(?))""",
            (market, first, last, json.dumps(sorted(instruments)))):
        observed, closed = labels.utc_timestamp(row["observed_at"]), closings.get(row["session_date"])
        if (closed is not None and observed is not None and closed <= observed <= now
                and _price(row["opening"]) and _price(row["closing"])):
            marks[row["session_date"], row["instrument_id"]] = row
    return marks


def _adverse(member, label, plan, marks):
    """Lowest verified daily close against the entry open. Any gap omits the measure."""
    path = [marks.get((day, member["instrument_id"])) for day in plan.dates]
    if any(mark is None or mark["ticker"] != member["ticker"] for mark in path):
        return None
    if not (_same(path[0]["opening"], label["entry_price"]) and _same(path[-1]["closing"], label["exit_price"])):
        return None
    if any(not 1 / 1.8 <= b["opening"] / a["closing"] <= 1.8 for a, b in zip(path, path[1:])):
        return None
    return min(0.0, (min(mark["closing"] for mark in path) / label["entry_price"] - 1) * 100)


def _outcomes(market, member, levels, plans, found, marks, session, now):
    """Decide the opening condition once, then report each fixed close separately."""
    opens = [row["entry_price"] for _, row in sorted(found.items())]
    mark = marks.get((session, member["instrument_id"]))
    if mark is not None and mark["ticker"] == member["ticker"]:
        opens.append(mark["opening"])
    # Only the range check and the displayed open drop float32 cents. Returns stay raw.
    opens = [guidance.comparable_price(market, value) for value in opens]
    fills = {levels["low"] <= value <= levels["high"] for value in opens}
    # Verified sources on opposite sides of the range leave the entry unresolved.
    entry = "unknown" if not fills else "conflict" if len(fills) > 1 else "filled" if fills == {True} else "unfilled"
    results = {}
    for horizon, plan in plans.items():
        label = found.get(horizon)
        cell = {"status": "missing", "due": plan.dates[-1]}
        if entry == "unfilled":
            cell["status"] = "unfilled"
        elif labels.utc_timestamp(plan.exit_at) > now:
            cell["status"] = "waiting"
        elif entry == "filled" and label is not None:
            cell.update(status="valid", net_pct=label["net_pct"], index_pct=label["index_pct"],
                        index_spread_pct=label["net_pct"] - label["index_pct"],
                        exit_price=label["exit_price"], adverse_pct=_adverse(member, label, plan, marks))
        results[str(horizon)] = cell
    return entry, opens[0] if entry in ("filled", "unfilled") else None, results


def _baseline(members, horizon, outcomes):
    """Unconditional B top three. One missing member voids the day instead of shrinking the basket."""
    found = [outcomes.get(m["id"], {}).get(horizon) for m in members]
    return None if None in found else fmean(row["net_pct"] for row in found)


def _interval(pairs, horizon, grid):
    """Block-bootstrap the paired differences on scheduled sessions, holes included.

    `grid` ends at the last matured tracked session and is capped, so its sample can
    be smaller than the all-time paired mean shown next to it.
    """
    deltas = [pairs[day][0] - pairs[day][1] if day in pairs else None for day in grid]
    paired = [i for i, value in enumerate(deltas) if value is not None]
    windows, free = 0, 0
    for i in paired:
        if i >= free:
            windows, free = windows + 1, i + horizon
    # The shared bootstrap also declines fewer than two holding periods of paired days.
    needed = max(INTERVAL_DAYS, 2 * horizon)
    result = {"status": "insufficient", "days": len(paired), "required_days": needed,
              "windows": windows, "required_windows": INTERVAL_WINDOWS, "sessions": len(grid),
              "from": grid[0] if grid else None, "to": grid[-1] if grid else None,
              "mean_pct": None, "ci_low_pct": None, "ci_high_pct": None}
    if len(paired) >= needed and windows >= INTERVAL_WINDOWS:
        # It also returns no limits when paired days are so clustered that a resample can miss them all.
        stats = metrics._comparison(deltas, horizon)
        if stats["ci_low_pct"] is not None:
            result.update(status="ready", **{k: stats[k] for k in ("mean_pct", "ci_low_pct", "ci_high_pct")})
    return result


def _observed(key, rows, plans, outcomes, now):
    """Unconditional open-to-close results of names that were not recommended."""
    rows = [(run, member) for run, member, tier in rows if tier == key]
    horizons = []
    for horizon in labels.HORIZONS:
        nets, waiting = [], 0
        for run, member in rows:
            label = outcomes.get(member["id"], {}).get(horizon)
            if label is not None:
                nets.append(label["net_pct"])
            else:
                waiting += labels.utc_timestamp(plans[run["id"]][horizon].exit_at) > now
        wins = sum(round(net, 10) > 0 for net in nets)
        horizons.append({"horizon": horizon, "total": len(rows), "waiting": waiting,
                         "missing": len(rows) - waiting - len(nets), "valid": len(nets), "wins": wins,
                         "win_rate_pct": wins * 100 / len(nets) if nets else None, "avg_net_pct": _mean(nets)})
    return {"key": key, "title": guidance.TITLES[key], "count": len(rows),
            "days": len({run["session_date"] for run, _ in rows}), "horizons": horizons}


def _summary(rows, horizon, days, outcomes, grid):
    cells = [row["outcomes"][str(horizon)] for row in rows]
    count = {s: sum(c["status"] == s for c in cells) for s in ("waiting", "missing", "unfilled", "valid")}
    valid = [c for c in cells if c["status"] == "valid"]
    wins = sum(round(c["net_pct"], 10) > 0 for c in valid)
    adverse = [c["adverse_pct"] for c in valid if c["adverse_pct"] is not None]
    by_day = defaultdict(list)
    for row, cell in zip(rows, cells):
        by_day[row["session"]].append(cell)
    pairs = {}
    for session, group in by_day.items():
        nets = [c["net_pct"] for c in group if c["status"] == "valid"]
        # An unresolved sibling would make this day's average depend on what arrived first.
        if not nets or any(c["status"] in ("waiting", "missing") for c in group):
            continue
        base = _baseline(days[session], horizon, outcomes)
        if base is not None:
            pairs[session] = fmean(nets), base
    return {
        "horizon": horizon, "total": len(cells), **count, "wins": wins,
        "win_rate_pct": wins * 100 / len(valid) if valid else None,
        "avg_net_pct": _mean(c["net_pct"] for c in valid),
        "avg_index_spread_pct": _mean(c["index_spread_pct"] for c in valid),
        "paired": {"days": len(pairs), "tier_pct": _mean(a for a, _ in pairs.values()),
                   "base_pct": _mean(b for _, b in pairs.values()),
                   "delta_pct": _mean(a - b for a, b in pairs.values()),
                   "first": min(pairs, default=None), "last": max(pairs, default=None),
                   "interval": _interval(pairs, horizon, grid)},
        "adverse": {"count": len(adverse), "avg_pct": _mean(adverse), "worst_pct": min(adverse, default=None)},
    }


def _tier(key, title, recommendations, days, outcomes, grids):
    rows = [r for r in recommendations if r["tier"] == key]
    entries = [r["entry"] for r in rows]
    return {"key": key, "title": title, "count": len(rows), "days": len({r["session"] for r in rows}),
            "triggered": entries.count("filled"), "unfilled": entries.count("unfilled"),
            "unverified": entries.count("unknown") + entries.count("conflict"),
            "horizons": [_summary(rows, h, days, outcomes, grids[h]) for h in labels.HORIZONS]}


def report(db, market, version, *, as_of, policy_version):
    if market not in labels.COST_PCT:
        raise ValueError(f"Unsupported swing market: {market}")
    now = labels.utc_timestamp(as_of)
    if now is None:
        raise ValueError("Timezone required")
    if not isinstance(policy_version, str) or not policy_version:
        raise ValueError("Policy version required")

    schedule = calendar.exchange_schedule(market)
    recorded, ready, rejected = [], [], 0
    for run in _runs(db, market, version, now):
        decided = labels.utc_timestamp(run["decided_at"])
        if decided is None or decided > now:
            continue
        recorded.append(run["session_date"])
        if run["state"] != "complete" or run["kind"] != "object" or run["policy"] != policy_version:
            continue
        items, pos = _items(run), _position(schedule, run)
        if items is None or pos is None:
            rejected += 1
        else:
            ready.append((run, pos, items))

    chosen = _selected(db, [run["id"] for run, _, _ in ready]) if ready else {}
    sessions, days, plans, picks, others = [], {}, {}, [], []
    grids = {h: [] for h in labels.HORIZONS}
    first = None
    counts = dict(picked=0, no_pick=0, incomplete=0, partial=0)
    for run, pos, items in ready:
        day, members = run["session_date"], chosen.get(run["id"])
        grades = _grades(items, members) if members is not None else None
        if grades is None:
            rejected += 1
            continue
        found = [(run, *grade) for grade in grades if grade[1] in guidance.ACTIONABLE]
        # A selected name that could not be judged is not evidence of "no pick".
        gap = any(tier == "UNAVAILABLE" for _, tier, _ in grades)
        counts["picked" if found else "incomplete" if gap else "no_pick"] += 1
        counts["partial"] += bool(found and gap)
        sessions.append(day)
        picks.extend(found)
        others.extend((run, member, tier) for member, tier, _ in grades if tier in OBSERVED)
        first = pos if first is None else first
        for h in labels.HORIZONS:
            # Runs are in date order. Keep only the capped tail up to the latest matured one.
            if schedule["close"].iloc[pos + h - 1] <= now:
                grids[h] = max(first, pos + 1 - INTERVAL_SESSIONS), pos + 1
        days[day] = members
        plans[run["id"]] = {h: labels.plan_for(schedule, pos, h) for h in labels.HORIZONS}

    grids = {h: schedule.index[slice(*span)].strftime("%Y-%m-%d").tolist() if span else []
             for h, span in grids.items()}
    outcomes, marks = {}, {}
    members = {m["id"]: m for run, *_ in (*picks, *others) for m in chosen[run["id"]]}
    if members:
        outcomes = _labels(db, market, members, plans, now)
    if picks:
        last = max(plan.dates[-1] for run, *_ in picks for plan in plans[run["id"]].values())
        marks = _marks(db, market, schedule, {m["instrument_id"] for _, m, _, _ in picks},
                       picks[0][0]["session_date"], min(last, now.date().isoformat()), now)
    recommendations = []
    for run, member, tier, levels in picks:
        entry, opening, results = _outcomes(market, member, levels, plans[run["id"]], outcomes.get(member["id"], {}),
                                            marks, run["session_date"], now)
        recommendations.append({
            "session": run["session_date"], "ticker": member["ticker"], "name": member["name"],
            "rank": member["rank"], "tier": tier, "title": guidance.TITLES[tier], **levels,
            "entry": entry, "opening": opening, "outcomes": results})

    missing_runs = 0
    if sessions:
        planned = schedule.loc[sessions[0]:max(recorded)].index.strftime("%Y-%m-%d")
        missing_runs = len(set(planned) - set(recorded))
    recent = sorted(recommendations, key=lambda r: r["rank"])
    recent.sort(key=lambda r: r["session"], reverse=True)
    # Provisional checks annotate the recent rows only. They never populate a mark,
    # a label, an opening denominator or the frozen recommendation packet.
    by_key = {(r["session_date"], m["ticker"]): r["id"] for r, m, _, _ in picks}
    visible = [(by_key[r["session"], r["ticker"]], r) for r in recent[:RECENT]]
    checks = swing_openings.observations(db, market, {rid for rid, _ in visible}, now)
    for rid, row in visible:
        preview = swing_openings.check(market, row, checks.get((rid, row["ticker"])))
        if preview:
            row["opening_check"] = preview
    return {
        "market": market, "version": version, "policy_version": policy_version,
        "label_version": labels.VERSION, "cost_pct": labels.COST_PCT[market], "applied": False,
        "sessions": {"recorded": len(recorded), "tracked": len(sessions),
                     "untracked": len(recorded) - len(sessions), "rejected": rejected,
                     "missing_runs": missing_runs, **counts,
                     "first": sessions[0] if sessions else None, "last": sessions[-1] if sessions else None},
        "tiers": [_tier(key, guidance.TITLES[key], recommendations, days, outcomes, grids)
                  for key in guidance.ACTIONABLE],
        "observations": [_observed(key, others, plans, outcomes, now) for key in OBSERVED],
        "recent": recent[:RECENT], "recent_omitted": max(0, len(recent) - RECENT),
    }

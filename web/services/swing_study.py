"""Owner-only research. It consumes frozen inputs and existing labels, never live data."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
import json

from market_data.calendar import EASTERN
from scoring.swing_ranking import PICKS
from scoring.swing_study import PER_MEMBER, VERSION, axes
from web.services import decision_label_service as calendar
from web.services import swing_metrics as metrics
from web.services import swing_labels as labels


def _observed(db, market, version, now):
    """The study and the live policy have independent clocks and versions."""
    for row in db.execute("""
        SELECT id,session_date,cutoff_at,decided_at,json_extract(details_json,'$.study') AS study
        FROM swing_runs WHERE market=? AND version=? AND state='complete'
        AND json_extract(details_json,'$.study.version')=?
        AND julianday(decided_at)<=julianday(?) ORDER BY session_date
    """, (market, version, VERSION, now.isoformat())):
        header = json.loads(row["study"])
        checkpoint = labels.utc_timestamp(header.get("checkpoint_at"))
        cutoff, decided = (labels.utc_timestamp(row[key]) for key in ("cutoff_at", "decided_at"))
        day = row["session_date"]
        if (header.get("session") == day and header.get("market") == market
                and None not in (checkpoint, cutoff, decided) and checkpoint <= cutoff <= decided <= now):
            yield day, (row["id"], header)


def _project(day, trial, key):
    """A missing order is never cash. Only an explicit, verified empty list can mean cash."""
    missing = replace(day, complete=False, axis_count=0)
    if not day.complete or not day.eligible or not isinstance(trial, dict):
        return missing
    n, count = len(day.eligible), trial.get("covered")
    if (type(trial.get("expected")) is not int or trial["expected"] != n
            or type(count) is not int or not 0 <= count <= n):
        return missing
    missing.axis_count = count
    order = trial.get("order")
    if (trial.get("state") != "ready" or count < n * .9 or not isinstance(order, list)
            or not all(isinstance(s, str) for s in order) or len(set(order)) != len(order)):
        return missing
    base = day.ranks.get("B", [])
    ids = {day.symbols[i]: i for i in base}
    if (len(ids) != len(base) or set(order) - ids.keys()
            or base[:PICKS] != day.picks("B") or len(base) > count):
        return missing
    if key == "curve":
        if order and order != list(ids):
            return missing
    elif key in ("sec", "dart"):
        if order != [s for s in ids if s in order]:
            return missing
    elif len(order) != len(ids):
        return missing
    ranked = [ids[s] for s in order]
    return replace(day, axis_count=count, ranks={**day.ranks, "study": ranked},
                   selected={**day.selected, "study": ranked[:PICKS]})


def _compare(days, horizon, mature):
    baskets = [metrics.Basket.from_day(day, horizon) for day in days]
    stats = metrics._summarize(days, baskets, horizon, "study", mature)
    changed, paired_double = 0, []
    for day in days:
        if not day.complete:
            continue
        outcomes = day.outcomes[horizon]
        new_ids, base_ids = day.picks("study"), day.picks("B")
        new, base = metrics._returns(new_ids, outcomes), metrics._returns(base_ids, outcomes)
        if new is not None and base is not None:
            changed += set(new_ids) != set(base_ids)
            paired_double.append(new[1] - base[1])
    stats.update(changed_days=changed, double_vs_price_pct=metrics._mean(paired_double))
    return stats


def _member(ticker, records):
    """Expose only selected figures. No external HTML, raw responses or internal IDs."""
    item = {"ticker": ticker, "events": [], "flows": {}, "estimates": []}
    for key, record in records.items():
        if record.get("status") not in ("available", "partial"):
            continue
        details = record.get("details", {})
        if key in ("dart", "sec"):
            for event in details["events"]:
                transaction_types = [t["classification"] for t in event.get("transactions", [])
                                     if event.get("detail_status") == "verified"]
                item["events"].append({
                    "kind": event["classification"], "id": event["id"],
                    "date": (labels.utc_timestamp(event["accepted_at"]).tz_convert(EASTERN).strftime("%Y-%m-%d %H:%M ET")
                             if key == "sec" else date.fromisoformat(event["receipt_date"]).isoformat()),
                    "plan": event.get("plan_10b5_1"),
                    "buys": transaction_types.count("non_derivative_purchase"),
                    "sales": transaction_types.count("non_derivative_sale"),
                    "verified": event.get("detail_status") == "verified",
                    "contract": event.get("contract", {}).get("details", {}),
                    "document_status": event.get("contract", {}).get("status"),
                })
        elif key == "estimates":
            item["estimates"] = [p["period"] for p in details.get("projections", [])]
        elif key == "opinions":
            item.update(brokers=details.get("broker_pairs"), revision=details.get("median_revision"))
        elif key == "eps":
            item.update(eps=record.get("value"), eps_month=details.get("change_30d"),
                        analysts=details.get("analysts"), basis=details.get("methodology"))
        elif key == "finra":
            item.update(settled=record["as_of"], short=record.get("value"),
                        shares=details.get("current_short_position"), cycle=details.get("comparison_status"))
        elif "exposure" in record:
            item["flows"][key] = record["exposure"]
    return item


def _latest(db, run, market):
    rid, header = run
    members = []
    for ticker, raw in db.execute("""
        SELECT ticker,json_extract(features_json,'$.study') FROM swing_members
        WHERE run_id=? AND eligible=1 ORDER BY ticker
    """, (rid,)):
        members.append(_member(ticker, json.loads(raw) if raw else {}))
    return {"session": header["session"], "eligible": len(members), "members": members,
            "shared": header["shared"], "coverage": {k: header["coverage"][k] for k in PER_MEMBER[market]},
            "trials": {key: {k: v for k, v in trial.items() if k != "order"}
                       for key, trial in header["trials"].items()}, "checkpoint": header["checkpoint_at"]}


def report(db, market, version, now):
    """Read the fixed first 60 study sessions. Later successes never replace missing dates."""
    now = calendar.observation_cutoff(now)
    observed = dict(_observed(db, market, version, now))
    result = {"version": VERSION, "applied": False, "latest": None, "experiments": {}}
    if not observed:
        return result
    result["latest"] = _latest(db, observed[max(observed)], market)
    schedule = calendar.exchange_schedule(market)
    fixed, maturity = metrics.fixed_window(schedule, min(observed), db, market, version, now)
    if not fixed:
        # Near the end of a published calendar, keep already due horizons
        # visible without inventing a review date or shortening the window.
        fixed = [str(day.date()) for day in schedule.loc[min(observed):].index[:metrics.WINDOW]]
        if not fixed or fixed[0] != min(observed):
            return result
    deadline = None
    if (maturity is not None and
            schedule["close"].searchsorted(maturity) + metrics.REPAIR_SESSIONS < len(schedule)):
        deadline = metrics.repair_deadline(schedule, maturity)
    as_of = min(now, deadline) if deadline is not None else now
    mature = deadline is not None and now >= deadline
    days = metrics._read_days(db, market, version, schedule, fixed, as_of)
    result["window"] = {
        "start": fixed[0], "end": fixed[-1] if len(fixed) == metrics.WINDOW else None, "planned": metrics.WINDOW,
        "observations": sum(d in observed for d in fixed), "mature": mature,
        "deadline": deadline.isoformat() if deadline is not None else None,
    }
    result["first_exit"] = {
        str(h): str(schedule.index[days[0].position + h - 1].date())
        for h in labels.HORIZONS if days[0].position + h <= len(schedule)
    }
    prices = metrics._mean(day.price_coverage_pct for day in days)
    errors = metrics._conflict_errors(db, schedule, market, version, fixed, as_of) if mature else 0
    for key in axes(market):
        projected = [_project(day, observed.get(day.date, (None, {}))[1].get("trials", {}).get(key), key)
                     for day in days]
        horizons = {}
        for horizon in labels.HORIZONS:
            due = [d for d in projected if d.position + horizon <= len(schedule)
                   and schedule["close"].iloc[d.position + horizon - 1] <= as_of]
            horizons[str(horizon)] = _compare(due, horizon, mature)
        primary = horizons[str(metrics.PRIMARY)]
        ratio = metrics._pct(sum(day.axis_count for day in projected), sum(len(d.eligible) for d in days))
        gate = metrics._gate("study", primary, mature, ratio, prices, errors)
        if mature:
            gate["checks"]["double_cost_edge"] = metrics._positive(primary["double_vs_price_pct"])
            gate["status"] = "review" if all(gate["checks"].values()) else "fail"
        result["experiments"][key] = {"horizons": horizons, "gate": gate, "coverage_pct": ratio}
    return result

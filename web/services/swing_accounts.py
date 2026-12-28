"""Owner-only account projections derived from frozen evidence, without writes or external calls."""
from __future__ import annotations

from scoring.swing_accounts import BASE, COMMON, POLICIES, VERSION, Session, matched_horizons, replay
from web.services import decision_label_service as calendar
from web.services import swing_account_data as data
from web.services import swing_labels as labels


def _account(policy, tape, cost, latest, dates):
    account = replay(policy, tape, cost)
    samples = account["sessions"]
    for name, delay, rate in (("double", False, 2 * cost), ("lag", True, cost)):
        variant = replay(policy, tape[:samples], rate, delay=delay)
        account[f"{name}_pct"] = variant["net_pct"] if variant["sessions"] == samples else None
    for item in account["holdings"]:
        offset = item.pop("due_offset")
        item["due"] = dates[offset] if offset < len(dates) else None
    # This is a ranking, not an opening fill. Capital or existing lots can block it.
    ranked = latest.get(policy.signal)
    account["ranked"] = [a.ticker for a in ranked[:3]] if ranked is not None else None
    return account


def _chart(accounts):
    """End all lines at a common close. No carry-forward over an unresolved valuation."""
    n = min(len(a["path"]) for a in accounts)
    if n < 2:
        return None
    values = [[0.] + [p["net_pct"] for p in a["path"][:n]] for a in accounts]
    hi = max(1., max(max(row) for row in values))
    lo = min(-1., min(min(row) for row in values))

    def y(value):
        return 138 * (hi-value) / (hi-lo) + 6

    return {"high": hi, "low": lo, "zero": y(0), "start": accounts[0]["path"][0]["day"],
            "end": accounts[0]["path"][n-1]["day"], "lines": [
                " ".join(f"{736*i/n:.2f},{y(v):.2f}" for i, v in enumerate(row)) for row in values]}


def report(db, market, version, now):
    schedule = calendar.exchange_schedule(market)
    signals, prices, latest, recovered = data.inputs(db, market, version, now, schedule)
    cost = labels.COST_PCT[market]
    result = {"rules_version": VERSION, "policy_version": version, "applied": False,
              "market": market, "cost_pct": cost, "recorded": len(signals),
              "reconstructed": recovered, "accounts": []}
    if not signals:
        result["accounts"] = [_account(policy, [], cost, {}, []) for policy in POLICIES[market]]
        return result

    first, last = min(signals), max(signals)
    start = int(schedule.index.searchsorted(first))
    limit = data.valuation_limit(schedule, market, last)
    end = min(limit, int(schedule["close"].searchsorted(now, side="right")))
    dates = schedule.index[start:limit].strftime("%Y-%m-%d").tolist()
    tape = [Session(day, signals.get(day, {}), prices.get(day, {})) for day in dates[:max(0, end-start)]]
    accounts = [_account(spec, tape, cost, signals[last], dates) for spec in POLICIES[market]]
    common = _account(COMMON, tape, cost, signals[last], dates) if market == "KRX" else None
    baseline = accounts[0]
    assert baseline["key"] == BASE.key
    aligned = True
    shared_days = min(a["sessions"] for a in accounts)
    for a, policy in zip(accounts, POLICIES[market], strict=True):
        differences = [i for i, session in enumerate(tape[:a["sessions"]])
                       if (session.orders.get(policy.signal) is None) != (session.orders.get(BASE.signal) is None)]
        if differences and differences[0] < shared_days:
            aligned = False
        comparable = (a["through"] == baseline["through"] and a["net_pct"] is not None
                      and baseline["net_pct"] is not None and not differences)
        a["vs_base_pct"] = a["net_pct"] - baseline["net_pct"] if comparable else None
        a["unavailable"] = sum(day.get(policy.signal) is None for day in signals.values())
    result.update(first=first, last=last, last_close=tape[-1].day if tape else None,
                  last_inputs=latest.get("as_of"), eligible=latest.get("eligible"),
                  latest_reason=latest.get("reason"), accounts=accounts, common=common,
                  chart=_chart(accounts) if aligned else None, aligned=aligned,
                  paired=matched_horizons(tape, cost, labels.HORIZONS))
    return result

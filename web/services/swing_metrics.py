"""Daily swing cohorts, paired comparisons and one predeclared 60-session review."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
from itertools import islice
from math import isfinite
from statistics import fmean

import numpy as np
import pandas as pd

from web.services import decision_label_service as calendar
from web.services import swing_labels as labels

PRIMARY = 10
WINDOW = 60
BOOTSTRAPS = 2000
REPAIR_SESSIONS = 2
CASH = (0.0, 0.0, 0.0)
PRICE_COMPARISONS = frozenset(("C", "D", "study"))


def _mean(values):
    values = [v for v in values if v is not None]
    return float(fmean(values)) if values else None


def _pct(n, d):
    return n * 100.0 / d if d else None


def _positive(value):
    # Arithmetic noise from equivalent portfolio sums cannot establish an edge.
    return value is not None and round(value, 10) > 0


@dataclass
class Day:
    date: str
    position: int
    complete: bool
    symbols: dict = field(default_factory=dict)
    eligible: list = field(default_factory=list)
    ranks: dict = field(default_factory=lambda: defaultdict(list))
    selected: dict = field(default_factory=lambda: defaultdict(list))
    outcomes: dict = field(default_factory=lambda: defaultdict(dict))
    axis_count: int = 0
    comparison_complete: bool = True
    tickers: dict = field(default_factory=dict)
    price_coverage_pct: float = 0.

    def available(self, arm):
        return self.complete and (arm != "E" or self.comparison_complete)

    def picks(self, arm, excluded=None):
        if arm == "A":
            return self.eligible
        if excluded is None:
            return self.selected.get(arm, [])
        ranked = (mid for mid in self.ranks.get(arm, []) if self.symbols[mid] != excluded)
        return list(islice(ranked, 3))


def _returns(ids, outcomes):
    if not ids:
        return CASH
    values = [outcomes.get(mid) for mid in ids]
    if any(value is None for value in values):
        return None
    return tuple(map(fmean, zip(*values)))


@dataclass
class Basket:
    """Allow one-symbol sensitivity without rescanning the whole universe per exclusion."""

    count: int
    missing: int
    total: float
    by_symbol: dict
    index_total: float
    index_by_symbol: dict

    @classmethod
    def from_day(cls, day, horizon):
        contributions, indices = {}, {}
        total = missing = 0
        for mid in day.eligible:
            ret = day.outcomes[horizon].get(mid)
            net = ret[0] if ret is not None else None
            if net is None:
                missing += 1
            else:
                total += net
            contributions[day.symbols[mid]] = net
            indices[day.symbols[mid]] = ret[2] if ret is not None else None
        return cls(len(day.eligible), missing, total, contributions,
                   sum(value for value in indices.values() if value is not None), indices)

    def net(self, exclude=None, *, index=False):
        count, missing = self.count, self.missing
        total, contributions = ((self.index_total, self.index_by_symbol) if index
                                else (self.total, self.by_symbol))
        if exclude in contributions:
            count -= 1
            value = contributions[exclude]
            if value is None:
                missing -= 1
            else:
                total -= value
        if missing:
            return None
        return total / count if count else 0.0


def _comparison(deltas, horizon):
    available = [value for value in deltas if value is not None]
    result = {"days": len(available), "mean_pct": _mean(available),
              "ci_low_pct": None, "ci_high_pct": None}
    if len(available) < 2 * horizon:
        return result
    # Resample contiguous scheduled dates, including holes. Within each bootstrap
    # sample the denominator counts only real, paired observations.
    n = len(deltas)
    values = np.array([np.nan if x is None else x for x in deltas])
    rng = np.random.default_rng(19745)
    blocks = (n + horizon - 1) // horizon
    starts = rng.integers(n, size=(BOOTSTRAPS, blocks, 1))
    indices = ((starts + np.arange(horizon)) % n).reshape(BOOTSTRAPS, -1)[:, :n]
    sampled = values[indices]
    counts = np.isfinite(sampled).sum(axis=1)
    means = np.nansum(sampled, axis=1)[counts > 0] / counts[counts > 0]
    if len(means) == BOOTSTRAPS:
        result["ci_low_pct"], result["ci_high_pct"] = map(float, np.percentile(means, [2.5, 97.5]))
    return result


def _nonoverlap(days, net, horizon):
    phases = []
    for phase in range(min(horizon, len(days))):
        returns = []
        wealth = peak = 1.0
        drawdown = 0.0
        next_position = -1
        for i in range(phase, len(days), horizon):
            day = days[i]
            if day.position < next_position:
                continue
            next_position = day.position + horizon
            value = net[i]
            if value is None:
                # An unobserved result breaks the observed equity curve.
                wealth = peak = 1.0
                continue
            returns.append(value)
            wealth *= max(0.0, 1 + value / 100)
            peak = max(wealth, peak)
            drawdown = max(drawdown, (1 - wealth / peak) * 100)
        phases.append({"offset": phase, "valid_days": len(returns), "avg_net_pct": _mean(returns),
                       "max_drawdown_pct": drawdown if returns else None})
    return phases


def _display_names(days):
    """Keep renames together and distinguish reused symbols without exposing internal IDs."""
    history, owners = defaultdict(dict), defaultdict(set)
    for day in days:
        for mid, instrument in day.symbols.items():
            ticker = day.tickers.get(mid, instrument)
            history[instrument].setdefault(ticker, day.date)
            owners[ticker].add(instrument)
    return {
        instrument: " → ".join(tickers) + (
            f" ({min(tickers.values())})" if any(len(owners[t]) > 1 for t in tickers) else ""
        )
        for instrument, tickers in history.items()
    }


def _sensitivity(days, baskets, horizon, arm, names):
    """Drop one instrument across all dates. Re-rank both portfolios and shrink the basket."""
    worst = {"net": None, "index": None, "basket": None, "price": None}
    failed, worst_ticker = [], None
    symbols, portfolios = set(), []
    for day, basket in zip(days, baskets):
        if not day.available(arm):
            continue
        symbols.update(day.symbols.values())
        outcomes = day.outcomes[horizon]
        ids = day.picks(arm)
        base = _returns(ids, outcomes)
        # Only a deleted top-three member can change the top-three selection.
        alternate = {}
        for mid in ids:
            symbol = day.symbols[mid]
            remaining = day.picks(arm, symbol)
            alternate[symbol] = (_returns(remaining, outcomes), bool(remaining))
        base_price, alternate_price = None, {}
        if arm in PRICE_COMPARISONS:
            price_ids = day.picks("B")
            base_price = _returns(price_ids, outcomes)
            for mid in price_ids:
                symbol = day.symbols[mid]
                alternate_price[symbol] = _returns(day.picks("B", symbol), outcomes)
        portfolios.append((basket, (base, bool(ids)), alternate, base_price, alternate_price))
    rows = []
    for symbol in sorted(symbols, key=names.get):
        nets, indices, basket_deltas, price_deltas = [], [], [], []
        for basket, base, alternate, base_price, alternate_price in portfolios:
            value, invested = alternate.get(symbol, base)
            if value is None:
                continue
            nets.append(value[0])
            index = value[2] if invested else basket.net(symbol, index=True)
            if index is not None:
                indices.append(value[0] - index)
            benchmark = basket.net(symbol)
            if benchmark is not None:
                basket_deltas.append(value[0] - benchmark)
            if arm in PRICE_COMPARISONS:
                price = alternate_price.get(symbol, base_price)
                if price is not None:
                    price_deltas.append(value[0] - price[0])
        series = {"net": nets, "index": indices, "basket": basket_deltas}
        if arm in PRICE_COMPARISONS:
            series["price"] = price_deltas
        passed = True
        for key, values in series.items():
            mean = _mean(values)
            if len(values) < 0.9 * len(days) or not _positive(mean):
                passed = False
            if mean is not None and (worst[key] is None or mean < worst[key]):
                worst[key] = mean
                if key == "basket":
                    worst_ticker = names[symbol]
        if not passed:
            failed.append(names[symbol])
        rows.append({"ticker": names[symbol], "passed": passed,
                     "days": {k: len(v) for k, v in series.items()},
                     "mean_pct": {k: _mean(v) for k, v in series.items()}})
    return {"tested": len(symbols), "passed": bool(symbols) and not failed,
            "rows": rows,
            "worst_mean_pct": worst, "worst_basket_ticker": worst_ticker, "failed": failed}


def _ticker_weights(day, ids):
    if not ids:
        return {None: 1.0}
    return {day.symbols[mid]: 1.0 / len(ids) for mid in ids}


def _summarize(days, baskets, horizon, arm, mature):
    names = _display_names(days)
    net, doubled, index_spread, doubled_spread, basket_delta, price_delta = [], [], [], [], [], []
    allocation, turnovers, previous = Counter(), [], None
    picked = cash = valid_picked = wins = 0
    for day, basket in zip(days, baskets):
        value = ref = price = index = None
        if day.available(arm):
            ids = day.picks(arm)
            picked += bool(ids)
            cash += not ids
            value = _returns(ids, day.outcomes[horizon])
            valid_picked += bool(ids and value is not None)
            wins += bool(ids and value is not None and value[0] > 0)
            # No picks means a cash return of zero. The independent basket and
            # the venue index still moved. Do not replace missing comparators with cash.
            ref = basket.net()
            index = value[2] if ids and value else basket.net(index=True)
            price = _returns(day.picks("B"), day.outcomes[horizon])
            weights = _ticker_weights(day, ids)
            if ids:
                allocation.update(weights)
            if previous is not None:
                turnovers.append(50 * sum(abs(weights.get(s, 0) - previous.get(s, 0))
                                          for s in weights.keys() | previous.keys()))
            previous = weights
        else:
            previous = None
        net.append(value[0] if value is not None else None)
        doubled.append(value[1] if value is not None else None)
        index_spread.append(value[0] - index if value is not None and index is not None else None)
        doubled_spread.append(value[1] - index if value is not None and index is not None else None)
        basket_delta.append(value[0] - ref if value is not None and ref is not None else None)
        price_delta.append(value[0] - price[0] if value is not None and price is not None else None)
    valid = sum(v is not None for v in net)
    phases = _nonoverlap(days, net, horizon)
    drawdowns = [row["max_drawdown_pct"] for row in phases if row["max_drawdown_pct"] is not None]
    sensitivity = None
    if mature and horizon == PRIMARY and arm not in ("A", "E"):
        sensitivity = _sensitivity(days, baskets, horizon, arm, names)
    return {
        "planned_days": len(days), "valid_days": valid, "missing_days": len(days) - valid,
        "coverage_pct": _pct(valid, len(days)), "picked_days": picked, "valid_picked_days": valid_picked,
        "win_rate_pct": _pct(wins, valid_picked), "wins": wins,
        "cash_days": cash, "avg_net_pct": _mean(net), "avg_double_cost_net_pct": _mean(doubled),
        "avg_index_spread_pct": _mean(index_spread), "avg_double_cost_index_spread_pct": _mean(doubled_spread),
        "vs_basket": _comparison(basket_delta, horizon),
        "vs_price": _comparison(price_delta, horizon), "distinct_tickers": len(allocation),
        "turnover_pct": _mean(turnovers), "max_drawdown_pct": max(drawdowns, default=None),
        "concentration_pct": _pct(max(allocation.values(), default=0), sum(allocation.values())),
        "most_selected_ticker": names[allocation.most_common(1)[0][0]] if allocation else None,
        "nonoverlap": phases, "leave_one_out": sensitivity,
    }


def _read_days(db, market, version, schedule, dates, as_of):
    if not dates:
        return []
    args = (market, version, dates[0], dates[-1])
    where = "r.market=? AND r.version=? AND r.session_date BETWEEN ? AND ?"
    days = {}
    for day in dates:
        pos = int(schedule.index.get_loc(pd.Timestamp(day)))
        days[day] = Day(day, position=pos, complete=False)
    runs = {}
    for row in db.execute(f"SELECT r.* FROM swing_runs r WHERE {where}", args):
        day = days.get(row["session_date"])
        if day is None:
            continue
        position = labels.entry_position(schedule, row)
        if position is None:
            continue
        if max(labels.utc_timestamp(row[k]) for k in ("cutoff_at", "decided_at")) > as_of:
            continue
        if row["state"] == "complete":
            proof = json.loads(row["details_json"]).get("price_evidence") or {}
            if not isinstance(proof, dict):
                continue
            coverage = proof.get("coverage_pct")
            if (proof.get("weekly_complete") is not True or type(coverage) not in (int, float)
                    or not 0 <= coverage <= 100):
                # A surviving watchlist is still observable. It cannot stand in
                # for the weekly cross section, even on a no-candidate day.
                continue
            day.position = position
            day.complete = True
            day.price_coverage_pct = coverage
            runs[row["id"]] = day
    if not runs:
        return list(days.values())
    axis = "flow" if market == "KRX" else "news"
    for row in db.execute(f"""
        SELECT m.id,m.run_id,m.ticker,m.instrument_id,m.{axis} axis,
               json_extract(m.features_json, '$.comparison.status') AS comparison_status
        FROM swing_members m
        JOIN swing_runs r ON r.id=m.run_id WHERE {where} AND m.eligible=1
    """, args):
        day = runs.get(row["run_id"])
        if day is not None:
            day.symbols[row["id"]] = row["instrument_id"]
            day.tickers[row["id"]] = row["ticker"]
            day.eligible.append(row["id"])
            day.comparison_complete &= row["comparison_status"] == "available"
            day.axis_count += isinstance(row["axis"], (int, float)) and isfinite(row["axis"])
    for row in db.execute(f"""
        SELECT k.run_id,k.member_id,k.arm,k.selected FROM swing_ranks k
        JOIN swing_runs r ON r.id=k.run_id
        WHERE {where} AND k.arm<>'A' ORDER BY k.run_id,k.arm,k.rank,k.member_id
    """, args):
        day = runs.get(row["run_id"])
        if day is not None and row["member_id"] in day.symbols:
            day.ranks[row["arm"]].append(row["member_id"])
            if row["selected"]:
                day.selected[row["arm"]].append(row["member_id"])
    for row in db.execute(f"""
        SELECT m.run_id,l.member_id,l.horizon,l.net_pct,l.double_cost_net_pct,l.index_pct
        FROM swing_runs r JOIN swing_members m ON m.run_id=r.id
        JOIN swing_labels l ON l.member_id=m.id
        WHERE {where} AND m.eligible=1 AND l.label_version=?
          AND l.observed_at<=? AND l.exit_at<=?
    """, (*args, labels.VERSION, as_of.isoformat(), as_of.isoformat())):
        day = runs.get(row["run_id"])
        if day is not None:
            day.outcomes[row["horizon"]][row["member_id"]] = (
                row["net_pct"], row["double_cost_net_pct"], row["index_pct"])
    return list(days.values())


def _conflict_errors(db, schedule, market, version, dates, as_of):
    """A displayed observation or recorded entry on a conflicting symbol fails review."""
    if not dates:
        return 0
    conflicts = db.execute("""
        SELECT d.action,m.ticker,r.cutoff_at,r.session_date
        FROM swing_decisions d JOIN swing_members m ON m.id=d.member_id
        JOIN swing_runs r ON r.id=m.run_id
        WHERE r.market=? AND r.version=? AND d.direction='CONFLICT'
        AND r.session_date BETWEEN ? AND ? AND julianday(r.decided_at)<=julianday(?)
    """, (market, version, dates[0], dates[-1], as_of.isoformat())).fetchall()
    errors = 0
    for action, ticker, cutoff, day in conflicts:
        end = min(schedule.at[pd.Timestamp(day), "close"], as_of).isoformat()
        violating = db.execute("""
            SELECT 1 FROM (
                SELECT market,ticker,created_at FROM paper_trades WHERE side='BUY'
                UNION ALL SELECT market,ticker,created_at FROM positions
            ) WHERE market=? AND ticker=?
            AND julianday(created_at) BETWEEN julianday(?) AND julianday(?) LIMIT 1
        """, (market, ticker, cutoff, end)).fetchone()
        errors += int(action == "OBSERVE" or violating is not None)
    return errors


def _gate(arm, stats, mature, axis_coverage, price_coverage, conflict_errors=0):
    if arm in ("A", "E"):
        return {"status": "reference", "checks": {}}
    if not mature:
        return {"status": "collecting", "checks": {}}
    required = 0.90 * WINDOW
    checks = {
        "no_conflicting_entry": conflict_errors == 0,
        "price_coverage_90pct": price_coverage is not None and price_coverage >= 90,
        "coverage_90pct": stats["valid_days"] >= required,
        "basket_pair_coverage_90pct": stats["vs_basket"]["days"] >= required,
        "valid_picked_days_30": stats["valid_picked_days"] >= 30,
        "positive_net": _positive(stats["avg_net_pct"]),
        "positive_index_spread": _positive(stats["avg_index_spread_pct"]),
        "basket_ci_lower_positive": _positive(stats["vs_basket"]["ci_low_pct"]),
        "leave_one_out_positive": stats["leave_one_out"]["passed"],
    }
    if arm in PRICE_COMPARISONS:
        checks.update(price_pair_coverage_90pct=stats["vs_price"]["days"] >= required,
                      price_ci_lower_positive=_positive(stats["vs_price"]["ci_low_pct"]),
                      axis_coverage_90pct=axis_coverage is not None and axis_coverage >= 90)
    return {"status": "pass" if all(checks.values()) else "fail", "checks": checks}


def fixed_window(schedule, start, db, market, version, as_of):
    if start is None:
        return [], None
    pos = int(schedule.index.searchsorted(pd.Timestamp(start)))
    if pos + WINDOW + max(labels.HORIZONS) > len(schedule):
        return [], None
    dates = [t.date().isoformat() for t in schedule.index[pos:pos + WINDOW]]
    # Even a no-pick/unavailable 60th day gets twenty further exchange sessions.
    last_exit = pos + WINDOW - 1 + max(labels.HORIZONS)
    for row in db.execute("""
        SELECT decided_at,cutoff_at FROM swing_runs
        WHERE market=? AND version=? AND session_date BETWEEN ? AND ?
    """, (market, version, dates[0], dates[-1])):
        clocks = [labels.utc_timestamp(row[k]) for k in ("decided_at", "cutoff_at")]
        if any(t is None or t > as_of for t in clocks):
            continue
        entry = labels.entry_position(schedule, row)
        if entry is not None:
            last_exit = max(last_exit, entry + max(labels.HORIZONS) - 1)
    if last_exit >= len(schedule):
        return dates, None
    return dates, schedule["close"].iloc[last_exit]


def repair_deadline(schedule, maturity):
    """Two additional venue sessions for missing labels, including post-close settlement."""
    i = int(schedule["close"].searchsorted(maturity)) + REPAIR_SESSIONS
    return schedule["close"].iloc[min(i, len(schedule) - 1)] + pd.Timedelta(hours=4)


def build_report(db, market, version, as_of, *, adjudicating=False):
    # Hold a consistent SQLite read snapshot while a concurrent refresh may insert labels.
    db.execute("SAVEPOINT swing_report")
    try:
        return _read_report(db, market, version, as_of, adjudicating=adjudicating)
    finally:
        db.execute("RELEASE swing_report")


def _read_report(db, market, version, as_of, *, adjudicating):
    if market not in labels.COST_PCT:
        raise ValueError(f"Unsupported swing market: {market}")
    schedule = calendar.exchange_schedule(market)
    start = db.execute("""
        SELECT MIN(session_date) FROM swing_runs WHERE market=? AND version=?
        AND julianday(decided_at) <= julianday(?)
    """, (market, version, as_of.isoformat())).fetchone()[0]
    fixed, maturity = fixed_window(schedule, start, db, market, version, as_of)
    mature = maturity is not None and maturity <= as_of
    if fixed and not mature:
        last = int(schedule["close"].searchsorted(as_of, side="right"))
        first = int(schedule.index.get_loc(pd.Timestamp(fixed[0])))
        # Include up to 20 extra preceding sessions so every horizon can display 60 due dates.
        dates = [d.date().isoformat() for d in schedule.index[max(first, last - 80):last]]
    else:
        dates = fixed
    days = _read_days(db, market, version, schedule, dates, as_of)
    arms = ("A", "B", "C" if market == "KRX" else "D", "E")
    horizons = {}
    axis_coverage = price_coverage = None
    for horizon in labels.HORIZONS:
        due = [day for day in days if day.position + horizon <= len(schedule)
               and schedule["close"].iloc[day.position + horizon - 1] <= as_of][-WINDOW:]
        baskets = [Basket.from_day(day, horizon) for day in due]
        if horizon == PRIMARY:
            axis_coverage = _pct(sum(d.axis_count for d in due), sum(len(d.eligible) for d in due))
            price_coverage = _mean(d.price_coverage_pct for d in due)
        horizons[str(horizon)] = {arm: _summarize(due, baskets, horizon, arm, mature) for arm in arms}
        for stats in horizons[str(horizon)].values():
            stats.update(from_date=due[0].date if due else None, to_date=due[-1].date if due else None)
    frozen = db.execute("""
        SELECT observed_at,gates_json,evidence_json FROM swing_adjudications
        WHERE market=? AND version=? AND label_version=? AND observed_at<=?
    """, (market, version, labels.VERSION, as_of.isoformat())).fetchone()
    conflict_errors = _conflict_errors(db, schedule, market, version, fixed, as_of)
    if frozen:
        gates = json.loads(frozen["gates_json"])
    elif adjudicating:
        gates = {arm: _gate(arm, horizons[str(PRIMARY)][arm], mature, axis_coverage,
                            price_coverage, conflict_errors) for arm in arms}
    else:
        status = "awaiting_review" if mature else "collecting"
        gates = {arm: {"status": "reference" if arm in ("A", "E") else status, "checks": {}} for arm in arms}
    failures = {}
    if dates:
        failures = dict(db.execute("""
            SELECT f.reason,COUNT(*) FROM swing_runs r JOIN swing_members m ON m.run_id=r.id
            JOIN swing_label_failures f ON f.member_id=m.id AND f.label_version=?
            LEFT JOIN swing_labels l ON l.member_id=m.id AND l.label_version=f.label_version
                AND l.horizon=f.horizon AND l.observed_at<=?
            WHERE r.market=? AND r.version=? AND r.session_date BETWEEN ? AND ?
                AND f.observed_at<=? AND l.member_id IS NULL GROUP BY f.reason
        """, (labels.VERSION, as_of.isoformat(), market, version, dates[0], dates[-1], as_of.isoformat())))
    return {
        "market": market, "version": version, "label_version": labels.VERSION,
        "round_trip_cost_pct": labels.COST_PCT[market], "bootstrap_samples": BOOTSTRAPS,
        "primary_horizon": PRIMARY, "gate_as_of": frozen["observed_at"] if frozen else None,
        "gate_evidence": json.loads(frozen["evidence_json"]) if frozen else None,
        "conflicting_entries": conflict_errors, "price_coverage_pct": price_coverage,
        "label_failures": failures, "window": {
            "start": fixed[0] if fixed else None, "end": fixed[-1] if fixed else None,
            "planned_sessions": WINDOW, "matures_at": maturity.isoformat() if maturity is not None else None,
            "repair_deadline": repair_deadline(schedule, maturity).isoformat() if maturity is not None else None,
            "mature": bool(mature), "mode": "fixed" if mature else "rolling",
        }, "horizons": horizons, "gates": gates, "axis_coverage_pct": axis_coverage,
        "caveats": [
            "Each return is a percentage-point, price-only cohort result. Cash days earn zero. "
            "A missing run or any missing selected outcome stays missing.",
            "The basket holds all eligible instruments at equal weight, including on an arm's cash days. "
            "The index follows selected instruments' boards or the equal-weight basket's boards on cash days.",
            "Turnover is mean one-way change between adjacent planned allocations including cash. "
            "Concentration is the largest instrument share of invested daily allocations.",
            "Drawdown is the worst observed non-overlapping phase drawdown. A missing label breaks "
            "the equity curve. Overlapping cohort returns are never compounded.",
            "The fixed review uses 2,000 paired circular date-block bootstrap samples of holding-period "
            "length. Five and twenty sessions are secondary. A passing result is research evidence only.",
            "Raw equity bars need confirmed split status. Split, halt, stale, missing, duplicate or "
            "inconsistent bars and unexplained overnight moves beyond a 1.8x ratio lack a label.",
        ],
    }

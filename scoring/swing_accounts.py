"""Long-only research accounts. Pure exchange-day replay, never broker positions.

An observation is the entire ranked list at the cutoff. None means unavailable,
() is an observed empty list. A mark is the official open and close of a later,
completed exchange session; neither price participates in selection.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from math import isfinite
from statistics import fmean
from typing import NamedTuple

VERSION = "swing-accounts-v1"
SLOTS = 3
EPS = 1e-12


class Policy(NamedTuple):
    key: str
    title: str
    signal: str
    horizon: int
    concentrated: bool = False


BASE = Policy("base-allow-10", "가격 10일 분산", "base", 10)
POLICIES = {
    "KRX": (BASE, Policy("trendmix-slots-5", "추세 복합 5일", "trendmix", 5, True),
            Policy("vol-allow-20", "저변동 20일", "lowvol", 20)),
    "US": (BASE, Policy("base-allow-20", "가격 20일 분산", "base", 20),
           Policy("base-slots-20", "가격 20일 집중", "base", 20, True)),
}
COMMON = Policy("common-slots-5", "코스피 공통 기준 5일", "common", 5, True)


class Asset(NamedTuple):
    instrument: str
    ticker: str
    benchmark: str


class Bar(NamedTuple):
    opening: float
    close: float
    # Raw, as-traded prices only. Adjust units of previously owned lots.
    split: float = 1.
    halted: bool = False
    ticker: str | None = None


@dataclass(frozen=True)
class Session:
    day: str
    orders: dict[str, tuple[Asset, ...] | None]
    prices: dict[str, Bar]


@dataclass
class _Lot:
    asset: Asset
    entered: str
    due: int
    amount: float
    units: float
    index_units: float


def targets(policy, order, owned):
    """Make the opening list before seeing this session's prices or sales."""
    if not order:
        return ()
    if (len({a.instrument for a in order}) != len(order)
            or len({a.ticker for a in order}) != len(order)):
        raise ValueError("Duplicate ranked security")
    if not policy.concentrated:
        return order[:SLOTS]
    held = {a.instrument for a in owned}
    tickers = {a.ticker for a in owned}
    return tuple(a for a in order if a.instrument not in held and a.ticker not in tickers)[:SLOTS-len(held)]


def _problem(bar):
    if bar is None:
        return "missing"
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(x) and x > 0
               for x in (bar.opening, bar.close, bar.split)):
        return "invalid"
    return None


class _Book:
    """Each lot has a matching index lot with identical dates and cash fraction."""

    def __init__(self, policy, fee):
        self.policy = policy
        self.fee = fee
        self.cash = self.index_cash = self.nav = self.index_nav = self.peak = 1.
        self.max_draw = self.fees = self.invested = self.realized = 0.
        self.lots = []
        self.counts = Counter()
        self.path = []
        self.history = []
        self.previous = {}

    def advance(self, i, today, order, *, waiting=False):
        """Stop *before* mutating the book if any required mark is unverified."""
        marks = today.prices
        picks = targets(self.policy, order, [lot.asset for lot in self.lots]) if self.cash > EPS else ()
        owned = {lot.asset for lot in self.lots}
        issues = {}
        for asset in sorted(owned.union(picks)):
            quote = marks.get(asset.instrument)
            if _problem(quote) or (quote.ticker is not None and quote.ticker != asset.ticker):
                issues[asset.ticker] = "price"
                continue
            if quote.halted and asset not in owned:
                continue
            bench = marks.get(asset.benchmark)
            if _problem(bench) or bench.halted:
                issues[asset.benchmark] = "benchmark"
                continue
            if asset in owned:
                # A second evidence path can start mid-holding. Apply the same
                # gap check across its boundary as within the label history.
                for key, bar in ((asset.instrument, quote), (asset.benchmark, bench)):
                    if not 1 / 1.8 <= bar.opening * bar.split / self.previous[key].close <= 1.8:
                        issues[asset.ticker if key == asset.instrument else key] = "discontinuity"
        if issues:
            ticker, reason = next(iter(issues.items()))
            return {"day": today.day, "ticker": ticker, "reason": reason,
                    "other_count": len(issues) - 1}

        if waiting:
            self.counts["delay_start"] += 1
        elif order is None:
            self.counts["missing"] += 1
        elif not order:
            self.counts["empty"] += 1
        elif not picks:
            self.counts["blocked"] += 1

        for lot in self.lots:
            lot.units *= marks[lot.asset.instrument].split
        if picks:
            if self.policy.concentrated:
                share = self.cash / (SLOTS - len(self.lots))
            else:
                share = min(self.cash, self.nav / self.policy.horizon) / len(picks)
            index_share = self.index_cash * (share / self.cash)
            invested = share / (1. + self.fee)
            bought = False
            for asset in picks:
                quote = marks[asset.instrument]
                if quote.halted:
                    self.counts["unfilled"] += 1
                    continue
                self.lots.append(_Lot(asset, today.day, i + self.policy.horizon - 1,
                                       invested, invested / quote.opening,
                                       index_share / (1. + self.fee) / marks[asset.benchmark].opening))
                self.cash -= share
                self.index_cash -= index_share
                self.fees += invested * self.fee
                self.counts["buys"] += 1
                self.counts["repeated"] += int(asset in owned)
                bought = True
            self.counts["entries"] += int(bought)
        if min(self.cash, self.index_cash) < -1e-10:
            raise ArithmeticError("Research account overspent")
        self.cash, self.index_cash = max(0., self.cash), max(0., self.index_cash)

        carry = []
        stock = index_stock = 0.
        for lot in self.lots:
            quote = marks[lot.asset.instrument]
            value = lot.units * quote.close
            paired = lot.index_units * marks[lot.asset.benchmark].close
            stock += value
            index_stock += paired
            if i < lot.due or quote.halted:
                self.counts["deferred"] += int(i >= lot.due)
                carry.append(lot)
        self.nav = self.cash + stock
        self.index_nav = self.index_cash + index_stock
        self.invested += stock / self.nav
        self.peak = max(self.peak, self.nav)
        self.max_draw = max(self.max_draw, 1 - self.nav / self.peak)
        # The maturity close is still exposed today. Proceeds are spendable tomorrow.
        for lot in self.lots:
            quote = marks[lot.asset.instrument]
            if i < lot.due or quote.halted:
                continue
            value = lot.units * quote.close
            self.cash += value
            self.index_cash += lot.index_units * marks[lot.asset.benchmark].close
            debit = lot.amount * (1 + self.fee)
            self.realized += value - debit
            self.counts["closed"] += 1
            self.counts["wins"] += int(value > debit)
            self.history.append({"ticker": lot.asset.ticker, "entry": lot.entered, "exit": today.day,
                                 "return_pct": 100 * (value / debit - 1)})
        self.lots = carry
        self.previous = marks
        self.path.append({"day": today.day, "net_pct": 100 * (self.nav - 1),
                          "index_pct": 100 * (self.index_nav - 1)})
        return None

    def result(self, sessions, pending):
        days = len(self.path)
        counts = self.counts
        usable = days > counts["missing"] + counts["delay_start"]
        last = self.path[-1] if usable else {}
        holdings = []
        for lot in self.lots:
            price = sessions[days-1].prices[lot.asset.instrument]
            holdings.append({"ticker": lot.asset.ticker, "entry": lot.entered,
                             "due_offset": lot.due, "remaining": max(lot.due + 1 - days, 0),
                             "weight_pct": 100 * lot.units * price.close / self.nav})
        return {
            "key": self.policy.key, "title": self.policy.title, "horizon": self.policy.horizon,
            "concentrated": self.policy.concentrated, "sessions": days,
            "through": self.path[-1]["day"] if days else None, "pending": pending,
            "net_pct": last.get("net_pct"), "index_pct": last.get("index_pct"),
            "vs_index_pct": 100 * (self.nav - self.index_nav) if usable else None,
            "drawdown_pct": 100 * self.max_draw if usable else None,
            "exposure_pct": 100 * self.invested / days if usable else None,
            "cash_pct": 100 * self.cash / self.nav if usable else None,
            "win_rate_pct": 100 * counts["wins"] / counts["closed"] if counts["closed"] else None,
            "fees_pct": 100 * self.fees, "realized_pct": 100 * self.realized,
            "path": self.path if usable else [], "holdings": holdings, "recent": self.history[-10:][::-1],
            "unpriced_days": len(sessions) - days,
            "overdue": sum(lot.due < len(sessions) for lot in self.lots),
            **{k: counts[k] for k in ("missing", "empty", "blocked", "buys", "entries", "closed",
                                        "repeated", "unfilled", "deferred")},
        }


def replay(policy: Policy, sessions: list[Session], cost_pct: float, *, delay=False):
    """Run to the last priceable close. Open lots never get a fictitious end sale."""
    if not isinstance(policy.horizon, int) or policy.horizon < 1:
        raise ValueError("Invalid holding period")
    if not isfinite(cost_pct) or cost_pct < 0:
        raise ValueError("Invalid round trip cost")
    book = _Book(policy, cost_pct / 100.)
    pending = None
    for i, today in enumerate(sessions):
        if i and today.day <= sessions[i-1].day:
            raise ValueError("Out-of-order exchange sessions")
        source = i - int(delay)
        signal = sessions[source].orders.get(policy.signal) if source >= 0 else None
        pending = book.advance(i, today, signal, waiting=source < 0)
        if pending:
            break
    return book.result(sessions, pending)


def _one_entry(sessions, start, picks, horizon, fee):
    """Isolate a single entry cohort, with the same split, halt and cost handling as the books."""
    book = _Book(BASE._replace(horizon=horizon, concentrated=True), fee)
    for offset in range(len(sessions) - start):
        if book.advance(offset, sessions[start + offset], picks if offset == 0 else ()):
            return None
        if not book.lots:
            return [r["return_pct"] for r in book.history]
    return None


def matched_horizons(sessions: list[Session], cost_pct: float, horizons=(5, 10, 20)):
    """Compare the same base selections on the same days, with equal weight per entry day.

    No daily selection can enter one average but be absent from another.
    These are individual returns, not the growth of a funded account.
    """
    if not isfinite(cost_pct) or cost_pct < 0:
        raise ValueError("Invalid round trip cost")
    returns = {h: [] for h in horizons}
    pending = immature = trades = 0
    for i, session in enumerate(sessions):
        picks = targets(BASE, session.orders.get(BASE.signal), ())
        if not picks:
            continue
        if i + max(horizons) > len(sessions):
            immature += 1
            continue
        outcomes = {h: _one_entry(sessions, i, picks, h, cost_pct / 100.) for h in horizons}
        if not all(outcomes.values()):
            pending += 1
            continue
        trades += len(outcomes[BASE.horizon])
        for h, values in outcomes.items():
            returns[h].append(fmean(values))

    base = returns[BASE.horizon]
    rows = []
    for horizon, values in returns.items():
        diff = [x - y for x, y in zip(values, base, strict=True)]
        rows.append({"horizon": horizon, "mean_pct": fmean(values) if values else None,
                     "vs_10_pct": fmean(diff) if values else None,
                     "better_days": sum(d > 0 for d in diff)})
    return {"days": len(base), "trades": trades, "pending": pending, "immature": immature, "rows": rows}

"""Predeclared cross-sectional comparison. No orders, network or ledger state."""
from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean, pstdev

PICKS = 3
ADDITIONAL_WEIGHT = .5
CONSENSUS_THRESHOLD = .65


@dataclass(frozen=True)
class Rank:
    ticker: str
    arm: str
    score: float
    rank: int
    selected: bool


def _standardize(values):
    """Use only observed exposures. A missing adjustment contributes zero."""
    if not values:
        return {}
    avg = fmean(values.values())
    sd = pstdev(values.values())
    return {key: (value - avg) / sd if sd else 0. for key, value in values.items()}


def rank(market: str, members: list[dict]) -> list[Rank]:
    if market not in ("KRX", "US"):
        raise ValueError("unknown market")
    pool = {m["ticker"]: m for m in members if m["eligible"]}
    relative = {key: m["ret20"] - m["index_ret20"] for key, m in pool.items()}
    strength = _standardize(relative)
    qualified = {key: delta for key, delta in relative.items()
                 if delta > 0 and pool[key]["ret20"] > 0}
    if market == "KRX":
        axis = "C"
        adjustment = _standardize({key: m["flow"] for key, m in pool.items()
                                   if m.get("flow") is not None})
    else:
        axis = "D"
        adjustment = {key: m["news"] for key, m in pool.items() if m.get("news") is not None}
    arms = {
        "A": {key: 1. / len(pool) for key in pool},
        "B": qualified,
        axis: {key: strength[key] + ADDITIONAL_WEIGHT * adjustment.get(key, 0.) for key in qualified},
        "E": {key: m["legacy_score"] for key, m in pool.items()
              if m.get("legacy_score") is not None and m["legacy_score"] >= CONSENSUS_THRESHOLD
              and m.get("buy_consensus") and not m.get("sell_consensus")},
    }
    ranks = []
    for arm, values in arms.items():
        ordered = sorted(values, key=lambda key: (
            -values[key], -pool[key]["liquidity"], pool[key]["instrument_id"],
        ))
        for i, key in enumerate(ordered, 1):
            ranks.append(Rank(key, arm, values[key], i, arm == "A" or i <= PICKS))
    return ranks

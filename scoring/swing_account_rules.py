"""Daily rank orders for the research accounts. No I/O, positions, orders or ledger state."""
from __future__ import annotations

from collections.abc import Mapping
import math
from numbers import Real
from statistics import fmean, mean, pstdev

from scoring.swing_ranking import rank

KOSPI = "^KS11"
BENCHMARKS = {"KRX": {"KOSPI": KOSPI, "KOSDAQ": "^KQ11"},
              "US": {"NASDAQ": "^GSPC", "NYSE": "^GSPC"}}
RULES = {"KRX": ("base", "trendmix", "lowvol", "common"), "US": ("base",)}
TREND_SESSIONS = 60
RETURN_SESSIONS = 20
PULLBACK_SESSIONS = 5
ADJUSTMENT_WEIGHT = .5
FLAT = 1e-13  # Dispersion below this is rounding, not an exposure.


def rank_session(market, members, closes) -> dict[str, tuple[str, ...] | None]:
    """Order every eligible ticker per rule: () is a valid no-signal, None is insufficient data.

    Each close sequence must end on the session before entry. The caller verifies dates,
    listing identity and the absence of corporate actions. Only KRX rules read closes.
    """
    if market not in RULES:
        raise ValueError("unknown market")
    ranks = dict.fromkeys(RULES[market])
    if not _valid_pool(market, members):
        return ranks
    base = ranks["base"] = _price_order(market, members)
    if market == "US":
        return ranks

    closes = closes if isinstance(closes, Mapping) else {}
    prices = _price_features(members, closes)
    if prices is not None:
        ranks["lowvol"] = _ordered(members, {t: -p["vol"] for t, p in prices.items()})

    kospi = _tail(closes, KOSPI, TREND_SESSIONS)
    if kospi is None or _contradicts(members, KOSPI, kospi):
        return ranks
    if kospi[-1] <= mean(kospi):
        # The index alone decides this, whatever the state of the member prices.
        ranks["trendmix"] = ranks["common"] = ()
        return ranks
    if prices is None:
        return ranks
    if base is not None and _benchmarks_verified(members, closes):
        ranks["trendmix"] = _mix_order(members, base, prices)
    shared = [{**m, "ret20": prices[m["ticker"]]["ret20"], "index_ret20": _change(kospi)}
              for m in members]
    ranks["common"] = _mix_order(shared, _price_order(market, shared), prices)
    return ranks


def _number(value, above):
    return (isinstance(value, Real) and not isinstance(value, bool)
            and math.isfinite(value) and value > above)


def _valid_pool(market, members):
    """Identity and the liquidity tie-break affect every rule, so one bad row fails them all."""
    if not isinstance(members, (list, tuple)) or not members:
        return False
    for m in members:
        if (not isinstance(m, dict) or not m.get("eligible", True)
                or not all(isinstance(m.get(k), str) and m[k]
                           for k in ("ticker", "instrument_id", "board", "benchmark"))
                or BENCHMARKS[market].get(m["board"]) != m["benchmark"]
                or not _number(m.get("liquidity"), 0)):
            return False
    return all(len({m[k] for m in members}) == len(members) for k in ("ticker", "instrument_id"))


def _price_order(market, members):
    """All of arm B, not only its picks. One unusable return makes the comparison unavailable."""
    if not all(_number(m.get(k), -1) for m in members for k in ("ret20", "index_ret20")):
        return None
    pool = [{**m, "eligible": True} for m in members]
    return tuple(r.ticker for r in rank(market, pool) if r.arm == "B")


def _tail(closes, symbol, count):
    try:
        values = list(closes[symbol])[-count:]
    except (KeyError, TypeError):
        return None
    if len(values) < count or not all(_number(v, 0) for v in values):
        return None
    return [float(v) for v in values]


def _change(prices, sessions=RETURN_SESSIONS):
    return prices[-1] / prices[-1 - sessions] - 1


def _same_return(stored, prices):
    return _number(stored, -1) and math.isclose(stored, _change(prices), abs_tol=1e-10)


def _price_features(members, closes):
    """Features for the whole pool, or None if any stored price disagrees with its history."""
    features = {}
    for m in members:
        prices = _tail(closes, m["ticker"], RETURN_SESSIONS + 1)
        if (prices is None or not _number(m.get("close"), 0)
                or not math.isclose(m["close"], prices[-1])
                or not _same_return(m.get("ret20"), prices)):
            return None
        daily = [new / old - 1 for old, new in zip(prices, prices[1:])]
        features[m["ticker"]] = {"ret20": _change(prices), "vol": pstdev(daily),
                                 "ret5": _change(prices, PULLBACK_SESSIONS)}
    return features


def _contradicts(members, symbol, prices):
    """A stored index return that differs from these closes puts the index history in doubt."""
    return any(_number(m.get("index_ret20"), -1) and not _same_return(m["index_ret20"], prices)
               for m in members if m["benchmark"] == symbol)


def _benchmarks_verified(members, closes):
    tails = {b: _tail(closes, b, RETURN_SESSIONS + 1) for b in {m["benchmark"] for m in members}}
    return all(tails[m["benchmark"]] is not None
               and _same_return(m["index_ret20"], tails[m["benchmark"]]) for m in members)


def _z(values):
    avg, sd = fmean(values.values()), pstdev(values.values())
    return {t: (v - avg) / sd if sd > FLAT else 0. for t, v in values.items()}


def _mix_order(members, qualified, prices):
    """Score against the whole eligible pool, then keep only the qualified tickers."""
    strength = _z({m["ticker"]: m["ret20"] - m["index_ret20"] for m in members})
    risk = _z({t: p["vol"] for t, p in prices.items()})
    recent = _z({t: p["ret5"] for t, p in prices.items()})
    # Rounding lets exact ties reach the liquidity rule instead of float noise.
    return _ordered(members, {
        t: round(strength[t] - ADJUSTMENT_WEIGHT * (risk[t] + recent[t]), 12) for t in qualified
    })


def _ordered(members, scores):
    pool = {m["ticker"]: m for m in members}
    return tuple(sorted(scores, key=lambda t: (
        -scores[t], -pool[t]["liquidity"], pool[t]["instrument_id"],
    )))

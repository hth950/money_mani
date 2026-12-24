"""Offline reconstruction of the legacy ensemble for swing research."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections import defaultdict
from datetime import datetime

import pandas as pd
import yaml

from backtester.engine import EXECUTION_MODEL, strategy_signature
from backtester.signals import SignalGenerator
from scoring.diversity_scorer import DiversityScorer
from scoring.retest_evidence import (
    StrategyRetestEvidence, evidence_time, finite_number, last_completed_session,
)
from scoring.technical_scorer import TechnicalScorer
from strategy.models import Strategy
from strategy.registry import StrategyRegistry
from utils.config_loader import load_config

logger = logging.getLogger(__name__)
LEGACY_STATUSES = {"validated", "validated_v2"}
RETEST_STATUSES = {"draft", "testing"}
MARKETS = {"KRX", "US"}
PRICE_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]
LEGACY_EXECUTE_THRESHOLD = 0.65


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _rule_key(strategy: Strategy) -> str:
    # An unused Keltner channel cannot distinguish the otherwise identical
    # 20-day Bollinger breakout and Bollinger squeeze rules.
    rules = {
        side: sorted({_json(rule) for rule in strategy.rules.get(side, [])})
        for side in ("entry", "exit")
    }
    rule_text = _json(rules).upper()
    indicators = [
        indicator for indicator in strategy.indicators
        if indicator["type"].lower() != "kc"
        or any(token in rule_text for token in (
            str(indicator["output_name"]).upper(), "KCL_", "KCM_", "KCU_", "KCLE_", "KCBE_", "KCUE_",
        ))
    ]
    return hashlib.sha256(_json([rules, indicators]).encode()).hexdigest()


def legacy_catalog(market: str, *, strategies=None, config=None):
    """Identify the predeclared rules separately from runtime scoring or DB availability."""
    if market not in MARKETS:
        raise ValueError("market must be KRX or US")
    config = load_config("scoring.yaml") if config is None else config
    if strategies is None:
        registry = StrategyRegistry()
        strategies = []
        for name in registry.list_strategies():
            try:
                strategies.append(registry.load(name))
            except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
                logger.warning("Could not read legacy strategy %s: %s", name, exc)
    legacy = []
    retest = {}
    for strategy in sorted({strategy.name: strategy for strategy in strategies}.values(), key=lambda row: row.name):
        if strategy.market not in ("ALL", market) or strategy.timeframe != "1d":
            continue
        if strategy.status in LEGACY_STATUSES and strategy.strategy_type == "indicator":
            retest[strategy.name] = strategy_signature(strategy)
            try:
                legacy.append((strategy, _rule_key(strategy)))
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                logger.warning("Legacy strategy %s has incomplete rules: %s", strategy.name, exc)
                legacy.append((strategy, None))
        elif strategy.status in RETEST_STATUSES:
            retest[strategy.name] = strategy_signature(strategy)
    policy_identity = {
        "retest_execution_model": EXECUTION_MODEL,
        "weights": config["weights"][market], "ensemble": config.get("ensemble", {}), "consensus": config.get("consensus", {}),
        "strategies": [
            [strategy.name, strategy.category, strategy.allowed_signal_types, group, retest[strategy.name]]
            for strategy, group in legacy
        ],
    }
    digest = hashlib.sha256(_json(policy_identity).encode()).hexdigest()
    return config, legacy, retest, digest


def _rule_inputs_ready(generator, indicators, strategy):
    """A missing lookback is unknown, not a completed strategy's quiet day."""
    for side in ("entry", "exit"):
        for rule in strategy.rules.get(side, []):
            kind = rule.get("condition")
            columns = {"threshold": ("indicator",), "threshold_compare": ("indicator_a", "indicator_b"),
                       "crossover": ("indicator_a", "indicator_b"), "band": ("indicator", "lower", "upper")}
            if kind not in columns:
                return False
            needed = 2 if kind == "crossover" else 1
            for key in columns[kind]:
                name = rule.get(key)
                col = generator._resolve_col(indicators, name) if isinstance(name, str) else None
                if col is None:
                    if (kind == "crossover" and key == "indicator_b") or key in ("lower", "upper"):
                        try:
                            if math.isfinite(float(name)):
                                continue
                        except (TypeError, ValueError):
                            pass
                    return False
                values = indicators[col].tail(needed)
                if len(values) != needed or not all(finite_number(v) is not None for v in values):
                    return False
    return True


class LegacyComparator:
    """Build E once per venue and evaluate only the shared eligible universe.

    E reproduces the legacy diversity/fallback consensus and five-axis weights.
    It uses completed per-symbol bars and frozen inputs only. The returned score
    is on 0..1 for consensus BUYs, before the separate historical 65/100 cutoff.
    Its frozen registry is a research benchmark, including in historical replay.
    """

    def __init__(self, market: str, *, strategies=None, config: dict | None = None,
                 evidence: StrategyRetestEvidence | None = None, catalog=None):
        if market not in MARKETS:
            raise ValueError("market must be KRX or US")
        self.market = market
        self.config, self.legacy, self.retest, self.policy_digest = (
            catalog if catalog is not None else legacy_catalog(market, strategies=strategies, config=config)
        )
        self.ensemble = self.config.get("ensemble", {})
        self.consensus = self.config.get("consensus", {})
        self.diversity = DiversityScorer(self.ensemble.get("min_category_diversity", 3))
        self.technical = TechnicalScorer()
        self.weights = dict(self.config["weights"][market])
        if (set(self.weights) != {"technical", "fundamental", "flow", "intel", "macro"}
                or any(not math.isfinite(weight) or weight < 0 for weight in self.weights.values())
                or not math.isclose(sum(self.weights.values()), 1.0)):
            raise ValueError("comparator weights must cover all five axes and sum to one")
        if evidence is None:
            validation = load_config("validation.yaml").get("evidence", {})
            evidence = StrategyRetestEvidence.from_database(
                market, self.retest, min_windows=validation.get("min_walk_forward_windows", 3),
            )
        self.evidence = evidence

    def evaluate(self, market: str, ticker: str, bars: pd.DataFrame, *, flow: float | None,
                 news: float | None, as_of: datetime, fundamental: float | None = None,
                 macro: float | None = None) -> dict:
        """Calculate E from completed OHLCV and optionally frozen axis inputs.

        Flow is a signed five-session net currency flow/turnover fraction, and
        news is a net direction of -1, 0 or 1. Fundamental and macro are frozen
        normalized legacy axis scores. Unknown inputs score neutrally with
        explicit provenance. US flow has zero weight.
        """
        if market != self.market:
            raise ValueError("comparator market does not match input market")
        cutoff = evidence_time(as_of)
        if cutoff is None:
            raise ValueError("as_of must be a valid timestamp")
        bars, status = self._price_bars(bars, cutoff)
        data = {
            "technical": {"status": status, "source": "completed_ohlcv", "bars": len(bars)},
            "flow": self._axis(flow, "frozen_net_krw_over_turnover", -1, 1),
            "intel": self._axis(news, "frozen_news_direction", -1, 1, discrete=True),
            "fundamental": self._axis(fundamental, "frozen_fundamental_score", 0, 1),
            "macro": self._axis(macro, "frozen_macro_score", 0, 1),
        }
        if market == "US":
            data["flow"] = {"status": "not_applicable", "source": None, "value": None, "score": 0.5}
        last_completed = bars.index[-1].date() if not bars.empty else None
        details = {
            "mode": "research_only",
            "as_of": cutoff.isoformat(),
            "last_completed_session": last_completed.isoformat() if last_completed else None,
            "legacy_registry": "frozen_yaml",
            "policy_digest": self.policy_digest,
            "weights": dict(self.weights),
            "strategy_count": len(self.legacy),
            "raw_votes": {"BUY": [], "SELL": []},
            "grouped_votes": {"BUY": [], "SELL": []},
            "strategy_errors": {},
            "axis_availability": data,
            "historical_execute_threshold": LEGACY_EXECUTE_THRESHOLD,
            "passes_historical_threshold": False,
            "evidence": {
                "legacy_policy": "legacy_indicator_strategies_research_only",
                "retest_policy": "same_symbol_execution_positive_nonoverlapping_tests_v2",
                "retest": {
                    name: self.evidence.report(
                        market, ticker, name, as_of=cutoff, last_completed=last_completed, current_signature=signature,
                    )
                    for name, signature in self.retest.items()
                },
            },
        }
        result = {"score": None, "buy_votes": 0, "sell_votes": 0,
                  "buy_consensus": False, "sell_consensus": False, "details": details}
        if status != "available":
            return result

        grouped = defaultdict(list)
        for strategy, key in self.legacy:
            if key is None:
                details["strategy_errors"][strategy.name] = "invalid_rules"
                continue
            try:
                generator = SignalGenerator(strategy)
                indicators = generator.compute_indicators(bars)
                if not _rule_inputs_ready(generator, indicators, strategy):
                    details["strategy_errors"][strategy.name] = "indicator_input_missing"
                    continue
                signals = generator.generate_signals(indicators)
                signal = {1: "BUY", -1: "SELL"}.get(signals.iloc[-1])
            except Exception as exc:
                details["strategy_errors"][strategy.name] = type(exc).__name__
                continue
            if signal and signal in strategy.allowed_signal_types:
                vote = {"name": strategy.name, "category": strategy.category or "unknown", "group": key}
                details["raw_votes"][signal].append(vote)
                grouped[(key, signal)].append(vote)

        weighted_votes = {}
        for (key, side), votes in grouped.items():
            details["grouped_votes"][side].append({
                "group": key, "members": [vote["name"] for vote in votes], "category": votes[0]["category"],
            })
            weighted_votes[key] = {"category": votes[0]["category"], "signal_type": side}
        details["consensus"] = {}
        for side, default in (("BUY", 5), ("SELL", 7)):
            count = len(details["grouped_votes"][side])
            threshold = self.consensus.get(f"{side.lower()}_threshold", default)
            diversity = self.diversity.score_ensemble(weighted_votes, side)
            passed = count >= threshold
            if self.ensemble.get("use_diversity_scorer", False):
                passed = (
                    passed and diversity["agreeing_categories"] >= self.consensus.get("min_categories", 2)
                    or diversity["meets_diversity_min"]
                    and diversity["weighted_score"] >= self.ensemble.get("min_weighted_score", 3.0)
                )
            result[f"{side.lower()}_votes"] = count
            result[f"{side.lower()}_consensus"] = passed
            details["consensus"][side] = {"threshold": threshold, "diversity": diversity}

        if result["buy_consensus"] and not details["strategy_errors"]:
            try:
                technical = self.technical.score(ticker, bars)
                score = finite_number(technical["score"])
                if technical["details"].get("error") or score is None or not 0 <= score <= 1:
                    raise ValueError("invalid technical score")
            except Exception as exc:
                data["technical"].update(status="error", reason=type(exc).__name__)
                return result
            data["technical"].update(score=score)
            result["score"] = round(sum(data[axis]["score"] * weight for axis, weight in self.weights.items()), 4)
            details["passes_historical_threshold"] = result["score"] >= LEGACY_EXECUTE_THRESHOLD
        return result

    @staticmethod
    def _axis(value, source: str, minimum: int, maximum: int, *, discrete: bool = False) -> dict:
        observed = finite_number(value)
        valid = observed is not None and minimum <= observed <= maximum and (
            not discrete or observed in {-1, 0, 1}
        )
        return {
            "status": "available" if valid else "unavailable" if value is None else "invalid",
            "source": source if valid else None,
            "value": observed if valid else None,
            "score": (observed - minimum) / (maximum - minimum) if valid else 0.5,
        }

    def _price_bars(self, bars, cutoff: pd.Timestamp) -> tuple[pd.DataFrame, str]:
        if (not isinstance(bars, pd.DataFrame) or not isinstance(bars.index, pd.DatetimeIndex)
                or not set(PRICE_COLUMNS).issubset(bars.columns)):
            return pd.DataFrame(), "unavailable"
        # Daily timestamps are exchange-local session labels. The caller
        # supplies completed bars and the exchange schedule verifies the cutoff.
        session_dates = bars.index.tz_localize(None).normalize()
        last_completed = last_completed_session(self.market, cutoff)
        if last_completed is None:
            return pd.DataFrame(), "insufficient_history"
        allowed = session_dates <= pd.Timestamp(last_completed)
        clean = bars.loc[allowed, PRICE_COLUMNS].copy()
        clean.index = session_dates[allowed]
        if len(clean) < 20:
            return clean, "insufficient_history"
        if not clean.index.is_unique or not clean.index.is_monotonic_increasing:
            return clean.iloc[:0], "invalid_session_index"
        clean = clean.apply(pd.to_numeric, errors="coerce")
        finite = clean.notna().all().all() and not clean.isin([math.inf, -math.inf]).any().any()
        price = clean[PRICE_COLUMNS[:-1]]
        valid = (finite and (price > 0).all().all() and (clean["Volume"] >= 0).all()
                 and (clean["High"] >= price.max(axis=1)).all() and (clean["Low"] <= price.min(axis=1)).all())
        return clean, "available" if valid else "invalid_ohlcv"

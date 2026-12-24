"""Offline reconstruction of the legacy ensemble for swing research."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from statistics import fmean

import pandas as pd
import yaml

from backtester.engine import EXECUTION_MODEL, WARMUP_BARS
from backtester.signals import SignalGenerator
from scoring.diversity_scorer import DiversityScorer
from scoring.technical_scorer import TechnicalScorer
from strategy.models import Strategy
from strategy.registry import StrategyRegistry
from utils.config_loader import load_config
from web.services.decision_label_service import exchange_schedule

logger = logging.getLogger(__name__)
LEGACY_STATUSES = {"validated", "validated_v2"}
RETEST_STATUSES = {"draft", "testing"}
MARKETS = {"KRX", "US"}
PRICE_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]
LEGACY_EXECUTE_THRESHOLD = 0.65


def _finite(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _stamp(value) -> pd.Timestamp | None:
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if pd.isna(stamp):
        return None
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _date(value) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _last_completed(market: str, timestamp: pd.Timestamp) -> date | None:
    schedule = exchange_schedule(market)
    position = int(schedule["close"].searchsorted(timestamp, side="right")) - 1
    return schedule.index[position].date() if position >= 0 else None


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


def _execution_payload(raw, market: str) -> dict:
    try:
        payload = json.loads(raw or "null")
    except (TypeError, ValueError):
        return {}
    execution = payload.get("execution") if isinstance(payload, dict) else None
    if (isinstance(execution, dict) and execution.get("model") == EXECUTION_MODEL
            and execution.get("market") == market
            and isinstance(execution.get("warmup_bars"), int)
            and execution["warmup_bars"] >= WARMUP_BARS):
        return payload
    return {}


class StrategyRetestEvidence:
    """Index persisted evidence by market, exact symbol and strategy name."""

    def __init__(self, backtests=(), walk_forward=(), *, min_windows: int = 3, source: str = "provided"):
        self.min_windows = max(min_windows, 1)
        self.source = source
        self.backtests = self._index(backtests)
        self.walk_forward = self._index(walk_forward)

    @staticmethod
    def _index(rows) -> dict:
        result = defaultdict(list)
        for row in rows:
            timestamp = _stamp(row.get("created_at"))
            if timestamp is not None:
                key = (str(row.get("market") or "").upper(), row.get("ticker"), row.get("strategy_name"))
                result[key].append((timestamp, row))
        for records in result.values():
            records.sort(key=lambda item: (item[0], item[1].get("id") or 0), reverse=True)
        return result

    @classmethod
    def from_database(cls, market: str, names, *, min_windows: int, path: Path | None = None):
        if path is None:
            from web.db.connection import DB_PATH

            path = DB_PATH
        if not names:
            return cls(min_windows=min_windows, source="no_retest_strategies")
        fields = {
            "backtest_results": "id, strategy_name, ticker, market, created_at, period, is_valid, "
                                "num_trades, validation_policy_json",
            "walk_forward_results": "id, strategy_name, ticker, market, created_at, total_windows, "
                                    "valid_windows, is_overfit, min_windows, windows_json",
        }
        try:
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                placeholders = ", ".join("?" for _ in names)
                rows = [
                    [dict(row) for row in db.execute(
                        f"SELECT {columns} FROM {table} WHERE UPPER(market) = ? "
                        f"AND strategy_name IN ({placeholders})",
                        (market, *names),
                    )]
                    for table, columns in fields.items()
                ]
        except sqlite3.DatabaseError:
            logger.info("No readable strategy retest evidence for %s", market, exc_info=True)
            return cls(min_windows=min_windows, source="database_unavailable")
        return cls(*rows, min_windows=min_windows, source="persisted_as_of")

    def report(self, market: str, ticker: str, strategy: str, *, as_of: pd.Timestamp,
               last_completed: date | None) -> dict:
        """Require published evidence and fully completed, disjoint test windows."""
        key = (market, ticker, strategy)
        bt_stamp, backtest = next(
            ((stamp, row) for stamp, row in self.backtests.get(key, ()) if stamp <= as_of), (None, {}),
        )
        wf_stamp, walk = next(
            ((stamp, row) for stamp, row in self.walk_forward.get(key, ()) if stamp <= as_of), (None, {}),
        )
        bt_available = _last_completed(market, bt_stamp) if bt_stamp is not None else None
        wf_available = _last_completed(market, wf_stamp) if wf_stamp is not None else None
        period = str(backtest.get("period") or "").split("~")
        start, end = map(_date, period) if len(period) == 2 else (None, None)
        bt_policy = _execution_payload(backtest.get("validation_policy_json"), market).get("execution")
        walk_policy = _execution_payload(walk.get("windows_json"), market)
        backtest_ready = bool(
            last_completed and bt_available and start and end and start < end <= min(last_completed, bt_available)
            and backtest.get("is_valid") == 1 and (_finite(backtest.get("num_trades")) or 0) > 0
            and bt_policy
        )

        windows = walk_policy.get("windows")
        window_periods, returns, sharpes = [], [], []
        all_windows_as_of = isinstance(windows, list)
        if all_windows_as_of:
            for window in windows:
                if not isinstance(window, dict):
                    all_windows_as_of = False
                    continue
                train_start, train_end, test_start, test_end = (
                    _date(window.get(field)) for field in ("train_start", "train_end", "test_start", "test_end")
                )
                if not (
                    last_completed and wf_available and train_start and train_end and test_start and test_end
                    and train_start < train_end < test_start < test_end <= min(last_completed, wf_available)
                ):
                    all_windows_as_of = False
                    continue
                if (window.get("valid") is True and (_finite(window.get("train_trades")) or 0) > 0
                        and (_finite(window.get("test_trades")) or 0) > 0
                        and all(_finite(window.get(field)) is not None for field in (
                            "train_return", "train_sharpe", "test_return", "test_sharpe",
                        ))):
                    window_periods.append((test_start, test_end))
                    returns.append(float(window["test_return"]))
                    sharpes.append(float(window["test_sharpe"]))
        window_periods.sort()
        non_overlapping = all(
            previous[1] < current[0] for previous, current in zip(window_periods, window_periods[1:])
        )
        mean_return = fmean(returns) if returns else None
        mean_sharpe = fmean(sharpes) if sharpes else None
        matching_execution = bool(bt_policy and bt_policy == walk_policy.get("execution"))
        # A negative training Sharpe skips the old relative degradation test.
        # Require positive results on the actual held-out windows as well.
        qualified = bool(
            all_windows_as_of and walk.get("total_windows") == len(windows)
            and walk.get("valid_windows") == len(window_periods)
            and len(window_periods) >= max(self.min_windows, _finite(walk.get("min_windows")) or 0)
            and non_overlapping and walk.get("is_overfit") == 0
        )
        walk_ready = qualified and mean_return > 0 and mean_sharpe > 0
        return {
            "ready_for_review": backtest_ready and walk_ready and matching_execution,
            "matching_execution": matching_execution,
            "source": self.source,
            "backtest": {
                "ready": backtest_ready, "id": backtest.get("id"), "period": backtest.get("period"),
                "created_at": backtest.get("created_at"), "closed_trades": backtest.get("num_trades"),
            },
            "walk_forward": {
                "ready": walk_ready, "id": walk.get("id"), "created_at": walk.get("created_at"),
                "qualified_windows": len(window_periods), "non_overlapping": non_overlapping if window_periods else None,
                "window_checks_passed": qualified,
                "mean_test_return": mean_return, "mean_test_sharpe": mean_sharpe,
                "as_of": all_windows_as_of, "overfit": walk.get("is_overfit"),
            },
        }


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
    retest = []
    for strategy in sorted({strategy.name: strategy for strategy in strategies}.values(), key=lambda row: row.name):
        if strategy.market not in ("ALL", market) or strategy.timeframe != "1d":
            continue
        if strategy.status in LEGACY_STATUSES and strategy.strategy_type == "indicator":
            retest.append(strategy.name)
            try:
                legacy.append((strategy, _rule_key(strategy)))
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                logger.warning("Legacy strategy %s has incomplete rules: %s", strategy.name, exc)
                legacy.append((strategy, None))
        elif strategy.status in RETEST_STATUSES:
            retest.append(strategy.name)
    policy_identity = {
        "weights": config["weights"][market], "ensemble": config.get("ensemble", {}), "consensus": config.get("consensus", {}),
        "strategies": [
            [strategy.name, strategy.category, strategy.allowed_signal_types, group]
            for strategy, group in legacy
        ],
    }
    digest = hashlib.sha256(_json(policy_identity).encode()).hexdigest()
    return config, legacy, retest, digest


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
        cutoff = _stamp(as_of)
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
                    name: self.evidence.report(market, ticker, name, as_of=cutoff, last_completed=last_completed)
                    for name in self.retest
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
                signals = generator.generate_signals(generator.compute_indicators(bars))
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
                score = _finite(technical["score"])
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
        observed = _finite(value)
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
        last_completed = _last_completed(self.market, cutoff)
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

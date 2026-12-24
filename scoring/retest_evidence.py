"""Shared audit of historical strategy results at the time they were available."""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path
from statistics import fmean

import pandas as pd

from backtester.engine import EXECUTION_MODEL, WARMUP_BARS
from web.services.decision_label_service import exchange_schedule

logger = logging.getLogger(__name__)


def finite_number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def evidence_time(value) -> pd.Timestamp | None:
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


def last_completed_session(market: str, timestamp: pd.Timestamp) -> date | None:
    schedule = exchange_schedule(market)
    position = int(schedule["close"].searchsorted(timestamp, side="right")) - 1
    return schedule.index[position].date() if position >= 0 else None


def execution_payload(raw, market: str) -> dict:
    try:
        payload = json.loads(raw or "null")
    except (TypeError, ValueError):
        return {}
    execution = payload.get("execution") if isinstance(payload, dict) else None
    if not isinstance(execution, dict):
        return {}
    signature = execution.get("strategy_signature")
    if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature):
        return {}
    if (execution.get("model") != EXECUTION_MODEL or execution.get("market") != market
            or type(execution.get("warmup_bars")) is not int or execution["warmup_bars"] < WARMUP_BARS
            or execution.get("equity_basis") != "initial_capital"
            or execution.get("exit_policy") != "signal_next_open"
            or execution.get("terminal_position") != "mark_to_market"):
        return {}
    for key in ("initial_capital", "commission", "slippage"):
        value = execution.get(key)
        if type(value) not in (int, float) or finite_number(value) is None:
            return {}
        if key == "initial_capital" and value <= 0:
            return {}
        if key != "initial_capital" and not 0 <= value < 1:
            return {}
    return payload


class StrategyRetestEvidence:
    """Index persisted evidence by market, exact symbol and strategy name."""

    def __init__(self, backtests=(), walk_forward=(), *, min_windows: int = 3, source: str = "provided"):
        self.min_windows = max(min_windows, 3)
        self.source = source
        self.backtests = self._index(backtests)
        self.walk_forward = self._index(walk_forward)

    @staticmethod
    def _index(rows) -> dict:
        result = defaultdict(list)
        for row in rows:
            timestamp = evidence_time(row.get("created_at"))
            if timestamp is not None:
                key = (str(row.get("market") or "").upper(), row.get("ticker"), row.get("strategy_name"))
                result[key].append((timestamp, row))
        for records in result.values():
            records.sort(key=lambda item: (item[0], item[1].get("id") or 0), reverse=True)
        return result

    def latest_by_strategy(self, as_of: pd.Timestamp):
        """Use UTC chronology and a stable ID tie-break for both evidence views."""
        def select(index):
            latest = defaultdict(dict)
            for (market, ticker, name), records in index.items():
                if not name or not ticker:
                    continue
                row = next((row for stamp, row in records if stamp <= as_of), None)
                if row is not None:
                    latest[name][market, ticker] = row
            return dict(latest)
        return select(self.backtests), select(self.walk_forward)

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
               last_completed: date | None, current_signature: str | None = None) -> dict:
        """Require published evidence and fully completed, disjoint test windows."""
        key = (market, ticker, strategy)
        bt_stamp, backtest = next(
            ((stamp, row) for stamp, row in self.backtests.get(key, ()) if stamp <= as_of), (None, {}),
        )
        wf_stamp, walk = next(
            ((stamp, row) for stamp, row in self.walk_forward.get(key, ()) if stamp <= as_of), (None, {}),
        )
        bt_available = last_completed_session(market, bt_stamp) if bt_stamp is not None else None
        wf_available = last_completed_session(market, wf_stamp) if wf_stamp is not None else None
        period = str(backtest.get("period") or "").split("~")
        start, end = map(_date, period) if len(period) == 2 else (None, None)
        bt_policy = execution_payload(backtest.get("validation_policy_json"), market).get("execution")
        walk_policy = execution_payload(walk.get("windows_json"), market)
        auditable = bool(
            last_completed and bt_available and start and end and start < end <= min(last_completed, bt_available)
            and bt_policy and (current_signature is None or bt_policy["strategy_signature"] == current_signature)
        )
        backtest_ready = (
            auditable and backtest.get("is_valid") == 1
            and type(backtest.get("num_trades")) is int and backtest["num_trades"] > 0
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
                if (window.get("valid") is True
                        and type(window.get("train_trades")) is int and window["train_trades"] > 0
                        and type(window.get("test_trades")) is int and window["test_trades"] > 0
                        and all(finite_number(window.get(field)) is not None for field in (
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
        matches_rule = bool(matching_execution and (
            current_signature is None or bt_policy["strategy_signature"] == current_signature
        ))
        # A negative training Sharpe skips the old relative degradation test.
        # Require positive results on the actual held-out windows as well.
        usable = bool(
            all_windows_as_of and walk.get("total_windows") == len(windows)
            and walk.get("valid_windows") == len(window_periods)
            and len(window_periods) >= max(self.min_windows, finite_number(walk.get("min_windows")) or 0)
            and non_overlapping
        )
        qualified = usable and walk.get("is_overfit") == 0
        walk_ready = qualified and mean_return > 0 and mean_sharpe > 0
        return {
            "ready_for_review": backtest_ready and walk_ready and matches_rule,
            "matching_strategy": matches_rule,
            "matching_execution": matching_execution,
            "source": self.source,
            "backtest": {
                "auditable": auditable, "ready": backtest_ready,
                "id": backtest.get("id"), "period": backtest.get("period"),
                "created_at": backtest.get("created_at"), "closed_trades": backtest.get("num_trades"),
            },
            "walk_forward": {
                "ready": walk_ready, "id": walk.get("id"), "created_at": walk.get("created_at"),
                "qualified_windows": len(window_periods), "non_overlapping": non_overlapping if window_periods else None,
                "usable": usable, "window_checks_passed": qualified,
                "mean_test_return": mean_return, "mean_test_sharpe": mean_sharpe,
                "as_of": all_windows_as_of, "overfit": walk.get("is_overfit"),
            },
        }

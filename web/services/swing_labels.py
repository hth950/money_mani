"""Exchange-session plans and raw, price-only return measurements for swing research."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone

import numpy as np
import pandas as pd

VERSION = "next_open_v2"
HORIZONS = (5, 10, 20)
COST_PCT = {"KRX": 0.31, "US": 0.04}
INDEX = {"KOSPI": "^KS11", "KOSDAQ": "^KQ11"}


@dataclass(frozen=True)
class Plan:
    dates: tuple[str, ...]
    entry_at: str
    exit_at: str


def utc_timestamp(value):
    try:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp) or stamp.tzinfo is None:
            return None
        return stamp.tz_convert("UTC")
    except (TypeError, ValueError, OverflowError):
        return None


def recorded_at(started_at, clock):
    """Use a post-read clock in production. A replay may supply a fixed observation instant."""
    if clock is None:
        return started_at
    finished = clock()
    if finished.tzinfo is None:
        raise ValueError("Timezone required for label observation")
    return max(started_at, finished.astimezone(timezone.utc))


def entry_position(schedule, run):
    clocks = [utc_timestamp(run[key]) for key in ("decided_at", "cutoff_at")]
    if None in clocks or min(clocks).date() < schedule.index[0].date():
        return None
    return int(schedule["open"].searchsorted(max(clocks), side="right"))


def plan_for(schedule, position: int, horizon: int) -> Plan:
    sessions = schedule.iloc[position:position + horizon]
    return Plan(tuple(stamp.date().isoformat() for stamp in sessions.index),
                sessions["open"].iloc[0].isoformat(), sessions["close"].iloc[-1].isoformat())


def benchmark_for(market, board):
    return "^GSPC" if market == "US" else INDEX.get(str(board).upper())


def _action_status(split, flag):
    """One corroborated clean action source suffices. Explicit actions on either source win."""
    known_split = pd.notna(split)
    known_flag = pd.notna(flag)
    if known_flag and str(flag).lower() not in {"false", "0", "0.0"}:
        return "corporate_action"
    if known_split and split != 0:
        return "split_or_unknown_action"
    if not (known_split or known_flag):
        return "split_history_unavailable"
    return None


class History:
    """Validate each session once, retaining duplicate and unavailable sessions as failures."""

    def __init__(self, frame, *, index=False):
        self.rows = {}
        self.reason = "missing_history"
        if not isinstance(frame, pd.DataFrame) or frame.empty:
            return
        frame = frame.copy()
        frame.columns = [str(col).strip().lower().replace("_", " ") for col in frame.columns]
        required = ["open", "high", "low", "close"]
        if not index:
            required.append("volume")
        if frame.columns.has_duplicates or any(col not in frame for col in required):
            self.reason = "invalid_columns"
            return
        split = next((col for col in ("stock splits", "splits", "split") if col in frame), None)
        if not index and split is None and "corporate action" not in frame:
            self.reason = "split_history_unavailable"
            return
        # Provider daily timestamps denote local session dates, including across DST.
        dates = pd.to_datetime(frame.index.astype(str).str[:10], format="%Y-%m-%d", errors="coerce")
        duplicates = dates.duplicated(keep=False)
        values = frame[required].apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)
        split_values = pd.to_numeric(frame[split], errors="coerce") if split else None
        action = frame["corporate action"].to_numpy() if "corporate action" in frame else None
        flags = [frame[col].to_numpy() for col in ("halt", "halted", "stale", "provider mismatch")
                 if col in frame]
        for i, stamp in enumerate(dates):
            if pd.isna(stamp):
                continue
            opening, high, low, closing = values[i, :4]
            reason = None
            if duplicates[i]:
                reason = "duplicate_session"
            elif not np.isfinite(values[i]).all() or min(values[i, :4]) <= 0:
                reason = "invalid_bar"
            elif high < max(opening, closing, low) or low > min(opening, closing):
                reason = "inconsistent_ohlc"
            elif not index and values[i, 4] <= 0:
                reason = "nontrading_session"
            elif any(pd.notna(flag[i]) and str(flag[i]).lower() not in {"false", "0", "0.0"} for flag in flags):
                reason = "halt_stale_or_provider_mismatch"
            elif not index:
                reason = _action_status(split_values.iloc[i] if split_values is not None else None,
                                        action[i] if action is not None else None)
            self.rows[stamp.date().isoformat()] = (opening, closing, reason)
        self.reason = "missing_session"

    def prices(self, plan):
        first, last = None, None
        for day in plan.dates:
            row = self.rows.get(day)
            if row is None:
                return None, self.reason
            opening, closing, reason = row
            if reason:
                return None, reason
            if last is not None and not 1 / 1.8 <= opening / last <= 1.8:
                return None, "unverified_price_discontinuity"
            if first is None:
                first = opening
            last = closing
        if not np.isfinite(last / first):
            return None, "return_out_of_range"
        return (float(first), float(last)), None


def measure(plan, prices, index, cost):
    pair, reason = prices.prices(plan)
    if reason:
        return None, reason
    index_pair, reason = index.prices(plan)
    if reason:
        return None, f"benchmark_{reason}"
    gross = (pair[1] / pair[0] - 1.0) * 100
    benchmark_return = (index_pair[1] / index_pair[0] - 1.0) * 100
    if not np.isfinite([gross, benchmark_return]).all():
        return None, "return_out_of_range"
    return (*pair, *index_pair, gross - cost, gross - 2 * cost, benchmark_return), None

"""Supply technical indicators with a contiguous history in the latest share units.

The raw daily evidence, turnover screen, valuation, entry prices and outcome labels are never rebased.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from market_data.swing_prices import FIELDS

VERSION = "current_share_units_v1"


def action_evidence(frame):
    """Keep dated source flags with a compact OHLCV snapshot. Never infer a split from a gap."""
    if not any(c in frame for c in ("Stock Splits", "Corporate Action", "Provider Mismatch")):
        return {}

    def values(column):
        return frame[column].tolist() if column in frame else [None] * len(frame)

    events = {}
    checks = frame.attrs.get("krx_history_checks") or {}
    recent = set(frame.tail(21).index.strftime("%Y-%m-%d"))
    for day, split, action, mismatch in zip(
        frame.index.strftime("%Y-%m-%d"), values("Stock Splits"), values("Corporate Action"),
        values("Provider Mismatch"), strict=True,
    ):
        if pd.notna(mismatch) and bool(mismatch):
            events[day] = {"kind": "provider_mismatch"}
        elif pd.isna(split) and pd.isna(action):
            events[day] = {"kind": "unknown_action_status"}
        elif pd.notna(split) and split != 0:
            try:
                ratio = float(split)
            except (ValueError, TypeError, OverflowError):
                ratio = 0
            if (math.isfinite(ratio) and ratio > 0 and ratio != 1
                    and frame.attrs.get("price_basis") == "as_traded"):
                events[day] = {"kind": "split", "factor": ratio}
            else:
                events[day] = {"kind": "unverified_action"}
        elif pd.notna(action) and bool(action):
            # A corroborated historical cash distribution leaves share units
            # unchanged. Keep the raw ex flag for the price and outcome gates.
            proof = checks.get(day) or {}
            if (day not in recent and proof.get("kind") == "cash"
                    and proof.get("ex_code") in ("02", "05") and pd.notna(split) and split == 0
                    and 0 < proof.get("cash_krw", 0) < proof.get("reference", 0)):
                continue
            events[day] = {"kind": "unverified_action"}
    return events


def for_indicators(raw, events, sessions):
    """Work back from the latest close. Only adjust bars strictly before a verified ex-date."""
    days = raw.index.strftime("%Y-%m-%d").tolist()
    if (not isinstance(events, dict) or len(set(days)) != len(days)
            or not raw.index.is_monotonic_increasing or set(events).difference(days)):
        raise ValueError("invalid_indicator_dates")
    if len(days) < 21 or days[-21:] != sessions[-21:] or any(day in events for day in days[-21:]):
        raise ValueError("unverified_recent_history")
    numbers = raw[FIELDS].to_numpy(dtype=float, copy=True)
    ok = np.isfinite(numbers).all(axis=1) & (numbers > 0).all(axis=1)
    ok &= numbers[:, 1] >= np.max(numbers[:, [0, 2, 3]], axis=1)
    ok &= numbers[:, 2] <= np.min(numbers[:, [0, 1, 3]], axis=1)
    applied = []
    first, factor, stop = 0, 1., None
    for i in range(len(days) - 1, -1, -1):
        day = days[i]
        event = events.get(day, {})
        kind = event.get("kind")
        offset = len(days) - i
        if offset > len(sessions) or day != sessions[-offset]:
            first, stop = i + 1, "missing_session"
            break
        if not ok[i] or kind in ("provider_mismatch", "unknown_action_status"):
            first, stop = i + 1, kind or "invalid_bar"
            break
        opening = float(numbers[i, 0])
        if factor != 1:
            numbers[i, :4] /= factor
            numbers[i, 4] *= factor
        if not i or not ok[i - 1]:
            continue
        if kind and kind != "split":
            first, stop = i, kind
            break
        multiplier = event.get("factor") if kind == "split" else 1.
        if (type(multiplier) not in (int, float) or not math.isfinite(multiplier) or multiplier <= 0
                or (kind == "split" and multiplier == 1)
                or not 1 / 1.8 <= opening * multiplier / float(numbers[i - 1, 3]) <= 1.8):
            first, stop = i, "unverified_price_discontinuity"
            break
        if kind == "split":
            factor *= multiplier
            if not math.isfinite(factor) or factor <= 0:
                first, stop = i, "invalid_cumulative_split"
                break
            applied.append({"date": day, "factor": multiplier})
    values = numbers[first:]
    if len(values) < 21 or not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError("invalid_indicator_history")
    adjusted = pd.DataFrame(values, index=raw.index[first:], columns=FIELDS)
    audit = {"version": VERSION, "from": days[first], "bars": len(values), "trimmed": first,
             "reason": stop, "splits": [item for item in reversed(applied) if item["date"] > days[first]]}
    return adjusted, audit

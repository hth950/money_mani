"""Corroborate KRX cash events and stale secondary quotes without changing KIS prices."""
from __future__ import annotations

import math

import pandas as pd

VERSION = "krx_cash_and_stale_quotes_v1"
_EXCHANGES = {"KOSPI": "KSC", "KOSDAQ": "KOE"}


def _number(value):
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError, OverflowError):
        return float("nan")


def krw_chart(meta, board):
    return (board in _EXCHANGES and meta.get("currency") == "KRW"
            and meta.get("exchangeName") == _EXCHANGES[board])


def payouts(payload, board, now):
    """Parse dated cash amounts from the same verified exchange chart as the split series."""
    if not krw_chart(payload["meta"], board):
        return {}
    entries = (payload.get("events") or {}).get("dividends")
    if not isinstance(entries, dict):
        return {}
    result, seen = {}, set()
    for row in entries.values():
        if not isinstance(row, dict):
            continue
        timestamp = row.get("date")
        if type(timestamp) is not int or not 0 < timestamp <= now.timestamp():
            continue
        day = pd.Timestamp(timestamp, unit="s", tz="UTC").tz_convert("Asia/Seoul").date().isoformat()
        value = _number(row.get("amount"))
        if day in seen:
            result.pop(day, None)
        elif row.get("currency") in (None, "KRW") and math.isfinite(value) and value > 0:
            result[day] = value
        seen.add(day)
    return result


def verify(kis, yahoo, ticker, *, regular, daily):
    """Resolve only an unchanged share basis or an identifiable prior-close placeholder.

    The last print has its own regular/after-hours check. Ex dates inside
    the 21-session price window retain their original exclusion.
    """
    if len(kis) < 2 or kis.index.has_duplicates or yahoo.index.has_duplicates:
        return
    dividends = yahoo.attrs.get("krx_cash_events", {})
    sessions = kis.index.strftime("%Y-%m-%d").tolist()
    unusual = kis["Provider Mismatch"].eq(True)
    if "Corporate Action" in kis:
        unusual |= kis["Corporate Action"].eq(True)
    pending = []
    for i in unusual.to_numpy(dtype=bool).nonzero()[0]:
        if i == 0 or i == len(kis) - 1 or kis.index[i] not in yahoo.index:
            continue
        day = sessions[i]
        row, other = kis.iloc[i], yahoo.loc[kis.index[i]]
        prior = float(kis.Close.iloc[i - 1])
        if (not math.isfinite(prior) or prior <= 0 or not math.isfinite(row.Volume) or row.Volume <= 0 or other["Stock Splits"] != 0
                or _number(row.get("KIS split rate")) != 0):
            continue
        code = str(row.get("KIS ex code", "")).strip()
        if (code in ("02", "05") and i < len(kis) - 21 and day in dividends
                and pd.notna(row["Provider Mismatch"]) and not row["Provider Mismatch"] and 0 < dividends[day] < prior
                and row.Close == other.Close):
            pending.append((i, "cash", code, prior))
        elif (code in ("00", "0") and pd.notna(row["Provider Mismatch"]) and row["Provider Mismatch"]
              and other.Close == prior != row.Close and day not in dividends):
            if other.Volume == 0 and other.Open == other.High == other.Low == prior:
                pending.append((i, "flat", code, prior))
            elif (other.Volume == row.Volume and other.Open == row.Open
                  and other.High == row.High and other.Low == row.Low):
                pending.append((i, "prior_close", code, prior))
    if not pending:
        return
    refs = regular(ticker, sessions[pending[0][0] - 1], sessions[pending[-1][0]])
    result = {}
    for i, kind, code, prior in pending:
        day = sessions[i]
        row = kis.iloc[i]
        today = refs.get(day) or {}
        previous = refs.get(sessions[i - 1]) or {}
        if (_number(previous.get("regularMarketClosingPrice")) != prior
                or _number(today.get("basePrice")) != prior
                or _number(today.get("regularMarketClosingPrice")) != row.Close
                or _number(today.get("tradingVolume")) != row.Volume):
            continue
        proof = {"kind": kind, "reference": prior, "ex_code": code, "close": float(row.Close),
                 "volume": float(row.Volume), "previous_session": sessions[i-1]}
        if kind == "cash":
            proof["cash_krw"] = dividends[day]
        elif kind == "flat":
            # A nontrading candle requires all five fields from a second dated source.
            nav = daily(ticker, day, day)
            if (len(nav) != 1 or nav.index[0] != kis.index[i] or nav.iloc[0].get("Reference") != prior
                    or any(nav.iloc[0].get(k) != row[k] for k in ("Open", "High", "Low", "Close", "Volume"))):
                continue
        result[day] = proof
    if result:
        for day, proof in result.items():
            if proof["kind"] != "cash":
                kis.loc[kis.index[sessions.index(day)], "Provider Mismatch"] = False
        kis.attrs["krx_history_checks"] = result

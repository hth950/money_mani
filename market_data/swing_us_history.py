"""Dated US opening-price checks. The daily chart never supplies a trade time or a ranking."""

from __future__ import annotations

import math
import re

from market_data.calendar import session_times
from market_data.swing_master import stamp

VENUES = {"NASDAQ": ("NMS", "NCM", "NGM"), "NYSE": ("NYQ",), "NYSE_ARCA": ("PCX",)}
HALF_DAY_VOLUME_GAP = .05
HALF_DAY_CLOSE_GAP = .005
VERSION = "us_regular_print_dated_open_v3"


def verified_series(meta, board):
    return (board in VENUES and meta.get("exchangeName") in VENUES[board]
            and meta.get("currency") == "USD" and meta.get("dataGranularity") == "1d"
            and meta.get("instrumentType") == ("ETF" if board == "NYSE_ARCA" else "EQUITY"))


def chart_code(ticker, board):
    parts = ticker.split("-")
    return parts[0] + "".join(p.lower() for p in parts[1:]) + (".O" if board == "NASDAQ" else "")


def _positive(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("invalid US daily chart value")
    return float(value)


def corroborate(ticker, board, day, raw, *, fetch, clock):
    """Use a third dated chart only to resolve the open on an otherwise matched US bar."""
    session = session_times("US", day)
    if (board not in ("NASDAQ", "NYSE") or not session or clock() < session[1]
            or not re.fullmatch(r"[A-Z][A-Z0-9]*(?:-[A-Z])?", ticker)):
        raise ValueError("unsupported US opening reference")

    def chart(ric):
        return fetch(f"https://api.stock.naver.com/chart/foreign/item/{ric}",
                     params={"periodType": "dayCandle"}).json()

    code = chart_code(ticker, board)
    payload = chart(code)
    # Some NYSE listings use a .K suffix. Only an empty symbol response qualifies.
    if payload == {} and board == "NYSE" and "-" not in ticker:
        code += ".K"
        payload = chart(code)
    if (not isinstance(payload, dict) or payload.get("code") != code
            or payload.get("stockExchangeType") != board or payload.get("infoType") != "item"
            or payload.get("periodType") != "dayCandle" or payload.get("hasVolume") is not True
            or not isinstance(payload.get("priceInfos"), list)):
        raise ValueError("mismatched US daily chart")
    target = day.replace("-", "")
    row, = (r for r in payload["priceInfos"] if isinstance(r, dict) and r.get("localDate") == target)
    prices = [_positive(row[k]) for k in ("openPrice", "highPrice", "lowPrice", "closePrice")]
    volume = _positive(row["accumulatedTradingVolume"])
    if (not volume.is_integer() or abs(volume - raw[4]) > HALF_DAY_VOLUME_GAP * volume
            or not prices[2] <= min(prices[0], prices[3]) <= max(prices[0], prices[3]) <= prices[1]
            or any(abs(x - y) > HALF_DAY_CLOSE_GAP + 1e-9 for x, y in zip(prices, raw[:4], strict=True))):
        raise ValueError("unconfirmed US opening reference")
    return {"source": "naver_day_candle", "ticker": ticker, "board": board, "code": code,
            "session": day, "observed_at": stamp(clock()), "ohlc": prices, "volume": int(volume)}

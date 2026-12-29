"""Read an exchange-dated regular open for a provisional check. Never fetch a last-price proxy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from struct import pack
from zoneinfo import ZoneInfo

from market_data import swing_us_history
from market_data.calendar import session_times
from market_data.swing_master import BOARDS, get, symbol, utc_now
from market_data.swing_prices import ZONES, kis_quote


@dataclass(frozen=True)
class Opening:
    source: str
    price: float
    volume: int
    # Start of the regular opening minute, or the exchange quote time of the day chart.
    quote_at: datetime


class UnsafeBasis(ValueError):
    """Do not repair a flagged change in units by switching to an unflagged source."""


class OpeningConflict(ValueError):
    """Two valid bars give different opening prices."""


def _positive(value):
    if isinstance(value, bool):
        raise ValueError("invalid_opening_number")
    n = float(value)
    if not isfinite(n) or not 0 < n < 1e15:
        raise ValueError("invalid_opening_number")
    return n


def _bar(source, values, stamp):
    price, high, low, last, volume = map(_positive, values)
    if not (low <= min(price, last) <= max(price, last) <= high and volume.is_integer()):
        raise ValueError("invalid_opening_bar")
    return Opening(source, price, int(volume), stamp)


def _domestic(ticker, date8, bell):
    # Require a clean KRX action flag on every attempt, including after a provider failure.
    payload = kis_quote(
        "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
        "FHKST03010100",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": ticker,
            "FID_INPUT_DATE_1": date8,
            "FID_INPUT_DATE_2": date8,
            "FID_PERIOD_DIV_CODE": "D",
            "FID_ORG_ADJ_PRC": "1",
        },
    )
    if payload["output1"]["stck_shrn_iscd"] != ticker:
        raise ValueError("wrong_symbol")
    (row,) = (r for r in payload["output2"] if r.get("stck_bsop_date") == date8)
    rate = row.get("prtt_rate")
    try:
        clean = not isinstance(rate, bool) and float(rate) == 0
    except (ValueError, TypeError, OverflowError):
        clean = False
    if str(row.get("flng_cls_code", "")).strip() not in ("0", "00") or not clean:
        raise UnsafeBasis("krx_action_or_unknown_basis")
    day_open = _positive(row["stck_oprc"])
    # Exchange-only time bar, pinned to the actual bell (including delayed sessions).
    local = bell.astimezone(ZoneInfo(ZONES["KRX"])).strftime("%H%M%S")
    payload = kis_quote(
        "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
        "FHKST03010200",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": ticker,
            "FID_INPUT_HOUR_1": local,
            "FID_PW_DATA_INCU_YN": "N",
            "FID_ETC_CLS_CODE": "",
        },
    )
    (bar,) = (
        r for r in payload["output2"] if r.get("stck_bsop_date") == date8 and r.get("stck_cntg_hour") == local
    )
    opening = _bar(
        "kis_krx_minute",
        (bar[k] for k in ("stck_oprc", "stck_hgpr", "stck_lwpr", "stck_prpr", "cntg_vol")),
        bell,
    )
    if opening.price != day_open:
        raise OpeningConflict("opening_disagreement")
    return opening


def _us_rows(ticker, board, endpoint, tr_id, **params):
    code = ticker.replace("-", "/")
    exchange = {"NASDAQ": "NAS", "NYSE": "NYS"}[board]
    payload = kis_quote(
        "/uapi/overseas-price/v1/quotations/" + endpoint,
        tr_id,
        {"AUTH": "", "EXCD": exchange, "SYMB": code, **params},
    )
    if payload["output1"]["rsym"] not in {prefix + exchange + code for prefix in ("D", "R")}:
        raise ValueError("wrong_symbol")
    return payload["output2"]


def _overseas(ticker, board, date8, bell):
    rows = _us_rows(
        ticker,
        board,
        "inquire-time-itemchartprice",
        "HHDFS76950200",
        NMIN="1",
        PINC="0",
        NEXT="",
        NREC="40",
        FILL="",
        KEYB="",
    )
    # The API includes premarket executions. Neither the first returned row nor the
    # first non-null bar at/after the bell establishes the opening minute.
    local = bell.astimezone(ZoneInfo(ZONES["US"])).strftime("%H%M%S")
    (row,) = (r for r in rows if r.get("xymd") == date8 and r.get("xhms") == local)
    if row["tymd"] != date8:
        raise ValueError("wrong_trade_date")
    return _bar("kis_us_minute", (row[k] for k in ("open", "high", "low", "last", "evol")), bell)


def _us_chart(ticker, board, day, bell, close):
    resp = get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
        params={
            "interval": "1d",
            "range": "5d",
            "includePrePost": "false",
            "events": "splits",
        },
        headers={"User-Agent": "Mozilla/5.0"},
    )
    (result,) = resp.json()["chart"]["result"]
    meta = result["meta"]
    if (
        meta["symbol"] != ticker
        or meta["exchangeTimezoneName"] != ZONES["US"]
        or meta["instrumentType"] != "EQUITY"
        or meta["dataGranularity"] != "1d"
        or not swing_us_history.verified_series(meta, board)
    ):
        raise ValueError("wrong_listing")
    if result.get("events", {}).get("splits"):
        raise UnsafeBasis("split_in_opening_chart")
    traded = datetime.fromtimestamp(_positive(meta["regularMarketTime"]), timezone.utc)
    times = [datetime.fromtimestamp(_positive(t), timezone.utc) for t in result["timestamp"]]
    zone = ZoneInfo(ZONES["US"])
    dates = [t.astimezone(zone).date().isoformat() for t in times]
    if (
        dates != sorted(set(dates))
        or dates[-1] != day
        or not bell <= times[-1] <= traded < close
        or traded > utc_now()
    ):
        raise ValueError("wrong_chart_session")
    (quotes,) = result["indicators"]["quote"]
    keys = ("open", "high", "low", "close", "volume")
    if any(len(quotes[k]) != len(times) for k in keys):
        raise ValueError("unaligned_chart")
    return _bar("yahoo_regular_day", (quotes[k][-1] for k in keys), traded)


def fetch(market, day, ticker, board):
    if board not in BOARDS[market] or not ticker or symbol(market, ticker) != ticker:
        raise ValueError("invalid_opening_request")
    bell, close = session_times(market, day)
    date8 = day.replace("-", "")
    if market == "KRX":
        return _domestic(ticker, date8, bell)
    # Neither broker series has split metadata. Require a current independent
    # regular-session chart on every attempt, including after a partial outage.
    chart = _us_chart(ticker, board, day, bell, close)
    rows = _us_rows(ticker, board, "dailyprice", "HHDFS76240000", GUBN="0", BYMD=date8, MODP="0")
    # The first trade in the 09:30 minute can differ from the exchange daily open.
    # Use that minute only while the dated day candle is still absent.
    today = [r for r in rows if r["xymd"] == date8]
    if today:
        (row,) = today
        opening = _bar(
            "kis_us_day", (row[k] for k in ("open", "high", "low", "clos", "tvol")), chart.quote_at
        )
    else:
        opening = _overseas(ticker, board, date8, bell)
    # Daily charts use float32. A different price even at that precision is ambiguous.
    if pack("!f", opening.price) != pack("!f", chart.price):
        raise OpeningConflict("opening_disagreement")
    return opening

"""Daily research bars in the exchange's as-traded price and share units."""

from __future__ import annotations

import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd
import requests

from market_data import swing_krx_history as kr_history
from market_data import swing_us_history as us_history
from market_data.kis_data_client import KisDataClient
from market_data.swing_master import get, stamp, symbol, utc_now
from market_data.swing_us_history import HALF_DAY_CLOSE_GAP, HALF_DAY_VOLUME_GAP
from utils.config_loader import get_env

log = logging.getLogger(__name__)
FIELDS = ["Open", "High", "Low", "Close", "Volume"]
ZONES = {"KRX": "Asia/Seoul", "US": "America/New_York"}
BENCH = {"KOSPI": "^KS11", "KOSDAQ": "^KQ11", "NASDAQ": "^GSPC", "NYSE": "^GSPC"}
_PROVIDER_ERRORS = (requests.RequestException, ValueError, TypeError, KeyError, IndexError, ET.ParseError)
_kis_lock = threading.Lock()
_next_kis = 0.0
_kis_failed_until = 0.0
KIS_COOLDOWN_SECONDS = 60
KRX_CLOSE_BASIS = "krx_regular_close_v2:" + kr_history.VERSION
US_CLOSE_BASIS = us_history.VERSION


def transport_failure(exc):
    """Only classify read failures safe to revisit. Never expose URLs or provider bodies."""
    if isinstance(exc, requests.HTTPError):
        response = exc.response
        if (response is not None and 500 <= response.status_code < 600
                and "Retry-After" not in response.headers):
            return "provider_5xx"
        return "provider_http_rejected"
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return "provider_connection_failed"
    return None


@lru_cache(maxsize=1)
def _kis():
    if get_env("KIS_API_KEY") and get_env("KIS_API_SECRET"):
        return KisDataClient()
    return None


def kis_quote(path, tr_id, params):
    global _next_kis, _kis_failed_until
    client = _kis()
    if client is None or time.monotonic() < _kis_failed_until:
        raise ValueError("KIS quotes unavailable")
    with _kis_lock:
        time.sleep(max(0.0, _next_kis - time.monotonic()))
        _next_kis = time.monotonic() + 0.22
        try:
            payload = client._get(path, tr_id, params)
        except requests.RequestException as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status is None or status in (401, 403, 429) or status >= 500:
                _kis_failed_until = time.monotonic() + KIS_COOLDOWN_SECONDS
            raise
        if not isinstance(payload, dict):
            raise ValueError("KIS quotation error")
        if str(payload.get("rt_cd")) != "0":
            if str(payload.get("msg_cd", "")).startswith("EGW"):
                _kis_failed_until = time.monotonic() + KIS_COOLDOWN_SECONDS
            raise ValueError("KIS quotation error")
        return payload


def _numeric(value):
    if value is None or value == "":
        return np.nan
    return float(str(value).replace(",", ""))


def _frame(rows, market, source):
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("Date"))).tz_localize(ZONES[market])
    frame.index.name = "Date"
    frame = frame.sort_index()
    frame.attrs.update(
        source=source,
        observed_at=stamp(utc_now()),
        price_basis="as_traded",
        bar_time_precision="exchange_session",
    )
    return frame


class KrxHistoryRequests:
    """Pace a pre-open batch and retry an interrupted page within its time budget."""

    def __init__(self, deadline):
        self.deadline = deadline
        self.next_at = 0.
        self.retries = []
        self.requests = 0
        self.interrupted = False
        self.rejected = False

    def __call__(self, path, tr_id, params):
        while True:
            delay = max(0., self.next_at - time.monotonic())
            if utc_now() + timedelta(seconds=delay) >= self.deadline:
                raise ValueError("KRX quote deadline")
            if delay:
                time.sleep(delay)
            self.next_at = time.monotonic() + 1.05
            self.requests += 1
            try:
                return kis_quote(path, tr_id, params)
            except requests.RequestException as exc:
                reason = transport_failure(exc)
                if reason not in ("provider_connection_failed", "provider_5xx"):
                    self.rejected = True
                    raise
                if (len(self.retries) >= 2
                        or utc_now() + timedelta(seconds=KIS_COOLDOWN_SECONDS + 16) >= self.deadline):
                    self.interrupted = True
                    raise
            # Reissue only this dated page, never a whole ticker or screen.
            self.retries.append({"ticker": params["FID_INPUT_ISCD"], "reason": reason})
            time.sleep(KIS_COOLDOWN_SECONDS + 1)


def _kis_history(market, ticker, start, end, board, krx_batch=None):
    # Order/account endpoints are never used. Request original as-traded bars.
    if ticker.startswith("^") or (market == "US" and board not in ("NASDAQ", "NYSE")):
        return pd.DataFrame()
    rows, cursor = [], end.replace("-", "")
    lower = start.replace("-", "")
    for _ in range(32):
        if market == "KRX":
            payload = (krx_batch or kis_quote)(
                "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
                "FHKST03010100",
                {
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": ticker,
                    "FID_INPUT_DATE_1": lower,
                    "FID_INPUT_DATE_2": cursor,
                    "FID_PERIOD_DIV_CODE": "D",
                    "FID_ORG_ADJ_PRC": "1",
                },
            )
            code = (payload.get("output1") or {}).get("stck_shrn_iscd")
            if code and code != ticker:
                raise ValueError("mismatched KIS symbol")
            keys = (
                "stck_bsop_date",
                "stck_oprc",
                "stck_hgpr",
                "stck_lwpr",
                "stck_clpr",
                "acml_vol",
                "acml_tr_pbmn",
            )
        else:
            payload = kis_quote(
                "/uapi/overseas-price/v1/quotations/dailyprice",
                "HHDFS76240000",
                {
                    "AUTH": "",
                    "EXCD": {"NASDAQ": "NAS", "NYSE": "NYS"}[board],
                    "SYMB": ticker.replace("-", "/"),
                    "GUBN": "0",
                    "BYMD": cursor,
                    "MODP": "0",
                },
            )
            keys = ("xymd", "open", "high", "low", "clos", "tvol", "tamt")
        batch = [r for r in payload.get("output2", []) if r.get(keys[0])]
        if not batch:
            break
        oldest = min(r[keys[0]] for r in batch)
        if oldest > cursor:
            break
        for r in batch:
            day = r[keys[0]]
            if lower <= day <= cursor:
                bar = dict(zip(FIELDS + ["Amount"], (_numeric(r.get(k)) for k in keys[1:])))
                bar["Date"] = pd.to_datetime(day, format="%Y%m%d")
                if market == "KRX":
                    # The split field isn't standardized to a share multiplier. Keep the raw
                    # codes for audit, and mark only an explicitly clean action row as clean.
                    bar["KIS split rate"] = r.get("prtt_rate")
                    bar["KIS ex code"] = r.get("flng_cls_code")
                    rate, ex = _numeric(r.get("prtt_rate")), str(r.get("flng_cls_code", "")).strip()
                    if np.isfinite(rate) and ex:
                        bar["Corporate Action"] = bool(rate != 0 or ex not in ("0", "00"))
                rows.append(bar)
        if oldest <= lower:
            break
        cursor = (pd.Timestamp(oldest) - pd.Timedelta(days=1)).strftime("%Y%m%d")
    return _frame(rows, market, "kis_daily_raw")


def _regular_quote(frame, meta, board, quote_at, close):
    """A KRX chart may lose its final close overnight while retaining the dated regular print."""
    if not pd.isna(frame.Close.iloc[-1]) or abs(quote_at - close) > timedelta(minutes=1):
        return
    if not kr_history.krw_chart(meta, board):
        return
    try:
        value, low, high = (_numeric(meta.get(k)) for k in (
            "regularMarketPrice", "regularMarketDayLow", "regularMarketDayHigh"))
    except (TypeError, ValueError, OverflowError):
        return
    last = frame.iloc[-1]
    if (not np.isfinite([low, value, high]).all() or not 0 < low <= value <= high
            or low != last.Low or high != last.High or not low <= last.Open <= high):
        return
    frame.loc[frame.index[-1], "Close"] = value
    frame.attrs["regular_quote"] = {"price": value, "at": quote_at.isoformat(), "daily_close": None}


def _encoded_close_boundary(bar, reported):
    """A missing close can equal a quoted extreme encoded in the chart as a float32 cent."""
    price = float(reported[2])
    if not (bar[2] <= bar[0] <= bar[1] and 0 < price < float(np.finfo(np.float32).max)
            and price == round(price, 2)):
        return None
    index = 1 if price > bar[1] else 2 if price < bar[2] else None
    if (index is not None and reported[index - 1] == price
            and abs(bar[index] - price) <= HALF_DAY_CLOSE_GAP and bar[index] == float(np.float32(price))):
        return index
    return None


def _us_regular_print(frame, meta, board, quote_at, session, bar_at, *, missing_close=False):
    """Validate the exchange's regular bar, independently of a broker's changing daily total."""
    opened, closed = session
    if (not us_history.verified_series(meta, board) or bar_at not in (opened.timestamp(), quote_at.timestamp())
            or not closed - timedelta(minutes=1) <= quote_at <= closed + timedelta(minutes=5)):
        return
    try:
        period = meta["currentTradingPeriod"]["regular"]
        if period["start"] != opened.timestamp() or period["end"] != closed.timestamp():
            return
        last = frame.iloc[-1]
        reported = np.array([_numeric(meta[k]) for k in (
            "regularMarketDayHigh", "regularMarketDayLow", "regularMarketPrice", "regularMarketVolume"
        )])
        bar = last[FIELDS].to_numpy(dtype=float, copy=True)
    except (KeyError, TypeError, ValueError, OverflowError):
        return
    # A long chart can have an explicit null in the final close cell even
    # when its independently timestamped regular print is complete.
    boundary = None
    if missing_close and np.isnan(bar[3]):
        bar[3] = reported[2]
        boundary = _encoded_close_boundary(bar, reported)
        if boundary is not None:
            original = float(bar[boundary])
            bar[boundary] = bar[3]
    if (not np.isfinite(bar).all() or not np.isfinite(reported).all() or np.any(bar <= 0)
            or not bar[2] <= min(bar[0], bar[3]) <= max(bar[0], bar[3]) <= bar[1]
            or not np.allclose(bar[1:4], reported[:3], rtol=0, atol=HALF_DAY_CLOSE_GAP + 1e-9)
            or not bar[4].is_integer() or bar[4] != reported[3]):
        return
    if missing_close:
        frame.loc[frame.index[-1], "Close"] = bar[3]
        frame.attrs["last_close_source"] = "yahoo_us_regular_close"
    frame.attrs["us_regular_print"] = {
        "session": frame.index[-1].date().isoformat(), "at": quote_at.isoformat(),
        "close_at": closed.isoformat(), "price": float(reported[2]), "daily_close_missing": missing_close,
        "high": float(reported[0]), "low": float(reported[1]), "volume": int(reported[3]),
    }
    if boundary is not None:
        field = FIELDS[boundary]
        frame.loc[frame.index[-1], field] = bar[boundary]
        frame.attrs["us_regular_print"]["chart_boundary"] = {"field": field, "original": original}


def _yahoo(market, ticker, start, end, board):
    if market == "KRX" and not ticker.startswith("^"):
        if board not in ("KOSPI", "KOSDAQ"):
            return pd.DataFrame()
        code = ticker + (".KS" if board == "KOSPI" else ".KQ")
    else:
        code = ticker
    zone = ZONES[market]
    # Yahoo's OHLC is already split-adjusted even with auto_adjust=False. All
    # subsequent splits through acquisition are needed to recover historical raw prices.
    now = utc_now()
    first = pd.Timestamp(start, tz=zone)
    resp = get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{code}",
        params={
            "period1": int(first.timestamp()),
            "period2": int(now.timestamp()) + 1,
            "interval": "1d",
            "events": "div,splits" if market == "KRX" and not ticker.startswith("^") else "splits",
            "includePrePost": "false",
        },
        headers={"User-Agent": "Mozilla/5.0"},
    )
    (payload,) = resp.json()["chart"]["result"]
    if payload["meta"]["symbol"].upper() != code or payload["meta"]["exchangeTimezoneName"] != zone:
        raise ValueError("mismatched Yahoo identity or exchange")
    index = pd.to_datetime(payload["timestamp"], unit="s", utc=True).tz_convert(zone).normalize()
    (quote,) = payload["indicators"]["quote"]
    frame = pd.DataFrame({k: quote[k.lower()] for k in FIELDS}, index=index, dtype=float)
    frame.index.name = "Date"
    if not frame.index.is_monotonic_increasing or frame.index.has_duplicates:
        raise ValueError("duplicate or unordered Yahoo sessions")
    splits = pd.Series(0.0, index=index)
    for event in payload.get("events", {}).get("splits", {}).values():
        day = pd.Timestamp(event["date"], unit="s", tz="UTC").tz_convert(zone).normalize()
        denominator = float(event["denominator"])
        if denominator <= 0 or not np.isfinite(denominator):
            raise ValueError("invalid Yahoo split denominator")
        ratio = float(event["numerator"]) / denominator
        if not np.isfinite(ratio) or ratio <= 0 or day not in index or splits.at[day]:
            raise ValueError("invalid Yahoo split event")
        splits.at[day] = ratio
    factors = splits.replace(0, 1).iloc[::-1].cumprod().iloc[::-1].shift(-1, fill_value=1.0)
    frame[FIELDS[:4]] = frame[FIELDS[:4]].mul(factors, axis=0)
    frame["Volume"] = frame["Volume"] / factors
    frame["Stock Splits"] = splits
    if market == "KRX" and not ticker.startswith("^"):
        frame.attrs["krx_cash_events"] = kr_history.payouts(payload, board, now)
    frame = frame.loc[start:end].copy()
    # The day label and candle timestamp can both refer to the open, even
    # after the bell. A lagged quote must not become an immutable close.
    if len(frame) and frame.index[-1] == index[-1] and (pd.Timestamp(now) - index[-1]).days <= 8:
        from market_data.calendar import session_times

        day = index[-1].date()
        session = session_times(market, day)
        quote_at = pd.to_datetime(payload["meta"].get("regularMarketTime"), unit="s", utc=True, errors="coerce")
        if (
            not session
            or now < session[1]
            or pd.isna(quote_at)
            or quote_at < session[1] - timedelta(minutes=1)
            or quote_at > now
            or quote_at.tz_convert(zone).date() != day
        ):
            frame = frame.iloc[:-1].copy()
            frame.attrs["withheld_unfinalized_session"] = day.isoformat()
        elif market == "KRX" and not ticker.startswith("^"):
            _regular_quote(frame, payload["meta"], board, quote_at, session[1])
        elif market == "US" and not ticker.startswith("^"):
            _us_regular_print(frame, payload["meta"], board, quote_at, session, payload["timestamp"][-1],
                              missing_close=quote["close"][-1] is None)
        if not pd.isna(quote_at):
            frame.attrs["last_regular_quote_at"] = quote_at.isoformat()
    if market == "US" and us_history.verified_series(payload["meta"], board):
        frame.attrs["verified_us_venue"] = board
    frame.attrs.update(
        source="yahoo_chart",
        price_basis="as_traded",
        observed_at=stamp(utc_now()),
        board=board
        or {"NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NYQ": "NYSE"}.get(
            payload["meta"].get("exchangeName")
        ),
        action_source="yahoo_split_events",
        volume_basis="index" if ticker.startswith("^") else "shares",
        bar_time_precision="exchange_session",
    )
    return frame


def _verify_last_close(frame, market, ticker, board):
    # Some Yahoo responses have an explicit null regular close while retaining
    # the completed day's OH(L)V. Preserve the independent confirmation.
    day = frame.index[-1].date().isoformat()
    if market == "US":
        if board not in ("NASDAQ", "NYSE") or pd.notna(frame.Close.iloc[-1]):
            return
        ric = us_history.chart_code(ticker, board)
        payload = get(
            f"https://api.stock.naver.com/stock/{ric}/price", params={"page": 1, "pageSize": 5}
        ).json()
        row = next(
            (
                r
                for r in payload
                if r["stockExchangeType"]["name"] == board and r["localTradedAt"][:10] == day
            ),
            None,
        )
        if not row:
            return
        clock = pd.Timestamp(row["localTradedAt"])
        from web.services.decision_label_service import exchange_schedule

        session = exchange_schedule(market).loc[day]
        if clock.tzinfo is None or not session["open"] <= clock <= session["close"] + pd.Timedelta(
            minutes=5
        ):
            return
        reference = [_numeric(row[key]) for key in ("openPrice", "highPrice", "lowPrice")]
        if not np.allclose(frame.iloc[-1][["Open", "High", "Low"]].astype(float), reference, rtol=0.005):
            return
        close = _numeric(row["closePrice"])
        if np.isfinite(close) and reference[2] <= close <= reference[1]:
            frame.loc[frame.index[-1], "Close"] = close
            frame.attrs.update(
                last_close_source="naver_us_regular",
                last_close_session=day,
                last_close_timestamp=row["localTradedAt"],
                observed_at=stamp(utc_now()),
            )
        return
    if market == "KRX" and not ticker.startswith("^"):
        _krx_regular_close(frame, ticker)


def _krx_regular_close(frame, ticker, yahoo=None):
    """Keep the dated KIS turnover. Verify the last regular close separately.

    On a KRX after-market day the last KIS 'stck_clpr' can be the later
    transaction. A one-percent tolerance cannot distinguish those markets.
    """
    if frame.empty or frame.index.has_duplicates:
        return frame
    if yahoo is not None and yahoo.index.has_duplicates:
        raise ValueError("duplicate KRX comparison dates")
    key = frame.index[-1]
    day = key.date().isoformat()
    original = _numeric(frame.at[key, "Close"])
    secondary = None
    if yahoo is not None and key in yahoo.index:
        secondary = _numeric(yahoo.at[key, "Close"])
    frame.attrs["krx_close_basis"] = KRX_CLOSE_BASIS
    # A metadata-only print also needs confirmation from Naver, even if KIS agrees.
    if (yahoo is not None and not yahoo.attrs.get("regular_quote")
            and secondary is not None and np.isfinite(secondary) and secondary > 0
            and abs(original - secondary) <= .01):
        frame.attrs.update(last_close_source="kis_yahoo_agreement", last_close_session=day)
        return frame

    def reject(reason):
        frame.loc[key, "Provider Mismatch"] = True
        frame.attrs.update(last_close_error=reason, last_close_session=day, observed_at=stamp(utc_now()))
        return frame

    try:
        record = _naver_regular(ticker, day, day).get(day) or {}
        regular = _numeric(record.get("regularMarketClosingPrice"))
        later = _numeric(record.get("closingPrice"))
    except _PROVIDER_ERRORS:
        return reject("regular_close_unavailable")
    if not np.isfinite(regular) or regular <= 0 or not frame.at[key, "Low"] <= regular <= frame.at[key, "High"]:
        return reject("regular_close_unverified")
    if secondary is not None and np.isfinite(secondary) and abs(secondary - regular) > .01:
        return reject("regular_close_disagreement")
    # Allow a different KIS value only if the later field identifies it and
    # both independent regular close readings agree. Preserve the other OHLC checks.
    if np.isfinite(original) and abs(original - regular) > .01:
        if (secondary is None or not np.isfinite(secondary) or not np.isfinite(later)
                or abs(original - later) > .01):
            return reject("regular_close_disagreement")
        frame.attrs["reported_close"] = original
        frame.attrs["later_close"] = later
    elif not np.isfinite(original) and (yahoo is not None or frame.attrs.get("source") in ("kis_daily_raw", "yahoo_chart")):
        return reject("regular_close_unverified")
    if yahoo is not None and yahoo.attrs.get("regular_quote") and key == yahoo.index[-1]:
        frame.attrs["regular_quote"] = yahoo.attrs["regular_quote"]
    frame.loc[key, "Close"] = regular
    frame.attrs.update(last_close_source="naver_krx_regular", last_close_session=day,
                       observed_at=stamp(utc_now()))
    return frame


def _naver_index(market, ticker, start, end):
    code = {"^KS11": "KOSPI", "^KQ11": "KOSDAQ"}.get(ticker)
    if not code:
        return pd.DataFrame()
    response = get(
        "https://fchart.stock.naver.com/sise.nhn",
        params={
            "symbol": code,
            "timeframe": "day",
            "requestType": 1,
            "startTime": start.replace("-", ""),
            "endTime": end.replace("-", ""),
        },
    )
    chart = ET.fromstring(response.content.decode("cp949")).find(".//chartdata")
    if chart is None or chart.get("symbol") != code:
        return pd.DataFrame()
    rows = []
    for item in chart.findall("item"):
        day, *values = item.attrib["data"].split("|")
        rows.append({"Date": pd.Timestamp(day), **dict(zip(FIELDS, map(float, values), strict=True))})
    return _frame(rows, market, "naver_index")


def _naver_regular(ticker, start, end):
    rows, cursor = {}, None
    for _ in range(32):
        params = {"code": ticker, "size": 100}
        if cursor:
            params["cursor"] = cursor
        result = get("https://m.stock.naver.com/front-api/stock/domestic/trend", params=params).json()[
            "result"
        ]
        batch = result["items"]
        if not batch:
            break
        for r in batch:
            day = r["localTradedAt"]
            if start <= day <= end:
                if day in rows:
                    raise ValueError("duplicate Naver trend session")
                rows[day] = r["krx"]
        nxt = result.get("cursor")
        if (
            min(r["localTradedAt"] for r in batch) <= start
            or not result.get("hasNext")
            or not nxt
            or cursor == nxt
        ):
            break
        cursor = nxt
    return rows


def _naver_raw(ticker, start, end):
    # The daily price endpoint contains original OHLC and volume. Its closing
    # price can include after-hours transactions. Require the regular close.
    lower = (date.fromisoformat(start) - timedelta(days=10)).isoformat()
    regular = _naver_regular(ticker, lower, end)
    rows = []
    for page in range(1, 33):
        data = get(
            f"https://m.stock.naver.com/api/stock/{ticker}/price", params={"page": page, "pageSize": 60}
        ).json()
        if not data:
            break
        for item in data:
            day = item["localTradedAt"]
            if day not in regular:
                continue
            meta = regular[day]
            close = _numeric(meta.get("regularMarketClosingPrice"))
            rows.append(
                {
                    "Date": day,
                    "Open": _numeric(item["openPrice"]),
                    "High": _numeric(item["highPrice"]),
                    "Low": _numeric(item["lowPrice"]),
                    "Close": close,
                    "Volume": _numeric(meta.get("tradingVolume")),
                    "Reference": _numeric(meta.get("basePrice")),
                }
            )
        if data[-1]["localTradedAt"] <= lower:
            break
    frame = _frame(rows, "KRX", "naver_daily_regular")
    if not frame.empty:
        prior = frame.Close.shift()
        known = prior.notna() & frame.Reference.notna() & (frame.Reference > 0)
        frame["Corporate Action"] = (frame.Reference != prior).where(known)
        frame.attrs["action_source"] = "regular_reference_against_preceding_raw_close"
        frame.attrs.update(krx_close_basis=KRX_CLOSE_BASIS, last_close_source="naver_krx_regular")
        frame = frame.loc[start:end]
    return frame


def _safe(call, *args):
    try:
        return call(*args)
    except _PROVIDER_ERRORS as exc:
        log.debug("Swing quote %s failed (%s)", call.__name__, type(exc).__name__)
        return pd.DataFrame()


def fetch_history(
    market: str, ticker: str, start: str, end: str, *, board: str | None = None, krx_batch=None,
    holding_mark: bool = False,
) -> pd.DataFrame:
    """Inclusive exchange-local session dates, as-traded OHLCV. Unknown actions stay unknown."""
    if market not in ZONES or date.fromisoformat(end) < date.fromisoformat(start):
        raise ValueError("invalid market or date range")
    is_index = ticker in BENCH.values() or (market == "US" and re.fullmatch(r"\^[A-Z0-9]{1,12}", ticker))
    if not is_index:
        if board is None and market == "KRX":
            board = {"KS": "KOSPI", "KQ": "KOSDAQ"}.get(ticker.rpartition(".")[2].upper())
        ticker = symbol(market, ticker)
        if not ticker:
            return pd.DataFrame()
    if market == "KRX" and ticker.startswith("^"):
        frame = _safe(_naver_index, market, ticker, start, end)
        return frame if not frame.empty else _safe(_yahoo, market, ticker, start, end, board)
    day = pd.Timestamp(utc_now()).tz_convert(ZONES[market]).date().isoformat()
    args = (krx_batch,) if market == "KRX" and krx_batch is not None else ()
    kis = _safe(_kis_history, market, ticker, start, end, board, *args)
    yahoo = _safe(_yahoo, market, ticker, start, end, board)
    result = _combine(market, ticker, start, end, board, kis, yahoo, mark_day=day if holding_mark else None)
    if market == "US" and not is_index:
        result.attrs["us_close_basis"] = US_CLOSE_BASIS
        if end >= day:
            return _us_same_day(result, yahoo, day, holding_mark)
    return result


def _us_same_day(frame, yahoo, day, holding_mark):
    """Only holdings may use a verified regular print before the second feed confirms it.

    On half days a dated KIS candle can keep changing well past the regular close.
    Do not permanently settle on a provisional price or lose older due labels.
    """
    if frame.empty or frame.index[-1].date().isoformat() != day:
        return frame
    proof = yahoo.attrs.get("us_regular_print", {})
    primary = frame.attrs.get("source") == "kis_daily_raw"
    verified = (not yahoo.empty and proof.get("session") == day
                and frame.index[-1] == yahoo.index[-1] and not frame.index.has_duplicates)
    confirmed = bool(verified and primary and np.isclose(frame.Close.iloc[-1], proof["price"],
                                                        rtol=0, atol=HALF_DAY_CLOSE_GAP + 1e-9))
    if confirmed and not holding_mark and frame["Provider Mismatch"].iloc[-1]:
        confirmed = False
    if not verified or not (holding_mark or confirmed):
        history = frame.iloc[:-1].copy()
        history.attrs["withheld_unfinalized_session"] = day
        return history
    if not holding_mark:
        return frame
    marked = frame.copy()
    report = {**proof, "kis_confirmed": confirmed}
    if primary:
        report["kis_close"] = float(frame.Close.iloc[-1])
        # Preserve split and provider mismatch flags. Never combine a regular
        # volume with a provisional turnover amount from a different tape.
        marked.loc[marked.index[-1], FIELDS] = yahoo.iloc[-1][FIELDS].to_numpy()
        if "Amount" in marked:
            marked.loc[marked.index[-1], "Amount"] = np.nan
    # Keep the precision of the OHLC candle, including a close at its high or low.
    marked.attrs.update(us_regular_print=report, last_close_source="yahoo_us_regular_close")
    return marked


@lru_cache(maxsize=8192)
def _us_half_day(day):
    from market_data.calendar import us_half_day_publication
    return us_half_day_publication(day) is not None


def us_half_day_mismatches(days, raw, reference, *, mark_day=None, verify_open=None):
    """Check date-aligned KIS and Yahoo OHLCV even after the NY date changes."""
    mismatches = np.zeros(len(days), dtype=bool)
    positions = [i for i, day in enumerate(days) if day != mark_day and _us_half_day(day)]
    if not positions:
        return mismatches
    left = raw[positions, :5]
    right = reference[positions, :5]
    prices = right[:, [0, 3]]
    # Some chart prices serialize a float32 cent, e.g. 1086.04 as 1086.0400390625.
    # Restore only that representation. Genuine sub-cent prints keep their precision.
    cents = prices.round(2)
    prices = np.where(cents.astype(np.float32).astype(float) == prices, cents, prices)
    valid = np.ones(len(positions), dtype=bool)
    for bars in (left, right):
        valid &= (np.isfinite(bars) & (bars > 0)).all(axis=1)
        valid &= bars[:, 2] <= np.minimum(bars[:, 0], bars[:, 3])
        valid &= bars[:, 1] >= np.maximum(bars[:, 0], bars[:, 3])
        valid &= np.isclose(bars[:, 4], bars[:, 4].round(), rtol=0, atol=1e-6)
    valid &= abs(left[:, 3] - prices[:, 1]) <= HALF_DAY_CLOSE_GAP + 1e-9
    valid &= abs(left[:, 4] - right[:, 4]) <= HALF_DAY_VOLUME_GAP * right[:, 4]
    open_ok = abs(left[:, 0] - prices[:, 0]) <= HALF_DAY_CLOSE_GAP + 1e-9
    if verify_open:
        # An extra source can only corroborate the opening price. Even a
        # small share-count disagreement disables this exception.
        for j in np.flatnonzero(valid & ~open_ok & (left[:, 4] == right[:, 4])):
            open_ok[j] = verify_open(positions[j], left[j], right[j])
    mismatches[positions] = ~(valid & open_ok)
    return mismatches


def _combine(market, ticker, start, end, board, kis, yahoo, *, mark_day=None):
    if kis.empty:
        if not yahoo.empty:
            if market == "KRX":
                return _krx_regular_close(yahoo, ticker)
            if not ticker.startswith("^") and date.fromisoformat(end) >= utc_now().date() - timedelta(
                days=8
            ):
                try:
                    _verify_last_close(yahoo, market, ticker, board or yahoo.attrs.get("board"))
                except _PROVIDER_ERRORS:
                    yahoo.attrs["crosscheck_unavailable"] = "naver_regular"
            return yahoo
        if market == "US":
            return yahoo
        return _safe(_naver_raw, ticker, start, end)
    if yahoo.empty:
        return _krx_regular_close(kis, ticker) if market == "KRX" else kis
    if kis.index.has_duplicates or kis.index.max() < yahoo.index.max():
        yahoo.attrs["rejected_source"] = "kis_duplicate_or_stale"
        return _krx_regular_close(yahoo, ticker) if market == "KRX" else yahoo
    primary_at = kis.attrs["observed_at"]
    if market == "KRX":
        _krx_regular_close(kis, ticker, yahoo)
    together = kis.index.intersection(yahoo.index)
    if len(together):
        # Keep the authoritative as-traded bars and flag disagreements for consumers.
        # Precision differences under 1% are common across consolidated US tapes.
        diff = ((kis.loc[together, FIELDS[:4]] / yahoo.loc[together, FIELDS[:4]] - 1).abs() > 0.01).any(
            axis=1
        )
        if market == "US" and not ticker.startswith("^"):
            if yahoo.attrs.get("us_regular_print"):
                kis.attrs["us_close_reference"] = dict(yahoo.attrs["us_regular_print"])

            def verify_open(i, raw, reference):
                when = together[i]
                if (board not in ("NASDAQ", "NYSE") or yahoo.attrs.get("verified_us_venue") != board
                        or diff.loc[when] or yahoo.loc[when, "Stock Splits"] != 0):
                    return False
                day = when.date().isoformat()
                try:
                    proof = us_history.corroborate(ticker, board, day, raw, fetch=get, clock=utc_now)
                except (*_PROVIDER_ERRORS, OverflowError):
                    return False
                proof.update(yahoo_open=float(reference[0]), kis_open=float(raw[0]))
                kis.attrs.setdefault("us_open_checks", {})[day] = proof
                return True

            diff |= us_half_day_mismatches(
                together.strftime("%Y-%m-%d"), kis.loc[together, FIELDS].to_numpy(dtype=float),
                yahoo.loc[together, FIELDS].to_numpy(dtype=float), mark_day=mark_day, verify_open=verify_open,
            )
        kis["Provider Mismatch"] = diff.reindex(kis.index)
        if kis.attrs.get("last_close_error"):
            kis.loc[kis.index[-1], "Provider Mismatch"] = True
        kis["Stock Splits"] = yahoo["Stock Splits"].reindex(kis.index)
        if market == "KRX":
            try:
                kr_history.verify(kis, yahoo, ticker, regular=_naver_regular, daily=_naver_raw)
            except _PROVIDER_ERRORS as exc:
                # A missing third source cannot clear a mismatch or a rights flag.
                kis.attrs["krx_history_unavailable"] = type(exc).__name__
        kis.attrs.update(
            primary_observed_at=primary_at,
            crosscheck_observed_at=yahoo.attrs["observed_at"],
            crosscheck="yahoo_chart",
            action_source="yahoo_split_events_and_kis_raw",
            observed_at=stamp(utc_now()),
        )
    return kis

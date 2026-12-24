"""Verify the KRX-only turnover leaders when the dated exchange report is delayed."""
from __future__ import annotations

from datetime import timedelta
import json
import sqlite3
import time

import requests

from market_data.calendar import KST, completed_sessions, session_times
from market_data.swing_master import stamp, symbol, utc_now
from market_data.swing_prices import KIS_COOLDOWN_SECONDS, _kis_history, kis_quote, transport_failure
from web.db import connection

MARKETS = {"KOSPI": "0001", "KOSDAQ": "1001"}
LIMIT = 30
TARGET = 60
MAX_SPLITS = 16
SOURCE = "kis_krx_dated_turnover"


class _BoardRequests:
    """One transport retry across an entire venue, including date checks and the final anchor."""

    def __init__(self):
        self.recovered = None

    def __call__(self, read, *args):
        try:
            return read(*args)
        except requests.RequestException as exc:
            reason = transport_failure(exc)
            if self.recovered is not None or reason not in ("provider_connection_failed", "provider_5xx"):
                raise
        # Let the shared quotation client's circuit recover. Retry the same
        # page or daily bar, keeping all uncommitted evidence in this call.
        time.sleep(KIS_COOLDOWN_SECONDS + 1)
        result = read(*args)
        self.recovered = {"reason": reason, "stage": "daily" if read is _check_bar else "rank"}
        return result


def _paced(request, *args):
    """Space the two full-board checks like the US bulk turnover confirmation."""
    started = time.monotonic()
    result = request(*args)
    time.sleep(max(0., 1.05 - (time.monotonic() - started)))
    return result


def _fetch(board, low, high):
    return _paced(
        kis_quote,
        "/uapi/domestic-stock/v1/quotations/volume-rank", "FHPST01710000",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_COND_SCR_DIV_CODE": "20171",
         "FID_INPUT_ISCD": MARKETS[board], "FID_DIV_CLS_CODE": "0",
         "FID_BLNG_CLS_CODE": "3", "FID_TRGT_CLS_CODE": "111111111",
         "FID_TRGT_EXLS_CLS_CODE": "0000000000", "FID_INPUT_PRICE_1": str(low) if low else "",
         "FID_INPUT_PRICE_2": str(high) if high else "", "FID_VOL_CNT": "", "FID_INPUT_DATE_1": ""},
    )["output"]


def _quantity(value):
    raw = str(value)
    if not raw.isascii() or not raw.isdigit() or int(raw) <= 0:
        raise ValueError("invalid KRX turnover quantity")
    return int(raw)


def _page(board, low, high):
    rows = []
    for n, raw in enumerate(_fetch(board, low, high), 1):
        t = symbol("KRX", raw["mksc_shrn_iscd"])
        price = _quantity(raw["stck_prpr"])
        amount = _quantity(raw["acml_tr_pbmn"])
        volume = _quantity(raw["acml_vol"])
        if (not t or _quantity(raw["data_rank"]) != n or n > LIMIT or price < low
                or (high is not None and price > high) or (rows and rows[-1]["amount"] < amount)):
            raise ValueError("invalid KRX ranking page")
        rows.append(dict(ticker=t, close=price, volume=volume, amount=amount))
    if len({r["ticker"] for r in rows}) != len(rows):
        raise ValueError("duplicate KRX ranking row")
    return rows


def _leaders(board, *, query=None):
    """A full page only bounds unseen amounts. Split until every bound is below rank 60."""
    query = query or _BoardRequests()
    root = query(_page, board, 0, None)
    partitions = [(0, None, root)]
    for step in range(MAX_SPLITS + 1):
        ordered = sorted((r for _, _, page in partitions for r in page), key=lambda r: (-r["amount"], r["ticker"]))
        if len({r["ticker"] for r in ordered}) != len(ordered):
            raise ValueError("overlapping KRX price ranges")
        cutoff = ordered[TARGET - 1]["amount"] if len(ordered) >= TARGET else 0
        unresolved = [(p[-1]["amount"], i) for i, (_, _, p) in enumerate(partitions)
                      if len(p) == LIMIT and p[-1]["amount"] >= cutoff]
        if not unresolved:
            if not cutoff:
                raise ValueError("insufficient KRX ranking depth")
            # A short response can also be a truncated page. Its last known
            # amount, never zero, has to certify the cutoff as well.
            if any(not p or p[-1]["amount"] >= cutoff for _, _, p in partitions):
                raise ValueError("unresolved KRX rank boundary")
            return ordered[:TARGET], root, [
                {"low": lo, "high": hi, "rows": len(p), "upper_bound": p[-1]["amount"]}
                for lo, hi, p in partitions
            ]
        if step == MAX_SPLITS:
            break
        _, i = max(unresolved)
        lo, hi, parent = partitions.pop(i)
        prices = sorted({row["close"] for row in parent})
        if len(prices) < 2:
            break
        pivot = prices[(len(prices) - 1) // 2]
        left, right = query(_page, board, lo, pivot), query(_page, board, pivot + 1, hi)
        children = {r["ticker"]: r for r in left + right}
        if (any(children.get(r["ticker"]) != r for r in parent)
                or sorted((r["amount"] for r in children.values()), reverse=True)[:LIMIT]
                != [r["amount"] for r in parent]):
            raise ValueError("KRX subranges do not reproduce parent")
        partitions.extend([(lo, pivot, left), (pivot + 1, hi, right)])
    raise ValueError("unresolved KRX rank boundary")


def _check_bar(row, day, board):
    frame = _paced(_kis_history, "KRX", row["ticker"], day, day, board)
    if len(frame) != 1 or frame.index[0].strftime("%Y-%m-%d") != day:
        raise ValueError("KRX ranking day mismatch")
    bar = frame.iloc[0]
    if (bar["Close"], bar["Volume"], bar["Amount"]) != (row["close"], row["volume"], row["amount"]):
        raise ValueError("KRX ranking totals mismatch")


def _directory(board, opening, now):
    """Use the already observed KIS listing file, including alphanumeric codes."""
    day_end = opening.astimezone(KST).replace(hour=23, minute=59, second=59, microsecond=999999)
    try:
        db = sqlite3.connect(connection.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            ts = db.execute("""SELECT MAX(observed_at) FROM swing_listing_refresh WHERE market='KRX'
                               AND observed_at BETWEEN ? AND ?""",
                            (stamp(opening - timedelta(hours=2)), stamp(min(now, day_end)))).fetchone()[0]
            if not ts:
                raise ValueError("KRX master unavailable")
            rows = db.execute("""SELECT ticker,details FROM swing_listing_history WHERE market='KRX'
                                 AND valid_from<=? AND (valid_to IS NULL OR valid_to>?)""", (ts, ts))
            master = {}
            for ticker, raw in rows:
                item = json.loads(raw)
                if item.get("board") != board:
                    continue
                if ticker in master or item.get("ticker") != ticker or item.get("source") != "kis_master":
                    raise ValueError("ambiguous KRX listing")
                master[ticker] = item
            return master, ts
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise ValueError("KRX master unavailable") from exc


def verified_ranking(board, day):
    """Validate every retained row against the master and dated unadjusted KRX bar."""
    started = utc_now()
    times = session_times("KRX", day)
    if (not times or started < times[1] + timedelta(minutes=30)
            or completed_sessions("KRX", started, 1) != [day]):
        raise ValueError("unfinished KRX ranking")
    master, observed = _directory(board, times[0], started)
    query = _BoardRequests()
    leaders, anchor, bounds = _leaders(board, query=query)
    for row in leaders:
        item = master.get(row["ticker"])
        if not item or item["kind"] in ("etf", "etn") or item["board"] != board or not item.get("issuer_id"):
            raise ValueError("KRX ranking listing mismatch")
        query(_check_bar, row, day, board)
        row.update(isin=item["issuer_id"], board=board, checked_at=stamp(utc_now()))
    if query(_page, board, 0, None) != anchor:
        raise ValueError("KRX ranking changed during verification")
    return {"board": board, "session": day, "source": SOURCE, "rows": leaders,
            "requested_at": stamp(started), "observed_at": stamp(utc_now()),
            "bounds": bounds, "venue": "J", "currency": "KRW", "verified": len(leaders),
            "master_observed_at": observed, "recovered_request": query.recovered}

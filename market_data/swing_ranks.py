"""Prior-session turnover screens. Rank sources are not market-cap lists."""

import csv
import io
import math
import re
from datetime import datetime, timedelta
from functools import lru_cache

import requests

from market_data import swing_krx_turnover
from market_data.calendar import session_times, us_half_day_publication
from market_data.swing_master import BOARDS, get, ranking_directory, stamp, symbol, utc_now
from market_data.swing_prices import _PROVIDER_ERRORS, _yahoo, kis_quote, transport_failure
from market_data.swing_rank_requests import BoardRequests, paced

HALF_DAY_SAMPLE_SIZE = 3
HALF_DAY_VOLUME_GAP = .05
HALF_DAY_CLOSE_GAP = .005


def _positive(value):
    value = float(str(value).replace(",", ""))
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid turnover")
    return value


def _top(rows, board, source, day):
    ranked = sorted(rows, key=lambda r: (-r["amount"], r["ticker"]))[:60]
    if len(ranked) != 60 or len({r["ticker"] for r in ranked}) != 60:
        raise ValueError("incomplete or duplicate turnover ranking")
    return {
        "board": board,
        "session": day,
        "observed_at": stamp(utc_now()),
        "source": source,
        "rows": ranked,
    }


def _published_krx(day, close):
    """The dated file is also written before the open and during the session."""
    path = f"data/listing/krx/{day}.csv"
    history = get(
        "https://api.github.com/repos/FinanceData/fdr_krx_data_cache/commits",
        params={"path": path, "per_page": 1, "sha": "master"},
    ).json()
    if not isinstance(history, list) or not history or not isinstance(history[0], dict):
        raise ValueError("missing KRX report revision")
    revision = history[0]["sha"]
    published = datetime.fromisoformat(str(history[0]["commit"]["committer"]["date"]).replace("Z", "+00:00"))
    if not re.fullmatch("[a-f0-9]{40}", revision) or not published.tzinfo or not close <= published <= utc_now():
        raise ValueError("KRX report not published after close")
    # Pin to the verified revision. The branch URL can resolve to a cached intraday file.
    url = f"https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/{revision}/{path}"
    records = list(csv.DictReader(io.StringIO(get(url).content.decode("utf-8-sig"))))
    if not records or not {"Code", "MarketId", "Amount", "ISU_CD"} <= records[0].keys():
        raise ValueError("missing FDR columns")
    proof = {"revision": revision, "published_at": stamp(published)}
    shares = _parse_krx_amounts(records)
    for row in shares.values():
        row["publication"] = proof
    return shares, "fdr_dated_krx", stamp(utc_now())


@lru_cache(maxsize=24)
def krx_daily_amounts(day):
    """One validated market-wide snapshot supplies all names' reported KRW turnover."""
    from market_data.calendar import session_times

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("invalid KRX session")
    session = session_times("KRX", day)
    if not session or session[1] > utc_now():
        raise ValueError("unfinished KRX session")
    try:
        return _published_krx(day, session[1])
    except _PROVIDER_ERRORS as primary:
        try:
            payload = get_krx_report(day)
            raw = payload["OutBlock_1"]
        except _PROVIDER_ERRORS:
            raise primary from None
        records = [
            {
                "Code": r["ISU_SRT_CD"],
                "MarketId": r["MKT_ID"],
                "Amount": r["ACC_TRDVAL"],
                "ISU_CD": r.get("ISU_CD"),
            }
            for r in raw
        ]
        return _parse_krx_amounts(records), "krx_dated_market_report", stamp(utc_now())


def _parse_krx_amounts(records):
    shares = {}
    for r in records:
        board = {"STK": "KOSPI", "KSQ": "KOSDAQ"}.get(r["MarketId"])
        ticker = symbol("KRX", r["Code"])
        if board and ticker and r["Amount"] not in ("", "-", "0", 0, None):
            if ticker in shares:
                raise ValueError("duplicate KRX symbol")
            shares[ticker] = {
                "ticker": ticker,
                "board": board,
                "amount": _positive(r["Amount"]),
                "isin": r.get("ISU_CD"),
            }
    if not all(sum(r["board"] == b for r in shares.values()) >= 500 for b in BOARDS["KRX"]):
        raise ValueError("incomplete KRX turnover report")
    return shares


def _krx(day):
    shares, source, _ = krx_daily_amounts(day)
    groups = {b: [r for r in shares.values() if r["board"] == b] for b in BOARDS["KRX"]}
    return {b: _top(rows, b, source, day) for b, rows in groups.items()}


def get_krx_report(day):
    r = requests.post(
        "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd",
        timeout=10,
        headers={"Referer": "https://data.krx.co.kr/"},
        data={
            "bld": "dbms/MDC/STAT/standard/MDCSTAT01501",
            "mktId": "ALL",
            "trdDd": day.replace("-", ""),
            "share": "1",
            "money": "1",
            "csvxls_isNo": "false",
        },
    )
    r.raise_for_status()
    return r.json()


def _naver_us(board, day):
    from web.services.decision_label_service import exchange_schedule

    session = exchange_schedule("US").loc[day]
    payload = get(
        f"https://api.stock.naver.com/stock/exchange/{board}/priceTop", params={"page": 1, "pageSize": 60}
    ).json()
    if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), list):
        raise ValueError("invalid ranking payload")
    rows = []
    for r in payload["stocks"]:
        if not isinstance(r, dict) or not isinstance(r.get("tradeStopType") or {}, dict):
            raise ValueError("invalid ranking payload")
        trade_time = r["localTradedAt"]
        ticker = symbol("US", r["symbolCode"])
        if (
            r["stockExchangeType"]["name"] != board
            or r["currencyType"]["code"] != "USD"
            or r.get("marketStatus") != "CLOSE"
            or not ticker
            or trade_time[:10] != day
        ):
            raise ValueError("undated, open or wrong-exchange turnover ranking")
        traded = datetime.fromisoformat(trade_time)
        if (
            traded.tzinfo is None
            or traded < session["close"] - timedelta(minutes=5)
            or traded > session["close"] + timedelta(minutes=5)
            or utc_now() < session["close"]
        ):
            raise ValueError("undated, open or wrong-exchange turnover ranking")
        amount = _positive(r["accumulatedTradingValueRaw"])
        if rows and rows[-1]["amount"] < amount:
            raise ValueError("Naver turnover order changed")
        rows.append(
            {
                "ticker": ticker,
                "amount": amount,
                "traded_at": trade_time,
                "halted": (r.get("tradeStopType") or {}).get("name") not in ("TRADING", None),
            }
        )
    return _top(rows, board, "naver_priceTop_usd", day)


def _kis_rows(payload):
    rows = payload.get("output2") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError("invalid ranking payload")
    return rows


def _kis_us_page(exch, date8):
    result = paced(
        kis_quote, "/uapi/overseas-stock/v1/ranking/trade-pbmn",
        "HHDFS76320010",
        {"EXCD": exch, "NDAY": "0", "VOL_RANG": "0", "AUTH": "", "KEYB": "", "PRC1": "", "PRC2": ""},
    )
    rows = []
    for rank, r in enumerate(_kis_rows(result)[:60], start=1):
        if r.get("excd") != exch or str(r["rank"]) != str(rank):
            raise ValueError("unexpected KIS rank or exchange")
        amount, volume = _positive(r["tamt"]), _positive(r["tvol"])
        if not volume.is_integer() or (rows and amount > rows[-1]["amount"]):
            raise ValueError("unexpected KIS rank or exchange")
        if r.get("xymd") and r["xymd"] != date8:
            raise ValueError("unverified KIS ranking session")
        if not isinstance(r["symb"], str) or not (ticker := symbol("US", r["symb"])):
            raise ValueError("unrecognized KIS ticker")
        rows.append({"ticker": ticker, "symbol": r["symb"], "amount": amount,
                     "volume": int(volume), "dated": bool(r.get("xymd"))})
    if len(rows) != 60 or len({r["ticker"] for r in rows}) != 60:
        raise ValueError("incomplete or duplicate turnover ranking")
    return rows


def _kis_us_check(exch, date8, row):
    bars = paced(
        kis_quote, "/uapi/overseas-price/v1/quotations/dailyprice",
        "HHDFS76240000",
        {"EXCD": exch, "SYMB": row["symbol"], "AUTH": "", "GUBN": "0", "BYMD": date8, "MODP": "0"},
    )
    matched = [b for b in _kis_rows(bars) if b.get("xymd") == date8]
    if len(matched) != 1:
        raise ValueError("unverified KIS ranking session")
    daily = matched[0]
    volume, amount = _positive(daily["tvol"]), _positive(daily["tamt"])
    if volume != row["volume"] or not math.isclose(amount, row["amount"], rel_tol=.0001):
        raise ValueError("unverified KIS ranking session")
    proof = {"daily_volume": int(volume), "daily_amount": amount, "daily_date": date8,
             "checked_at": stamp(utc_now())}
    # Keep the broker's last price for audit. It can be an extended-hours
    # print and must never be used as the official close for a label.
    if daily.get("clos") not in (None, ""):
        proof["daily_last"] = _positive(daily["clos"])
    return proof


def _half_day_sample(first, board, day, started):
    """Select before reading any reference values. Never replace a failed comparison."""
    opening, _ = session_times("US", day)
    master, at = ranking_directory("US", board, opening, started)
    selected = {}
    for record in first:
        ticker = record["ticker"]
        entry = master.get(ticker, {})
        if entry.get("kind") == "common" and entry.get("halted") is False and entry.get("instrument_id"):
            selected[ticker] = entry["instrument_id"]
            if len(selected) == HALF_DAY_SAMPLE_SIZE:
                return selected, at
    raise ValueError("insufficient US common shares")


def _half_day_reference(row, board, day, instrument_id):
    """Detect a provisional tape shared by both KIS endpoints on an early close."""
    try:
        frame = _yahoo("US", row["ticker"], day, day, board)
        proof = frame.attrs.get("us_regular_print", {})
        if (len(frame) != 1 or frame.index[0].date().isoformat() != day
                or proof.get("session") != day or frame.iloc[0]["Stock Splits"] != 0):
            raise ValueError
        volume = _positive(frame.iloc[0]["Volume"])
        if not volume.is_integer():
            raise ValueError
        price = _positive(proof["price"])
        reference = {"source": "yahoo_chart", "instrument_id": instrument_id,
                     "at": proof["at"], "observed_at": frame.attrs["observed_at"],
                     "price": price, "volume": int(volume)}
    except _PROVIDER_ERRORS as exc:
        raise ValueError("US regular print unavailable") from exc
    if ("daily_last" not in row or abs(row["daily_last"] - price) > HALF_DAY_CLOSE_GAP + 1e-9
            or abs(row["daily_volume"] - volume) > HALF_DAY_VOLUME_GAP * volume):
        raise ValueError("KIS half-day reference mismatch")
    return reference


def _kis_us(board, day):
    # Even a date-labelled KIS candle may still change after an early close.
    started = utc_now()
    publication = us_half_day_publication(day)
    if publication and started < publication:
        raise ValueError("provisional KIS half-day totals")
    exch = {"NASDAQ": "NAS", "NYSE": "NYS"}[board]
    date8 = day.replace("-", "")
    query = BoardRequests()
    first = query(_kis_us_page, exch, date8)
    sample, master_at = _half_day_sample(first, board, day, started) if publication else ({}, None)
    rows = []
    for record in first:
        row = {k: record[k] for k in ("ticker", "amount", "volume")}
        row["halted"] = False
        if publication or not record["dated"]:
            row.update(query(_kis_us_check, exch, date8, record, stage="daily"))
        if row["ticker"] in sample:
            row["regular_reference"] = _half_day_reference(row, board, day, sample[row["ticker"]])
        rows.append(row)

    # Comparing early rows with their daily bars is insufficient if they move
    # while we check the rest of the board. Discard the entire changing page.
    checked = sum("daily_date" in r for r in rows)
    if checked and query(_kis_us_page, exch, date8) != first:
        raise ValueError("KIS ranking changed during verification")
    screen = _top(rows, board, "kis_dated_trade_pbmn_usd", day)
    screen.update(requested_at=stamp(started), verified=len(rows), currency="USD",
                  daily_checks=checked, independent_checks=len(sample), master_observed_at=master_at,
                  recovered_request=query.recovered)
    return screen


RANK_REJECTIONS = (
    "provider_5xx", "provider_connection_failed", "provider_http_rejected",
    "unrecognized KIS ticker", "invalid ranking payload",
    "KRX ranking totals mismatch", "KRX ranking day mismatch",
    "KRX master unavailable", "KRX ranking listing mismatch",
    "KRX subranges do not reproduce parent", "KRX ranking changed during verification",
    "unresolved KRX rank boundary", "unfinished KRX ranking", "invalid KRX ranking page",
    "invalid KRX turnover quantity", "duplicate KRX ranking row", "overlapping KRX price ranges",
    "insufficient KRX ranking depth", "ambiguous KRX listing",
    "unverified KIS ranking session",
    "KIS ranking changed during verification",
    "provisional KIS half-day totals",
    "US master unavailable", "ambiguous US listing", "insufficient US common shares",
    "US regular print unavailable", "KIS half-day reference mismatch",
    "unexpected KIS rank or exchange",
    "incomplete or duplicate turnover ranking",
    "KIS quotes unavailable",
    "KIS quotation error",
    "KRX report not published after close",
    "missing KRX report revision",
    "unfinished KRX session",
    "invalid turnover",
    "Naver turnover order changed",
    "undated, open or wrong-exchange turnover ranking",
)


def _rejection(exc):
    if failure := transport_failure(exc):
        return failure
    if type(exc) is ValueError and str(exc) in RANK_REJECTIONS:
        return str(exc)
    return type(exc).__name__


def fetch_ranks(market, day, boards=None):
    diagnostics = {}
    if market == "KRX":
        try:
            rankings = _krx(day)
            return (
                rankings,
                [],
                {
                    k: {
                        "source": v["source"],
                        "observed_at": v["observed_at"],
                        **v["rows"][0].get("publication", {}),
                    }
                    for k, v in rankings.items()
                },
            )
        except _PROVIDER_ERRORS as exc:
            diagnostics = {
                b: {"source": None, "rejected": {"dated_krx_report": _rejection(exc)}}
                for b in BOARDS[market]
            }
            # Preserve the dated exchange report as the primary source. In the
            # last evening slot (or the next preparation) require both verified
            # KRX-only KIS screens together. Never freeze just one venue.
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and utc_now() >= datetime.fromisoformat(day + "T23:30:00+09:00"):
                try:
                    rankings = {b: swing_krx_turnover.verified_ranking(b, day) for b in BOARDS[market]}
                    unique = {r["ticker"] for result in rankings.values() for r in result["rows"]}
                    if (len(unique) != 120 or any(len(r["rows"]) != 60 for r in rankings.values())
                            or len({r["master_observed_at"] for r in rankings.values()}) != 1):
                        raise ValueError("incomplete or duplicate turnover ranking")
                except _PROVIDER_ERRORS as secondary:
                    for detail in diagnostics.values():
                        detail["rejected"]["kis_krx_turnover"] = _rejection(secondary)
                else:
                    for b, ranking in rankings.items():
                        diagnostics[b]["recovered_request"] = ranking.get("recovered_request")
                        diagnostics[b].update({k: ranking[k] for k in (
                            "source", "observed_at", "requested_at", "master_observed_at", "venue",
                            "currency", "verified", "bounds",
                        )})
                    return rankings, [], diagnostics
            return {}, ["krx_dated_turnover_missing"], diagnostics
    rankings, reasons = {}, []
    for board in boards or BOARDS[market]:
        details = {"source": None, "rejected": {}}
        diagnostics[board] = details
        try:
            rankings[board] = _kis_us(board, day)
            details.update({field: rankings[board][field] for field in (
                "requested_at", "verified", "currency", "daily_checks", "independent_checks",
                "master_observed_at", "recovered_request",
            )})
        except _PROVIDER_ERRORS as kis_error:
            details["rejected"]["kis_trade_pbmn"] = _rejection(kis_error)
            try:
                rankings[board] = _naver_us(board, day)
            except _PROVIDER_ERRORS as naver_error:
                details["rejected"]["naver_priceTop_usd"] = _rejection(naver_error)
                reasons.append(board.lower() + "_dated_turnover_missing")
        if board in rankings:
            details.update(source=rankings[board]["source"], observed_at=rankings[board]["observed_at"])
    return rankings, reasons, diagnostics

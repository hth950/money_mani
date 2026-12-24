"""Prior-session turnover screens. Rank sources are not market-cap lists."""

import csv
import io
import math
import re
from datetime import datetime, timedelta
from functools import lru_cache

import requests

from market_data import swing_krx_turnover
from market_data.calendar import us_half_day_publication
from market_data.swing_master import BOARDS, get, stamp, symbol, utc_now
from market_data.swing_prices import _PROVIDER_ERRORS, kis_quote, transport_failure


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
    rows = []
    for r in payload["stocks"]:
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


def _kis_us(board, day):
    # The ranking has no exchange timestamp. On a half day even the dated
    # daily totals can still move after the bell. A timestamped fallback
    # must pass the actual early-close window independently.
    publication = us_half_day_publication(day)
    if publication and utc_now() < publication:
        raise ValueError("provisional KIS half-day totals")
    exch = {"NASDAQ": "NAS", "NYSE": "NYS"}[board]
    payload = kis_quote(
        "/uapi/overseas-stock/v1/ranking/trade-pbmn",
        "HHDFS76320010",
        {"EXCD": exch, "NDAY": "0", "VOL_RANG": "0", "AUTH": "", "KEYB": "", "PRC1": "", "PRC2": ""},
    )
    rows = []
    for rank, r in enumerate(payload["output2"][:60], start=1):
        if r.get("excd") != exch or int(r["rank"]) != rank:
            raise ValueError("unexpected KIS rank or exchange")
        amount, volume = _positive(r["tamt"]), _positive(r["tvol"])
        date8 = day.replace("-", "")
        # HHDFS76320010 normally omits session dates. Verify its regular-session
        # totals against a dated KIS daily bar. Premarket and stale rows fail.
        if r.get("xymd") and r["xymd"] != date8:
            raise ValueError("unverified KIS ranking session")
        if rows and amount > rows[-1]["amount"]:
            raise ValueError("unexpected KIS rank or exchange")
        if not r.get("xymd") or publication:
            bars = kis_quote(
                "/uapi/overseas-price/v1/quotations/dailyprice",
                "HHDFS76240000",
                {"EXCD": exch, "SYMB": r["symb"], "AUTH": "", "GUBN": "0", "BYMD": date8, "MODP": "0"},
            )
            daily = next((b for b in bars["output2"] if b.get("xymd") == date8), {})
            if _positive(daily.get("tvol")) != volume or not math.isclose(
                _positive(daily.get("tamt")), amount, rel_tol=0.0001
            ):
                raise ValueError("unverified KIS ranking session")
        ticker = symbol("US", r["symb"])
        if not ticker:
            raise ValueError("unrecognized KIS ticker")
        rows.append({"ticker": ticker, "amount": amount, "volume": volume, "halted": False})
    return _top(rows, board, "kis_dated_trade_pbmn_usd", day)


def _rejection(exc):
    if failure := transport_failure(exc):
        return failure
    if type(exc) is ValueError and str(exc) in (
        "KRX ranking totals mismatch", "KRX ranking day mismatch",
        "KRX master unavailable", "KRX ranking listing mismatch",
        "KRX subranges do not reproduce parent", "KRX ranking changed during verification",
        "unresolved KRX rank boundary", "unfinished KRX ranking", "invalid KRX ranking page",
        "invalid KRX turnover quantity", "duplicate KRX ranking row", "overlapping KRX price ranges",
        "insufficient KRX ranking depth", "ambiguous KRX listing",
        "unverified KIS ranking session",
        "provisional KIS half-day totals",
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
    ):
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

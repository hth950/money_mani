"""Read the configured real KIS stock account. No order or cash operations."""

from __future__ import annotations

import hmac
import re
import time
from decimal import Decimal, InvalidOperation

import requests

from market_data import swing_prices
from market_data.kis_data_client import KIS_BASE
from market_data.swing_master import symbol
from utils.config_loader import get_env
from utils.private_http import private_http

MARKETS = ("KRX", "US")
_ENDPOINTS = {
    "KRX": ("/uapi/domestic-stock/v1/trading/inquire-balance", "TTTC8434R"),
    "US": ("/uapi/overseas-stock/v1/trading/inquire-present-balance", "CTRP6504R"),
}


class BalanceError(Exception):
    """Only fixed error codes may cross the account boundary."""


def _account():
    # Match the previous PyKis product default for an eight-digit stock account.
    match = re.fullmatch(r"([0-9]{8})(?:-?([0-9]{2}))?", get_env("KIS_ACCOUNT_NUMBER").strip())
    if not match:
        raise BalanceError("account")
    return match[1], match[2] or "01"


def account_scope():
    """Do not mix a previous account's snapshots with a new account or API key."""
    key, secret = get_env("KIS_API_KEY"), get_env("KIS_API_SECRET")
    if not key or not secret:
        return None
    try:
        number, product = _account()
    except BalanceError:
        return None
    return hmac.digest(secret.encode(), f"kis-portfolio:{key}:{number}-{product}".encode(), "sha256").hex()


@private_http()
def _request(market, cursor):
    path, tr_id = _ENDPOINTS[market]
    number, product = _account()
    params = {"CANO": number, "ACNT_PRDT_CD": product}
    if market == "KRX":
        params.update(
            AFHR_FLPR_YN="N",
            OFL_YN="",
            INQR_DVSN="02",
            UNPR_DVSN="01",
            FUND_STTL_ICLD_YN="N",
            FNCG_AMT_AUTO_RDPT_YN="N",
            PRCS_DVSN="00",
            CTX_AREA_FK100=cursor[0] if cursor else "",
            CTX_AREA_NK100=cursor[1] if cursor else "",
        )
    else:
        # Execution-date positions including fractional holdings across all US venues.
        params.update(WCRC_FRCR_DVSN_CD="02", NATN_CD="840", TR_MKET_CD="00", INQR_DVSN_CD="00")
    client = swing_prices._kis()
    if not client or (client._app_key, client._app_secret) != (
        get_env("KIS_API_KEY"),
        get_env("KIS_API_SECRET"),
    ):
        raise BalanceError("account")
    # Reuse the price client's OAuth token and pacing; a balance failure must not
    # open the market-data circuit breaker or log the account-bearing request URL.
    try:
        with swing_prices._kis_lock:
            time.sleep(max(0.0, swing_prices._next_kis - time.monotonic()))
            swing_prices._next_kis = time.monotonic() + 0.22
            token = client._get_token()
            headers = {
                "authorization": "Bearer " + token,
                "appkey": client._app_key,
                "appsecret": client._app_secret,
                "Content-Type": "application/json; charset=utf-8",
                "tr_id": tr_id,
                "custtype": "P",
                "tr_cont": "N" if cursor else "",
            }
            response = client._session.get(
                KIS_BASE + path, params=params, headers=headers, timeout=(4, 12), allow_redirects=False
            )
        if response.status_code != 200:
            raise BalanceError("rejected" if response.status_code in (401, 403, 429) else "connection")
        return response.json(), response.headers.get("tr_cont")
    except requests.HTTPError as exc:
        rejected = exc.response is not None and exc.response.status_code in (401, 403, 429)
        raise BalanceError("rejected" if rejected else "connection") from None
    except (requests.RequestException, ValueError, TypeError, KeyError):
        raise BalanceError("connection") from None


def _amount(value, *, required=False):
    if isinstance(value, bool):
        raise BalanceError("invalid")
    if value is None or str(value).strip() == "":
        if required:
            raise BalanceError("invalid")
        return None
    try:
        n = Decimal(str(value).strip())
    except InvalidOperation:
        raise BalanceError("invalid") from None
    if not n.is_finite() or n < 0 or n > Decimal("1e20") or 0 < n < Decimal("1e-16"):
        raise BalanceError("invalid")
    return n


def _position(market, raw):
    if not isinstance(raw, dict):
        raise BalanceError("invalid")
    kr = market == "KRX"
    qty = _amount(raw.get("hldg_qty" if kr else "ccld_qty_smtl1"), required=True)
    if not qty:
        return None
    code = raw.get("pdno")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./ -]{0,23}", code.strip()):
        raise BalanceError("invalid")
    ticker = symbol(market, code) or code.strip().upper()
    currencies = {str(raw.get(k) or "").strip().upper() for k in ("buy_crcy_cd", "crcy_cd")} - {""}
    if not kr and currencies != {"USD"}:
        raise BalanceError("currency")
    avg = _amount(raw.get("pchs_avg_pric" if kr else "avg_unpr3"))
    if not avg:
        cost = _amount(raw.get("pchs_amt" if kr else "frcr_pchs_amt"))
        avg = cost / qty if cost else None
    price = _amount(raw.get("prpr" if kr else "ovrs_now_pric1"))
    pnl = (price / avg - 1) * 100 if price and avg else None
    name = raw.get("prdt_name")
    return {
        "ticker": ticker,
        "name": name.strip()[:100] if isinstance(name, str) and name.strip() else ticker,
        "market": market,
        "currency": "KRW" if kr else "USD",
        "quantity": float(qty),
        "avg_price": float(avg) if avg else None,
        "current_price": float(price) if price else None,
        "pnl_pct": float(pnl) if pnl is not None else None,
        "exchange": str(raw.get("ovrs_excg_cd", ""))[:8].strip() if not kr else "KRX",
    }


def _combine_lots(first, other):
    # Combine only distinct product/loan lots with the same broker quote and venue.
    # A repeated page or an ambiguous duplicate is never extra shares.
    for field in ("exchange", "currency", "current_price"):
        if first[field] != other[field]:
            raise BalanceError("duplicate")
    a, b = (Decimal(str(p["quantity"])) for p in (first, other))
    qty = a + b
    avg = pnl = None
    if first["avg_price"] and other["avg_price"]:
        avg = (a * Decimal(str(first["avg_price"])) + b * Decimal(str(other["avg_price"]))) / qty
        if first["current_price"]:
            pnl = (Decimal(str(first["current_price"])) / avg - 1) * 100
    return {
        **first,
        "quantity": float(qty),
        "avg_price": float(avg) if avg else None,
        "pnl_pct": float(pnl) if pnl is not None else None,
    }


def _confirm_empty(market, summary):
    # Total assets include deposits. Stock cost and market value must independently be zero.
    suffix = "_amt" if market == "KRX" else ""
    for key in ("pchs_amt_smtl", "evlu_amt_smtl"):
        if _amount(summary.get(key + suffix), required=True) != 0:
            raise BalanceError("partial")


def _fetch_page(market, cursor):
    # One transient read retry, never retry a refusal or an incomplete response.
    try:
        return _request(market, cursor)
    except BalanceError as exc:
        if str(exc) != "connection":
            raise
    time.sleep(0.5)
    return _request(market, cursor)


def fetch(market, *, request=None):
    """Return an entire successful market snapshot or fail without returning any page."""
    if market not in MARKETS:
        raise ValueError("unsupported market")
    get_page = request or _fetch_page
    cursor = None
    positions, seen, lots = {}, set(), set()
    for _ in range(50):
        payload, flag = get_page(market, cursor)
        if not isinstance(payload, dict) or payload.get("rt_cd") != "0":
            raise BalanceError("rejected")
        rows = payload.get("output1")
        if not isinstance(rows, list) or not isinstance(flag, str):
            raise BalanceError("invalid")
        for row in rows:
            position = _position(market, row)
            if position:
                ticker = position["ticker"]
                lot = (
                    ticker,
                    str(row.get("prdt_type_cd") or "").strip(),
                    str(row.get("loan_dt") or "").strip(),
                )
                if lot in lots:
                    raise BalanceError("duplicate")
                lots.add(lot)
                positions[ticker] = (
                    _combine_lots(positions[ticker], position) if ticker in positions else position
                )
        if flag.strip() in ("D", "E", ""):
            summary = payload.get("output2" if market == "KRX" else "output3")
            if market == "KRX" and isinstance(summary, list) and len(summary) == 1:
                summary = summary[0]
            if not isinstance(summary, dict) or not summary:
                raise BalanceError("invalid")
            if not positions:
                _confirm_empty(market, summary)
            return list(positions.values())
        if market != "KRX" or flag.strip() not in ("M", "F"):
            raise BalanceError("partial")
        cursor = (payload.get("ctx_area_fk100"), payload.get("ctx_area_nk100"))
        if (
            not all(isinstance(x, str) and len(x) <= 100 for x in cursor)
            or not any(x.strip() for x in cursor)
            or cursor in seen
        ):
            raise BalanceError("partial")
        seen.add(cursor)
    raise BalanceError("partial")

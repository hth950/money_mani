"""Bind valuation observations to a specific listing and completed trading session."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from zoneinfo import ZoneInfo

from market_data.calendar import completed_sessions, session_times
from market_data.swing_master import stamp, symbol
from market_data.swing_prices import KRX_CLOSE_BASIS, ZONES, kis_quote

VERSION = "listing_quote_v1"
KRX_MULTIPLES = "krx_regular_multiples_v1"
EXCHANGES = {
    "KOSPI": ("KSC",),
    "KOSDAQ": ("KOE",),
    "NASDAQ": ("NMS", "NGM", "NCM"),
    "NYSE": ("NYQ",),
}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _yahoo_info(code):
    import yfinance as yf

    return yf.Ticker(code).get_info()


def _yahoo(market, ticker, board, session, close, clock):
    code = ticker + {"KOSPI": ".KS", "KOSDAQ": ".KQ"}.get(board, "")
    info = _yahoo_info(code)
    observed = clock()
    if (
        not isinstance(info, dict)
        or info.get("symbol") != code
        or info.get("exchange") not in EXCHANGES[board]
        or info.get("quoteType") != "EQUITY"
        or info.get("currency") != ("KRW" if market == "KRX" else "USD")
    ):
        return {}, {"status": "invalid", "reason": "quote_identity_mismatch"}
    timestamp = _number(info.get("regularMarketTime"))
    price = _number(info.get("regularMarketPrice"))
    if timestamp is None or timestamp <= 0 or timestamp > observed.timestamp():
        return {}, {"status": "invalid", "reason": "invalid_quote_time"}
    quoted = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    closing = session_times(market, session)[1]
    reference = {"symbol": code, "exchange": info["exchange"], "regular_quote_at": stamp(quoted),
                 "financial_currency": info.get("financialCurrency"),
                 "price": price, "observed_at": stamp(observed)}
    if quoted.astimezone(ZoneInfo(ZONES[market])).date().isoformat() != session or quoted < closing - timedelta(minutes=1):
        return {}, {**reference, "status": "stale", "reason": "unconfirmed_session_close"}
    if not price or not math.isclose(price, close, rel_tol=1e-6, abs_tol=0.01 if market == "US" else 0.1):
        return {}, {**reference, "status": "invalid", "reason": "quote_close_mismatch"}
    values = {key: _number(info.get(field)) for key, field in (
        ("per", "trailingPE"), ("pbr", "priceToBook"), ("roe", "returnOnEquity"),
        ("div", "dividendYield"), ("profit_margin", "profitMargins"),
    )}
    dividend = _number(info.get("dividendRate"))
    basis = "reported_dividend_yield" if values["div"] is not None else None
    if dividend is not None and dividend >= 0 and (market == "KRX" or values["div"] is None):
        values["div"] = dividend / price * 100
        basis = "dividend_rate_over_regular_close"
    if values["div"] is not None and values["div"] < 0:
        values["div"] = basis = None
    if market == "KRX":
        values.pop("profit_margin")
    present = {k: v for k, v in values.items() if v is not None}
    return present, {**reference, "status": "available" if present else "missing",
                      "sector": info.get("sector"), "dividend_basis": basis}


def _after_market_match(member, bars, quote, price):
    """Only identify the raw KIS print already reconciled to both Naver prices."""
    pair = bars.get("krx_closes")
    evidence = member.get("quote_evidence_id")
    if (not isinstance(pair, dict) or type(evidence) is not int or evidence <= 0
            or type(pair.get("evidence_id")) is not int
            or pair.get("evidence_id") != evidence or member.get("price_source") != "kis_daily_raw"
            or member.get("close_source") != "naver_krx_regular" or member.get("close_corrected") is not True
            or member.get("close_error") or pair.get("krx_close_basis") != KRX_CLOSE_BASIS
            or pair.get("last_close_session") != member["as_of_session"]
            or price is None or price <= 0 or price != _number(pair.get("reported_close"))
            or price != _number(pair.get("later_close"))):
        return False
    # Volume alone cannot establish the session of this undated quote.
    candle = bars["data"][-1]
    if len(candle) != 5:
        return False
    for field, value in zip(("stck_oprc", "stck_hgpr", "stck_lwpr"), candle[:3]):
        actual = _number(quote.get(field))
        if actual is None or actual <= 0 or actual != _number(value):
            return False
    return True


def _kis(member, bars, close, volume, clock):
    # FHKST01010100 has no session date. Bind the quote to the dated daily bar.
    ticker = member["ticker"]
    data = kis_quote(
        "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker},
    )["output"]
    price = _number(data.get("stck_prpr"))
    reprice = price != close
    if (
        data.get("stck_shrn_iscd") != ticker
        or _number(data.get("acml_vol")) != volume or volume <= 0 or data.get("temp_stop_yn") != "N"
        or (reprice and not _after_market_match(member, bars, data, price))
    ):
        return {}, {"status": "invalid", "reason": "kis_dated_bar_mismatch"}
    values, checks, inputs = {}, {}, {}
    if reprice:
        inputs.update({key: _number(data[key]) for key in ("stck_oprc", "stck_hgpr", "stck_lwpr")})
    for name, denominator in (("per", "eps"), ("pbr", "bps")):
        ratio, divisor = _number(data.get(name)), _number(data.get(denominator))
        inputs.update({name: ratio, denominator: divisor})
        if ratio is None or ratio <= 0 or divisor is None or divisor <= 0:
            checks[name] = "missing_or_nonpositive"
        elif abs(price / divisor - ratio) > 0.011 or not math.isfinite(close / divisor):
            checks[name] = "ratio_mismatch"
        else:
            checks[name] = "verified"
            # Never carry the after-market multiple into a regular-close valuation.
            values[name] = close / divisor if reprice else ratio
    return values, {
        "status": "available" if len(values) == 2 else "partial" if values else "missing",
        "checks": checks, "basis": "regular_close_recalculated" if reprice else "matched_dated_close_and_volume",
        "price": close, "shares": volume, "quoted_price": price, "reported": inputs,
        "quote_evidence_id": member.get("quote_evidence_id"),
        "observed_at": stamp(clock()), "time_precision": "observation_only",
    }


def _attempt(fn, clock):
    started = clock()
    try:
        values, proof = fn()
    except Exception as exc:
        values, proof = {}, {"status": "error", "reason": type(exc).__name__}
    return values, {"requested_at": stamp(started), **proof, "completed_at": stamp(clock())}


def snapshot(collector, market, member, bars, clock):
    """One verified Yahoo listing and optional Korean multiples from a read-only KIS quote."""
    board, ticker = member["board"], member["ticker"]
    session = member["as_of_session"]
    close, volume = _number(member.get("close")), _number(bars["data"][-1][-1])
    if (
        board not in EXCHANGES or board not in (("KOSPI", "KOSDAQ") if market == "KRX" else ("NASDAQ", "NYSE"))
        or not member.get("instrument_id") or symbol(market, ticker) != ticker
        or not close or close <= 0 or not volume or volume <= 0
        or bars["days"][-1] != session or _number(bars["data"][-1][-2]) != close
        or completed_sessions(market, clock(), 1) != [session]
    ):
        return {"status": "invalid", "reason": "valuation_reference_mismatch", "details": {}}

    values, yahoo = _attempt(lambda: _yahoo(market, ticker, board, session, close, clock), clock)
    providers = dict.fromkeys(values, "yfinance")
    sources = {"yfinance": yahoo}
    if market == "KRX" and not {"per", "pbr"} <= values.keys():
        fallback, sources["kis"] = _attempt(lambda: _kis(member, bars, close, volume, clock), clock)
        for key, value in fallback.items():
            if key not in values:
                providers[key] = "kis"
                values[key] = value
    provenance = {
        "source": "+".join(sorted(set(providers.values()))) or "none",
        "instrument_id": member["instrument_id"], "symbol": yahoo.get("symbol") or ticker,
        "board": board, "reference_session": session, "metric_sources": providers,
        "quote_checks": sources, "observed_at": stamp(clock()), "period_verified": False,
        "roe_unit": "ratio", "dividend_unit": "percentage_points", "dividend_basis": yahoo.get("dividend_basis"),
    }
    if sources.get("kis", {}).get("basis") == "regular_close_recalculated":
        provenance["recalculated_metrics"] = [k for k, provider in providers.items() if provider == "kis"]
    result = collector.score_observed(market, ticker, values, yahoo.get("sector"), provenance)
    result["details"].update(provenance)
    if not values:
        statuses = {s["status"] for s in sources.values()}
        result["details"]["data_status"] = next(
            (s for s in ("invalid", "stale", "error") if s in statuses), "missing"
        )
        result["score"] = None
    return result


def _statements(code, equity):
    import yfinance as yf

    issuer = yf.Ticker(code)
    income = issuer.get_income_stmt(freq="yearly")
    balance = issuer.get_balance_sheet(freq="yearly") if equity else None
    return income, balance


def annual_reference(market, quote, filing, clock):
    """Rebuild an annual ratio independently of the vendor's undated trailing ratio."""
    import pandas as pd

    proof = quote.get("details", {}).get("quote_checks", {}).get("yfinance", {})
    ticker = proof.get("symbol")
    currency = proof.get("financial_currency")
    if proof.get("status") not in ("available", "missing") or not ticker or not currency:
        return {"status": "missing", "reason": "annual_identity_or_currency_missing"}
    started = clock()
    income, balance = _statements(ticker, market == "KRX")
    result = {"source": "yfinance_annual", "symbol": ticker, "currency": currency,
              "requested_at": stamp(started), "observed_at": stamp(clock())}
    if income is None or income.empty or not income.index.is_unique or not income.columns.is_unique:
        return {**result, "status": "missing", "reason": "annual_income_missing"}
    dates = sorted((pd.Timestamp(c) for c in income.columns), reverse=True)
    if len(dates) < 2 or dates[0].date() > started.astimezone(ZoneInfo(ZONES[market])).date():
        return {**result, "status": "invalid", "reason": "unverified_fiscal_period"}
    period = dates[0]
    start = dates[1].date() + timedelta(days=1)
    if not 330 <= (period.date() - start).days <= 400:
        return {**result, "status": "invalid", "reason": "non_annual_period"}
    result.update(period_end=period.date().isoformat(), period_start=start.isoformat(),
                  start_basis="day_after_preceding_annual_end", fiscal_interval="annual")
    if market == "US":
        consolidated = filing["line_items"][0].split(":")[-1] == "ProfitLoss"
        numerator = "NetIncomeIncludingNoncontrollingInterests" if consolidated else "NetIncome"
        denominator = "TotalRevenue"
        other = income
        result["basis"] = "annual_profit_loss_over_total_revenue"
    else:
        # DART's fiscal year label is a year/month. Retain the full vendor
        # date separately. Standalone accounts cannot match consolidated equity.
        result.update(vendor_period_end=result["period_end"], period_end=period.strftime("%Y-%m"),
                      statement_scope="CFS", basis="annual_profit_loss_over_year_end_equity")
        numerator = "NetIncomeIncludingNoncontrollingInterests"
        denominator = "TotalEquityGrossMinorityInterest"
        other = balance
    if (
        numerator not in income.index or other is None or not other.index.is_unique or not other.columns.is_unique
        or period not in other.columns or denominator not in other.index
    ):
        return {**result, "status": "missing", "reason": "annual_account_pair_missing"}
    profit = _number(income.loc[numerator, period])
    divisor = _number(other.loc[denominator, period])
    if profit is None or divisor is None or divisor <= 0:
        return {**result, "status": "missing", "reason": "invalid_annual_amount"}
    return {**result, "status": "available", "line_items": [numerator, denominator],
            "numerator": profit, "denominator": divisor, "value": profit / divisor}

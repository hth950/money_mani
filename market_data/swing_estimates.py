"""Same-response estimates. Never join relative fiscal period labels across requests."""
from __future__ import annotations

from collections import defaultdict
from math import isclose, isfinite
from statistics import median


def _number(value):
    if hasattr(value, "item"):
        value = value.item()
    return value if type(value) in (int, float) and isfinite(value) else None


def _period(table, period):
    if not table.index.is_unique or not table.columns.is_unique or period not in table.index:
        return {}
    return table.loc[period].to_dict()


def earnings_revision(member, *, ticker_factory=None):
    """Keep an observation of the vendor's next-quarter series, under one basis."""
    fund = member.get("fundamental", {}).get("details", {})
    proof = fund.get("quote_checks", {}).get("yfinance", {})
    board = member.get("board")
    symbol = member["ticker"] + {"KOSPI": ".KS", "KOSDAQ": ".KQ"}.get(board, "")
    currency = "KRW" if board in ("KOSPI", "KOSDAQ") else "USD"
    if (board not in ("KOSPI", "KOSDAQ", "NASDAQ", "NYSE") or fund.get("board") != board
            or not member.get("instrument_id") or fund.get("instrument_id") != member["instrument_id"]
            or not member.get("as_of_session") or fund.get("reference_session") != member["as_of_session"]
            or proof.get("status") not in ("available", "missing") or proof.get("symbol") != symbol
            or proof.get("financial_currency") != currency):
        return {"status": "missing", "reason": "unverified_estimate_identity"}
    if ticker_factory is None:
        import yfinance as yf
        ticker_factory = yf.Ticker
    ticker = ticker_factory(symbol)
    # These public methods share yfinance's earningsTrend module cache. Never
    # compare last week's +1q snapshot with this week's (possibly rolled) +1q.
    trend = _period(ticker.get_eps_trend(), "+1q")
    if not trend:
        return {"status": "missing", "reason": "missing_eps_trend"}
    estimate = _period(ticker.get_earnings_estimate(), "+1q")
    method = trend.get("methodology")
    if not estimate or not method and not estimate.get("methodology"):
        return {"status": "missing", "reason": "missing_earnings_estimate"}
    if (method not in ("gaap", "normalized") or method != estimate.get("methodology")
            or trend.get("currency") != currency or estimate.get("currency") != currency):
        return {"status": "invalid", "reason": "unverified_eps_basis"}
    current, week, month = (_number(trend.get(k)) for k in ("current", "7daysAgo", "30daysAgo"))
    avg, count = (_number(estimate.get(k)) for k in ("avg", "numberOfAnalysts"))
    if current is None or avg is None or count is None or count < 1 or count != int(count):
        return {"status": "missing", "reason": "incomplete_estimate"}
    if not isclose(current, avg, abs_tol=1e-6):
        return {"status": "invalid", "reason": "estimate_reference_mismatch"}
    details = {"symbol": symbol, "period": "+1q", "methodology": method, "currency": currency, "current": current,
               "week_ago": week, "month_ago": month, "analysts": int(count),
               "units": "eps_change_over_abs_prior", "time_precision": "observation_only"}
    if month is not None and month != 0:
        details["change_30d"] = (current - month) / abs(month)
    if week is None or week == 0:
        return {"status": "partial", "reason": "eps_prior_unusable", "details": details}
    return {"status": "available", "details": details, "value": (current - week) / abs(week)}


def target_changes(record):
    """Summarize the most recent pair per broker, never a mixed-house target change."""
    by_broker = defaultdict(list)
    for report in record.get("details", {}).get("reports", []):
        by_broker[report["broker"]].append((report["date"], report["target_krw"]))
    changes = []
    for reports in by_broker.values():
        if len(reports) < 2:
            continue
        (old_day, previous), (new_day, current) = sorted(reports)[-2:]
        if old_day != new_day and previous > 0 and current > 0:
            changes.append(current / previous - 1)
    if changes:
        record["details"]["broker_pairs"] = len(changes)
        record["details"]["median_revision"] = median(changes)
    return record

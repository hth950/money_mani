"""Public U.S. market observations for forward-only, pre-open validation."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from statistics import fmean
from zoneinfo import ZoneInfo

import requests

FINRA_URL = "https://api.finra.org/data/group/otcMarket/name/consolidatedShortInterest"
CBOE_URL = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/{index}_History.csv"
NEW_YORK = ZoneInfo("America/New_York")
FINRA_WINDOW_DAYS = 62
# Settlement age includes the reporting lag and nearly a full cycle between
# publications. Cross-ticker checks catch a missing cycle sooner.
FINRA_STALE_DAYS = 35
FINRA_BATCH_SIZE = 200
CBOE_INDICES = ("VIX", "VIX9D", "VIX3M", "VVIX")
REQUEST_TIMEOUT = (3, 6)
MAX_RESPONSE_BYTES = 1024 * 1024
TICKER = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?")
BERKSHIRE_B = re.compile(r"BERKSHIRE HATHAWAY(?: INC)? CLASS B(?: COMMON STOCK| SHARES)?")
FINRA_FIELDS = {
    "symbolCode", "issueName", "marketClassCode", "issuerServicesGroupExchangeCode",
    "settlementDate", "accountingYearMonthNumber", "currentShortPositionQuantity",
    "previousShortPositionQuantity", "averageDailyVolumeQuantity", "changePreviousNumber",
    "changePercent", "daysToCoverQuantity", "stockSplitFlag", "revisionFlag",
}


class _SourceProblem(Exception):
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def _record(status, as_of, details, *, reason=None, value=None):
    record = {"status": status, "as_of": as_of, "details": details}
    if reason is not None:
        record["reason"] = reason
    if value is not None:
        record["value"] = value
    return record


def _request(http, method, url, can_fetch, *, accept, **kwargs):
    if not can_fetch():
        raise _SourceProblem("missing", "collection_window_closed")
    try:
        with getattr(http, method)(
            url, headers={"Accept": accept}, timeout=REQUEST_TIMEOUT,
            allow_redirects=False, stream=True, **kwargs,
        ) as response:
            headers = requests.structures.CaseInsensitiveDict(response.headers)
            if response.status_code == 204:
                return None, headers
            if response.status_code != 200:
                raise _SourceProblem("error", f"http_{response.status_code}")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise _SourceProblem("invalid", "response_too_large")
                body.extend(chunk)
            return bytes(body), headers
    except requests.RequestException as exc:
        raise _SourceProblem("error", type(exc).__name__) from exc


def _iso_day(value):
    if not isinstance(value, str):
        raise ValueError("invalid_date")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("invalid_date")
    return parsed


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _finra_rows(http, symbols, since, before, can_fetch):
    limit = 8 * len(symbols)
    data, headers = _request(
        http, "post", FINRA_URL, can_fetch, accept="application/json",
        json={
            "limit": limit,
            "domainFilters": [{"fieldName": "symbolCode", "values": sorted(symbols)}],
            "compareFilters": [
                {"fieldName": "settlementDate", "compareType": "gte", "fieldValue": since.isoformat()},
                {"fieldName": "settlementDate", "compareType": "lesser", "fieldValue": before.isoformat()},
            ],
        },
    )
    try:
        rows = json.loads(data) if data is not None else []
    except ValueError as exc:
        raise _SourceProblem("invalid", "invalid_json") from exc
    if not isinstance(rows, list):
        raise _SourceProblem("invalid", "invalid_response_shape")

    # The symbol/date constraints must hold even if FINRA ignores a request filter.
    grouped = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("symbolCode"), str):
            raise _SourceProblem("invalid", "invalid_finra_row")
        symbol = row["symbolCode"]
        if symbol not in symbols:
            raise _SourceProblem("invalid", "unexpected_symbol")
        try:
            settlement = _iso_day(row.get("settlementDate"))
        except ValueError as exc:
            raise _SourceProblem("invalid", "invalid_settlement_date") from exc
        if not since <= settlement < before or settlement.weekday() >= 5:
            raise _SourceProblem("invalid", "unexpected_settlement_date")
        grouped[symbol].append(row)

    try:
        total = int(headers.get("Record-Total", "" if data is not None else 0))
        offset = int(headers.get("Record-Offset", 0))
        on_page = int(headers.get("Total-Records-On-Page", len(rows)))
        effective_limit = int(headers.get("Record-Limit", limit))
    except ValueError as exc:
        raise _SourceProblem("invalid", "invalid_record_counts") from exc
    if total > len(rows) or on_page > len(rows):
        raise _SourceProblem("partial", "truncated_finra_response")
    if total != len(rows) or on_page != len(rows) or offset != 0 or not len(rows) <= effective_limit <= limit:
        raise _SourceProblem("invalid", "invalid_record_counts")
    return grouped


def _finra_cycle(row):
    if not FINRA_FIELDS.issubset(row):
        raise _SourceProblem("invalid", "missing_finra_fields")
    symbol = row["symbolCode"]
    issue = row["issueName"]
    market = row["marketClassCode"]
    exchange = row["issuerServicesGroupExchangeCode"]
    if not all(isinstance(field, str) and field.strip() for field in (issue, market, exchange)):
        raise _SourceProblem("invalid", "missing_issue_identity")
    if market == "OTC" or exchange == "S":
        raise _SourceProblem("invalid", "not_exchange_listed")
    if symbol == "BRKB" and (
        not BERKSHIRE_B.fullmatch(" ".join(issue.upper().replace(".", "").split()))
        or (market, exchange) != ("NYSE", "A")
    ):
        raise _SourceProblem("invalid", "brkb_identity_mismatch")

    settlement = row["settlementDate"]
    if row["accountingYearMonthNumber"] != int(settlement.replace("-", "")):
        raise _SourceProblem("invalid", "inconsistent_settlement_date")
    split, revision = row["stockSplitFlag"], row["revisionFlag"]
    if split not in (None, "S") or revision not in (None, "R"):
        raise _SourceProblem("invalid", "unknown_finra_flag")

    shares = {}
    for key, field in (
        ("current_short_position", "currentShortPositionQuantity"),
        ("previous_short_position", "previousShortPositionQuantity"),
        ("average_daily_volume", "averageDailyVolumeQuantity"),
        ("change_shares", "changePreviousNumber"),
    ):
        value = row[field]
        if value is not None and (type(value) is not int or (value < 0 and key != "change_shares")):
            raise _SourceProblem("invalid", "invalid_finra_quantity")
        shares[key] = value
    for key, field in (("change_percent", "changePercent"), ("days_to_cover", "daysToCoverQuantity")):
        value = row[field]
        number = _number(value)
        if value is not None and (number is None or (number < 0 and key == "days_to_cover")):
            raise _SourceProblem("invalid", "invalid_finra_quantity")
        shares[key] = number

    current, previous, change = (shares[key] for key in (
        "current_short_position", "previous_short_position", "change_shares"
    ))
    if not split and not revision and None not in (current, previous, change) and current - previous != change:
        raise _SourceProblem("invalid", "inconsistent_short_position_change")
    return {
        "settlement_date": settlement,
        "issue_name": issue,
        "market_class": market,
        "exchange_code": exchange,
        "stock_split_flag": split,
        "revision_flag": revision,
        **shares,
    }


def _finra_observation(cycles, latest_settlement, observed_day, details):
    if not cycles:
        return _record("missing", observed_day.isoformat(), details, reason="symbol_not_reported")

    latest = cycles[-1]["settlement_date"]
    age = (observed_day - _iso_day(latest)).days
    details.update(settlement_date=latest, settlement_age_days=age, as_of_basis="settlement_date")
    current = cycles[-1]
    details.update(current, cycles=cycles)
    if latest != latest_settlement or age > FINRA_STALE_DAYS:
        return _record("missing", latest, details, reason="stale_settlement")

    if len(cycles) > 1:
        prior = cycles[-2]
        details["prior_observed_settlement"] = prior["settlement_date"]
        details["prior_observed_short_position"] = prior["current_short_position"]
        details["comparison_status"] = _finra_comparison(current, prior)
    else:
        details["comparison_status"] = "prior_settlement_not_observed"

    # FINRA may round or cap this metric and uses zero as an unavailable
    # default. Preserve the published quantity and the position separately.
    value = current["days_to_cover"]
    if not value or not current["average_daily_volume"] or current["current_short_position"] is None:
        return _record("partial", latest, details, reason="days_to_cover_unavailable")
    return _record("available", latest, details, value=value)


def _finra_comparison(current, prior):
    if current["stock_split_flag"]:
        return "stock_split_in_cycle"
    if current["revision_flag"]:
        return "previous_cycle_revised"
    if any(current[key] != prior[key] for key in ("issue_name", "market_class", "exchange_code")):
        return "issue_details_changed"
    separation = (_iso_day(current["settlement_date"]) - _iso_day(prior["settlement_date"])).days
    if separation > 20 or prior["current_short_position"] is None:
        return "prior_settlement_not_observed"
    if current["previous_short_position"] != prior["current_short_position"]:
        return "reported_previous_differs"
    return "prior_position_matches"


def finra(tickers: list[str], now: datetime, *, http, can_fetch: Callable[[], bool]) -> dict:
    """Read the latest public FINRA cycles during live collection.

    The caller must record actual receipt and reject work completed after its
    pre-open cutoff. The date range limits settlements, which are distinct
    from publication times and cannot establish historical availability.
    """
    if now.utcoffset() is None:
        raise ValueError("FINRA collection requires a timezone-aware clock")
    observed_day = now.astimezone(NEW_YORK).date()
    since = observed_day - timedelta(days=FINRA_WINDOW_DAYS)
    details = {
        "source_url": FINRA_URL,
        "observation_date": observed_day.isoformat(),
        "as_of_basis": "observation_date",
        "availability_basis": "live_public_response",
        "unit": "reported_days_to_cover",
        "value_field": "daysToCoverQuantity",
    }
    by_symbol = defaultdict(list)
    results = {}
    for ticker in dict.fromkeys(tickers):
        if not TICKER.fullmatch(ticker):
            results[ticker] = _record("invalid", observed_day.isoformat(), dict(details), reason="invalid_ticker")
            continue
        by_symbol["BRKB" if ticker == "BRK-B" else ticker].append(ticker)

    data = {}
    symbols = list(by_symbol)
    for start in range(0, len(symbols), FINRA_BATCH_SIZE):
        batch = set(symbols[start:start + FINRA_BATCH_SIZE])
        try:
            data.update(_finra_rows(http, batch, since, observed_day, can_fetch))
        except _SourceProblem as problem:
            for symbol in batch:
                for ticker in by_symbol[symbol]:
                    results[ticker] = _record(
                        problem.status, observed_day.isoformat(), {**details, "symbol": symbol},
                        reason=problem.reason,
                    )

    cycles_by_symbol = {}
    for symbol, rows in data.items():
        dates = sorted(row["settlementDate"] for row in rows)
        try:
            if len(dates) != len(set(dates)):
                raise _SourceProblem("invalid", "duplicate_settlement")
            cycles_by_symbol[symbol] = [
                _finra_cycle(row) for row in sorted(rows, key=lambda row: row["settlementDate"])
            ]
        except _SourceProblem as problem:
            latest = dates[-1]
            for ticker in by_symbol[symbol]:
                results[ticker] = _record(
                    problem.status, latest, {
                        **details, "symbol": symbol, "as_of_basis": "settlement_date",
                        "settlement_date": latest,
                        "settlement_age_days": (observed_day - _iso_day(latest)).days,
                    }, reason=problem.reason,
                )

    latest = max((cycles[-1]["settlement_date"] for cycles in cycles_by_symbol.values()), default=None)
    for symbol, tickers_for_symbol in by_symbol.items():
        for ticker in tickers_for_symbol:
            if ticker not in results:
                results[ticker] = _finra_observation(
                    cycles_by_symbol.get(symbol, []), latest, observed_day,
                    {**details, "symbol": symbol, "latest_observed_settlement": latest},
                )
    return results


def _cboe_closes(body, index, expected):
    parser = csv.reader(io.StringIO(body.decode("utf-8-sig")), strict=True)
    columns = [column.strip().upper() for column in next(parser, [])]
    price_column = "VVIX" if index == "VVIX" else "CLOSE"
    if len(columns) != len(set(columns)) or not {"DATE", price_column}.issubset(columns):
        raise _SourceProblem("invalid", "invalid_cboe_header")
    day_at, price_at = columns.index("DATE"), columns.index(price_column)
    latest_session = None
    values = {}
    for row in parser:
        if not row:
            continue
        if len(row) != len(columns):
            raise _SourceProblem("invalid", "invalid_cboe_row")
        session = datetime.strptime(row[day_at].strip(), "%m/%d/%Y").date().isoformat()
        if session <= expected[-1] and (latest_session is None or session > latest_session):
            latest_session = session
        if session not in expected:
            continue
        if session in values:
            raise _SourceProblem("invalid", "duplicate_cboe_session")
        value = _number(row[price_at])
        if value is None or value <= 0:
            raise _SourceProblem("invalid", "invalid_cboe_close")
        values[session] = value
    return values, latest_session


def _cboe_curve(series, session):
    values = {index.lower(): series[index][session] for index in CBOE_INDICES}
    values["vix9d_vix3m"] = values["vix9d"] / values["vix3m"]
    values["vix_vix3m"] = values["vix"] / values["vix3m"]
    if any(not math.isfinite(value) or value <= 0 for value in values.values()):
        raise _SourceProblem("invalid", "invalid_cboe_ratio")
    return values


def cboe(dates: list[str], *, http, can_fetch: Callable[[], bool]) -> dict:
    """Align the four daily Cboe closes to the supplied completed U.S. sessions."""
    try:
        sessions = [_iso_day(day) for day in dates]
    except ValueError:
        sessions = []
    if not sessions or sorted(set(sessions)) != sessions or any(day.weekday() >= 5 for day in sessions):
        as_of = sessions[-1].isoformat() if sessions else None
        return _record("invalid", as_of, {}, reason="invalid_completed_sessions")

    as_of = dates[-1]
    series, sources = {}, {}
    for index in CBOE_INDICES:
        url = CBOE_URL.format(index=index)
        source = {"source_url": url}
        sources[index] = source
        try:
            body, _ = _request(http, "get", url, can_fetch, accept="text/csv")
            if not body:
                raise _SourceProblem("missing", "empty_cboe_history")
            values, latest = _cboe_closes(body, index, dates)
        except _SourceProblem as problem:
            source.update(status=problem.status, reason=problem.reason)
            continue
        except (ValueError, csv.Error):
            source.update(status="invalid", reason="invalid_cboe_csv")
            continue
        series[index] = values
        missing = [session for session in dates if session not in values]
        source.update(latest_session=latest, missing_sessions=missing)
        if as_of not in values:
            source.update(status="missing", reason="latest_session_missing")
        elif missing:
            source.update(status="partial", reason="incomplete_context")
        else:
            source["status"] = "available"

    details = {"sources": sources, "sessions": dates, "unit": "index_ratio"}
    aligned = [session for session in dates if all(session in series.get(index, {}) for index in CBOE_INDICES)]
    details["aligned_session_count"] = len(aligned)
    if as_of not in aligned:
        statuses = {source["status"] for source in sources.values()}
        if "invalid" in statuses:
            status = "invalid"
        elif "error" in statuses:
            status = "error"
        elif any(as_of in values for values in series.values()):
            status = "partial"
        else:
            status = "missing"
        return _record(status, as_of, details, reason="latest_closes_unavailable")

    try:
        current = _cboe_curve(series, as_of)
        details.update(current)
        if aligned != dates:
            return _record("partial", as_of, details, reason="incomplete_context", value=current["vix9d_vix3m"])
        context = [_cboe_curve(series, session) for session in aligned]
        details["window_means"] = {
            field: fmean(point[field] for point in context)
            for field in ("vix9d_vix3m", "vix_vix3m", "vvix")
        }
    except (_SourceProblem, OverflowError):
        return _record("invalid", as_of, details, reason="invalid_cboe_ratio")
    return _record("available", as_of, details, value=current["vix9d_vix3m"])

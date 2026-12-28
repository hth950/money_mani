"""Read a single KIS quotation page for one supplemental KRX observation."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import math
import re

KINDS = ("lending", "credit", "short_volume", "program", "estimates", "opinions")
_PREFIX = "/uapi/domestic-stock/v1/quotations/"
_ENDPOINTS = {
    "lending": ("daily-loan-trans", "HHPST074500C0"),
    "credit": ("daily-credit-balance", "FHPST04760000"),
    "short_volume": ("daily-short-sale", "FHPST04830000"),
    "program": ("program-trade-by-stock-daily", "FHPPG04650201"),
    "estimates": ("estimate-perform", "HHKST668300C0"),
    "opinions": ("invest-opinion", "FHKST663300C0"),
}
_DAILY_FIELDS = {
    "lending": ("output1", "bsop_date", "rmnd_stcn"),
    "credit": ("output", "deal_date", "whol_loan_rmnd_stcn"),
    "short_volume": ("output2", "stck_bsop_date", "ssts_cntg_qty"),
    "program": ("output", "stck_bsop_date", "whol_smtn_ntby_qty"),
}
_NUMBER = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")
_FISCAL_PERIOD = re.compile(r"(?!0000)[0-9]{4}\.(?:0[1-9]|1[0-2])E?")


def _result(status, *, reason=None, as_of=None, details=None, value=None):
    result = {
        "status": status,
        "as_of": as_of.isoformat() if as_of else None,
        "details": {"n": 0, **(details or {})},
    }
    if reason:
        result["reason"] = reason
    if value is not None:
        result["value"] = value
    return result


def _day(value, *, wire=False):
    pattern = r"[0-9]{8}" if wire else r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    if isinstance(value, str) and re.fullmatch(pattern, value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _compact(day):
    return day.isoformat().replace("-", "")


def _blank(value):
    return value is None or (isinstance(value, str) and value.strip() in ("", "-", "--", "N/A"))


def _number(value, *, whole=False):
    if isinstance(value, str) and _NUMBER.fullmatch(value.strip()):
        value = Decimal(value.strip().replace(",", ""))
    if type(value) not in (int, float, Decimal):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    if whole:
        integer = int(value)
        return integer if value == integer else None
    return value if type(value) in (int, float) else float(value)


def _params(kind, ticker, lower, prior, session):
    if kind == "lending":
        return {
            "MRKT_DIV_CLS_CODE": "3", "MKSC_SHRN_ISCD": ticker,
            "START_DATE": _compact(lower), "END_DATE": _compact(prior), "CTS": "",
        }
    if kind == "estimates":
        return {"SHT_CD": ticker}

    params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker}
    if kind in ("credit", "program"):
        params["FID_INPUT_DATE_1"] = _compact(session)
        if kind == "credit":
            params["FID_COND_SCR_DIV_CODE"] = "20476"
    else:
        params["FID_INPUT_DATE_1"] = _compact(lower)
        if kind == "short_volume":
            params["FID_INPUT_DATE_2"] = _compact(session)
        else:
            params["FID_COND_SCR_DIV_CODE"] = "16633"
            params["FID_INPUT_DATE_2"] = _compact(session - timedelta(days=1))
    return params


def _daily(kind, payload, days, session):
    output, date_field, value_field = _DAILY_FIELDS[kind]
    credit = kind == "credit"
    balance = kind in ("lending", "credit")
    # The newest eligible credit deal settles two exchange sessions later.
    window = days[-8:-2] if credit else days[-(6 if balance else 5):]
    details = {
        "units": "shares", "required_n": len(window),
        "metric": "five_session_balance_change" if balance else "five_session_sum",
        "window_start": window[0].isoformat(), "window_end": window[-1].isoformat(),
        "expected_as_of": days[-1].isoformat(), "ignored_session_rows": 0,
    }
    if credit:
        details["expected_deal_date"] = window[-1].isoformat()

    rows = payload.get(output)
    if not isinstance(rows, list):
        return _result("invalid", reason="invalid_output_shape", details=details)

    values = {}
    seen = set()
    market_days = set(days)
    settlements = dict(zip(window, days[-6:])) if credit else {}
    for row in rows:
        day = _day(row.get(date_field), wire=True) if isinstance(row, dict) else None
        if day is None or day > session:
            return _result("invalid", reason="invalid_observation_date", details=details)
        if day == session:
            details["ignored_session_rows"] += 1
            continue
        if day < days[0]:
            continue
        if day not in market_days or day in seen:
            reason = "duplicate_observation_date" if day in seen else "unrecognized_krx_session"
            return _result("invalid", reason=reason, details=details)
        seen.add(day)

        if credit and day > window[-1]:
            stamp = row.get("stlm_date")
            if not _blank(stamp) and stamp != "00000000":
                settlement = _day(stamp, wire=True)
                if settlement is None or (day == days[-2] and settlement != session) or (
                    day == days[-1] and settlement <= session
                ):
                    return _result("invalid", reason="credit_settlement_mismatch", details=details)
            continue
        if day not in window:
            continue
        if credit:
            stamp = row.get("stlm_date")
            if _blank(stamp) or stamp == "00000000":
                continue
            if _day(stamp, wire=True) != settlements[day]:
                return _result("invalid", reason="credit_settlement_mismatch", details=details)
        raw = row.get(value_field)
        if _blank(raw):
            continue
        number = _number(raw, whole=True)
        if number is None or (kind != "program" and number < 0):
            return _result("invalid", reason="invalid_share_count", details=details)
        values[day] = number

    details["n"] = len(values)
    details["last_reported_session"] = max(seen).isoformat() if seen else None
    missing = [day.isoformat() for day in window if day not in values]
    if missing:
        details["missing_sessions"] = missing
        latest = max(values, default=None)
        as_of = settlements.get(latest) if credit else latest
        if credit and latest:
            details.update(deal_date=latest.isoformat(), settlement_date=as_of.isoformat())
        return _result(
            "partial" if values else "missing",
            reason="incomplete_window" if values else "no_completed_window_data",
            as_of=as_of, details=details,
        )

    value = values[window[-1]] - values[window[0]] if balance else sum(values.values())
    if _number(value, whole=True) is None:
        return _result("invalid", reason="invalid_share_total", details=details)
    if balance:
        details.update(start_shares=values[window[0]], end_shares=values[window[-1]])
    if credit:
        details.update(deal_date=window[-1].isoformat(), settlement_date=days[-1].isoformat())
    return _result("available", as_of=days[-1], details=details, value=value)


def _table(payload, key):
    block = payload.get(key)
    if isinstance(block, dict):
        return [block] if block else []
    return [] if block is None else block


def _estimate_padding(value):
    return _blank(value) or _number(value) == 0


def _estimates(payload, ticker):
    details = {"units": "kis_reported", "time_precision": "observation_only"}
    identity, periods, table2, table3 = (
        _table(payload, key) for key in ("output1", "output4", "output2", "output3")
    )
    if any(not isinstance(table, list) or any(not isinstance(row, dict) for row in table)
           for table in (identity, periods, table2, table3)):
        return _result("invalid", reason="invalid_estimate_shape", details=details)
    labels = [row.get("dt") for row in periods]
    data_fields = ("data1", "data2", "data3", "data4", "data5")
    if (len(identity) <= 1 and (not identity or _blank(identity[0].get("sht_cd")))
            and all(map(_estimate_padding, labels)) and all(
                _estimate_padding(row.get(field)) for row in table2 + table3 for field in data_fields
            )):
        return _result("missing", reason="no_estimate_data", details=details)
    if len(identity) != 1 or identity[0].get("sht_cd") != "A" + ticker:
        return _result("invalid", reason="estimate_symbol_mismatch", details=details)

    if len(labels) > 5 or any(
        not _estimate_padding(label) and (not isinstance(label, str) or not _FISCAL_PERIOD.fullmatch(label))
        for label in labels
    ):
        return _result("invalid", reason="invalid_fiscal_period", details=details)
    labels = [None if _estimate_padding(label) else label for label in labels]
    present = [label for label in labels if label is not None]
    if len(present) != len(set(present)):
        return _result("invalid", reason="duplicate_fiscal_period", details=details)

    projections = []
    missing = invalid = 0
    tables = {"output2": table2, "output3": table3}
    # Each output4 label belongs to its data1–data5 column, including any blank slots.
    unlabelled = sum(
        not _estimate_padding(row.get(f"data{slot}"))
        for rows in tables.values() for row in rows
        for slot in range(1, 6)
        if slot > len(labels) or labels[slot - 1] is None
    )
    for slot, label in enumerate(labels, start=1):
        if label is None or not label.endswith("E"):
            continue
        period = {"period": label, "output2": {}, "output3": {}}
        for key, rows in tables.items():
            if not rows:
                missing += 1
            for index, row in enumerate(rows):
                raw = row.get(f"data{slot}")
                number = _number(raw)
                if number is not None:
                    period[key][str(index)] = number
                elif _blank(raw):
                    missing += 1
                else:
                    invalid += 1
        if period["output2"] or period["output3"]:
            projections.append(period)
    details.update(
        n=len(projections), periods=labels, projections=projections,
        missing_cells=missing, invalid_cells=invalid, unlabelled_cells=unlabelled,
    )
    if not projections:
        if invalid or unlabelled:
            return _result("invalid", reason="invalid_projection_cells", details=details)
        return _result("missing", reason="no_numeric_projections", details=details)
    if missing or invalid or unlabelled:
        return _result("partial", reason="incomplete_projection_coverage", details=details)
    return _result("available", details=details)


def _broker(value):
    if isinstance(value, str):
        name = value.strip()
        punctuation = " .&()+,-·㈜"
        if 0 < len(name) <= 80 and all(c.isalnum() or c in punctuation for c in name) and any(
            c.isalnum() for c in name
        ):
            return name
    return None


def _opinions(payload, days, session):
    details = {"units": "KRW", "time_precision": "report_date"}
    rows = payload.get("output")
    if not isinstance(rows, list):
        return _result("invalid", reason="invalid_output_shape", details=details)

    reports = {}
    conflicts = set()
    market_days = set(days)
    invalid = ignored = duplicates = 0
    for row in rows:
        day = _day(row.get("stck_bsop_date"), wire=True) if isinstance(row, dict) else None
        if day == session or (day is not None and day < days[0]):
            ignored += 1
            continue
        if day not in market_days:
            invalid += 1
            continue
        broker = _broker(row.get("mbcr_name"))
        target = _number(row.get("hts_goal_prc"), whole=True)
        if not broker or target is None or target <= 0:
            invalid += 1
            continue
        key = (day, broker)
        if key in reports:
            if reports[key] == target:
                duplicates += 1
            else:
                conflicts.add(key)
        else:
            reports[key] = target
    retained = [
        {"date": day.isoformat(), "broker": broker, "target_krw": reports[day, broker]}
        for day, broker in sorted(reports.keys() - conflicts)
    ]
    details.update(n=len(retained), reports=retained, invalid_rows=invalid,
                   ignored_rows=ignored, duplicates=duplicates, conflicts=len(conflicts))
    if not retained:
        status = "invalid" if invalid or conflicts else "missing"
        return _result(status, reason="no_valid_opinions" if status == "invalid" else "no_prior_opinions",
                       details=details)
    latest = date.fromisoformat(retained[-1]["date"])
    if invalid or conflicts:
        return _result("partial", reason="excluded_invalid_opinions", as_of=latest, details=details)
    return _result("available", as_of=latest, details=details)


def fetch(kind: str, ticker: str, dates: list[str], session: str, *, quote) -> dict:
    """Use the caller's 30 completed sessions as the calendar and issue one quote."""
    if kind not in KINDS:
        return _result("invalid", reason="unknown_kind")
    if not isinstance(ticker, str) or not re.fullmatch(r"[0-9A-Z]{6}", ticker):
        return _result("invalid", reason="invalid_ticker")
    upcoming = _day(session)
    days = [_day(day) for day in dates] if isinstance(dates, list) else []
    if (len(days) != 30 or not upcoming or upcoming.weekday() >= 5
            or any(day is None or day.weekday() >= 5 for day in days)
            or any(a >= b for a, b in zip(days, days[1:])) or days[-1] >= upcoming):
        return _result("invalid", reason="invalid_session_calendar")
    endpoint, tr_id = _ENDPOINTS[kind]
    try:
        payload = quote(_PREFIX + endpoint, tr_id, _params(kind, ticker, days[0], days[-1], upcoming))
    except Exception:
        return _result("error", reason="kis_quote_failed")
    if not isinstance(payload, dict):
        return _result("invalid", reason="invalid_payload_shape")
    if str(payload.get("rt_cd", "0")) != "0":
        return _result("error", reason="kis_service_error")
    if kind == "estimates":
        return _estimates(payload, ticker)
    if kind == "opinions":
        return _opinions(payload, days, upcoming)
    return _daily(kind, payload, days, upcoming)

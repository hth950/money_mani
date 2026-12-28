"""Supplemental DART and EDGAR evidence for pre-open research."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
import json
import re
from threading import Lock
import time
import unicodedata
from zoneinfo import ZoneInfo

from lxml import etree
import requests

from market_data.selection_shadow_sources import DART_SEARCH, KST, utc_datetime

DART_DETAIL_TYPES = {
    "I001": "exchange_disclosure",
    "I002": "fair_disclosure",
    "I003": "market_notice",
    "D001": "large_ownership_report",
    "D002": "insider_ownership_report",
    "D005": "insider_transaction_plan",
}
DART_PAGE_SIZE = 100
DART_PAGE_LIMIT = 20
DART_BYTES = 512 * 1024
DART_ERRORS = {
    "010": "dart_unregistered_key",
    "011": "dart_unusable_key",
    "012": "dart_ip_denied",
    "020": "dart_rate_limited",
    "100": "dart_unsupported_filter",
    "800": "dart_maintenance",
    "901": "dart_key_expired",
}
DART_STOP_REASONS = {
    "fetch_interrupted", "request_failed", "http_error", "http_denied",
    "dart_unregistered_key", "dart_unusable_key", "dart_ip_denied",
    "dart_rate_limited", "dart_maintenance", "dart_key_expired",
}

SEC_PRIMARY = re.compile(r"(?:xslF345X[0-9]{2}/)?([A-Za-z0-9_][A-Za-z0-9_.-]{0,119}\.[Xx][Mm][Ll])")
SEC_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
SEC_FORM4 = {"4", "4/A"}
SEC_FORM144 = {"144", "144/A"}
SEC_SCHEDULES = {
    f"{prefix} {form}{amendment}"
    for prefix in ("SCHEDULE", "SC")
    for form in ("13D", "13G")
    for amendment in ("", "/A")
}
SEC_CURRENT_REPORTS = {"8-K", "8-K/A"}
SEC_FORMS = SEC_FORM4 | SEC_FORM144 | SEC_SCHEDULES | SEC_CURRENT_REPORTS
SEC_XML_LIMIT = 25
SEC_XML_BYTES = 1024 * 1024
SEC_TRANSACTION_LIMIT = 200
SEC_TRANSACTION_CODES = frozenset("ACDEFGHIJLMOPSUWXZ")
SEC_ET = ZoneInfo("America/New_York")
SEC_INTERVAL = 0.2
_sec_lock = Lock()
_next_sec_request = 0.0


class _CollectionIssue(Exception):
    """A public reason code that never includes a URL or provider message."""


def _read_body(http, url: str, max_bytes: int, can_fetch: Callable[[], bool], **kwargs) -> bytes:
    if not can_fetch():
        raise _CollectionIssue("fetch_interrupted")
    try:
        with http.get(url, timeout=5, allow_redirects=False, stream=True, **kwargs) as response:
            if response.status_code in (403, 429):
                raise _CollectionIssue("http_denied")
            if response.status_code != 200:
                raise _CollectionIssue("http_error")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=16_384):
                if len(body) + len(chunk) > max_bytes:
                    raise _CollectionIssue("response_too_large")
                body.extend(chunk)
            return bytes(body)
    except requests.RequestException:
        raise _CollectionIssue("request_failed") from None


def _record(status: str, reason: str | None, events: list[dict], **details) -> dict:
    return {
        "status": status,
        "reason": reason,
        "details": {"events": events, "event_count": len(events), "window_days": 7, **details},
    }


def _dart_classification(title: str, remarks: str, detail_type: str) -> str:
    compact = re.sub(r"[\s·ㆍᆞ・]", "", unicodedata.normalize("NFKC", title)).removesuffix("(자율공시)")
    if "철" in remarks or "철회" in compact:
        return "withdrawal"
    if any(marker in compact for marker in ("정정", "[첨부추가]", "[변경")):
        return "correction"
    if "정" in remarks:
        return "subsequently_corrected"
    if detail_type in ("I001", "I002"):
        if compact == "단일판매공급계약체결":
            return "new_supply_contract"
        if compact == "단일판매공급계약해지":
            return "supply_contract_termination"
        if compact in ("영업(잠정)실적(공정공시)", "연결재무제표기준영업(잠정)실적(공정공시)"):
            return "preliminary_results"
    return DART_DETAIL_TYPES[detail_type]


def _dart_row(row: dict, detail_type: str, start: str, end: str, key: str) -> dict | None:
    receipt, filed, title = (row.get(field) for field in ("rcept_no", "rcept_dt", "report_nm"))
    if not isinstance(filed, str) or not re.fullmatch(r"[0-9]{8}", filed):
        raise ValueError
    date.fromisoformat(f"{filed[:4]}-{filed[4:6]}-{filed[6:]}")
    if not start <= filed <= end:
        return None
    if not isinstance(receipt, str) or not re.fullmatch(r"[0-9]{14}", receipt):
        raise ValueError
    if not isinstance(title, str) or not title.strip() or key in title:
        raise ValueError
    remarks = row.get("rm", "")
    if not isinstance(remarks, str):
        raise ValueError
    event = {
        "id": receipt,
        "title": title.strip()[:512],
        "receipt_date": filed,
        "timestamp_precision": "receipt_date",
        "stock_code": row["stock_code"],
        "classification": _dart_classification(title, remarks, detail_type),
    }
    corp_code, corp_name = row.get("corp_code"), row.get("corp_name")
    if isinstance(corp_code, str) and re.fullmatch(r"[0-9]{8}", corp_code):
        event["corp_code"] = corp_code
    if isinstance(corp_name, str) and corp_name.strip() and key not in corp_name:
        event["corp_name"] = corp_name.strip()[:256]
    return event


def _dart_page(http, params: dict, can_fetch: Callable[[], bool]) -> tuple[int, list[dict]]:
    raw = _read_body(http, DART_SEARCH, DART_BYTES, can_fetch, params=params)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise _CollectionIssue("dart_invalid_response") from None
    if not isinstance(payload, dict):
        raise _CollectionIssue("dart_invalid_response")
    status = payload.get("status")
    if status == "013":
        if params["page_no"] == 1:
            return 1, []
        raise _CollectionIssue("dart_invalid_pagination")
    if status != "000":
        reason = DART_ERRORS.get(status, "dart_api_error") if isinstance(status, str) else "dart_invalid_response"
        raise _CollectionIssue(reason)
    rows, pages = payload.get("list"), payload.get("total_page")
    page = payload.get("page_no", params["page_no"])
    if (not isinstance(rows, list) or not 0 < len(rows) <= DART_PAGE_SIZE
            or type(pages) is not int or type(page) is not int
            or page != params["page_no"] or not 1 <= page <= pages):
        raise _CollectionIssue("dart_invalid_pagination")
    if "total_count" in payload:
        count = payload["total_count"]
        if (type(count) is not int or (count + DART_PAGE_SIZE - 1) // DART_PAGE_SIZE != pages
                or len(rows) != min(DART_PAGE_SIZE, count - DART_PAGE_SIZE * (page - 1))):
            raise _CollectionIssue("dart_invalid_pagination")
    return pages, rows


def dart_events(tickers: list[str], now: datetime, *, http, key: str,
                can_fetch: Callable[[], bool]) -> dict[str, dict]:
    """Query each supplemental detail type once for the whole ticker batch."""
    targets = set(tickers)
    if not targets:
        return {}
    common = {"timestamp_precision": "receipt_date", "detail_types": list(DART_DETAIL_TYPES)}
    if not key or not key.strip():
        return {ticker: _record("missing", "missing_credentials", [], **common) for ticker in tickers}
    if now.utcoffset() is None:
        return {ticker: _record("invalid", "dart_observation_time_missing_zone", [], **common) for ticker in tickers}

    day = now.astimezone(KST).date()
    start, end = (day - timedelta(days=6)).strftime("%Y%m%d"), day.strftime("%Y%m%d")
    events, conflicts, coverage = {}, set(), {}
    malformed = set()
    stop_reason = None
    for detail_type in DART_DETAIL_TYPES:
        if stop_reason:
            coverage[detail_type] = {"status": "missing", "reason": stop_reason}
            continue
        completed_pages, expected_pages = 0, None
        status, reason = "available", None
        for page in range(1, DART_PAGE_LIMIT + 1):
            try:
                pages, rows = _dart_page(http, {
                    "crtfc_key": key, "bgn_de": start, "end_de": end,
                    "pblntf_detail_ty": detail_type, "last_reprt_at": "N",
                    "page_count": DART_PAGE_SIZE, "page_no": page,
                }, can_fetch)
            except _CollectionIssue as exc:
                reason = str(exc)
                if completed_pages:
                    status = "partial"
                elif reason == "fetch_interrupted":
                    status = "missing"
                elif reason in ("dart_invalid_response", "dart_invalid_pagination", "dart_unsupported_filter",
                                "response_too_large"):
                    status = "invalid"
                else:
                    status = "error"
                if reason in DART_STOP_REASONS:
                    stop_reason = reason
                break
            completed_pages += 1
            if expected_pages is None:
                expected_pages = pages
            elif pages != expected_pages:
                status, reason = "partial", "dart_pagination_changed"
            for row in rows:
                if not isinstance(row, dict):
                    malformed.update(targets)
                    continue
                ticker = row.get("stock_code")
                if ticker is None:
                    continue
                if not isinstance(ticker, str):
                    malformed.update(targets)
                    continue
                if ticker not in targets:
                    continue
                try:
                    event = _dart_row(row, detail_type, start, end, key)
                except ValueError:
                    malformed.add(ticker)
                    continue
                if event is None or event["id"] in conflicts:
                    continue
                receipt = event["id"]
                previous, types = events.setdefault(receipt, (event, []))
                if previous != event:
                    malformed.update((ticker, previous["stock_code"]))
                    conflicts.add(receipt)
                    del events[receipt]
                elif detail_type not in types:
                    types.append(detail_type)
            if page >= pages:
                break
        else:
            status, reason = "partial", "dart_page_limit"
        coverage[detail_type] = {"status": status, "reason": reason}

    results = {}
    for ticker in tickers:
        matching = [
            {**event, "detail_type": types[0], "detail_types": types}
            for event, types in events.values() if event["stock_code"] == ticker
        ]
        matching.sort(key=lambda event: (event["receipt_date"], event["id"]), reverse=True)
        covered = [entry for entry in coverage.values() if entry["status"] != "available"]
        status, reason = "available", None
        if covered:
            status, reason = covered[0]["status"], covered[0]["reason"]
            if matching or len(covered) < len(coverage) or any(e["status"] == "partial" for e in covered):
                status = "partial"
        if ticker in malformed:
            status, reason = "partial", reason or "dart_invalid_rows"
        results[ticker] = _record(status, reason, matching, type_coverage=coverage, **common)
    return results


def _cik(value) -> int | None:
    raw = str(value)
    if not re.fullmatch(r"[0-9]{1,10}", raw):
        return None
    return int(raw) or None


def _form4_url(cik: int, accession: str, primary) -> str:
    match = SEC_PRIMARY.fullmatch(primary) if isinstance(primary, str) else None
    if match is None or not SEC_ACCESSION.fullmatch(accession):
        raise _CollectionIssue("sec_invalid_primary_document")
    filename = match[1]
    folder = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{filename}"


def _read_sec_xml(http, url: str, user_agent: str, can_fetch: Callable[[], bool]) -> bytes:
    global _next_sec_request
    with _sec_lock:
        time.sleep(max(0, _next_sec_request - time.monotonic()))
        _next_sec_request = time.monotonic() + SEC_INTERVAL
        return _read_body(http, url, SEC_XML_BYTES, can_fetch,
                          headers={"User-Agent": user_agent, "Accept": "application/xml"})


def _text(node, path: str) -> str | None:
    for element in path.split("/"):
        values = node.findall(element)
        if len(values) > 1:
            raise _CollectionIssue("sec_invalid_xml_fields")
        if not values:
            return None
        node = values[0]
    if len(node):
        raise _CollectionIssue("sec_invalid_xml_fields")
    return (node.text or "").strip()


def _xml_bool(value: str | None) -> bool | None:
    if value in ("1", "true"):
        return True
    if value in ("0", "false"):
        return False
    if value is None:
        return None
    raise _CollectionIssue("sec_invalid_xml_boolean")


def _check_transaction_date(stamp: str | None, accepted_day: date) -> None:
    try:
        if stamp is None or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", stamp):
            raise ValueError
        transaction_day = date.fromisoformat(stamp)
    except ValueError:
        raise _CollectionIssue("sec_invalid_transaction_date") from None
    if transaction_day > accepted_day:
        raise _CollectionIssue("sec_transaction_after_acceptance")


def _form4_transaction(row, derivative: bool, accepted_day: date) -> dict:
    code = _text(row, "transactionCoding/transactionCode")
    filed_form = _text(row, "transactionCoding/transactionFormType")
    stamp = _text(row, "transactionDate/value")
    disposition = _text(row, "transactionAmounts/transactionAcquiredDisposedCode/value")
    equity_swap = _xml_bool(_text(row, "transactionCoding/equitySwapInvolved"))
    _check_transaction_date(stamp, accepted_day)
    deemed = _text(row, "deemedExecutionDate/value")
    if deemed:
        _check_transaction_date(deemed, accepted_day)
    if (code not in SEC_TRANSACTION_CODES or filed_form != "4" or disposition not in ("A", "D")
            or equity_swap is None):
        raise _CollectionIssue("sec_invalid_transaction_fields")
    if (code == "P" and disposition != "A") or (code == "S" and disposition != "D"):
        raise _CollectionIssue("sec_transaction_direction_mismatch")
    if derivative:
        kind = "derivative_transaction"
    elif equity_swap:
        kind = "equity_swap_transaction"
    elif code in ("P", "S"):
        shares = _text(row, "transactionAmounts/transactionShares/value")
        if not shares or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", shares) or not re.search(r"[1-9]", shares):
            raise _CollectionIssue("sec_invalid_transaction_shares")
        kind = "non_derivative_purchase" if code == "P" else "non_derivative_sale"
    else:
        kind = "other_non_derivative_transaction"
    return {"transaction_date": stamp, "code": code, "classification": kind,
            "acquired_disposed": disposition, "is_derivative": derivative, "equity_swap": equity_swap}


def _parse_form4(raw: bytes, cik: int, form: str, accepted: datetime) -> dict:
    try:
        root = etree.fromstring(raw, parser=etree.XMLParser(
            resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False, recover=False,
        ))
    except (etree.XMLSyntaxError, ValueError):
        raise _CollectionIssue("sec_invalid_form4_xml") from None
    if root.tag != "ownershipDocument" or root.getroottree().docinfo.doctype:
        raise _CollectionIssue("sec_invalid_form4_xml")
    if len(root.findall("issuer")) != 1 or _cik(_text(root, "issuer/issuerCik")) != cik:
        raise _CollectionIssue("sec_form4_issuer_mismatch")
    if _text(root, "documentType") != form:
        raise _CollectionIssue("sec_form4_type_mismatch")
    plan = _xml_bool(_text(root, "aff10b5One"))
    paths = ("nonDerivativeTable/nonDerivativeTransaction", "derivativeTable/derivativeTransaction")
    rows = []
    for i, path in enumerate(paths):
        table, tag = path.split("/")
        transactions = root.findall(path)
        if len(root.findall(table)) > 1 or transactions != root.findall(f".//{tag}"):
            raise _CollectionIssue("sec_invalid_xml_fields")
        rows.extend((row, i == 1) for row in transactions)
    if len(rows) > SEC_TRANSACTION_LIMIT:
        raise _CollectionIssue("sec_transaction_limit")
    accepted_day = accepted.astimezone(SEC_ET).date()
    transactions = [_form4_transaction(row, is_derivative, accepted_day) for row, is_derivative in rows]
    kinds = {row["classification"] for row in transactions}
    if len(kinds) > 1:
        kind = "mixed_transactions"
    else:
        kind = next(iter(kinds), "no_reported_transactions")
    return {
        "issuer_verification": "form4_xml",
        "issuer_cik": cik,
        "plan_10b5_1": plan,
        "transaction_classification": kind,
        "transactions": transactions,
    }


def _sec_recent_events(recent: dict, now: datetime) -> tuple[dict, set[str]]:
    core = ("form", "acceptanceDateTime", "accessionNumber")
    arrays = [recent.get(field) for field in core] if isinstance(recent, dict) else []
    if not arrays or not all(isinstance(a, list) for a in arrays) or len({len(a) for a in arrays}) != 1:
        raise _CollectionIssue("sec_filings_schema_changed")
    primary, items = recent.get("primaryDocument"), recent.get("items")
    primary_valid = isinstance(primary, list) and len(primary) == len(arrays[0])
    items_valid = isinstance(items, list) and len(items) == len(arrays[0])

    lower = now - timedelta(days=7)
    events, reasons, conflicts = {}, set(), set()
    for i, (form, stamp, accession) in enumerate(zip(*arrays)):
        if not isinstance(form, str):
            reasons.add("sec_invalid_rows")
            continue
        if form not in SEC_FORMS:
            continue
        try:
            if not isinstance(stamp, str):
                raise ValueError
            accepted = utc_datetime(stamp, require_zone=True)
        except (OverflowError, ValueError):
            reasons.add("sec_invalid_acceptance")
            continue
        if not lower <= accepted <= now:
            continue
        if not isinstance(accession, str) or not SEC_ACCESSION.fullmatch(accession):
            reasons.add("sec_invalid_accession")
            continue
        document = primary[i] if form in SEC_FORM4 and primary_valid else None
        disclosure_items = None
        if form in SEC_CURRENT_REPORTS:
            if not items_valid or not isinstance(items[i], str):
                reasons.add("sec_invalid_items")
                continue
            disclosure_items = items[i]
            if "2.02" not in re.split(r"[\s,;]+", disclosure_items.strip()):
                continue
            kind, verification = "results_item_2_02", "submissions"
        elif form in SEC_FORM144:
            kind, verification = "proposed_sale_notice", "unverified"
        elif form in SEC_SCHEDULES:
            kind, verification = "beneficial_ownership_report", "unverified"
        else:
            kind, verification = ("form4_amendment" if form == "4/A" else "form4"), "unverified"
        event = {
            "id": accession, "form": form, "accepted_at": accepted.isoformat(),
            "timestamp_precision": "accepted_at", "is_amendment": form.endswith("/A"),
            "classification": kind, "issuer_verification": verification,
        }
        if disclosure_items is not None:
            event["items"] = disclosure_items[:256]
        if accession in conflicts:
            continue
        previous = events.setdefault(accession, (event, accepted, document))
        if previous != (event, accepted, document):
            reasons.add("sec_conflicting_accession")
            conflicts.add(accession)
            del events[accession]
    return events, reasons


def sec_events(cik: str | int, recent: dict, now: datetime, *, http, user_agent: str,
               can_fetch: Callable[[], bool]) -> dict:
    """Use recent submissions already matched to the issuer, enriching Form 4 only."""
    issuer = _cik(cik)
    common = {"timestamp_precision": "accepted_at", "cik": issuer}
    if not issuer or now.utcoffset() is None:
        return _record("invalid", "sec_issuer_or_observation_time_invalid", [], **common)
    try:
        events, reasons = _sec_recent_events(recent, now.astimezone(timezone.utc))
    except _CollectionIssue as exc:
        return _record("invalid", str(exc), [], **common)

    results, attempts = [], 0
    stopped = None
    for event, accepted, primary in sorted(events.values(),
                                           key=lambda item: (item[1], item[0]["id"]), reverse=True):
        results.append(event)
        if event["form"] not in SEC_FORM4:
            continue
        try:
            url = _form4_url(issuer, event["id"], primary)
            if stopped:
                raise _CollectionIssue(stopped)
            if not user_agent or "@" not in user_agent:
                raise _CollectionIssue("sec_contact_user_agent_unconfigured")
            if attempts >= SEC_XML_LIMIT:
                raise _CollectionIssue("sec_xml_limit")
            attempts += 1
            raw = _read_sec_xml(http, url, user_agent, can_fetch)
            event.update(_parse_form4(raw, issuer, event["form"], accepted))
        except _CollectionIssue as exc:
            reason = str(exc)
            if reason in ("fetch_interrupted", "http_denied"):
                stopped = reason
            event["detail_status"] = "unverified"
            event["detail_reason"] = reason
            reasons.add(reason)
        else:
            event["detail_status"] = "verified"
    issues = sorted(reasons)
    return _record("partial" if issues else "available", issues[0] if issues else None,
                   results, issues=issues, **common)

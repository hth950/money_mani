from datetime import datetime, timezone
import json
import logging

import pytest
import requests

from market_data import swing_filing_events as filings

NOW = datetime(2026, 12, 28, 17, tzinfo=timezone.utc)  # December 29 in Seoul
KEY = "local-test-dart-api-key"
AGENT = "Money Mani contact@example.org"
CIK = 123
TITLE = "단일판매ㆍ공급계약체결"


class Response:
    def __init__(self, payload, status=200):
        self.body = json.dumps(payload).encode() if isinstance(payload, dict) else payload
        self.status_code = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def iter_content(self, chunk_size):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset:offset + chunk_size]


class Session:
    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    def get(self, url, *, timeout, allow_redirects, stream, **kwargs):
        assert timeout > 0
        assert allow_redirects is False
        assert stream is True
        self.calls.append((url, kwargs))
        return self.respond(url, **kwargs)


def dart_row(receipt, title=TITLE, **values):
    return {
        "stock_code": "000001", "corp_code": "00123456", "corp_name": "테스트 기업",
        "rcept_dt": "20261228", "rcept_no": f"20261228{receipt:06}", "report_nm": title,
        "rm": "", **values,
    }


def dart_page(page, total, *rows):
    return Response({"status": "000", "page_no": page, "total_page": total, "list": list(rows)})


def test_dart_batches_only_supplemental_types_and_keeps_receipts_separate():
    supply = dart_row(1)
    corrected = dart_row(2, rm="유정")
    correction = dart_row(3, f"[기재정정]{TITLE}")
    withdrawal = dart_row(4, rm="유철")
    termination = dart_row(5, "단일판매·공급계약해지")
    plan = dart_row(6, "임원ㆍ주요주주특정증권등거래계획보고서")
    withdrawn_plan = dart_row(9, "임원ㆍ주요주주특정증권등거래계획철회보고서")

    def respond(url, *, params):
        assert url == filings.DART_SEARCH
        assert params["last_reprt_at"] == "N" and "corp_code" not in params and "pblntf_ty" not in params
        assert params["bgn_de"] == "20261223" and params["end_de"] == "20261229"
        page, kind = params["page_no"], params["pblntf_detail_ty"]
        if kind == "I001":
            if page == 1:
                return dart_page(1, 2, supply, corrected, correction, withdrawal)
            return dart_page(2, 2, supply, termination, dart_row(7, stock_code="999999"),
                             dart_row(8, rcept_dt="20261222"))
        if kind == "I002":
            return dart_page(1, 1, supply)
        if kind == "D005":
            return dart_page(1, 1, plan, withdrawn_plan)
        return Response({"status": "013"})

    session = Session(respond)
    result = filings.dart_events(["000001", "000002"], NOW, http=session, key=KEY, can_fetch=lambda: True)
    assert len(session.calls) == 7
    assert set(params["params"]["pblntf_detail_ty"] for _, params in session.calls) == set(filings.DART_DETAIL_TYPES)
    assert result["000001"]["status"] == result["000002"]["status"] == "available"
    assert result["000002"]["details"]["events"] == []
    by_receipt = {int(row["id"][-6:]): row for row in result["000001"]["details"]["events"]}
    assert {i: row["classification"] for i, row in by_receipt.items()} == {
        1: "new_supply_contract", 2: "subsequently_corrected", 3: "correction", 4: "withdrawal",
        5: "supply_contract_termination", 6: "insider_transaction_plan", 9: "withdrawal",
    }
    assert by_receipt[1]["detail_types"] == ["I001", "I002"]
    assert by_receipt[1]["corp_code"] == "00123456" and by_receipt[1]["corp_name"] == "테스트 기업"
    assert all(row["receipt_date"] == "20261228" and row["timestamp_precision"] == "receipt_date"
               and "accepted_at" not in row and "group_id" not in row for row in by_receipt.values())


def test_dart_interruption_and_request_errors_preserve_completed_evidence(caplog):
    def respond(_url, *, params):
        if params["page_no"] == 1:
            return dart_page(1, 2, dart_row(1))
        raise requests.ConnectionError(f"provider error {KEY}")

    session = Session(respond)
    with caplog.at_level(logging.DEBUG):
        results = filings.dart_events(["000001"], NOW, http=session, key=KEY, can_fetch=lambda: True)
    result = results["000001"]
    assert result["status"] == "partial" and result["reason"] == "request_failed"
    assert result["details"]["event_count"] == 1 and len(session.calls) == 2
    assert KEY not in caplog.text and KEY not in json.dumps(result)

    session = Session(respond)
    results = filings.dart_events(["000001"], NOW, http=session, key=KEY,
                                  can_fetch=lambda: len(session.calls) < 1)
    result = results["000001"]
    assert result["status"] == "partial" and result["reason"] == "fetch_interrupted"
    assert result["details"]["event_count"] == 1 and len(session.calls) == 1
    assert result["details"]["type_coverage"]["D005"]["status"] == "missing"


def test_dart_empty_cap_and_unsupported_status_are_distinct(monkeypatch):
    monkeypatch.setattr(filings, "DART_PAGE_LIMIT", 2)

    def respond(_url, *, params):
        page, kind = params["page_no"], params["pblntf_detail_ty"]
        if kind == "I001":
            return dart_page(page, 20, dart_row(page))
        if kind == "I002":
            return Response({"status": "100", "message": KEY})
        return Response({"status": "013"})

    session = Session(respond)
    result = filings.dart_events(["000001"], NOW, http=session, key=KEY, can_fetch=lambda: True)["000001"]
    assert result["status"] == "partial" and result["reason"] == "dart_page_limit"
    assert result["details"]["type_coverage"]["I002"] == {"status": "invalid", "reason": "dart_unsupported_filter"}
    assert result["details"]["event_count"] == 2 and len(session.calls) == 7
    assert KEY not in json.dumps(result)


def test_dart_malformed_and_conflicting_rows_have_no_classification():
    def respond(_url, *, params):
        if params["pblntf_detail_ty"] == "I001":
            return dart_page(1, 1, dart_row(1), dart_row(1, rm="정"),
                             dart_row(2, rcept_dt="20261239"), dart_row(3, rcept_no="bad"))
        return Response({"status": "013"})

    session = Session(respond)
    result = filings.dart_events(["000001"], NOW, http=session, key=KEY, can_fetch=lambda: True)["000001"]
    assert result["status"] == "partial" and result["reason"] == "dart_invalid_rows"
    assert result["details"]["events"] == []


@pytest.mark.parametrize(("bad_page", "reason"), [
    (Response(b'{"status":"000", "list":['), "dart_invalid_response"),
    (Response({"status": "013"}), "dart_invalid_pagination"),
    (dart_page(1, 2, dart_row(2)), "dart_invalid_pagination"),
    (Response({"status": "000", "page_no": 2, "total_page": 2,
               "total_count": 102, "list": [dart_row(2)]}), "dart_invalid_pagination"),
])
def test_dart_truncated_or_inconsistent_pages_keep_other_page_evidence(bad_page, reason):
    def respond(_url, *, params):
        if params["pblntf_detail_ty"] == "I001":
            return dart_page(1, 2, dart_row(1)) if params["page_no"] == 1 else bad_page
        return Response({"status": "013"})

    session = Session(respond)
    result = filings.dart_events(["000001"], NOW, http=session, key=KEY, can_fetch=lambda: True)["000001"]
    assert result["status"] == "partial" and result["reason"] == reason
    assert [e["id"] for e in result["details"]["events"]] == [dart_row(1)["rcept_no"]]


def test_dart_covers_a_type_with_more_than_five_pages():
    def respond(_url, *, params):
        if params["pblntf_detail_ty"] != "I001":
            return Response({"status": "013"})
        page = params["page_no"]
        count = 100 if page <= 5 else 10
        rows = [dart_row(page * 100 + i, stock_code="999999") for i in range(count - 1)]
        return Response({"status": "000", "page_no": page, "total_page": 6,
                         "total_count": 510, "list": [*rows, dart_row(page)]})

    session = Session(respond)
    result = filings.dart_events(["000001"], NOW, http=session, key=KEY, can_fetch=lambda: True)["000001"]
    assert result["status"] == "available" and result["details"]["event_count"] == 6


def row(form, number, *, stamp="2026-12-28T16:00:00Z", primary="xslF345X05/form4.xml", items=""):
    return form, stamp, f"0000000123-26-{number:06}", primary, items


def recent(*rows):
    names = ("form", "acceptanceDateTime", "accessionNumber", "primaryDocument", "items")
    return {name: [row[i] for row in rows] for i, name in enumerate(names)}


def transaction(code="P", *, derivative=False, stamp="2026-12-28", shares="100", swap="0", disposition=None):
    tag = "derivativeTransaction" if derivative else "nonDerivativeTransaction"
    if disposition is None:
        disposition = "D" if code == "S" else "A"
    return f"""
    <{tag}>
      <transactionDate><value>{stamp}</value></transactionDate>
      <transactionCoding>
        <transactionFormType>4</transactionFormType>
        <transactionCode>{code}</transactionCode>
        <equitySwapInvolved>{swap}</equitySwapInvolved>
      </transactionCoding>
      <transactionAmounts>
        <transactionShares><value>{shares}</value></transactionShares>
        <transactionAcquiredDisposedCode><value>{disposition}</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
    </{tag}>
    """


def form4(*non_derivative, derivative=(), cik="0000000123", form="4", plan="0"):
    checkbox = "" if plan is None else f"<aff10b5One>{plan}</aff10b5One>"
    return f"""
    <ownershipDocument>
      <documentType>{form}</documentType>
      <issuer><issuerCik>{cik}</issuerCik></issuer>
      {checkbox}
      <nonDerivativeTable>{''.join(non_derivative)}</nonDerivativeTable>
      <derivativeTable>{''.join(derivative)}</derivativeTable>
    </ownershipDocument>
    """.encode()


def sec(session, data, *, can_fetch=lambda: True, now=NOW):
    return filings.sec_events(CIK, data, now, http=session, user_agent=AGENT, can_fetch=can_fetch)


def test_sec_flags_only_verified_form4_and_keeps_metadata_forms_distinct(monkeypatch):
    monkeypatch.setattr(filings, "SEC_INTERVAL", 0)
    documents = {
        "000000012326000001": form4(transaction("P"), plan="true"),
        "000000012326000002": form4(transaction("S"), form="4/A", plan="1"),
        "000000012326000003": form4(transaction("A"), transaction("F"),
                                 derivative=[transaction("S", derivative=True)], plan=None),
    }

    def respond(url, *, headers):
        assert headers["User-Agent"] == AGENT
        assert url.startswith("https://www.sec.gov/Archives/edgar/data/123/")
        assert url.endswith("/form4.xml") and "xslF" not in url
        return Response(documents[url.split("/")[-2]])

    session = Session(respond)
    data = recent(
        row("4", 1), row("4", 1), row("4/A", 2), row("4", 3),
        row("144", 4), row("144/A", 5), row("SCHEDULE 13D", 6), row("SCHEDULE 13G/A", 7),
        row("8-K", 8, items="2.02,9.01"), row("8-K/A", 9, items="12.02"),
        row("4", 10, stamp="2026-12-29T12:00:00+00:00"),
        row("4", 11, stamp="2026-12-21T16:59:59Z"),
        row("SC 13G", 12, stamp="2026-12-21T12:00:00-05:00"),
    )
    result = sec(session, data)
    assert result["status"] == "available" and len(session.calls) == 3
    events = {int(e["id"][-6:]): e for e in result["details"]["events"]}
    assert set(events) == {1, 2, 3, 4, 5, 6, 7, 8, 12}
    assert events[1]["transaction_classification"] == "non_derivative_purchase" and events[1]["plan_10b5_1"] is True
    assert events[2]["classification"] == "form4_amendment" and events[2]["is_amendment"]
    assert events[2]["plan_10b5_1"] is True and events[2]["transaction_classification"] == "non_derivative_sale"
    assert {t["classification"] for t in events[3]["transactions"]} == {
        "derivative_transaction", "other_non_derivative_transaction",
    }
    assert events[3]["transaction_classification"] == "mixed_transactions" and events[3]["plan_10b5_1"] is None
    for i in (1, 2, 3):
        assert events[i]["issuer_verification"] == "form4_xml" and events[i]["issuer_cik"] == CIK
    for i in (4, 5, 6, 7, 12):
        assert events[i]["issuer_verification"] == "unverified" and "transactions" not in events[i]
    assert events[4]["classification"] == "proposed_sale_notice"
    assert events[7]["classification"] == "beneficial_ownership_report" and events[7]["is_amendment"]
    assert events[8]["classification"] == "results_item_2_02"
    assert events[12]["accepted_at"] == "2026-12-21T17:00:00+00:00"


@pytest.mark.parametrize("primary", ["https://www.sec.gov/form4.xml", "//malicious.example/a.xml", "/foo.xml",
                                     "xslF345X05/../a.xml", "xslF345X05/a.xml?q=x",
                                     "xslF345X05/%2e%2e.xml", r"xslF345X05\form4.xml", "primary.htm"])
def test_sec_never_fetches_an_unsafe_document_name(primary):
    session = Session(lambda *args, **kwargs: pytest.fail("unexpected request"))
    result = sec(session, recent(row("4", 1, primary=primary)))
    assert result["status"] == "partial"
    assert result["details"]["events"][0]["detail_reason"] == "sec_invalid_primary_document"
    assert session.calls == []


@pytest.mark.parametrize(("document", "reason"), [
    (form4(transaction(), cik="0000000321"), "sec_form4_issuer_mismatch"),
    (form4(transaction(), form="4/A"), "sec_form4_type_mismatch"),
    (form4(transaction(stamp="2026-12-29")), "sec_transaction_after_acceptance"),
    (form4(transaction(), transaction(stamp="2026-12-99")), "sec_invalid_transaction_date"),
    (form4(transaction(disposition="D")), "sec_transaction_direction_mismatch"),
    (form4(transaction(shares="0")), "sec_invalid_transaction_shares"),
    (form4(transaction(code="BAD")), "sec_invalid_transaction_fields"),
    (form4(transaction(), plan="yes"), "sec_invalid_xml_boolean"),
    (b'<!DOCTYPE ownershipDocument SYSTEM "https://malicious.example/file">' + form4(transaction()),
     "sec_invalid_form4_xml"),
    (b"<broken", "sec_invalid_form4_xml"),
])
def test_sec_malformed_xml_keeps_only_metadata(monkeypatch, document, reason):
    monkeypatch.setattr(filings, "SEC_INTERVAL", 0)
    session = Session(lambda *args, **kwargs: Response(document))
    result = sec(session, recent(row("4", 1)))
    event = result["details"]["events"][0]
    assert result["status"] == "partial" and event["detail_reason"] == reason
    assert "transactions" not in event and "plan_10b5_1" not in event and "issuer_cik" not in event


def test_sec_checks_transaction_date_in_eastern_and_excludes_equity_swaps(monkeypatch):
    monkeypatch.setattr(filings, "SEC_INTERVAL", 0)
    session = Session(lambda *args, **kwargs: Response(form4(transaction(swap="1"))))
    result = sec(session, recent(row("4", 1, stamp="2026-12-29T01:00:00Z")),
                 now=datetime(2026, 12, 29, 2, tzinfo=timezone.utc))
    event = result["details"]["events"][0]
    assert event["transaction_classification"] == "equity_swap_transaction"
    assert event["plan_10b5_1"] is False
    session.respond = lambda *args, **kwargs: Response(form4(transaction(stamp="2026-12-29")))
    result = sec(session, recent(row("4", 1, stamp="2026-12-29T01:00:00Z")),
                 now=datetime(2026, 12, 29, 2, tzinfo=timezone.utc))
    assert result["reason"] == "sec_transaction_after_acceptance"


def test_sec_response_size_cap_budget_and_interruption_preserve_metadata(monkeypatch):
    monkeypatch.setattr(filings, "SEC_INTERVAL", 0)
    monkeypatch.setattr(filings, "SEC_XML_LIMIT", 1)
    monkeypatch.setattr(filings, "SEC_XML_BYTES", 10)
    session = Session(lambda *args, **kwargs: Response(b"x" * 11))
    data = recent(row("4", 1), row("4", 2), row("144", 3))
    result = sec(session, data)
    assert result["status"] == "partial" and len(session.calls) == 1
    by_id = {int(e["id"][-6:]): e for e in result["details"]["events"]}
    assert by_id[2]["detail_reason"] == "response_too_large"
    assert by_id[1]["detail_reason"] == "sec_xml_limit"
    assert by_id[3]["classification"] == "proposed_sale_notice"

    session = Session(lambda *args, **kwargs: pytest.fail("unexpected request"))
    result = sec(session, data, can_fetch=lambda: False)
    assert "fetch_interrupted" in result["details"]["issues"] and result["details"]["event_count"] == 3
    assert session.calls == []


def test_sec_keeps_other_filings_verified_after_issuer_mismatch(monkeypatch):
    monkeypatch.setattr(filings, "SEC_INTERVAL", 0)

    def respond(url, **kwargs):
        issuer = "0000000987" if "000000012326000007" in url else "0000000123"
        return Response(form4(transaction("S"), cik=issuer))

    session = Session(respond)
    data = recent(*(row("4", i) for i in range(1, 8)))
    result = sec(session, data, can_fetch=lambda: len(session.calls) < 6)
    assert result["status"] == "partial" and len(session.calls) == 6
    events = result["details"]["events"]
    assert events[0]["detail_reason"] == "sec_form4_issuer_mismatch" and "transactions" not in events[0]
    assert all(e["transaction_classification"] == "non_derivative_sale" for e in events[1:-1])
    assert events[-1]["detail_reason"] == "fetch_interrupted" and "transactions" not in events[-1]


def test_sec_invalid_timestamp_accession_and_conflicting_metadata_do_not_generate_events():
    session = Session(lambda *args, **kwargs: pytest.fail("unexpected request"))
    data = recent(row("4", 1, stamp="2026-12-28T16:00:00"), row("4", 2), row("144", 2), row("4", 3))
    data["accessionNumber"][-1] = "../wrong"
    result = sec(session, data)
    assert result["status"] == "partial"
    assert result["details"]["events"] == []
    assert result["details"]["issues"] == [
        "sec_conflicting_accession", "sec_invalid_acceptance", "sec_invalid_accession",
    ]
    assert sec(session, {"form": []})["status"] == "invalid"


def test_sec_does_not_follow_redirects_and_stops_on_access_denial(monkeypatch):
    monkeypatch.setattr(filings, "SEC_INTERVAL", 0)
    data = recent(row("4", 1))
    session = Session(lambda *args, **kwargs: Response(b"", status=302))
    assert sec(session, data)["reason"] == "http_error"
    assert len(session.calls) == 1

    session = Session(lambda *args, **kwargs: Response(b"", status=429))
    result = sec(session, recent(row("4", 1), row("4", 2)))
    assert result["reason"] == "http_denied"
    assert len(session.calls) == 1
    assert all(e["detail_reason"] == "http_denied" for e in result["details"]["events"])

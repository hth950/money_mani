"""Public annual financial comparisons must stand on their own dated evidence."""
from datetime import datetime

import pandas as pd
import pytest

from market_data import swing_valuation as valuation
from market_data.selection_shadow_sources import ShadowSources, _annual_sec_margin


def now():
    return datetime.fromisoformat("2026-12-24T13:40:00+00:00")


def _fact(amount, *, start="2025-01-01", currency="USD"):
    return {"units": {currency: [{"accn": "a1", "start": start, "end": "2025-12-31", "val": amount}]}}


def test_total_revenue_precedes_a_partial_contract_component():
    rows = {"NetIncomeLoss": _fact(20), "Revenues": _fact(200),
            "RevenueFromContractWithCustomerExcludingAssessedTax": _fact(125),
            "RevenueNotFromContractWithCustomer": _fact(75)}
    result = _annual_sec_margin({"us-gaap": rows}, "a1", "2025-12-31")
    assert result["value"] == .1 and result["period_start"] == "2025-01-01"
    assert result["line_items"][1] == "us-gaap:Revenues"
    del rows["Revenues"]
    assert _annual_sec_margin({"us-gaap": rows}, "a1", "2025-12-31") is None


@pytest.mark.parametrize("revenue", [
    _fact(200, start="2025-01-04"), _fact(200, currency="CAD"), _fact(-100), _fact(0),
])
def test_partial_fiscal_overlap_and_other_currency_cannot_form_a_margin(revenue):
    assert _annual_sec_margin({"us-gaap": {"NetIncomeLoss": _fact(20), "Revenues": revenue}},
                              "a1", "2025-12-31") is None


def test_conflicting_duplicate_amounts_and_mixed_taxonomies_are_unavailable():
    facts = {"us-gaap": {"NetIncomeLoss": _fact(20)}, "ifrs-full": {"Revenue": _fact(200)}}
    assert _annual_sec_margin(facts, "a1", "2025-12-31") is None
    facts["us-gaap"]["Revenues"] = _fact(200)
    facts["us-gaap"]["Revenues"]["units"]["USD"].append(_fact(210)["units"]["USD"][0])
    assert _annual_sec_margin(facts, "a1", "2025-12-31") is None


@pytest.fixture
def sources(monkeypatch):
    s = ShadowSources()
    s.sec_submissions["ABC"] = 10, {"form": ["10-K"], "accessionNumber": ["a1"],
                                  "acceptanceDateTime": ["2026-02-04T13:00:00Z"], "reportDate": ["2025-12-31"]}
    payload = {"cik": 10, "facts": {"us-gaap": {"NetIncomeLoss": _fact(20), "Revenues": _fact(200)}}}
    monkeypatch.setattr(s, "_sec_json", lambda *args: payload)
    yield s
    s.close()


def _quote(currency="USD", status="available"):
    return {"details": {"quote_checks": {"yfinance": {
        "status": status, "symbol": "ABC", "financial_currency": currency,
    }}}}


def _vendor(monkeypatch, prev="2024-12-31", end="2025-12-31", income=20, revenue=200):
    def tables(code, equity):
        assert code == "ABC"
        df = pd.DataFrame({
            pd.Timestamp(prev): {"NetIncome": 6, "TotalRevenue": 50, "NetIncomeIncludingNoncontrollingInterests": 9},
            pd.Timestamp(end): {"NetIncome": income, "TotalRevenue": revenue,
                                 "NetIncomeIncludingNoncontrollingInterests": 21},
        })
        return df, pd.DataFrame({pd.Timestamp(end): {"TotalEquityGrossMinorityInterest": 100}}) if equity else None
    monkeypatch.setattr(valuation, "_statements", tables)


def _compare(s, quote=None):
    return s.compare_financial("sec", "ABC", now(), {"metric": "profit_margin", "value": .59},
        annual_reference=lambda f: valuation.annual_reference("US", quote or _quote(), f, now))


def test_exact_annual_pair_does_not_mix_in_a_trailing_margin(monkeypatch, sources):
    _vendor(monkeypatch)
    result = _compare(sources)
    assert result["status"] == "comparable" and result["amounts_match"]
    assert result["difference"] == 0 and result["incumbent"]["value"] == .59
    assert result["annual_reference"]["value"] == .1
    _vendor(monkeypatch, income=30)
    changed = _compare(sources)
    assert changed["status"] == "comparable" and not changed["amounts_match"]
    assert changed["difference"] == pytest.approx(-.05)


def test_vendor_dates_currency_and_scope_are_checked_independently(monkeypatch, sources):
    _vendor(monkeypatch, end="2025-12-28")
    assert _compare(sources)["status"] == "basis_unverified"
    _vendor(monkeypatch, prev="2024-12-29")
    assert _compare(sources)["status"] == "basis_unverified"
    _vendor(monkeypatch)
    assert _compare(sources, _quote("EUR"))["status"] == "basis_unverified"
    assert _compare(sources, _quote(status="stale"))["status"] == "missing"
    partial = {"NetIncomeLoss": _fact(20), "RevenueFromContractWithCustomerExcludingAssessedTax": _fact(100)}
    monkeypatch.setattr(sources, "_sec_json", lambda *a: {"cik": 10, "facts": {"us-gaap": partial}})
    result = _compare(sources)
    assert result["reason"] == "revenue_scope_unverified" and result["difference"] is None


def test_korean_consolidated_scope_requires_matching_annual_accounts(monkeypatch, sources):
    _vendor(monkeypatch)
    filing = {"value": .21, "currency": "KRW", "numerator": 21, "denominator": 100,
              "period_end": "2025-12", "statement_scope": "CFS",
              "basis": "annual_profit_loss_over_year_end_equity"}
    monkeypatch.setattr(sources, "_dart_financial", lambda *a: (filing, None))

    def compare():
        return sources.compare_financial("dart", "ABC", now(), {"metric": "roe"},
            annual_reference=lambda f: valuation.annual_reference("KRX", _quote("KRW"), f, now))

    assert compare()["difference"] == 0
    filing["statement_scope"] = "OFS"
    assert compare()["status"] == "basis_unverified"


def test_failed_annual_lookup_keeps_the_original_filing(monkeypatch, sources):
    def failed(*args):
        raise TimeoutError

    monkeypatch.setattr(valuation, "_statements", failed)
    result = _compare(sources)
    assert result["status"] == "missing" and result["difference"] is None
    assert result["as_filed"]["accession"] == "a1" and result["annual_reference"]["status"] == "error"


def test_wrong_issuer_or_unzoned_acceptance_never_qualifies(monkeypatch, sources):
    monkeypatch.setattr(sources, "_sec_json", lambda *a: {"cik": "00099"})
    assert _compare(sources)["reason"] == "sec_issuer_mismatch"
    sources.sec_submissions["ABC"][1]["acceptanceDateTime"] = ["2026-01-02T10:00:00"]
    assert _compare(sources)["reason"] == "no_annual_filing_as_of_observation"


@pytest.fixture
def dart_annual(sources, monkeypatch):
    from market_data import selection_shadow_sources as provider

    monkeypatch.setattr(provider, "get_env", lambda _: "fixture")
    sources.dart_corps = {"000001": "00000001"}
    original = {"corp_code": "00000001", "stock_code": "000001", "report_nm": "사업보고서 (2025.12)",
                "rcept_no": "20260316000111", "rcept_dt": "20260316", "rm": "정연"}
    latest = {**original, "report_nm": "[첨부정정]사업보고서 (2025.12)",
              "rcept_no": "20260319000222", "rcept_dt": "20260319", "rm": "연"}
    filings = {"status": "000", "page_no": 1, "total_page": 1, "total_count": 2, "list": [latest, original]}
    common = {"rcept_no": original["rcept_no"], "corp_code": "00000001", "bsns_year": "2025",
              "reprt_code": "11011", "currency": "KRW"}
    accounts = {"status": "000", "list": [
        {**common, "sj_div": "BS", "account_id": "ifrs-full_Equity", "thstrm_amount": "100"},
        {**common, "sj_div": "CIS", "account_id": "ifrs-full_ProfitLoss", "thstrm_amount": "21"},
    ]}

    class Response:
        def __init__(self, data):
            self.json = lambda: data

        def raise_for_status(self):
            pass

    def get(url, *, params, timeout):
        if url == provider.DART_SEARCH:
            assert params.get("last_reprt_at", "N") == "N"
            return Response(filings)
        assert url == provider.DART_ACCOUNTS and params["bsns_year"] == "2025"
        return Response(accounts if params["fs_div"] == "CFS" else {"status": "013"})

    monkeypatch.setattr(sources.http, "get", get)
    return filings, accounts, lambda: sources._dart_financial("000001", now())


@pytest.mark.parametrize("same_day", [False, True])
def test_dart_attachment_keeps_statement_receipt_and_correction_separate(dart_annual, same_day):
    filings, _, fetch = dart_annual
    latest, original = filings["list"]
    if same_day:
        latest.update(rcept_no="20260316000222", rcept_dt="20260316")
    filings["list"].reverse()
    report, reason = fetch()
    assert reason is None and report["value"] == .21 and report["statement_scope"] == "CFS"
    assert report["accession"] == original["rcept_no"] and report["receipt_date"] == "2026-03-16"
    assert report["attachment_correction"] == {
        "accession": latest["rcept_no"], "receipt_date": "2026-03-16" if same_day else "2026-03-19"}


def test_dart_matching_latest_receipt_still_takes_precedence(dart_annual):
    filings, accounts, fetch = dart_annual
    for row in accounts["list"]:
        row["rcept_no"] = filings["list"][0]["rcept_no"]
    report, reason = fetch()
    assert reason is None and report["accession"] == "20260319000222"
    assert "attachment_correction" not in report


@pytest.mark.parametrize("which,field,value", [
    ("latest", "report_nm", "[기재정정]사업보고서 (2025.12)"),
    ("latest", "report_nm", "[첨부추가]사업보고서 (2025.12)"),
    ("latest", "rm", "정연"), ("original", "rm", "철연"),
    ("original", "rcept_dt", "20260310"), ("original", "stock_code", "999999"),
    ("original", "report_nm", "사업보고서 (2024.12)"),
    ("original", "corp_code", "99999999"), ("original", "rm", "연"),
    ("filings", "total_page", 2), ("filings", "total_count", 3),
    ("filings", "status", "020"), ("accounts", "status", "020"),
    ("income", "rcept_no", "20260316000999"), ("income", "corp_code", "99999999"),
    ("income", "bsns_year", "2024"), ("income", "reprt_code", "11012"),
    ("income", "sj_div", "SCE"), ("income", "sj_div", "BS"),
])
def test_dart_cannot_infer_original_from_uncertain_history(dart_annual, which, field, value):
    filings, accounts, fetch = dart_annual
    latest, original = filings["list"]
    target = {"filings": filings, "accounts": accounts, "latest": latest, "original": original,
              "income": accounts["list"][1]}[which]
    target[field] = value
    assert fetch()[0] is None


def test_dart_intervening_correction_blocks_original(dart_annual):
    filings, _, fetch = dart_annual
    filings["list"].append({**filings["list"][1], "report_nm": "[기재정정]사업보고서 (2025.12)",
                            "rcept_no": "20260317000999", "rcept_dt": "20260317"})
    filings["total_count"] = 3
    assert fetch()[0] is None


def test_dart_attachment_rejects_conflicting_statement_amounts(dart_annual):
    _, accounts, fetch = dart_annual
    accounts["list"].append({**accounts["list"][1], "sj_div": "IS", "thstrm_amount": "22"})
    assert fetch()[0] is None

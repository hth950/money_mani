"""A month-end vendor label is explained only by a complete, unamended 52/53-week 10-K."""
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from market_data import swing_valuation as valuation
from market_data.fiscal_weeks import month_end_labels, reconcile
from market_data.selection_shadow_sources import ShadowSources

NOW = datetime.fromisoformat("2026-12-24T13:40:00+00:00")
REVENUE = "RevenueFromContractWithCustomerExcludingAssessedTax"
# Public 10-K figures: preceding start, start, end, vendor labels, amounts, weeks, close offsets.
CASES = {
    "AAPL": ("2024-09-29", "2025-09-28", "2026-09-26", "2025-09-30", "2026-09-30",
             132175000000, 478834000000, 52, [-3, -4], ["last_weekday_of_month"]),
    "MRVL": ("2024-02-04", "2025-02-02", "2026-01-31", "2025-01-31", "2026-01-31",
             2670100000, 8194600000, 52, [1, 0], ["weekday_nearest_month_end"]),
    "MU": ("2024-08-30", "2025-08-29", "2026-09-03", "2025-08-31", "2026-08-31",
           84969000000, 133188000000, 53, [-3, 3], ["weekday_nearest_month_end"]),
}


def _fact(start, end, amount, **changes):
    return {"start": start, "end": end, "val": amount, "accn": "a1", "form": "10-K", "fp": "FY",
            "filed": "2026-11-03", **changes}


class Case:
    def __init__(self, ticker, monkeypatch):
        prior, start, end, before, after, income, revenue, *_ = CASES[ticker]
        self.ticker = ticker
        closed = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
        self.income = [_fact(prior, closed, 7), _fact(start, end, income)]
        self.revenue = [_fact(prior, closed, 70), _fact(start, end, revenue)]
        self.facts = {"us-gaap": {"NetIncomeLoss": {"units": {"USD": self.income}},
                                  REVENUE: {"units": {"USD": self.revenue}}}}
        self.recent = {"form": ["10-K"], "acceptanceDateTime": ["2026-11-03T21:01:00Z"],
                       "accessionNumber": ["a1"], "reportDate": [end]}
        self.vendor = {"prev": before, "end": after, "income": income, "revenue": revenue}
        self.quote = {"status": "available", "symbol": ticker, "financial_currency": "USD"}
        self.reference = {}
        self.metric = "profit_margin"
        self.cik = 10
        self.sources = ShadowSources()
        monkeypatch.setattr(self.sources, "_sec_json", lambda *a: {"cik": self.cik, "facts": self.facts})
        monkeypatch.setattr(valuation, "_statements", self.statements)

    def statements(self, code, equity):
        v = self.vendor
        return pd.DataFrame({
            pd.Timestamp(v["prev"]): {"NetIncome": 7, "TotalRevenue": 70},
            pd.Timestamp(v["end"]): {"NetIncome": v["income"], "TotalRevenue": v["revenue"]},
        }), None

    def amend(self, **row):
        added = {"form": "10-K/A", "acceptanceDateTime": "2026-12-01T21:00:00Z", "accessionNumber": "a2",
                 "reportDate": self.recent["reportDate"][0], **row}
        for key, value in added.items():
            self.recent[key].append(value)

    def run(self):
        self.sources.sec_submissions[self.ticker] = 10, self.recent
        quote = {"details": {"quote_checks": {"yfinance": self.quote}}}
        return self.sources.compare_financial(
            "sec", self.ticker, NOW, {"metric": self.metric, "value": .59},
            annual_reference=lambda f: {**valuation.annual_reference("US", quote, f, lambda: NOW), **self.reference})


@pytest.fixture
def case(monkeypatch):
    made = []

    def make(ticker="AAPL"):
        made.append(Case(ticker, monkeypatch))
        return made[-1]
    yield make
    for item in made:
        item.sources.close()


@pytest.mark.parametrize("ticker", CASES)
def test_month_end_labels_are_a_diagnostic_with_original_evidence(case, ticker):
    prior, start, end, before, after, income, revenue, weeks, offsets, conventions = CASES[ticker]
    result = case(ticker).run()
    assert result["status"] == "period_label_match" and result["reason"] == "vendor_month_end_labels"
    # These two fields feed the comparison totals and must stay empty.
    assert result["difference"] is None and "amounts_match" not in result
    filed, vendor, proof = result["as_filed"], result["annual_reference"], result["period_reconciliation"]
    assert (filed["period_start"], filed["period_end"]) == (start, end)
    assert vendor["period_end"] == after
    assert date.fromisoformat(vendor["period_start"]) == date.fromisoformat(before) + timedelta(days=1)
    for source in (filed, vendor):
        assert (source["numerator"], source["denominator"]) == (income, revenue)
    assert proof["fiscal_weeks"] == weeks and proof["conventions"] == conventions
    assert [b["offset_days"] for b in proof["boundaries"]] == offsets
    assert proof["preceding_period"][0] == prior and proof["issuer_cik"] == 10


def test_exact_vendor_dates_stay_comparable_without_extra_evidence(case):
    c = case()
    c.vendor.update(prev="2025-09-27", end="2026-09-26")
    result = c.run()
    assert result["status"] == "comparable" and result["amounts_match"] and result["difference"] == 0
    assert "period_reconciliation" not in result


@pytest.mark.parametrize("start,end,expected", [
    ("2023-10-01", "2024-09-28", ("2023-09-30", "2024-09-30")),
    ("2023-02-26", "2024-03-02", ("2023-02-28", "2024-02-29")),  # Leap February, 53 weeks.
    ("2024-12-29", "2026-01-03", ("2024-12-31", "2025-12-31")),  # Close falls in the next year.
    ("2025-09-28", "2026-09-27", None),  # 365 days.
    ("2025-09-28", "2026-09-19", None),  # 51 weeks.
    ("2025-09-28", "2026-10-10", None),  # 54 weeks.
    ("2025-09-14", "2026-09-12", None),  # Mid-month close.
    ("2025-10-05", "2026-10-03", None),  # Preceding close is four days late.
    ("2025-08-25", "2026-08-23", None),  # Closes seven and eight days early.
    ("2025-08-27", "2026-09-01", None),  # Five days early, then late: no single rule.
])
def test_both_closes_need_one_fiscal_week_rule(start, end, expected):
    labels = month_end_labels(date.fromisoformat(start), date.fromisoformat(end))
    assert (labels and tuple(d.isoformat() for d in labels[:2])) == expected


@pytest.mark.parametrize("prev,end", [
    ("2025-09-30", "2026-09-29"), ("2025-09-29", "2026-09-30"), ("2025-09-30", "2026-09-26"),
    ("2025-10-31", "2026-10-31"), ("2025-08-31", "2026-08-31"), ("2024-09-30", "2025-09-30"),
    ("2025-10-31", "2026-09-30"), ("2025-09-30", "2026-06-30"),
])
def test_vendor_labels_must_be_the_exact_implied_month_ends(case, prev, end):
    c = case()
    c.vendor.update(prev=prev, end=end)
    result = c.run()
    assert result["status"] != "period_label_match" and result["difference"] is None


def _set(target, **changes):
    return lambda c: getattr(c, target).update(changes)


def _facts(rows, index, **changes):
    return lambda c: getattr(c, rows)[index].update(changes)


def _add(rows, **changes):
    return lambda c: getattr(c, rows).append({**getattr(c, rows)[1], **changes})


def _calendar_predecessor(c):
    for rows in (c.income, c.revenue):
        rows[0]["start"] = "2024-10-01"


def _ifrs(c):
    c.facts = {"ifrs-full": {"ProfitLossAttributableToOwnersOfParent": {"units": {"USD": c.income}},
                             "Revenue": {"units": {"USD": c.revenue}}}}


def _submission(key, value):
    return lambda c: c.recent.update({key: [value]})


REJECTED = {
    "income_one_dollar_off": _set("vendor", income=132175000001),
    "revenue_one_dollar_off": _set("vendor", revenue=478833999999),
    "other_currency": _set("quote", financial_currency="EUR"),
    "other_symbol": _set("quote", symbol="AAPB"),
    "trailing_interval": _set("reference", fiscal_interval="trailing"),
    "undocumented_vendor_start": _set("reference", start_basis="assumed"),
    "same_origin": _set("reference", source="sec"),
    "other_vendor_scope": _set("reference", line_items=["NetIncomeIncludingNoncontrollingInterests", "TotalRevenue"]),
    "other_basis": _set("reference", basis="ttm_profit_over_revenue"),
    "ratio_disagrees": _set("reference", value=.59),
    "vendor_read_before_acceptance": _set("reference", requested_at="2026-11-03T20:00:00+00:00"),
    "unzoned_vendor_time": _set("reference", observed_at="2026-12-24T13:40:00"),
    "other_metric": lambda c: setattr(c, "metric", "roe"),
    "wrong_issuer": lambda c: setattr(c, "cik", 99),
    "amended": lambda c: c.amend(),
    "amendment_without_period": lambda c: c.amend(reportDate=""),
    "amendment_with_unknown_time": lambda c: c.amend(acceptanceDateTime="2026-12-01T21:00:00"),
    "second_annual_report": lambda c: c.amend(form="10-K", acceptanceDateTime="2026-11-02T21:00:00Z"),
    "transition_report": lambda c: c.amend(form="10-KT"),
    "repeated_accession": lambda c: c.amend(form="10-K", accessionNumber="a1",
                                            acceptanceDateTime="2026-11-03T21:01:00Z"),
    "uneven_submission_columns": lambda c: c.recent["form"].append("8-K"),
    "foreign_annual_form": _submission("form", "20-F"),
    "only_an_amendment": _submission("form", "10-K/A"),
    "no_preceding_year": lambda c: c.income.pop(0),
    "no_preceding_revenue": lambda c: c.revenue.pop(0),
    "preceding_calendar_year": _calendar_predecessor,
    "preceding_starts_disagree": _facts("income", 0, start="2024-09-22"),
    "ifrs_accounts": _ifrs,
    "accepted_before_year_end": _submission("acceptanceDateTime", "2026-09-20T21:00:00Z"),
    "unavailable_vendor_table": _set("reference", status="stale"),
    "later_annual_interval": _add("income", start="2025-12-28", end="2026-12-26"),
    "preceding_gap": _facts("income", 0, end="2025-09-20"),
    "preceding_stub": _facts("income", 0, start="2025-03-30"),
    "preceding_from_other_filing": _facts("income", 0, accn="a0"),
    "quarterly_fact": _facts("income", 1, fp="Q4"),
    "fact_from_other_form": _facts("revenue", 1, form="8-K"),
    "restated_elsewhere": _add("income", accn="a9", form="8-K", val=1),
    "other_start_elsewhere": _add("revenue", accn="a9", form="10-Q", start="2025-10-01"),
    "second_start_in_filing": _add("income", start="2025-10-01"),
    "overlapping_annual_interval": _add("income", start="2025-06-29", end="2026-06-27"),
}


@pytest.mark.parametrize("issue", REJECTED)
def test_incomplete_or_conflicting_evidence_is_never_reconciled(case, issue):
    c = case()
    REJECTED[issue](c)
    result = c.run()
    assert result["status"] in ("basis_unverified", "missing")
    assert result["difference"] is None and "period_reconciliation" not in result


@pytest.mark.parametrize("harmless", [
    lambda c: c.amend(acceptanceDateTime="2026-12-25T21:00:00Z"),  # Not public yet.
    lambda c: c.amend(reportDate="2025-09-27"),
    lambda c: c.amend(form="10-K", reportDate="", acceptanceDateTime="1999-12-01T21:00:00Z"),
    lambda c: c.amend(form="10-Q"),
    _add("income", accn="a9", form="DEF 14A", fp=None, val=132200000000),  # Rounded proxy figure.
    _add("income", accn="a9", form="8-K", val=1, filed="2026-12-28"),
    _add("income", accn="a9", form="8-K"),
])
def test_unrelated_or_later_filings_do_not_hide_a_verified_year(case, harmless):
    c = case()
    harmless(c)
    assert c.run()["status"] == "period_label_match"


def test_profit_loss_must_pair_with_the_consolidated_vendor_line(case, monkeypatch):
    c = case()
    c.facts["us-gaap"]["ProfitLoss"] = c.facts["us-gaap"].pop("NetIncomeLoss")
    assert c.run()["status"] == "missing"
    table, _ = c.statements("AAPL", False)
    table.loc["NetIncomeIncludingNoncontrollingInterests"] = table.loc["NetIncome"]
    monkeypatch.setattr(valuation, "_statements", lambda *a: (table, None))
    assert c.run()["status"] == "period_label_match"


def test_undated_trailing_margin_and_stale_evidence_are_not_used(case):
    c = case()
    assert c.run()["status"] == "period_label_match"
    result = c.sources.compare_financial("sec", "AAPL", NOW, {"metric": "profit_margin", "value": .59})
    assert result["status"] == "basis_unverified" and "period_reconciliation" not in result
    fresh = c.run()
    proof = c.sources.sec_fiscal_weeks["AAPL"]
    assert reconcile("AAPL", fresh["as_filed"], fresh["annual_reference"], proof)
    assert reconcile("AAPL", fresh["as_filed"], fresh["annual_reference"], {**proof, "accession": "a0"}) is None
    c.amend()
    assert c.run()["status"] == "basis_unverified"
    assert c.sources.sec_fiscal_weeks["AAPL"] is None

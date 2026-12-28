"""Explain month-end vendor labels on a 52/53-week SEC fiscal year. Diagnostic only."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta

METHOD = "sec_fiscal_weeks_to_month_end_v1"
DAY = timedelta(days=1)
# Both boundaries must follow one filer rule. Each window spans exactly seven
# days, so a weekday has one possible close per month. This is not a tolerance.
CONVENTIONS = {"last_weekday_of_month": (-6, 0), "weekday_nearest_month_end": (-3, 3)}
VENDOR_INCOME = {"NetIncomeLoss": "NetIncome", "ProfitLoss": "NetIncomeIncludingNoncontrollingInterests"}
ANNUAL_FORMS = {f"{form}{suffix}" for form in ("10-K", "10-KT", "20-F", "40-F") for suffix in ("", "/A")}


def _weeks(start: date, end: date) -> int | None:
    weeks, extra = divmod((end - start).days + 1, 7)
    return weeks if not extra and weeks in (52, 53) else None


def _instant(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timezone required")
    return result


def month_end_labels(start: date, end: date) -> tuple[date, date, list[str]] | None:
    """Preceding and current month-end labels implied by the two actual fiscal closes."""
    if _weeks(start, end) is None:
        return None
    found = {}
    for name, (low, high) in CONVENTIONS.items():
        labels = []
        for close in (start - DAY, end):
            months = (close.replace(day=1) - DAY, close.replace(day=monthrange(close.year, close.month)[1]))
            labels += [m for m in months if low <= (close - m).days <= high]
        if len(labels) == 2 and (labels[0].year + 1, labels[0].month) == (labels[1].year, labels[1].month):
            found[name] = tuple(labels)
    if len(set(found.values())) != 1:
        return None
    return *next(iter(found.values())), sorted(found)


def _only_annual_filing(recent: dict, filing: dict, observed_at: datetime) -> bool:
    """No other annual report or amendment may describe this period as of the observation."""
    columns = [recent[key] for key in ("form", "acceptanceDateTime", "accessionNumber", "reportDate")]
    if len({len(column) for column in columns}) != 1:
        return False
    accepted, own = _instant(filing["available_at"]), 0
    for form, stamp, accession, period in zip(*columns):
        if accession == filing["accession"]:
            own += 1
            if form != "10-K" or period != filing["period_end"] or _instant(stamp) != accepted:
                return False
            continue
        if form not in ANNUAL_FORMS or (period and period != filing["period_end"]):
            continue
        try:
            at = _instant(stamp)
        except (AttributeError, TypeError, ValueError):
            return False
        # An undated report older than the 10-K cannot amend it.
        if at <= observed_at and (period or at >= accepted):
            return False
    return own == 1


def sec_evidence(facts: dict, recent: dict, cik: int, filing: dict, observed_at: datetime) -> dict | None:
    """Document the 52/53-week year and its predecessor from one unamended 10-K."""
    try:
        if filing["form"] != "10-K" or not _only_annual_filing(recent, filing, observed_at):
            return None
        start, end = (date.fromisoformat(filing[key]) for key in ("period_start", "period_end"))
        weeks, prior_end = _weeks(start, end), start - DAY
        if weeks is None:
            return None
        prior_starts = set()
        for item, amount in zip(filing["line_items"], (filing["numerator"], filing["denominator"])):
            taxonomy, tag = item.split(":")
            if taxonomy != "us-gaap":
                return None
            current, prior = set(), set()
            for fact in facts[taxonomy][tag]["units"][filing["currency"]]:
                own = fact["accn"] == filing["accession"]
                filed = fact.get("filed")
                if not own and filed and date.fromisoformat(filed) > observed_at.date():
                    continue
                first, last = date.fromisoformat(fact["start"]), date.fromisoformat(fact["end"])
                if not 330 <= (last - first).days <= 400:
                    continue
                if own:
                    if fact.get("form") != "10-K" or fact.get("fp") != "FY" or last > end or prior_end < last < end:
                        return None
                    if last == prior_end:
                        prior.add(first)
                # Proxy statements repeat rounded amounts; every other filing must agree.
                if last == end and (own or "14A" not in (fact.get("form") or "")):
                    current.add((first, float(fact["val"])))
            if current != {(start, amount)} or len(prior) != 1:
                return None
            prior_starts |= prior
        if len(prior_starts) != 1:
            return None
        prior_start, = prior_starts
        if _weeks(prior_start, prior_end) is None:
            return None
        return {"issuer_cik": cik, "accession": filing["accession"], "fiscal_weeks": weeks,
                "preceding_period": [prior_start.isoformat(), prior_end.isoformat()]}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def reconcile(ticker: str, filing: dict, reference: dict, evidence: dict | None) -> dict | None:
    """Accept only a complete vendor annual pair that differs solely in its date labels."""
    try:
        income, revenue = filing["line_items"]
        if (
            not evidence or evidence["accession"] != filing["accession"]
            or reference["status"] != "available" or reference["source"] != "yfinance_annual"
            or reference["symbol"] != ticker.replace(".", "-")
            or reference["fiscal_interval"] != "annual"
            or reference["start_basis"] != "day_after_preceding_annual_end"
            or reference["basis"] != filing["basis"] or reference["currency"] != filing["currency"]
            or reference["line_items"] != [VENDOR_INCOME[income.split(":")[-1]], "TotalRevenue"]
            or any(type(reference[key]) not in (int, float) or reference[key] != filing[key]
                   for key in ("numerator", "denominator", "value"))
        ):
            return None
        start, end = (date.fromisoformat(filing[key]) for key in ("period_start", "period_end"))
        accepted, requested, observed = map(_instant, (
            filing["available_at"], reference["requested_at"], reference["observed_at"]))
        if not accepted <= requested <= observed or end >= accepted.date():
            return None
        labels = month_end_labels(start, end)
        if labels is None:
            return None
        before, after, conventions = labels
        if [reference["period_start"], reference["period_end"]] != [(before + DAY).isoformat(), after.isoformat()]:
            return None
        return {
            "method": METHOD, **evidence, "conventions": conventions, "amounts_identical": True,
            "boundaries": [
                {"sec_close": close.isoformat(), "vendor_label": label.isoformat(), "offset_days": (close - label).days}
                for close, label in ((start - DAY, before), (end, after))
            ],
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return None

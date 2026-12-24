"""Fixture-only tests for SEC security group disambiguation and dated replay."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from market_data import swing_security as sec
from market_data.swing_universe import _stock_stats

NOW = datetime(2026, 12, 24, 13, 30, tzinfo=timezone.utc)
CIK = "0000123456"
ACCEPTED = "2026-11-09T11:00:10Z"
LISTING = {"ticker": "AAA", "board": "NYSE", "instrument_id": "US:AAA", "issuer_id": "123456",
           "kind": "unclassified", "source": "nasdaqtrader"}


def group(title="Common Stock", t="AAA", market="NYSE"):
    return list(zip(sec.LABELS, [title, t, market]))


def cover(rows):
    return ('<table class="report">' +
            ''.join(f"<tr><td>{k}</td><td>{v}</td><td>&#160;</td></tr>" for k, v in rows)
            + '</table>').encode()


def disclosure():
    return dict(cik=CIK, tickers=["AAA", "AAA-B"], exchanges=["NYSE", "NYSE"],
                filings={"recent": {
                    "form": ["8-K", "10-Q"], "acceptanceDateTime": [ACCEPTED, ACCEPTED],
                    "accessionNumber": ["0000123456-26-000003", "0000123456-26-000002"],
                }})


def source(monkeypatch, filing, group_rows, *, cik=CIK, form="10-Q", extra=()):
    requests = []
    def request(url, headers):
        requests.append(url)
        assert headers == {"User-Agent": "demo@example.invalid"}
        if "submissions/" in url:
            return SimpleNamespace(json=lambda: filing)
        assert url == "https://www.sec.gov/Archives/edgar/data/123456/000012345626000002/R1.htm"
        fields = [("Document Type", form), ("Entity Central Index Key", cik)]
        return SimpleNamespace(content=cover(fields + group("Preferred Stock", "AAA-B") + group_rows + list(extra)))
    monkeypatch.setattr(sec, "get", request)
    monkeypatch.setattr(sec, "get_env", lambda k: "demo@example.invalid")
    monkeypatch.setattr(sec, "utc_now", lambda: NOW)
    return requests


@pytest.mark.parametrize("title", ["Common Shares (Par Value $1.00 Per Share)",
                                    "Class A Common Stock, par value $0.0001 per share",
                                    "Class A Subordinate Voting Shares", "Ordinary Shares"])
def test_matching_group_with_multiple_share_classes_and_dated_replay(monkeypatch, title):
    calls = source(monkeypatch, disclosure(), group(title))
    item = sec.resolve(LISTING, None, NOW, fetch=True)
    assert item["kind"] == "common" and item["instrument_id"] == LISTING["instrument_id"]
    assert LISTING["kind"] == "unclassified"
    proof = item["security_proof"]
    assert proof["title"] == title and proof["provider"] == "sec" and proof["form"] == "10-Q"
    assert sec.resolve(LISTING, proof, NOW+timedelta(days=2)) == item
    assert sec.resolve(LISTING, proof, NOW-timedelta(seconds=1)) == LISTING
    for replacement in ({"instrument_id": "other"}, {"issuer_id": "15"}, {"board": "NASDAQ"},
                        {"history_from": "2026-12-01"}, {"ticker": "OLD"}):
        alt = {**LISTING, **replacement}
        assert sec.resolve(alt, proof, NOW)["kind"] == "unclassified"
    assert len(calls) == 2


@pytest.mark.parametrize("defect", ["exchange", "foreign", "issuer", "form", "title", "two_groups",
                                     "registry", "adr", "preferred", "withdrawn", "security_order",
                                     "cik", "expired", "after_cutoff", "missing_zone", "bad_accession"])
def test_no_upgrade_when_issuer_type_venue_or_time_unproven(monkeypatch, defect):
    filing, fields, kw = disclosure(), group(), {}
    recent = filing["filings"]["recent"]
    if defect == "cik":
        filing["cik"] = "0000999999"
    elif defect == "foreign":
        filing["exchanges"][0] = "Nasdaq"
    elif defect == "issuer":
        kw["cik"] = "0000999999"
    elif defect == "form":
        kw["form"] = "10-K"
    elif defect == "withdrawn":
        filing["tickers"][0] = "OLD"
    elif defect == "exchange":
        fields = group(market="NASDAQ")
    elif defect == "title":
        fields = group("Notes due 2040")
    elif defect == "adr":
        fields = group("American Depositary Shares representing Common Stock")
    elif defect == "registry":
        fields = group("New York Registry Shares")
    elif defect == "preferred":
        fields = group("Preferred Shares convertible to Common Stock")
    elif defect == "two_groups":
        kw["extra"] = group("Preferred")
    elif defect == "security_order":
        fields.insert(1, ("Title of 12(g) Security", "Preferred Stock"))
    elif defect == "bad_accession":
        recent["accessionNumber"][1] = "../unexpected"
    else:
        recent["acceptanceDateTime"][1] = {
            "after_cutoff": "2026-12-24T13:30:01Z", "expired": "2011-12-01T01:00:00Z",
            "missing_zone": "2026-01-01T00:00:00",
        }[defect]
    source(monkeypatch, filing, fields, **kw)
    row = sec.resolve(LISTING, None, NOW, fetch=True)
    assert row["kind"] == "unclassified"
    assert _stock_stats(row, pd.DataFrame(), ["2026-12-23"], "US")["reason"] == "security_type_unverified"


def test_live_only_no_calls_after_deadline_or_for_ineligible_listings(monkeypatch):
    calls = source(monkeypatch, disclosure(), group())
    for kind in ("etf", "depositary_receipt", "spac", "other", "preferred", "common"):
        item = {**LISTING, "kind": kind}
        assert sec.resolve(item, None, NOW, fetch=True) == item
    assert sec.resolve(LISTING, None, NOW) == LISTING
    assert sec.resolve(LISTING, None, NOW-timedelta(seconds=1), fetch=True) == LISTING
    assert not calls
    times = iter([NOW, NOW+timedelta(seconds=6)])
    monkeypatch.setattr(sec, "utc_now", lambda: next(times))
    assert sec.resolve(LISTING, None, NOW+timedelta(seconds=5), fetch=True) == LISTING


def test_no_cross_instrument_fallback_after_a_provider_error(monkeypatch):
    source(monkeypatch, disclosure(), group())
    def timeout(*a, **kw):
        raise sec.requests.Timeout()
    monkeypatch.setattr(sec, "get", timeout)
    record = sec.resolve(LISTING, None, NOW, fetch=True)
    assert record["kind"] == "unclassified" and record["security_proof"]["status"] == "unverified"

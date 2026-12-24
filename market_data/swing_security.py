"""Corroborate an ambiguous US security with the SEC cover of a current periodic filing."""
from __future__ import annotations

from datetime import datetime, timedelta
import re

from bs4 import BeautifulSoup
import requests

from market_data.swing_master import get, stamp, symbol, utc_now
from utils.config_loader import get_env

VERSION = "sec_cover_12b_v1"
FORMS = {"10-Q", "10-K", "20-F", "40-F"}
MAX_AGE = timedelta(days=400)
TITLE = re.compile(
    r"(?:Class [A-Z0-9-]+ )?(?:Common (?:Stock|Shares?)|Ordinary Shares?|Subordinate Voting Shares?)"
    r"(?:[ ,(]+(?:par value|no par value)\b[^;]*)?", re.I,
)
INCOMPATIBLE = re.compile(r"\b(?:preferred|preference|depositary|depository|ADR|ADS|units?|rights?|"
                          r"warrants?|notes?|debentures?|bonds?|SPAC|ETF|ETN)\b", re.I)
LABELS = ("Title of 12(b) Security", "Trading Symbol", "Security Exchange Name")


def _equity(title):
    return bool(isinstance(title, str) and TITLE.fullmatch(title) and not INCOMPATIBLE.search(title))


def _cover(raw, cik, form, ticker, board):
    """Read adjacent cells from one security group, never a company-wide text match."""
    reports = BeautifulSoup(raw, "html.parser").select("table.report")
    if len(reports) != 1:
        raise ValueError("ambiguous_cover")
    rows = []
    for tr in reports[0].find_all("tr"):
        cells = [" ".join(c.get_text(" ", strip=True).split()) for c in tr.find_all("td", recursive=False)]
        if len(cells) >= 2 and not any(cells[2:]):
            rows.append((cells[0], cells[1]))
        else:
            rows.append(("", ""))
    if ([v for k, v in rows if k == "Entity Central Index Key"] != [cik]
            or [v for k, v in rows if k == "Document Type"] != [form]):
        raise ValueError("filing_mismatch")
    hits = [i for i, (k, v) in enumerate(rows) if k == LABELS[1] and symbol("US", v) == ticker]
    if len(hits) != 1:
        raise ValueError("ambiguous_share_class")
    i = hits[0]
    group = rows[i-1:i+2]
    if tuple(k for k, v in group) != LABELS or group[-1][1].upper() != board:
        raise ValueError("security_group_mismatch")
    return group[0][1]


def _fetch(item, now):
    contact = get_env("SEC_USER_AGENT")
    if not contact or "@" not in contact:
        raise ValueError("sec_contact_missing")
    headers = {"User-Agent": contact}
    ticker, board, cik = item["ticker"], item["board"], str(item["issuer_id"]).zfill(10)
    data = get(f"https://data.sec.gov/submissions/CIK{cik}.json", headers=headers).json()
    pairs = list(zip(data["tickers"], data["exchanges"], strict=True))
    if data["cik"] != cik or [(b or "").upper() for t, b in pairs if symbol("US", t) == ticker] != [board]:
        raise ValueError("filing_listing_mismatch")
    recent = data["filings"]["recent"]
    filings = []
    for form, raw, accession in zip(recent["form"], recent["acceptanceDateTime"], recent["accessionNumber"], strict=True):
        if form not in FORMS:
            continue
        accepted = datetime.fromisoformat(raw)
        if accepted.tzinfo and now - MAX_AGE <= accepted <= now:
            filings.append((accepted, form, accession))
    if not filings:
        raise ValueError("no_recent_periodic_filing")
    accepted, form, accession = max(filings)
    if not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession):
        raise ValueError("invalid_accession")
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/R1.htm"
    raw = get(url, headers=headers).content
    title = _cover(raw, cik, form, ticker, board)
    return {"status": "verified" if _equity(title) else "unsupported_title",
            "form": form, "accession": accession, "accepted_at": stamp(accepted),
            "title": title, "url": url}


def resolve(item, cached, cutoff, *, fetch=False):
    """Only refine an unknown type. Negative evidence from the directory takes priority."""
    if (item.get("kind") != "unclassified" or item.get("halted")
            or item.get("board") not in ("NASDAQ", "NYSE") or not item.get("instrument_id")
            or not re.fullmatch(r"[0-9]{1,10}", str(item.get("issuer_id") or ""))):
        return item
    identity = {k: item[k] for k in ("instrument_id", "issuer_id", "ticker", "board")}
    proof = cached
    if not proof and fetch:
        started = utc_now()
        if started > cutoff:
            return item
        try:
            result = _fetch(item, started)
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            result = {"status": "unverified", "reason": type(exc).__name__}
        proof = {**identity, **result, "provider": "sec", "version": VERSION,
                 "requested_at": stamp(started), "observed_at": stamp(utc_now())}
    if not proof:
        return item
    # A weekly replay may only see the exact filing verified for that listing.
    try:
        observed = datetime.fromisoformat(proof["observed_at"])
        requested = datetime.fromisoformat(proof["requested_at"])
        if (proof.get("provider") != "sec" or proof.get("version") != VERSION
                or any(proof.get(k) != v for k, v in identity.items())
                or not requested <= observed <= cutoff):
            return item
        accepted = False
        if proof.get("status") == "verified":
            filed = datetime.fromisoformat(proof["accepted_at"])
            accepted = (proof.get("form") in FORMS and _equity(proof.get("title"))
                        and cutoff - MAX_AGE <= filed <= requested
                        and (item.get("history_from") or "") <= filed.date().isoformat())
    except (TypeError, ValueError, KeyError, AttributeError):
        return item
    return {**item, "kind": "common" if accepted else item["kind"], "security_proof": proof}

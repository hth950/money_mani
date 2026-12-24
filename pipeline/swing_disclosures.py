"""Point-in-time material filing evidence, independent of news direction."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import re

from market_data.calendar import KST, session_times
from market_data.selection_shadow_sources import SEC_FORMS, ShadowSources
from market_data.swing_universe import resolve_instrument
from pipeline import swing_inputs as inputs
from pipeline.swing_alerts import clean, send_once
from web.db.connection import get_db
from web.services import swing_store as store


def _filing(market, event, details, observed):
    number = str(event.get("id", ""))
    if market == "US":
        cik = str(details.get("cik", ""))
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", number) or not cik.isdigit():
            return None
        stamp = datetime.fromisoformat(event["accepted_at"])
        if not stamp.tzinfo or stamp > observed or event["form"] not in SEC_FORMS:
            return None
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{number.replace('-', '')}/{number}-index.htm"
        return number, store.iso(stamp), "timestamp", url, clean(event["form"] + " " + (event.get("items") or ""))
    if not re.fullmatch(r"\d{14}", number) or details.get("disclosure_type") != "B":
        return None
    day = datetime.strptime(event["receipt_date"], "%Y%m%d").date()
    if day > observed.astimezone(KST).date():
        return None
    url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={number}"
    return number, str(day), "date", url, clean(event.get("title") or "주요사항 보고서")


def record(market, ticker, identity, data):
    """Preserve first receipt. DART dates have no fabricated intraday timestamp."""
    if not identity or data.get("status") not in ("available", "partial"):
        return []
    observed = datetime.fromisoformat(data["observed_at"])
    details = data["details"]
    new = []
    with get_db() as db:
        for event in details.get("events", []):
            try:
                filing = _filing(market, event, details, observed)
            except (ValueError, KeyError, TypeError):
                continue
            if not filing:
                continue
            number, original, precision, url, description = filing
            inserted = db.execute("""INSERT OR IGNORE INTO swing_disclosures
                (market,ticker,instrument_id,provider,filing_id,first_seen_at,
                 original_at,precision,url,description) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (market, ticker, identity, data["provider"], number, store.iso(observed),
                 original, precision, url, description))
            if inserted.rowcount:
                new.append(filing)
    return new


def check(market, session, *, clock=inputs.utc_now, send=None):
    opening, closing = session_times(market, session)
    with get_db() as db:
        store.ensure_schema(db)
        run = store.latest_run(db, market, clock())
        tickers = set(inputs.watchlist(market))
        if run and run["session_date"] == session:
            tickers.update(row[0] for row in db.execute(
                "SELECT ticker FROM swing_members WHERE run_id=? AND eligible=1", (run["id"],)))
        tickers.update(row[0] for row in db.execute("""
            SELECT ticker FROM positions WHERE market=? AND status='open'
            UNION SELECT ticker FROM paper_positions WHERE market=? AND status='open'""",
            (market, market)))
        entities = {t: resolve_instrument(db, market, t, clock()) for t in tickers}
    source = ShadowSources()
    available = new_count = alerts = 0
    etfs = partial = 0
    issues = Counter()
    try:
        for ticker, item in sorted(entities.items()):
            # The company feed only covers SEC_FORMS. Fund filings require a
            # different identifier and form set. Retain the full monitored count.
            if market == "US" and item and item.get("kind") == "etf":
                etfs += 1
                continue
            if not item:
                issues["listing_unresolved"] += 1
                continue
            if clock() >= closing:
                issues["after_close"] += 1
                continue
            data = inputs.disclosure(source, market, ticker, clock, issuer_id=item.get("issuer_id"))
            if data.get("status") == "available":
                available += 1
            else:
                partial += data.get("status") == "partial"
                reason = (data.get("details") or {}).get("reason")
                issues[reason or data.get("status") or "missing"] += 1
            for number, when, precision, url, description in record(market, ticker, item["instrument_id"], data):
                new_count += 1
                now = clock()
                # A date-only filing can be described only as newly *seen* today.
                recent = (when == session if precision == "date" else
                          opening - timedelta(minutes=15) < datetime.fromisoformat(when) <= now)
                if not recent or not opening <= now < closing:
                    continue
                content = f"{market} · {clean(ticker)} 주요 공시 확인\n{description}\n{when} · {url}"
                if send_once(market, session, "filing:" + number, content, send=send, now=now) == "sent":
                    alerts += 1
    finally:
        source.close()
    applicable = len(tickers) - etfs
    return {"total": len(tickers), "applicable": applicable, "etf_excluded": etfs,
            "available": available, "partial": partial, "issues": dict(issues),
            "new": new_count, "sent": alerts,
            "status": ("not_applicable" if not applicable else "available" if available == applicable
                       else "partial" if available or partial else "missing")}

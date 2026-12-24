"""Point-in-time sector evidence for the two simulated books, independent of selection."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import logging
import math
import sqlite3

from market_data import swing_universe, swing_valuation
from market_data.calendar import completed_sessions
from web.db.connection import get_db
from web.services import swing_store as store

log = logging.getLogger(__name__)
VERSION = "venue_books_v1"


def held_rows(db, market, as_of):
    """Resolve each holding at the cutoff. Never infer a sector from a reused symbol."""
    from pipeline.swing_holdings import holding_instrument, open_rows

    rows = []
    for held in open_rows(db, market):
        try:
            item = holding_instrument(db, held, as_of)
        except (sqlite3.Error, KeyError, ValueError, TypeError):
            item = None
        rows.append({
            "ledger": held["ledger"], "market": market, "ticker": held["ticker"],
            "instrument_id": (item or {}).get("instrument_id"), "listing": item,
        })
    return rows


def _known_sector(value):
    if not isinstance(value, str) or value.strip().casefold() in {"", "unknown", "n/a", "미상", "none"}:
        return None
    return value.strip()


def _on_time(raw, cutoff):
    try:
        stamp = datetime.fromisoformat(raw)
        return bool(stamp.tzinfo and stamp <= cutoff)
    except (ValueError, TypeError):
        return False


def mapping(value):
    return value if isinstance(value, dict) else {}


def verified_fundamental(member, session, cutoff):
    """Reject stale, late and cross-listing inputs before using the optional axes."""
    fund = mapping(member.get("fundamental"))
    details = mapping(fund.get("details"))
    if (fund.get("provider") != "fundamentals" or fund.get("status") not in ("available", "partial")
            or not _on_time(fund.get("observed_at"), cutoff)
            or not member.get("instrument_id") or details.get("instrument_id") != member["instrument_id"]
            or not member.get("board") or member["board"] != details.get("board")
            or details.get("reference_session") != session or member.get("as_of_session") != session):
        return {}
    checks = mapping(details.get("quote_checks"))
    for provider in mapping(details.get("metric_sources")).values():
        quote = mapping(checks.get(provider)) if isinstance(provider, str) else {}
        if quote.get("status") not in ("available", "partial") or not _on_time(quote.get("observed_at"), cutoff):
            return {}
    return fund


def verified_sector(member, session, cutoff):
    """Only use the exchange-matched close of the same listed instrument."""
    fund = verified_fundamental(member, session, cutoff)
    checks = mapping(fund.get("details", {}).get("quote_checks"))
    quote = mapping(checks.get("yfinance"))
    if (quote.get("status") not in ("available", "missing")
            or not _on_time(quote.get("observed_at"), cutoff)):
        return None
    return _known_sector(quote.get("sector"))


def supplement(data, clock, deadline):
    """Fetch only a dated sector for held equities outside the candidate pool."""
    market = data["market"]
    with get_db() as db:
        holdings = held_rows(db, market, clock())
    if not holdings:
        return
    covered = {m["instrument_id"] for m in data["members"] if m["eligible"]}
    sessions = completed_sessions(market, clock(), 60)
    sectors = data.setdefault("holding_sectors", {})
    for position in holdings:
        if clock() >= deadline:
            break
        item = position["listing"]
        identity = position["instrument_id"]
        if not identity or identity in covered or identity in sectors:
            continue
        ticker, board = position["ticker"], item.get("board")
        record = sectors[identity] = {
            "status": "missing", "market": market, "ticker": ticker, "board": board,
            "reference_session": sessions[-1], "requested_at": store.iso(clock()),
        }
        if (item.get("kind") != "common" or item.get("halted")
                or board not in swing_valuation.EXCHANGES):
            record.update(status="not_applicable", observed_at=store.iso(clock()))
            continue
        try:
            history = swing_universe.fetch_history(market, ticker, sessions[0], sessions[-1], board=board)
            reason = swing_universe._quality(history, sessions)
            if reason or clock() >= deadline:
                record["reason"] = reason or "deadline"
                continue
            record["price_source"] = history.attrs.get("source")
            _, quote = swing_valuation._yahoo(
                market, ticker, board, sessions[-1], float(history.Close.iloc[-1]), clock,
            )
            record["quote"] = quote
            if quote["status"] in ("available", "missing") and _known_sector(quote.get("sector")):
                record["status"] = "available"
            else:
                record["reason"] = quote.get("reason") or "unknown_sector"
        except Exception as exc:
            record.update(status="error", reason=type(exc).__name__)
            log.warning("Holding sector unavailable for %s (%s)", ticker, type(exc).__name__)
        finally:
            record["observed_at"] = store.iso(clock())


def books(positions, members, data, market, session, cutoff):
    """Return one row per listed instrument in each book, keeping venues separate."""
    sectors = {m["instrument_id"]: verified_sector(m, session, cutoff)
               for m in members if m.get("eligible") and m.get("instrument_id")}
    result = defaultdict(dict)
    for p in positions:
        if p["market"] != market:
            continue
        identity = p.get("instrument_id")
        ticker = p["ticker"]
        sector = sectors.get(identity)
        record = mapping(mapping(data.get("holding_sectors")).get(identity))
        quote = mapping(record.get("quote"))
        if (identity and identity not in sectors and record.get("status") == "available"
                and record.get("market") == market and record.get("ticker") == ticker
                and record.get("board") == (p.get("listing") or {}).get("board")
                and record.get("reference_session") == session
                and _on_time(record.get("observed_at"), cutoff)
                and quote.get("status") in ("available", "missing")
                and _on_time(quote.get("observed_at"), cutoff)):
            sector = _known_sector(quote.get("sector"))
        result[p.get("ledger", "strategy")][identity or ticker] = {
            "market": market, "ticker": ticker, "sector": sector,
        }
    return {ledger: list(rows.values()) for ledger, rows in result.items()}


def assess_books(scorer, portfolios, **kwargs):
    """Use the higher risk for the board. Preserve each calculation for the owner."""
    result = {}
    for ledger, positions in (portfolios or {"empty": []}).items():
        assessment = scorer.assess(positions=positions, **kwargs)
        if not math.isfinite(assessment["risk_score"]) or not 0 <= assessment["risk_score"] <= 100:
            raise ValueError("invalid risk score")
        result[ledger] = assessment
    high = max(result.values(), key=lambda r: (bool(r.get("hard_block_reason")), r["risk_score"]))
    return {**high, "portfolios": {
        book: {"risk_score": entry["risk_score"], **entry["risk_breakdown"]["portfolio"]["inputs"]}
        for book, entry in result.items() if book != "empty"
    }}

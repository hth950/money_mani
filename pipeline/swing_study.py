"""Read-only pre-open observations. No model calls, broker orders or alert path."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
import logging

from market_data import swing_contracts, swing_estimates, swing_filing_events, swing_industry
from market_data import swing_krx_supplement as krx, swing_us_supplement as us
from market_data.calendar import completed_sessions, session_times
from market_data.swing_prices import kis_quote
from pipeline.swing_controls import paused
from scoring.swing_study import VERSION, same_listing
from utils.config_loader import get_env
from web.services.swing_store import dumps, iso

log = logging.getLogger(__name__)


def _error(reason):
    return {"status": "error", "reason": reason}


def _evidence(member, day):
    return {"version": VERSION, "session": day, "instrument": member["instrument_id"], "symbol": member["ticker"],
            "issuer": member.get("issuer_id"), "board": member.get("board"),
            "quote": member.get("quote_evidence_id"), "records": {}}


def _stamp(record, start, end):
    if not isinstance(record, dict) or record.get("status") not in (
        "available", "missing", "partial", "invalid", "error"
    ):
        record = _error("provider_shape")
    result = {**record, "requested_at": iso(start), "observed_at": iso(end)}
    try:
        dumps(result)
    except (ValueError, TypeError, OverflowError):
        return {**_error("provider_payload"), "requested_at": iso(start), "observed_at": iso(end)}
    return result


def collect(data, rows, sources, save, deadline, clock):
    """Append optional sources only after the ordinary preparation has been saved."""
    market, day = data["market"], data["session_date"]
    start = clock()
    if not rows or paused("supplement") or start >= deadline:
        return
    opening = session_times(market, day)[0]
    # Respect the original price recheck, turnover confirmation and news slots.
    confirming = market == "US" and bool(data.get("weekly_confirmation"))
    if confirming:
        # News runs separately. Revisit the entire confirmed universe but
        # fill only unattempted cells, before the independent freeze.
        rows = [r for r in data["members"] if r["eligible"]]
    deadline = min(deadline, start + timedelta(minutes=12),
                   opening - timedelta(minutes=17 if confirming else 31))
    if market == "US" and not confirming and not (data.get("weekly_turnover") or {}).get("confirmed"):
        deadline = min(deadline, opening - timedelta(minutes=46))
    if not opening - timedelta(hours=1) <= start < deadline:
        return
    prior = data.get("study", {})
    if (prior.get("version") != VERSION or prior.get("session") != day
            or prior.get("market") != market):
        prior = {}
    for member in rows:
        if not prior or not same_listing(member.get("study"), member, day):
            member["study"] = _evidence(member, day)
    shared = dict(prior.get("shared", {}))
    if (confirming and all(k in shared for k in ("tsmc", "exports", "curve"))
            and all({"finra", "sec", "eps"} <= r["study"]["records"].keys() for r in rows)):
        return
    counts = Counter(prior.get("attempts", {}))
    study = data["study"] = {
        "version": VERSION, "session": day, "market": market,
        "started_at": prior.get("started_at", iso(start)), "shared": shared,
        "attempts": counts,
    }
    dates = completed_sessions(market, start, 30)
    tickers = [row["ticker"] for row in rows]
    http = sources.http

    def ready():
        return clock() < deadline and not paused("supplement")

    def filings_ready():
        return ready() and not paused("filings")

    def sample(key, fn, members=None):
        """Time-stamp batches only when fully read. No upstream error body is retained."""
        requested = clock()
        if requested >= deadline or paused("supplement"):
            return False
        try:
            result = fn()
        except Exception as exc:
            log.warning("Supplement %s unavailable (%s)", key, type(exc).__name__)
            result = None
        end = clock()
        if not requested <= end <= deadline or paused("supplement"):
            return False
        counts[key] += 1
        if members is None:
            shared[key] = _stamp(result if result is not None else _error("source_error"), requested, end)
        else:
            for member in members:
                rec = result.get(member["ticker"]) if isinstance(result, dict) else None
                member["study"]["records"][key] = _stamp(rec or _error("source_error"), requested, end)
        return True

    # A later US turnover confirmation can reuse same-session market observations.
    if "curve" not in shared:
        curve_dates = completed_sessions("US", start, 20)
        sample("curve", lambda: us.cboe(curve_dates, http=http, can_fetch=ready))
    if market == "US":
        remaining = [r for r in rows if "finra" not in r["study"]["records"]]
        if remaining:
            sample("finra", lambda: us.finra([r["ticker"] for r in remaining], clock(),
                                             http=http, can_fetch=ready), remaining)
    elif filings_ready():
        sample("dart", lambda: swing_filing_events.dart_events(
            tickers, clock(), http=http, key=get_env("DART_API_KEY"), can_fetch=filings_ready), rows)
    if market == "KRX" and filings_ready():
        _contracts(rows, http, counts, filings_ready, clock)
    save()
    for key, fetch in (
        ("tsmc", lambda: swing_industry.tsmc(clock(), http=http)),
        ("exports", lambda: swing_industry.customs(clock(), http=http, can_fetch=ready)),
    ):
        if key not in shared:
            sample(key, fetch)
    save()
    if market == "KRX":
        _krx(rows, dates, day, sources.kis is not None, sample, ready, save)
    else:
        _sec(rows, sources, sample, filings_ready, save, clock, confirming)
    _eps([r for r in rows if "eps" not in r["study"]["records"]], sample, ready, save)
    study["finished_at"] = iso(clock())
    save()


def _contracts(rows, http, counts, filings_ready, clock):
    key = get_env("DART_API_KEY")
    if not key:
        return
    failures = 0
    for member in rows:
        filing = member["study"]["records"].get("dart", {})
        for event in filing.get("details", {}).get("events", []):
            if not swing_contracts.relevant(event):
                continue
            if not filings_ready() or counts["contracts"] >= swing_contracts.MAX_DOCUMENTS:
                return
            started = clock()
            try:
                result = swing_contracts.contract(event, http=http, key=key, can_fetch=filings_ready)
            except Exception:
                result = _error("source_error")
            end = clock()
            if not filings_ready() or end < started:
                return
            counts["contracts"] += 1
            event["contract"] = _stamp(result, started, end)
            failures = failures + 1 if result["status"] == "error" else 0
            if failures >= 3 or result.get("reason") in swing_filing_events.DART_STOP_REASONS:
                return


def _krx(rows, dates, day, configured, sample, ready, save):
    if not configured:
        for member in rows:
            for kind in krx.KINDS:
                member["study"]["records"][kind] = {"status": "missing", "reason": "missing_credentials"}
        return
    for kind in krx.KINDS:
        errors = 0
        for i, member in enumerate(rows, 1):
            if not ready():
                return
            ticker = member["ticker"]

            def one():
                record = krx.fetch(kind, ticker, dates, day, quote=kis_quote)
                if kind == "opinions":
                    swing_estimates.target_changes(record)
                return {ticker: record}

            if not sample(kind, one, [member]):
                return
            errors = errors + 1 if member["study"]["records"][kind]["status"] == "error" else 0
            if errors >= 3:
                break
            if i == 16 and i < len(rows):
                save()
        save()


def _sec(rows, sources, sample, filings_ready, save, clock, confirming):
    # EDGAR includes both reporting owners and issuers. The XML reader must
    # still verify the issuer. Share downloads between classes of the same issuer.
    agent = get_env("SEC_USER_AGENT").strip()
    first_request = sources.request_count

    def sec_ready():
        return filings_ready() and sources.request_count - first_request < 160

    groups = {}
    for member in rows:
        if not sec_ready():
            break
        if "sec" in member["study"]["records"]:
            continue
        ticker = member["ticker"]
        if member.get("filings", {}).get("status") not in {"available", "partial"}:
            continue
        if confirming and ticker not in sources.sec_submissions and sources.request_count - first_request <= 158:
            # The first preparation's in-memory EDGAR cache is not persisted.
            # Request the public index again without touching the live filing record.
            try:
                if sources.sec(ticker, clock()).status not in ("available", "partial"):
                    continue
            except Exception:
                continue
        cik, recent = sources.sec_submissions.get(ticker, (None, None))
        if cik and str(cik).lstrip("0") == str(member.get("issuer_id")).lstrip("0"):
            groups.setdefault(cik, (recent, []))[1].append(member)

    for i, (cik, (recent, members)) in enumerate(groups.items(), 1):
        if not sec_ready():
            break

        def sec():
            record = swing_filing_events.sec_events(
                cik, recent, clock(), http=sources.http, user_agent=agent, can_fetch=sec_ready)
            return {m["ticker"]: record for m in members}

        sample("sec", sec, members)
        if i % 15 == 0 and i < len(groups):
            save()
        result = members[0]["study"]["records"].get("sec", {})
        if "http_denied" in result.get("details", {}).get("issues", []):
            break
    save()


def _eps(rows, sample, ready, save):
    errors = 0
    for i, member in enumerate(rows, 1):
        if not ready():
            return
        ticker = member["ticker"]
        if not sample("eps", lambda: {ticker: swing_estimates.earnings_revision(member)}, [member]):
            return
        errors = errors + 1 if member["study"]["records"]["eps"]["status"] == "error" else 0
        if errors >= 3:
            break
        if i % 15 == 0 and i < len(rows):
            save()

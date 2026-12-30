"""Read-only projections for the observation board and the owner review page."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3
from urllib.parse import urlsplit

from market_data.calendar import KST, schedule, session_times, us_half_day_turnover_retry
from scoring.swing_policy import ENTRY_LOCK_REASON
from scoring import swing_recommendations
from pipeline.swing_controls import STAGES, paused
from web.db.connection import get_db
from web.services import swing_openings, swing_performance, swing_store as store

MARKETS = ("KRX", "US")


def kst(value, *, year=False):
    if not value:
        return None
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    pattern = "%Y.%m.%d %H:%M" if year else "%m.%d %H:%M"
    return dt.astimezone(KST).strftime(pattern) if dt.tzinfo else None


def public_url(value):
    if not isinstance(value, str) or any(ord(c) < 33 for c in value) or "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in ("http", "https") and parsed.hostname and "." in parsed.hostname
                and not parsed.username and not parsed.password and parsed.port in (None, 80, 443)):
            return value
    except ValueError:
        pass
    return None


def _clock(market, now):
    data = schedule(market)
    i = int(data["close"].searchsorted(now, side="right"))
    when = data.index[i].date().isoformat()
    opening, closing = session_times(market, when)
    cutoff = opening - timedelta(minutes=15)
    phase = ("live" if opening <= now else "frozen" if cutoff <= now else
             "news" if opening - timedelta(minutes=30) <= now else
             "prepare" if opening - timedelta(hours=1) <= now else "waiting")
    return {
        "session": when, "phase": phase, "opening": kst(opening), "closing": kst(closing),
        "completed_session": data.index[i-1].date().isoformat() if i else None,
        "preparation": kst(opening - timedelta(minutes=60)),
        "news_at": kst(opening - timedelta(minutes=30)), "cutoff": kst(cutoff),
        "cutoff_utc": store.iso(cutoff), "closing_utc": store.iso(closing),
        "next_at": store.iso(cutoff if now < cutoff else closing),
    }


def _latest_holdings(db, market, now, venue):
    from pipeline.swing_holdings import open_rows
    result = []
    for position in open_rows(db, market):
        last = db.execute("""SELECT * FROM swing_holding_events
            WHERE ledger=? AND position_id=? AND market=? AND ticker=? AND observed_at<=?
            ORDER BY observed_at DESC,id DESC LIMIT 1""",
            (position["ledger"], position["position_id"], market, position["ticker"], store.iso(now))).fetchone()
        details = json.loads(last["details_json"]) if last else {}
        quote = details.get("quote", {})
        opening = session_times(market, venue["session"])[0]
        quote_at = datetime.fromisoformat(quote["price_at"]) if quote.get("price_at") else None
        expired = bool(last and venue["phase"] == "live" and (
            last["session_date"] != venue["session"] or
            now - datetime.fromisoformat(last["observed_at"]) > timedelta(minutes=50) or
            (quote_at and (quote_at < opening or now - quote_at > timedelta(minutes=50)))))
        warning = last and last["action"] == "EXIT_REVIEW" and last["session_date"] == venue["session"]
        if expired:
            quote = {}
        regular = quote.get("regular_print") or {}
        result.append({
            **position, "price": quote.get("price"), "price_time": kst(quote.get("price_at")),
            "pnl_pct": details.get("pnl_pct") if quote else None, "as_of": kst(last["observed_at"]) if last else None,
            "action": last["action"] if last and (not expired or warning) else "UNAVAILABLE",
            "reason": (last["reason"] + " · 장중 시세 대기" if expired and warning else
                       "장중 시세 확인 대기" if expired else last["reason"] if last else "첫 시세 점검 대기"),
            "source": quote.get("source"), "stale": expired,
            "regular_at": kst(regular.get("at")), "kis_confirmed": regular.get("kis_confirmed"),
        })
    return result


def _article_review(db, run, details):
    # Missing historical metadata must not hide the board or the holding checks.
    try:
        return _frozen_articles(db, run, details)
    except (KeyError, TypeError, ValueError, OverflowError, sqlite3.Error):
        logging.getLogger(__name__).warning("Cannot verify frozen article metadata", exc_info=True)
        return {"status": "unverified"}


def _frozen_articles(db, run, details):
    """Read the frozen run's article clocks and rank movements, never live feeds or current tickers."""
    news = details.get("news", {})
    if not (run and run["state"] == "complete" and news.get("status") == "available"
            and news.get("article_count") and news.get("version") and news.get("window_start")):
        return None
    from pipeline.swing_news import article_snapshot

    unverified = {"status": "unverified"}
    market, day = run["market"], run["session_date"]
    cutoff = datetime.fromisoformat(run["cutoff_at"])
    if news.get("cutoff") != store.iso(cutoff):
        return unverified
    articles, attempts = article_snapshot(db, market, day, cutoff, news["version"])
    rows = {}
    for key, attempt in attempts.items():
        if attempt["status"] != "parsed":
            continue
        item = articles[key]
        if attempt["model"] != news.get("model") or not (
            news["window_start"] < item["published_at"] <= item["seen_at"] <= item["available_at"]
            <= attempt["completed_at"] <= news["cutoff"]
        ):
            return unverified
        rows[key] = {
            "title": item["title"], "publisher": item["publisher_domain"] or item["publisher"],
            "url": public_url(item["url"]), "published_at": item["published_at"],
            "seen_at": item["seen_at"], "completed_at": attempt["completed_at"], "links": [],
        }
    if len(rows) != news["article_count"]:
        return unverified
    # Only links saved at freeze count. A later filing, alias or model answer cannot add a company.
    linked = [dict(row) for row in db.execute("""
        SELECT m.ticker,b.rank AS price_rank,d.rank AS news_rank,
               json_extract(m.features_json,'$.events') AS evidence
          FROM swing_members m
          LEFT JOIN swing_ranks b ON b.member_id=m.id AND b.run_id=m.run_id AND b.arm='B'
          LEFT JOIN swing_ranks d ON d.member_id=m.id AND d.run_id=m.run_id AND d.arm='D'
         WHERE m.run_id=? AND m.eligible=1 AND json_array_length(m.features_json,'$.events')>0
         ORDER BY m.ticker""", (run["id"],))]
    for row in [*linked, *details.get("discovery", [])]:
        discovery = "evidence" not in row
        events = row["events"] if discovery else json.loads(row["evidence"])
        for event in events:
            item = rows.get(event["article_id"])
            if (not item or event["published_at"] != item["published_at"]
                    or event["url"] != articles[event["article_id"]]["url"]
                    or not item["seen_at"] <= event["available_at"] <= news["cutoff"]):
                return unverified
            item["links"].append({
                "ticker": row["ticker"], "direction": event["direction"],
                "discovery": discovery, "price_rank": row.get("price_rank"),
                "news_rank": row.get("news_rank"),
            })
    last = db.execute("""SELECT MAX(completed_at) FROM swing_news_retrievals
        WHERE market=? AND session_date=? AND completed_at<=? AND status IN ('ok','repeated','empty')""",
        (market, day, news["cutoff"])).fetchone()[0]

    def display(stamp):
        if not stamp:
            return None
        parsed = datetime.fromisoformat(stamp)
        if not parsed.tzinfo:
            raise ValueError("Missing timezone")
        return parsed.astimezone(KST).strftime("%Y.%m.%d %H:%M:%S")

    ordered = sorted(rows.values(), key=lambda r: r["published_at"], reverse=True)
    ordered.sort(key=lambda r: all(link["discovery"] for link in r["links"]))
    for item in ordered:
        for field in ("published", "seen", "completed"):
            item[field + "_kst"] = display(item[field + "_at"])
    return {"status": "available", "cutoff_kst": display(news["cutoff"]), "last_fetch_kst": display(last),
            "linked": [item for item in ordered if item["links"]],
            "other": [item for item in ordered if not item["links"]]}


def _quality(db, run, details, jobs, *, owner=False):
    market_data = details.get("news", {})
    rows, coverage, missing = [], Counter(), Counter()
    if run:
        for row in db.execute("""
            SELECT m.ticker,m.name,m.board,m.reason,m.eligible,m.close,m.ret20,m.index_ret20,
                   m.liquidity,m.flow,m.news,m.legacy_score,d.action,d.reason AS explanation,
                   json_extract(m.features_json,'$.price_source') price_source,
                   json_extract(m.features_json,'$.close_source') close_source,
                   json_extract(m.features_json,'$.close_corrected') close_corrected,
                   json_extract(m.features_json,'$.close_error') close_error,
                   CASE WHEN json_type(m.features_json,'$.krx_history_checks')='object'
                        THEN json_extract(m.features_json,'$.krx_history_checks') END krx_history_checks,
                   json_extract(m.features_json,'$.security_proof.status') security_status,
                   json_extract(m.features_json,'$.security_proof.url') security_url,
                   json_extract(m.features_json,'$.comparison.status') comparison_status,
                   json_extract(m.features_json,'$.indicator_history.from') indicator_from,
                   json_extract(m.features_json,'$.indicator_history.trimmed') indicator_trimmed,
                   json_array_length(m.features_json,'$.indicator_history.splits') indicator_splits,
                   json_extract(d.risk_json,'$.status') risk_status,
                   json_extract(m.features_json,'$.fundamental.status') fundamental_status,
                   json_array_length(m.features_json,'$.fundamental.details.recalculated_metrics') recalculated_metrics,
                   json_extract(m.features_json,'$.filings.status') filing_status,
                   json_extract(m.features_json,'$.as_filed.status') financial_status,
                   COALESCE(json_extract(m.features_json,'$.as_filed.as_filed.available_at'),
                            json_extract(m.features_json,'$.as_filed.as_filed.receipt_date')) financial_at,
                   json_extract(m.features_json,'$.as_filed.amounts_match') amounts_match,
                   json_extract(m.features_json,'$.filings.details.reason') filing_reason,
                   json_extract(m.features_json,'$.liquidity_method') liquidity_method,
                   json_extract(m.features_json,'$.in_watchlist') in_watchlist
            FROM swing_members m JOIN swing_decisions d ON m.id=d.member_id
            WHERE m.run_id=? ORDER BY m.eligible DESC,m.liquidity DESC,m.ticker""", (run["id"],)):
            member = dict(row)
            checks = json.loads(member.pop("krx_history_checks") or "{}")
            if row["eligible"] and isinstance(checks, dict):
                for evidence in checks.values():
                    kind = evidence.get("kind") if isinstance(evidence, dict) else None
                    coverage["cash_checks"] += kind == "cash"
                    coverage["stale_quotes"] += kind in ("flat", "prior_close")
            link = public_url(member["security_url"])
            member["security_url"] = (link if member["security_status"] == "verified" and link
                                      and link.startswith("https://www.sec.gov/Archives/edgar/data/") else None)
            if not owner and member["action"] == "WATCH":
                member["explanation"] = "장전 관찰을 보류합니다."
            rows.append(member)
            if row["eligible"]:
                coverage["eligible"] += 1
                for key in ("flow", "news", "legacy_score"):
                    coverage[key] += row[key] is not None
                for key in ("fundamental", "filing", "comparison", "risk"):
                    coverage[key] += row[key + "_status"] == "available"
                coverage["as_filed"] += row["financial_at"] is not None
                coverage["comparable"] += row["financial_status"] == "comparable"
                coverage["period_label_match"] += row["financial_status"] == "period_label_match"
                coverage["annual_match"] += row["amounts_match"] == 1
                coverage["proxy"] += row["liquidity_method"] == "close_times_shares_proxy"
                coverage["regular_close"] += bool(row["close_source"])
                coverage["corrected_close"] += bool(row["close_corrected"])
                coverage["recalculated_multiples"] += bool(row["recalculated_metrics"])
                coverage["indicator_history"] += bool(row["indicator_from"])
                coverage["rebased"] += bool(row["indicator_splits"])
                coverage["trimmed"] += bool(row["indicator_trimmed"])
            elif row["action"] == "UNAVAILABLE":
                missing[row["reason"] or "unknown"] += 1
    if not run and jobs.get("news"):
        market_data = jobs["news"]["result"]
    news = dict(market_data)
    discarded = news.get("discarded_results") or {}
    duplicates = sum(discarded.get(why, 0) for why in ("duplicate", "duplicate_title", "republished"))
    news["duplicates"] = duplicates
    news["duplicate_ratio"] = duplicates / news["result_count"] if news.get("result_count") else None
    eligible = coverage["eligible"]
    total = len(rows)
    return {
        "members": rows, "total": total, "eligible": eligible, "coverage": dict(coverage),
        "missing": dict(missing), "invalid": sum(missing.values()),
        "missing_pct": 100 * sum(missing.values()) / total if total else None,
        "filing_reason": next((r["filing_reason"] for r in rows if r["filing_reason"]), None),
        "providers": dict(Counter(r["price_source"] for r in rows if r["price_source"])),
        "price_status": details.get("status"), "price_reason": details.get("reason"),
        "price_evidence": details.get("price_evidence"),
        "price_at": kst(details.get("observed_at")), "as_of": details.get("as_of_session"),
        "rankings": details.get("ranking_sources", {}), "weekly_session": details.get("weekly_cutoff_session"),
        "master_at": kst(details.get("master_observed_at")), "master_warnings": details.get("master_warnings", []),
        "news": news, "macro": details.get("macro", {}),
        "article_review": _article_review(db, run, details) if owner else None,
    }


def _jobs(db, market, session):
    return {row["phase"]: {"state": row["state"], "attempts": row["attempts"], "time": kst(row["finished_at"] or row["claimed_at"]),
                           "result": json.loads(row["result_json"] or "{}")}
            for row in db.execute("SELECT * FROM swing_jobs WHERE market=? AND session_date=?",
                                  (market, session))}


def _turnover_sources(boards, result):
    """Expose known diagnostics only. Never echo an exception or a provider response."""
    from market_data.swing_ranks import RANK_REJECTIONS

    providers = ("dated_krx_report", "kis_krx_turnover", "kis_trade_pbmn", "naver_priceTop_usd")
    accepted = ("kis_krx_dated_turnover", "fdr_dated_krx", "krx_dated_market_report",
                "kis_dated_trade_pbmn_usd", "naver_priceTop_usd")
    sources = result.get("ranking_sources")
    details = {}
    for board in boards:
        source = sources.get(board) if isinstance(sources, dict) else None
        if not isinstance(source, dict):
            continue
        item = {"rejected": {}}
        if source.get("source") in accepted:
            item["source"] = source["source"]
            checked = source.get("daily_checks")
            if type(checked) is int and 0 < checked <= 60:
                item["daily_checks"] = checked
            independent = source.get("independent_checks")
            if type(independent) is int and 0 < independent <= item.get("daily_checks", 0):
                item["independent_checks"] = independent
            recovered = source.get("recovered_request")
            if (isinstance(recovered, dict) and recovered.get("stage") in ("daily", "rank")
                    and recovered.get("reason") in ("provider_5xx", "provider_connection_failed")):
                item["recovered_request"] = {k: recovered[k] for k in ("stage", "reason")}
        errors = source.get("rejected")
        if isinstance(errors, dict):
            for provider in providers:
                if provider in errors:
                    code = errors[provider]
                    item["rejected"][provider] = code if code in RANK_REJECTIONS else "invalid ranking payload"
        if item.get("source") or item["rejected"]:
            details[board] = item
    return details


def _closing_jobs(db, market, day, now, *, owner=False):
    """Keep the previous close visible when the board has moved to the next opening."""
    if not day:
        return None
    summary = {}
    history = []
    # The current attempt may still be running or predate the archive. Include
    # it once and preserve the public summary as it looked before each retry.
    rows = db.execute("""SELECT * FROM (
        SELECT phase,claimed_at,finished_at,attempts,state,result_json FROM swing_turnover_checks
        WHERE market=?1 AND session_date=?2
        UNION ALL
        SELECT phase,claimed_at,finished_at,attempts,state,result_json FROM swing_jobs j
        WHERE market=?1 AND session_date=?2 AND phase IN ('turnover','turnover:evening','settle')
        AND NOT EXISTS (SELECT 1 FROM swing_turnover_checks c WHERE c.market=j.market
          AND c.session_date=j.session_date AND c.phase=j.phase AND c.attempts=j.attempts)
        ) WHERE julianday(claimed_at)<=julianday(?3) ORDER BY julianday(claimed_at), attempts""",
        (market, day, store.iso(now)))
    for row in rows:
        phase = row["phase"].partition(":")[0]
        finished = row["finished_at"]
        visible = bool(finished and datetime.fromisoformat(finished) <= now)
        result = json.loads(row["result_json"] or "{}") if visible else {}
        status = row["state"] if visible else "running"
        item = {"state": status, "attempts": row["attempts"],
                "time": kst(finished if visible else row["claimed_at"])}
        if phase == "turnover":
            counts = result.get("counts") or {}
            boards = ("KOSPI", "KOSDAQ") if market == "KRX" else ("NYSE", "NASDAQ")
            item["counts"] = {b: counts[b] for b in boards if isinstance(counts, dict) and type(counts.get(b)) is int}
            if owner and visible:
                history.append({"evening": row["phase"] == "turnover:evening",
                                "attempt": row["attempts"], "state": status, "time": item["time"],
                                "sources": _turnover_sources(boards, result)})
            if market == "US" and status == "deferred":
                retry = us_half_day_turnover_retry(day, datetime.fromisoformat(row["claimed_at"]), provisional=True)
                if retry and now < retry:
                    item["retry"] = kst(retry)
        elif status == "done":
            events = result.get("entries") or {}
            item["inserted"] = events.get("inserted")
            item["unavailable"] = events.get("unavailable")
        summary[phase] = item
    if history:
        summary["turnover"]["history"] = history
    return {"session": day, **summary} if summary else None


def _configured_version(market):
    try:
        from pipeline.swing_inputs import configured_version
        return configured_version(market)
    except Exception:
        logging.getLogger(__name__).warning("Current observation policy unavailable for %s", market)
        return None


def _report(db, market, version, now):
    result = swing_performance.report(db, market, version, as_of=now)
    window = result["window"]
    counts = db.execute("""SELECT count(*),COALESCE(SUM(state='complete'),0)
        FROM swing_runs WHERE market=? AND version=? AND session_date BETWEEN ? AND ?
        AND julianday(decided_at)<=julianday(?)""",
        (market, version, window["start"], window["end"], store.iso(now))).fetchone()
    window.update(recorded=counts[0], complete=counts[1], maturity_kst=kst(window.get("matures_at"), year=True),
                  repair_kst=kst(window.get("repair_deadline"), year=True))
    return result


def validation(market, version=None, *, now=None):
    if market not in MARKETS:
        raise ValueError("unknown market")
    now = now or datetime.now(timezone.utc)
    current = _configured_version(market)
    with get_db() as db:
        db.execute("BEGIN")
        versions = [r[0] for r in db.execute("""SELECT version FROM swing_runs WHERE market=?
            AND julianday(decided_at)<=julianday(?)
            GROUP BY version ORDER BY MAX(session_date) DESC""", (market, store.iso(now)))]
        if version and version not in versions:
            raise LookupError("unknown version")
        active = version or (versions[0] if versions else "")
        result = _report(db, market, active, now)
        try:
            from web.services import swing_study
            study = result["study"] = swing_study.report(db, market, active, now)
            if study["latest"]:
                study["latest"]["time_kst"] = kst(study["latest"]["checkpoint"], year=True)
            if study.get("window"):
                study["window"]["deadline_kst"] = kst(study["window"]["deadline"], year=True)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
            logging.getLogger(__name__).warning("Study report unavailable for %s (%s)", market, type(exc).__name__)
            result["study"] = {"error": True, "applied": False}
        try:
            from web.services import swing_accounts
            result["accounts"] = swing_accounts.report(db, market, active, now)
        except Exception as exc:
            # An optional research projection must never take down the original adjudication page.
            logging.getLogger(__name__).warning("Account comparison unavailable for %s (%s)", market, type(exc).__name__)
            result["accounts"] = {"error": True, "applied": False}
        result["versions"] = versions
        try:
            from web.services import swing_candidate_news
            result["candidate_news"] = swing_candidate_news.report(db, market, active, now)
        except Exception as exc:
            logging.getLogger(__name__).warning("Candidate comparison unavailable (%s)", type(exc).__name__)
            result["candidate_news"] = {"error": True}
        try:
            from web.services import swing_recommendation_results
            result["recommendations"] = swing_recommendation_results.report(
                db, market, active, as_of=now, policy_version=swing_recommendations.VERSION,
            )
        except Exception as exc:
            logging.getLogger(__name__).warning("Recommendation report unavailable for %s (%s)",
                                                market, type(exc).__name__)
            result["recommendations"] = {"error": True}
        result["configured_version"] = current
        result["previous_version"] = bool(current and active and current != active)
        result["exit_reviews"] = [dict(r) for r in db.execute("""
            SELECT h.ledger,l.horizon,count(*) samples,avg(l.avoided_loss_pct) mean_pct,
                   avg(l.avoided_loss_pct>0)*100 win_rate_pct
            FROM swing_holding_events h JOIN swing_exit_labels l ON h.id=l.event_id
            WHERE h.market=? AND l.observed_at<=? AND l.label_version=?
            GROUP BY h.ledger,l.horizon ORDER BY h.ledger,l.horizon""",
            (market, store.iso(now), result["label_version"]))]
        return result


def _cards(db, run, details, now, *, owner, closed=False):
    """Project one frozen selection with its own evidence, never the next session's inputs."""
    market = run["market"]
    rows = store.observations(db, run["id"], owner=owner)
    guidance = store.recommendations(run, details, rows)
    if closed and guidance["status"] != "ready":
        return None
    if guidance["status"] == "ready":
        swing_openings.attach(db, run, rows, now)
    if rows:
        from pipeline.swing_news import session_window
        from web.services import swing_candidate_news
        swing_candidate_news.attach(db, run, details, rows)
        start = session_window(market, run["session_date"]).start
    for row in rows:
        row["disclosures"] = []
        for record in db.execute("""SELECT provider,description,first_seen_at,original_at,precision,url
                FROM swing_disclosures WHERE market=? AND instrument_id=? AND first_seen_at>?
                AND first_seen_at<=? ORDER BY first_seen_at DESC""",
                (market, row["instrument_id"], store.iso(start), run["cutoff_at"])):
            original = record["original_at"]
            if record["precision"] == "timestamp" and datetime.fromisoformat(original) <= start:
                continue
            if record["precision"] == "date" and original < str(start.astimezone(KST).date()):
                continue
            row["disclosures"].append({
                "provider": record["provider"], "description": record["description"],
                "seen": kst(record["first_seen_at"]), "url": public_url(record["url"]),
                "published": original if record["precision"] == "date" else kst(original),
            })
        row["strength"] = (row["ret20"] - row["index_ret20"]) * 100
        prices = row.pop("close_history", [])
        if len(prices) == 21:
            low, high = min(prices), max(prices)
            row["points"] = " ".join(f"{i * 4},{28 - (p-low)/(high-low or 1)*24:.1f}"
                                     for i, p in enumerate(prices))
        row["warnings"] = [key for key, ok in row["risk"].get("quality", {}).items()
                           if key.endswith("_available") and not ok]
        for event in row["events"]:
            event["url"] = public_url(event.get("url"))
            event["published_kst"] = kst(event.get("published_at"), year=True)
    return {"observations": rows, "recommendations": guidance,
            "count": sum(r["action"] == "OBSERVE" for r in rows)}


def _last_closed(db, market, clock, now, *, owner):
    """Find the latest confirmed result, including a confirmed day with zero picks.

    A completed observation basket can still lack a valid recommendation packet.
    Never use this projection for live observations, alerts or entry eligibility.
    """
    runs = db.execute("""
        SELECT * FROM swing_runs WHERE market=? AND state='complete' AND session_date<?
          AND julianday(decided_at)<=julianday(?)
        ORDER BY session_date DESC, decided_at DESC, id DESC""",
        (market, clock["session"], store.iso(now)))
    for run in runs:
        details = store.read_object(run["details_json"])
        packet = details.get("recommendations")
        if not isinstance(packet, dict) or packet.get("status") != "ready":
            continue
        times = session_times(market, run["session_date"])
        if not times or times[1] > now:
            continue
        cards = _cards(db, run, details, now, owner=owner, closed=True)
        if cards is not None:
            return {**cards, "session": run["session_date"], "decided": kst(run["decided_at"]),
                    "closing": kst(times[1]), "active": False, "entry_allowed": False}
    return None


def board(*, now=None, owner=False):
    now = now or datetime.now(timezone.utc)
    venues, holdings = [], []
    configured = {m: _configured_version(m) for m in MARKETS}
    with get_db() as db:
        db.execute("BEGIN")
        for market in MARKETS:
            clock = _clock(market, now)
            run = store.latest_run(db, market, now)
            is_current = store.is_current(run, now)
            jobs = _jobs(db, market, clock["session"])
            details = store.read_object(run["details_json"]) if run else {}
            cards = {"observations": [], "recommendations": {"status": "waiting"}, "count": 0}
            if is_current:
                cards = _cards(db, run, details, now, owner=owner)
            last_closed = None
            if run and cards["recommendations"]["status"] != "ready":
                last_closed = _last_closed(db, market, clock, now, owner=owner)
            if not owner:
                for phase, job in jobs.items():
                    if phase.startswith(("holdings:", "filings:")):
                        job["result"] = {"status": job["result"].get("status", job["state"])}
            disclosures = [dict(r) for r in db.execute("""SELECT ticker,provider,first_seen_at,
                    original_at,url,description FROM swing_disclosures
                WHERE market=? AND first_seen_at BETWEEN ? AND ? AND original_at>=?
                ORDER BY first_seen_at DESC LIMIT 6""",
                (market, store.iso(now - timedelta(days=7)), store.iso(now),
                 (now - timedelta(days=7)).date().isoformat()))]
            for filing in disclosures:
                filing["url"] = public_url(filing["url"])
                filing["seen"] = kst(filing["first_seen_at"])
            version = run["version"] if run else ""
            report = _report(db, market, version, now)
            summary = {"window": report["window"], "price": report["horizons"]["10"]["B"],
                       "gate": report["gates"]["B"]["status"]}
            if owner:
                holdings.extend(_latest_holdings(db, market, now, clock))
            venues.append({
                "market": market, "label": "한국" if market == "KRX" else "미국",
                "closing_jobs": _closing_jobs(db, market, clock["completed_session"], now, owner=owner),
                "configured_version": configured[market],
                "previous_version": bool(configured[market] and version and configured[market] != version),
                **clock, "active": is_current, "latest_session": run["session_date"] if run else None,
                "version": version, **cards, "last_closed": last_closed,
                "decided": kst(run["decided_at"]) if run else None,
                "state": run["state"] if run else None, "reason": run["reason"] if run else None,
                "quality": _quality(db, run, details, jobs, owner=owner),
                "jobs": jobs, "validation": summary, "disclosures": disclosures,
                "exploration": [d["ticker"] for d in details.get("discovery", [])],
            })
    return {"as_of": kst(now), "as_of_utc": store.iso(now), "markets": venues,
            "paused": [k for k, groups in STAGES.items() if paused(groups[0])],
            "holdings": holdings, "entry_allowed": False, "lock_reason": ENTRY_LOCK_REASON}

"""One read-only experiment on the inputs to the scheduled news job.

Nothing in the general news, score, recommendation or alert paths reads this
table. The real model always sees its original articles, in its original order.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import queue
import re
import threading
import time
from urllib.parse import urlencode, urlsplit
import zlib

from market_data.calendar import completed_sessions
from pipeline import swing_inputs as inputs, swing_news as news, swing_news_match as match
from pipeline.swing_controls import paused
from pipeline.web_search import Feed, KR_REGION, WebSearcher
from scoring.swing_ranking import rank
from web.db.connection import get_db
from web.services import swing_store as store

EXPERIMENT = "candidate_news_v1"
# Prevent a future display from silently applying newer issuer, validation or
# seat selection rules to a historical comparison.
RULES = hashlib.sha256(b"\0".join(Path(p).read_bytes() for p in (
    match.__file__, news.__file__, __file__,
))).hexdigest()
PER_COMPANY = 2
TOTAL_SECONDS = 30
QUERY_SECONDS = 10
FREEZE_MARGIN = timedelta(seconds=12)
YAHOO_HOST = "feeds.finance.yahoo.com"
_MATERIAL = {"earnings", "guidance", "contract", "lawsuit", "recall", "deal", "launch"}


def shortlist(data, market, day, claimed):
    """Recheck B using only the price preparation on hand at the news claim."""
    from pipeline.swing_session import price_frame

    if (data.get("market") != market or data.get("session_date") != day
            or data.get("status") == "missing" or data["received_at"] > store.iso(claimed)):
        return []
    history = completed_sessions(market, claimed, 265)
    pool = {}
    for member in data.get("members", []):
        ticker = member["ticker"]
        if not member.get("eligible") or not news._TICKERS[market].fullmatch(ticker):
            continue
        if price_frame(market, member, data, history, claimed)[2] is None:
            if ticker in pool:
                raise ValueError("ambiguous instrument")
            pool[ticker] = member
    return [pool[r.ticker] for r in rank(market, list(pool.values())) if r.arm == "B" and r.selected]


def _request(searcher, market, query, timeout):
    """Bound even a trickling response. The thread does no DB work and has no retries."""
    replies = queue.SimpleQueue()

    def fetch():
        try:
            if market == "KRX":
                reply = searcher.fetch_news("naver", query, 100, KR_REGION)
            else:
                params = urlencode({"s": query, "region": "US", "lang": "en-US"})
                feed = Feed("yahoo.com", f"https://{YAHOO_HOST}/rss/2.0/headline?{params}",
                            frozenset({YAHOO_HOST}))
                reply = searcher.fetch_feed(feed)
            replies.put(reply)
        except Exception:
            replies.put(None)

    threading.Thread(target=fetch, name="candidate-news-read", daemon=True).start()
    try:
        response = replies.get(timeout=timeout)
    except queue.Empty:
        return "timeout", []
    if isinstance(response, dict):
        if response.get("status") == "rate_limited":
            return "rate_limited", []
        items = response.get("results")
        if response.get("status") in ("ok", "empty") and isinstance(items, list):
            return ("ok" if items else "empty"), items[:100]
    return "error", []


def source_url(value):
    """Only offer normal public HTTPS article links. Never fetch a result URL."""
    if (not isinstance(value, str) or len(value) > 2048 or "\\" in value
            or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (parts.scheme == "https" and parts.username is None and parts.password is None
                and parts.port in (None, 443)
                and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", host)
                and not host.endswith((".internal", ".local", ".localhost", ".home", ".lan"))):
            return value
    except ValueError:
        pass
    return None


def _search(searcher, market, win, members, clock, limited):
    deadline = time.monotonic() + TOTAL_SECONDS
    blocked = "rate_limited" if limited else None
    if market == "KRX" and "naver" not in searcher.providers(KR_REGION):
        blocked = "no_source"
    for member in members:
        query = match.query_name(market, member, win.session_date)
        status, raw = blocked, []
        remaining = min(deadline - time.monotonic(), (win.cutoff - FREEZE_MARGIN - clock()).total_seconds())
        if not status:
            if remaining < 1 or paused("supplement") or paused("news"):
                status = "skipped"
            elif not query:
                status = "no_source"
            else:
                status, raw = _request(searcher, market, query, min(QUERY_SECONDS, remaining))
                if status == "rate_limited":
                    blocked = "blocked"
        seen = clock()
        if status in ("ok", "empty") and (seen > win.cutoff - FREEZE_MARGIN or time.monotonic() > deadline):
            status, raw = "timeout", []
        yield member, query, status, seen, raw


def _filings(db, market, member, win, as_of):
    if paused("filings"):
        return []
    rows = db.execute("""SELECT precision,original_at,url FROM swing_disclosures
        WHERE market=? AND ticker=? AND instrument_id=? AND first_seen_at>? AND first_seen_at<=?""",
        (market, member["ticker"], member["instrument_id"], store.iso(win.start), store.iso(as_of)))
    links = []
    for precision, stamp, url in rows:
        if precision == "date":
            zone = news._ZONES[market]
            valid = str(win.start.astimezone(zone).date()) <= stamp <= str(as_of.astimezone(zone).date())
        else:
            valid = store.iso(win.start) < stamp <= store.iso(as_of)
        if valid and (link := news._article_url(url)):
            links.append(link[0])
    return links


def _baseline(db, market, win, claimed, as_of, window):
    """Use actual submitted prompt order, including failed batches. Never infer a model answer."""
    articles, attempts = news.article_snapshot(db, market, win.session_date, as_of, news.VERSION)
    # An RSS headline can be corrected before the model call. Both revisions
    # occupied actual prompt slots, even though only the latest is displayed.
    submitted = db.execute("""SELECT a.id, m.article_id, s.available_at FROM swing_news_analyses a
        JOIN swing_news_analysis_articles m ON m.analysis_id=a.id
        LEFT JOIN swing_news_articles s ON s.article_id=m.article_id AND s.market=a.market
            AND s.session_date=a.session_date AND s.available_at<=a.requested_at
        WHERE a.market=? AND a.session_date=? AND a.version=? AND a.requested_at>=? AND a.called_at<=?
        ORDER BY a.id, CAST(substr(m.prompt_ref,2) AS INTEGER)""",
        (market, win.session_date, news.VERSION, store.iso(claimed), store.iso(as_of))).fetchall()
    baseline = [row[1] for row in submitted]
    calls = len({row[0] for row in submitted})
    if (calls > news.CALLS_PER_RUN or len(baseline) > calls * news.BATCH_SIZE
            or len(set(baseline)) != len(baseline) or any(not row[2] for row in submitted)):
        raise ValueError("ambiguous news batch")
    parsed = {ref for ref, a in attempts.items() if a["status"] == "parsed"}
    official = window.get("by_ticker", {}) if window.get("status") == "available" else {}
    events = {(ticker, company["instrument_id"]): {event["article_id"] for event in company["events"]}
              for ticker, company in official.items()}
    return articles, baseline, parsed, events, calls * news.BATCH_SIZE


def _priority(item):
    return (item["filing"], item["match"] == "title", item["topic"] in _MATERIAL,
            item["topic"] != "opinion", bool(item["publisher_domain"]), item["published_at"], item["article_id"])


def _issuer(market, win, member, query, status, seen, raw, articles, baseline, parsed, filings, prior,
            *, verified=frozenset()):
    """Count direct mentions separately from evidence. Include the general feed in both views."""
    rejected = Counter()
    sources, dates = [], []
    hits = {}
    urls = {a["url_key"] for a in articles.values()}
    titles = {a["title_key"] for a in articles.values()}

    def add(article, targeted):
        ref = article["article_id"]
        details = match.classify(market, member, win.session_date, article)
        if not details and ref in verified:
            # A conservative alias filter cannot erase the model's already
            # grounded association with this exact instrument (e.g. Target).
            title = news._names_issuer(article["title"], {news._name_tokens(member["name"])})
            details = {"match": "title" if title else "snippet", "topic": "other", "group": ref}
        if not details:
            if targeted:
                rejected["unrelated"] += 1
            return
        hits[ref] = {**article, **details, "targeted": targeted, "filing": article["url_key"] in filings,
                     "verified": ref in verified, "submitted": ref in baseline, "parsed": ref in parsed}

    for article in articles.values():
        add(article, False)
    for original in raw:
        a = news._examine(market, original, seen, win)
        if a["published_at"]:
            dates.append(a["published_at"])
        problem = a["reason"]
        if not problem:
            if a["article_id"] in prior:
                problem = "republished"
            elif a["url_key"] in urls or a["title_key"] in titles:
                problem = "duplicate"
        source = {key: (a[key] or "")[:limit] for key, limit in
                  (("title", 500), ("url", 2048), ("snippet", 4000), ("source_date", 128))}
        sources.append({**source, "article_id": a["article_id"], "reason": problem})
        if problem:
            rejected[problem] += 1
            continue
        urls.add(a["url_key"])
        titles.add(a["title_key"])
        add(a, True)
        if a["article_id"] not in hits:
            sources[-1]["reason"] = "unrelated"
    oldest = min(dates, default=None)
    if status == "ok" and len(raw) >= (100 if market == "KRX" else 20) and (
            not oldest or oldest > store.iso(win.start)):
        status = "partial"
    ordered = sorted(hits.values(), key=_priority, reverse=True)
    # Also consider general results that missed the model cut. Do not give
    # another seat to a story already present in a submitted article.
    chosen = []
    preferred = sorted(ordered, key=lambda item: (item["verified"], item["submitted"]), reverse=True)
    submitted = [a for a in preferred if a["submitted"]]
    for a in preferred:
        if len(chosen) == PER_COMPANY:
            break
        if not a["verified"] and (a["match"] != "title" or
                                  (not a["filing"] and a["topic"] not in _MATERIAL)):
            continue
        if not a["submitted"] and a["parsed"]:
            continue
        if not a["submitted"]:
            # An existing article may cover this event only in its excerpt.
            # Keep that original in the trial instead of adding a reprint.
            covered = next((b for b in submitted if match.same_event(a, b)), None)
            if covered:
                rejected["same_event"] += 1
                if not any(match.same_event(covered, b) for b in chosen):
                    chosen.append(covered)
                continue
        if any(match.same_event(a, b) for b in chosen):
            rejected["same_event"] += 1
            continue
        chosen.append(a)
    fields = ("article_id", "title", "url", "publisher_domain", "published_at", "seen_at", "content_hash",
              "match", "topic", "group", "targeted", "filing", "submitted", "parsed")
    return dict(ticker=member["ticker"], name=member["name"], instrument_id=member["instrument_id"],
                issuer_id=member.get("issuer_id"), query=query, status=status, seen_at=store.iso(seen),
                results=len(raw), rejected=dict(rejected), filing_count=len(filings), oldest_at=oldest, sources=sources,
                articles=[{k: a[k] for k in fields} for a in ordered], picks=chosen)


def compare(companies, baseline, evidence, capacity):
    """Allocate at most 2 x 3 seats, using the same number of batches as the control."""
    picked, urls, titles = [], set(), set()
    for slot in range(PER_COMPANY):
        for company in companies:
            if len(picked) >= capacity or slot >= len(company["picks"]):
                continue
            a = company["picks"][slot]
            if a["url_key"] not in urls and a["title_key"] not in titles:
                picked.append(a["article_id"])
                urls.add(a["url_key"])
                titles.add(a["title_key"])
    added = [ref for ref in picked if ref not in baseline]
    shadow = list(dict.fromkeys(picked + baseline))[:capacity] if added else baseline[:]
    dropped = [ref for ref in baseline if ref not in shadow]
    for company in companies:
        company.pop("picks")
        for article in company["articles"]:
            article["selected"] = article["article_id"] in shadow
    return {"baseline": baseline, "shadow": shadow, "capacity": capacity, "added": len(added),
            "omitted": dropped, "event_articles": len(evidence.intersection(baseline)),
            "omitted_events": sorted(evidence.intersection(dropped))}


def collect(market, day, window, *, clock, searcher=None):
    """One supplement to a claimed regular job. Only the final insert takes a write lock."""
    win = news.session_window(market, day)
    started = clock()
    if (not win or window.get("session_date") != day or window.get("market") != market
            or window.get("version") != news.VERSION or started >= win.cutoff):
        return {"status": "outside_window"}
    version = inputs.configured_version(market)
    with get_db() as db:
        db.execute("BEGIN")
        job = db.execute("""SELECT claimed_at FROM swing_jobs WHERE market=? AND session_date=?
            AND phase='news' AND state='running'""", (market, day)).fetchone()
        if not job or db.execute("SELECT 1 FROM swing_candidate_news WHERE market=? AND session_date=?",
                                 (market, day)).fetchone():
            return {"status": "not_claimed"}
        claimed = datetime.fromisoformat(job[0])
        if not win.cutoff - timedelta(minutes=15) <= claimed <= started:
            return {"status": "outside_window"}
        data = inputs.read_preparation(db, market, day, version, claimed)
        articles, baseline, parsed, events, capacity = _baseline(db, market, win, claimed, started, window)
        evidence = set().union(*events.values())
        members = shortlist(data, market, day, claimed)
        filings = {m["ticker"]: _filings(db, market, m, win, started) for m in members}
        prior = {row[0] for row in db.execute("""SELECT article_id FROM swing_news_articles
            WHERE market=? AND session_date<? UNION ALL
            SELECT json_extract(a.value,'$.article_id') FROM swing_candidate_news n,
                json_each(n.snapshot_json,'$.companies') c, json_each(c.value,'$.articles') a
            WHERE n.market=? AND n.session_date<?""", (market, day, market, day))}
    companies = []
    if members:
        searcher = searcher or WebSearcher(news.SOURCES[market][0])
        limited = market == "KRX" and window.get("sources", {}).get("naver", {}).get("rate_limited")
        for member, query, status, seen, raw in _search(searcher, market, win, members, clock, limited):
            key = member["ticker"], member["instrument_id"]
            companies.append(_issuer(market, win, member, query, status, seen, raw, articles, baseline,
                                     parsed, filings[member["ticker"]], prior, verified=events.get(key, set())))
    comparison = compare(companies, baseline, evidence, capacity)
    comparison["lost_sources"] = [
        {k: articles[ref][k] for k in ("title", "url", "published_at")}
        for ref in comparison["omitted_events"]
    ]
    if not data or data.get("status") == "missing":
        status = "no_preparation"
    elif not companies:
        status = "no_candidates"
    elif any(c["status"] not in ("ok", "empty") for c in companies):
        status = "incomplete"
    else:
        status = "complete"
    provider = "naver" if market == "KRX" else "yahoo"
    sources = {c["instrument_id"]: c.pop("sources") for c in companies}
    packed = zlib.compress(store.dumps(sources).encode())
    snapshot = store.dumps(dict(status=status, provider=provider, companies=companies, comparison=comparison,
                                general_status=window.get("status"), matcher_sha256=RULES))
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        completed = clock()
        if completed > win.cutoff:
            return {"status": "late"}
        db.execute("""INSERT INTO swing_candidate_news
            (market,session_date,version,experiment,claimed_at,prepared_at,started_at,completed_at,cutoff_at,
             snapshot_json,sources_zlib)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (market, day, version, EXPERIMENT, store.iso(claimed),
            data.get("received_at"), store.iso(started), store.iso(completed), store.iso(win.cutoff),
            snapshot, packed))
    return {"status": status, "candidates": len(companies), "added": comparison["added"]}

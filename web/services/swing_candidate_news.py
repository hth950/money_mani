"""Read candidate searches alongside the frozen decision. Never query a provider here."""
from __future__ import annotations

from datetime import datetime
import logging
from urllib.parse import urlsplit

from market_data.calendar import KST
from pipeline import swing_candidate_news as trial, swing_news as news
from web.services import swing_store as store

log = logging.getLogger(__name__)
_SEARCH = {
    "ok": "종목 조회 완료", "empty": "검색 결과 없음", "error": "종목 조회 실패",
    "timeout": "조회 시간 초과", "blocked": "후속 조회 중단", "rate_limited": "요청 한도 도달",
    "skipped": "조회 건너뜀", "no_source": "검색 경로 미설정", "no_preparation": "가격 준비 지연",
    "untargeted": "장전 조회 대상 밖", "unrecorded": "종목별 조회 기록 없음", "partial": "일부 조회 · 제공 한도",
}
_TOPIC = {"earnings": "실적", "guidance": "실적 전망", "deal": "인수·합병", "recall": "리콜",
          "contract": "계약", "lawsuit": "소송", "launch": "제품 출시", "other": "기업 언급", "opinion": "의견·시황"}


def _kst(stamp):
    stamp = datetime.fromisoformat(stamp)
    if not stamp.tzinfo:
        raise ValueError("source timezone missing")
    return stamp.astimezone(KST).strftime("%Y.%m.%d %H:%M")


def _archived(db, run, general, rows, *, same_rules=False):
    """Fallback for an issuer without a search. Read only that run's stored names and articles."""
    if not rows or general.get("cutoff") != run["cutoff_at"] or not general.get("version"):
        return {}
    articles, attempts = news.article_snapshot(db, run["market"], run["session_date"],
                                               datetime.fromisoformat(run["cutoff_at"]), general["version"])
    if len(articles) != general.get("usable_article_count"):
        return {}
    result = {}
    for row in rows:
        hits = []
        evidence = {e.get("article_id") for e in row["events"]}
        if same_rules:
            raw = db.execute("""SELECT features_json FROM swing_members
                WHERE run_id=? AND ticker=? AND instrument_id=?""",
                (run["id"], row["ticker"], row["instrument_id"])).fetchone()
            member = store.read_object(raw[0]) if raw else {}
        names = {news._name_tokens(row["ticker_name"])}
        names |= {short for short, full in news._PRESS_NAMES.items() if news._name_tokens(full) in names}
        for ref, a in articles.items():
            if same_rules:
                detail = trial.match.classify(run["market"], member, run["session_date"], a)
            else:
                title = news._names_issuer(a["title"], names)
                detail = ({"match": "title" if title else "snippet", "topic": "other"}
                          if title or news._names_issuer(a["snippet"], names) else None)
            if not detail and ref in evidence:
                title = news._names_issuer(a["title"], names)
                detail = {"match": "title" if title else "snippet", "topic": "other"}
            if detail:
                hits.append({**a, **detail, "parsed": attempts.get(ref, {}).get("status") == "parsed",
                             "submitted": ref in attempts, "selected": False, "targeted": False})
        result[row["instrument_id"]] = hits
    return result


def _link(article):
    url = trial.source_url(article["url"])
    return {"title": article["title"][:300], "url": url,
            "source": article["publisher_domain"] or ("포털 · " + urlsplit(url).hostname if url else "포털"),
            "published": _kst(article["published_at"]), "seen": _kst(article["seen_at"]),
            "topic": _TOPIC[article["topic"]], "match": article["match"],
            "added": article["selected"] and not article["submitted"], "parsed": article["parsed"]}


def _summary(status, articles, events, available, *, compared=False):
    reviewed = {e.get("article_id") for e in events}
    directions = {e.get("direction") for e in events}
    if events:
        detail = {0: "중립", 1: "긍정", -1: "부정"}.get(next(iter(directions))) if len(directions) == 1 else None
        label = f"기업 사건 {len(events)}건" + (f" · {detail}" if detail else "")
    elif articles:
        label = "기업 사건 미확인" if available else "기존 분석 기준 미달"
    elif status in ("ok", "empty"):
        label = "관련 기사 없음" if available else "종목 검색 일치 없음"
    else:
        label = _SEARCH[status]
    links = [a for a in articles or [] if a["article_id"] not in reviewed]
    links.sort(key=lambda a: (a["selected"] and not a["submitted"], a["match"] == "title",
                              a["published_at"]), reverse=True)
    return {"status": status, "status_text": _SEARCH[status], "label": label,
            "mentions": len(articles) if articles is not None else None,
            "titles": sum(a["match"] == "title" for a in articles or []),
            "parsed": sum(a["parsed"] for a in articles or []),
            "unparsed": sum(not a["parsed"] for a in articles or []),
            "additional": sum(a["targeted"] for a in articles or []),
            "baseline": sum(a["submitted"] for a in articles or []),
            "shadow": sum(a["selected"] for a in articles) if compared else None,
            "events": len(events), "available": available, "links": [_link(a) for a in links[:3]]}


def _snapshot(db, run):
    record = db.execute("""SELECT claimed_at,started_at,completed_at,snapshot_json FROM swing_candidate_news
        WHERE market=? AND session_date=? AND version=? AND experiment=? AND cutoff_at=? AND completed_at<=?""",
        (run["market"], run["session_date"], run["version"], trial.EXPERIMENT, run["cutoff_at"],
         run["cutoff_at"])).fetchone()
    if record is None:
        return None, {}
    snapshot = store.read_object(record["snapshot_json"])
    if snapshot.get("provider") != ("naver" if run["market"] == "KRX" else "yahoo"):
        raise ValueError("source mismatch")
    start = store.iso(news.session_window(run["market"], run["session_date"]).start)
    for company in snapshot["companies"]:
        if not record["started_at"] <= company["seen_at"] <= record["completed_at"]:
            raise ValueError("unverified search time")
        for item in company["articles"]:
            if not start < item["published_at"] <= item["seen_at"] <= company["seen_at"]:
                raise ValueError("unverified article time")
    return record, snapshot

def _read(db, run, details, rows):
    record, snapshot = _snapshot(db, run)
    general = details.get("news", {})
    available = general.get("status") == "available"
    by_id = {(c["ticker"], c["instrument_id"]): c for c in snapshot.get("companies", [])}
    missing = [row for row in rows if (row["ticker"], row["instrument_id"]) not in by_id]
    archived = _archived(db, run, general, missing, same_rules=snapshot.get("matcher_sha256") == trial.RULES)
    companies = []
    for row in rows:
        company = by_id.get((row["ticker"], row["instrument_id"]))
        if company:
            articles, status = company["articles"], company["status"]
        else:
            status = "untargeted" if record else "unrecorded"
            if snapshot.get("status") == "no_preparation":
                status = "no_preparation"
            articles = archived.get(row["instrument_id"])
        item = _summary(status, articles, row["events"], available,
                        compared=bool(company and snapshot["comparison"]["capacity"]))
        if company and company.get("oldest_at"):
            item["oldest"] = _kst(company["oldest_at"])
        companies.append({"ticker": row["ticker"], "name": row["ticker_name"],
                          "tier": (row.get("recommendation") or {}).get("label"), **item})
    result = {"day": run["session_date"], "status": snapshot.get("status", "unrecorded"),
              "companies": companies, "available": available}
    if record:
        comparison = snapshot["comparison"]
        finalists = {(row["ticker"], row["instrument_id"]) for row in rows}
        displaced = [{"ticker": c["ticker"], "name": c["name"], "status_text": _SEARCH[c["status"]],
                      "mentions": len(c["articles"]),
                      "links": [_link(a) for a in c["articles"] if a["selected"] and not a["submitted"]]}
                     for key, c in by_id.items() if key not in finalists]
        result.update(provider="네이버 뉴스" if run["market"] == "KRX" else "Yahoo Finance",
                      capacity=comparison["capacity"], displaced=displaced,
                      lost_sources=[{"title": a["title"][:300], "url": trial.source_url(a["url"]),
                                     "published": _kst(a["published_at"])}
                                    for a in comparison["lost_sources"]] if available else [],
                      start=_kst(record["claimed_at"]), end=_kst(record["completed_at"]),
                      seconds=round((datetime.fromisoformat(record["completed_at"]) -
                                     datetime.fromisoformat(record["started_at"])).total_seconds(), 1),
                      initial=[c["ticker"] for c in snapshot["companies"]],
                      baseline=len(comparison["baseline"]), shadow=len(comparison["shadow"]),
                      added=comparison["added"], omitted=len(comparison["omitted"]),
                      event_articles=comparison["event_articles"] if available else None,
                      lost=len(comparison["omitted_events"]) if available else None)
    return result


def attach(db, run, details, rows):
    if not rows:
        return
    try:
        report = _read(db, run, details, rows)
        for row, company in zip(rows, report["companies"]):
            row["company_news"] = company
    except Exception as exc:
        log.warning("Candidate news unavailable (%s)", type(exc).__name__)


def report(db, market, version, now):
    """Show recent comparable runs only. Past decisions never acquire new search results."""
    days = []
    for run in db.execute("""SELECT * FROM swing_runs WHERE market=? AND version=? AND decided_at<=?
            AND state='complete' ORDER BY session_date DESC LIMIT 10""", (market, version, store.iso(now))):
        details = store.read_object(run["details_json"])
        rows = store.observations(db, run["id"])
        store.recommendations(run, details, rows)
        try:
            days.append(_read(db, run, details, rows))
        except Exception as exc:
            log.warning("Invalid candidate news for %s (%s)", run["session_date"], type(exc).__name__)
            days.append({"day": run["session_date"], "status": "unverified", "companies": []})
    return {"days": days, "experiment": trial.EXPERIMENT}

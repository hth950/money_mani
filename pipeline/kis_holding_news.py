"""Recent public news about one listed issuer, for the owner's read-only holding review.

``collect`` sees a public listing record and never a position or an account. It sends one
bounded search, reads only what the search itself returned and writes nothing. Headlines are
sorted by subject. Nobody has checked the articles' facts, and no direction is inferred.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta
import logging
import re
import unicodedata

from pipeline import swing_candidate_news as search, swing_news as news, swing_news_match as match
from pipeline.swing_controls import paused
from pipeline.web_search import KR_REGION, WebSearcher

logger = logging.getLogger("money_mani.pipeline.kis_holding_news")

DAYS = 7
MAX_ARTICLES = 5
EXCERPT_CHARS = 300
SOURCES = {"KRX": "네이버 뉴스 검색", "US": "Yahoo Finance 뉴스 피드"}
# A full answer that does not reach the window's start has cut older articles off.
_PAGE = {"KRX": 100, "US": 20}
_ISSUER = {"KRX": re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]"), "US": re.compile(r"[0-9]{1,10}")}
# A fund has no issuer news of its own, and a preferred share must not borrow the common share's.
# "unclassified" is a US listing whose name omits the share type. Its SEC issuer is still known.
_KINDS = {"KRX": {"common", "reit", "depositary_receipt"}, "US": {"common", "depositary_receipt", "unclassified"}}
_PORTALS = {"yahoo.com": "Yahoo Finance", "naver.com": "네이버 뉴스"}
TOPICS = {
    "earnings": "실적", "guidance": "회사 전망", "contract": "계약·수주", "lawsuit": "소송·분쟁", "recall": "리콜",
    "deal": "인수·합병", "launch": "신제품·서비스", "other": "기타", "opinion": "의견·전망 기사",
}
_MATERIAL = set(TOPICS) - {"other", "opinion"}

# Listed names that are also everyday words, beyond those the shared matcher knows. A headline
# needs the ticker, a legal form or a corporate opening before one of them means the company.
_ORDINARY = {
    "affirm", "ball", "booking", "carrier", "coach", "crown", "dover", "eagle", "equity", "fox", "lemonade", "lucid",
    "marathon", "news", "open", "pool", "principal", "progress", "regions", "rocket", "service", "shell", "sun",
    "toast", "waters", "zoom",
    "나무", "남성", "대교", "대동", "대상", "동방", "동서", "선진", "신원", "전방", "진도", "태양", "화신",
}
# Fixed phrases that contain an issuer's name but mean somebody or something else.
_ELSEWHERE = re.compile(
    r"\boracle\s+of\s+omaha\b|\bmerck\s+kgaa\b|(?:기아|\bkia)\s*타이거즈|기아\s*(?:난민|문제|대책|인구|위기|종식|퇴치)", re.I)


def _clean(value: str) -> str:
    """Drop control and direction-changing characters. The words stay as published."""
    text = "".join(c for c in value if c.isspace() or not unicodedata.category(c).startswith("C"))
    return " ".join(text.split())


def _supported(market, instrument) -> bool:
    if market not in SOURCES or not isinstance(instrument, dict):
        return False
    fields = [instrument.get(k) for k in ("kind", "ticker", "name", "issuer_id", "instrument_id")]
    if not all(isinstance(value, str) and value.strip() for value in fields):
        return False
    kind, ticker, _, issuer, identity = fields
    return bool(kind in _KINDS[market] and news._TICKERS[market].fullmatch(ticker) and _ISSUER[market].fullmatch(issuer)
                and (market == "US" or identity == f"KRX:{issuer}"))


def _confirmed(text: str, names, ticker: str) -> bool:
    """Tell whether the text means the company and not an everyday word."""
    if match._find(text, [n for n in names if "".join(n) not in _ORDINARY], ticker):
        return True
    for word in (re.escape("".join(n)) for n in names if "".join(n) in _ORDINARY):
        if re.search("[가-힣]", word):
            pattern = (rf"^(?:[\[(<][^\])>]{{1,20}}[\])>]\s*)*{word}\s*[,(]|\(주\)\s*{word}{match._END}|"
                       rf"(?<![0-9A-Za-z가-힣]){word}\s*\((?:주|{re.escape(ticker)})\)")
        else:
            pattern = (rf"\b{word}(?:{match._LEGAL_AFTER.pattern})|^{word}(?:{match._CORPORATE_VERB.pattern})|"
                       rf"\b{word}\b.{{0,40}}(?:\$|\(|(?:NYSE|NASDAQ)\s*:\s*){re.escape(ticker)}\b")
        if match._find(text, names, ticker) and re.search(pattern, text, re.I):
            return True
    return False


def _excerpt(article: dict, names, ticker: str) -> str | None:
    """Return the first complete published sentence that names the issuer, unless the title says it."""
    for sentence in match._sentences(article["snippet"]):
        text = match._text(_ELSEWHERE.sub(" ", sentence), match.SNIPPET_CHARS)
        if not match._find(text, names, ticker):
            continue
        sentence, key = _clean(sentence), news._title_key(sentence)
        if (_confirmed(text, names, ticker) and 20 <= len(sentence) <= EXCERPT_CHARS
                and re.search(r"[.!?…][\"'”’)\]]*$", sentence)
                and key not in article["title_key"] and article["title_key"] not in key):
            return sentence
        return None
    return None


def _relevant(market, instrument, day, names, article) -> dict | None:
    """Accept a headline that names the issuer, or a sentence that reports a concrete event about it."""
    ticker = instrument["ticker"]
    reading = {**article, **{k: _ELSEWHERE.sub(" ", article[k]) for k in ("title", "snippet")}}
    found = match.classify(market, instrument, day, reading)
    if not found:
        return None
    if found["match"] == "title":
        text = match._text(reading["title"], match.TITLE_CHARS)
    else:
        if found["topic"] not in _MATERIAL:
            return None
        text = next((s for s in match._sentences(match._text(reading["snippet"], match.SNIPPET_CHARS))
                     if match._find(s, names, ticker)), "")
    return {**reading, **found, "original": article} if _confirmed(text, names, ticker) else None


def _publisher(article: dict) -> str:
    if article["publisher_domain"]:
        return article["publisher_domain"]
    # A portal's copy does not prove who wrote it, so name the portal.
    host = news._article_url(article["url"])[1].lower()
    return next((label for domain, label in _PORTALS.items() if host == domain or host.endswith("." + domain)), host)


def _window(market, instrument, now: datetime) -> tuple[news.Window, str | None]:
    """Return the last seven days, cut short when the ticker only recently got this issuer."""
    zone = news._ZONES[market]
    start, since = now - timedelta(days=DAYS), instrument.get("history_from")
    if since:
        first = datetime.combine(date.fromisoformat(since), time(), zone)
        if first > start:
            return news.Window(now.astimezone(zone).date().isoformat(), min(first, now), now), since
    return news.Window(now.astimezone(zone).date().isoformat(), start, now), None


def _review(market, instrument, raw: list, seen: datetime) -> tuple[str, str, list[dict]]:
    """Turn one search answer into a status, a summary and at most five separate stories."""
    win, since = _window(market, instrument, seen)
    names = match._names(market, instrument, win.session_date)
    dates, unverified, unsafe, hits, urls, titles = [], 0, [], [], set(), set()
    for item in raw:
        article = news._examine(market, item, seen, win)
        reason, published = article["reason"], article["published_at"]
        if (not published or published > news._iso(seen)
                or reason in ("malformed_item", "malformed_text", "invalid_title", "permalink_date_mismatch")):
            unverified += 1
            continue
        dates.append(published)
        # An unusable link hides the later checks, so apply the window here.
        if reason not in (None, "invalid_url") or published <= news._iso(win.start):
            continue
        found = _relevant(market, instrument, win.session_date, names, article)
        if not found:
            continue
        if reason or not search.source_url(article["url"].strip()):
            unsafe.append(article["title_key"])
        elif article["url_key"] not in urls and article["title_key"] not in titles:
            urls.add(article["url_key"])
            titles.add(article["title_key"])
            hits.append(found)
    if raw and unverified == len(raw):
        return "unavailable", "뉴스 검색 결과의 발행 시각이나 형식을 확인할 수 없어 관련 기사 유무를 판단하지 못했습니다.", []

    # Prefer a concrete event over commentary, then a headline, a named publisher and the latest copy.
    hits.sort(key=lambda a: (a["topic"] in _MATERIAL, a["topic"] != "opinion", a["match"] == "title",
                             bool(a["publisher_domain"]), a["published_at"], a["url_key"]), reverse=True)
    stories = []
    for hit in hits:
        if not any(match.same_event(hit, other) for other in stories):
            stories.append(hit)
    shown = sorted(stories[:MAX_ARTICLES], key=lambda a: (a["published_at"], a["url_key"]), reverse=True)
    articles = []
    for story in shown:
        original = story["original"]
        article = {"title": _clean(original["title"])[:match.TITLE_CHARS], "url": original["url"].strip(),
                   "publisher": _publisher(original), "published_at": original["published_at"],
                   "topic": TOPICS[story["topic"]]}
        if excerpt := _excerpt(original, names, instrument["ticker"]):
            article["excerpt"] = excerpt
        articles.append(article)

    name = _clean(instrument["name"])
    period = f"{since} 이후" if since else f"최근 {DAYS}일"
    limits = []
    if len(raw) >= _PAGE[market] and min(dates) > news._iso(win.start):
        local = datetime.fromisoformat(min(dates)).astimezone(news._ZONES["KRX"])
        limits.append(f"검색 결과가 조회 한도에 도달해 한국 시각 {local:%Y-%m-%d %H:%M} 이전에 나온 기사는 빠졌을 수 있습니다.")
    if unverified > len(raw) * (1 - news.MIN_PARSE_RATE):
        limits.append(f"검색 결과 {unverified}건은 발행 시각이나 형식을 확인하지 못해 제외했습니다.")
    if lost := len(set(unsafe) - titles):
        limits.append(f"관련 기사 {lost}건은 안전한 원문 주소를 확인하지 못해 제외했습니다.")
    if stories:
        counts = Counter(TOPICS[s["topic"]] for s in stories)
        subjects = ", ".join(f"{label} {counts[label]}건" for label in TOPICS.values() if counts[label])
        text = [f"{period} {name} 관련 소식 {len(stories)}건을 확인했습니다({subjects})."]
        if len(hits) > len(stories):
            text.append(f"같은 사건을 다룬 기사 {len(hits) - len(stories)}건은 하나로 묶었습니다.")
        if len(stories) > MAX_ARTICLES:
            text.append(f"구체적인 사건을 우선해 {MAX_ARTICLES}건만 표시합니다.")
        text += [*limits, "제목과 검색 요약만 확인했으며 기사 본문의 사실 여부와 주가 영향은 판단하지 않았습니다."]
    else:
        text = [f"뉴스 조회는 마쳤지만 {period} 결과에서 {name} 관련성이 확인된 기사를 찾지 못했습니다.",
                *limits, "관련 소식이 전혀 없다는 뜻은 아닙니다."]
    return "partial" if limits else "available", " ".join(text), articles


def collect(market, instrument, *, clock, searcher=None) -> dict:
    """Look up one issuer once. Only a clock without a time zone raises."""
    started = news._utc(clock())

    def answer(status, summary, articles=(), at=started):
        return {"status": status, "source": SOURCES.get(market, "") if isinstance(market, str) else "",
                "checked_at": news._iso(at), "articles": list(articles), "summary": summary}

    failed = "뉴스 조회에 실패해 관련 기사 유무를 확인하지 못했습니다."
    try:
        if not isinstance(market, str) or not _supported(market, instrument):
            return answer("unsupported", "발행사가 확인된 국내·미국 보통주와 예탁증권, 국내 리츠만 뉴스를 조회합니다. "
                                         "이 종목은 관련 기사 유무를 확인하지 않았습니다.")
        if paused("news"):
            return answer("paused", "뉴스 수집이 일시 중지되어 관련 기사 유무를 확인하지 않았습니다.")
        # The query names a holding, so it must not reach the logs.
        searcher = searcher or WebSearcher(news.SOURCES[market][0], private=True)
        if market == "KRX" and "naver" not in searcher.providers(KR_REGION):
            return answer("unavailable", "네이버 뉴스 검색이 설정되지 않아 관련 기사 유무를 확인하지 못했습니다.")
        day = started.astimezone(news._ZONES[market]).date().isoformat()
        query = match.query_name(market, instrument, day)
        status, raw = search._request(searcher, market, query, search.QUERY_SECONDS)
        seen = max(started, news._utc(clock()))
        if status == "rate_limited":
            return answer("rate_limited", "뉴스 제공처의 요청 한도에 걸려 관련 기사 유무를 확인하지 못했습니다.", at=seen)
        if status not in ("ok", "empty"):
            return answer("unavailable", failed, at=seen)
        status, summary, articles = _review(market, instrument, raw, seen)
        return answer(status, summary, articles, seen)
    except Exception as exc:
        # The message can quote a request or an article, so keep only its type.
        logger.warning("holding news lookup failed: %s", type(exc).__name__)
        return answer("unavailable", failed)

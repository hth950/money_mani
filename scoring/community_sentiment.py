"""Korean stock community sentiment collector (DCInside + FMKorea crawling + LLM analysis).

The result is a research record. It is excluded from every active ranking.
"""
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from utils.cache import TTLCache

KST = timezone(timedelta(hours=9))
logger = logging.getLogger("money_mani.scoring.community_sentiment")

_community_cache = TTLCache(ttl=1800, maxsize=4)  # 30분 TTL

MAX_POST_AGE = timedelta(hours=24)

COMMUNITY_SENTIMENT_PROMPT = """다음은 한국 주식 커뮤니티(DCInside, FMKorea) 최신 게시글 제목 목록입니다.
전체적인 투자자 심리를 분석하여 0.0(극도의 공포/패닉)~1.0(극도의 탐욕/불장)으로 평가하세요.

주의: 한국 커뮤니티의 비꼼/반어법을 반드시 고려하세요.
예시:
- "ㅋㅋ 불장이네" → 실제로는 부정적 (비꼼)
- "이게 반등이라고 ㄷㄷ" → 실제로는 부정적
- "손절각인듯" → 부정적
- "삼성 진짜 이제 반등각" → 긍정적

게시글 제목 목록:
{titles}

다음 형식으로 정확히 출력하세요 (다른 텍스트 없이):
점수|한줄이유

예시:
0.34|손절/공포 게시글이 많고 긍정적 신호가 적어 투자 심리가 위축된 상태

점수는 0.0~1.0 소수점 2자리, 이유는 20자 이내 한글로."""


class CommunitySentimentCollector:
    """KRX-only: Crawl DCInside/FMKorea and analyze sentiment via LLM batch."""

    # This gallery is a read-only archive whose newest posts date from 2011. It stays
    # quarantined by the age check for as long as it shows no current post.
    DCINSIDE_HTML_URL = "https://gall.dcinside.com/board/lists/?id=stock"
    FMKOREA_RSS_URL = "https://www.fmkorea.com/index.php?mid=stock&act=rss"

    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "ko-KR,ko;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    def __init__(self):
        self._request_delay = 2.5

    def _fetch_dcinside(self) -> list[dict]:
        """Read the numbered posts of the gallery, leaving out notices, surveys and ads."""
        resp = requests.get(self.DCINSIDE_HTML_URL, headers=self.HEADERS, timeout=10)
        resp.raise_for_status()
        posts = []
        for row in BeautifulSoup(resp.text, "html.parser").select("tr.ub-content"):
            number = row.select_one("td.gall_num")
            link = row.select_one("td.gall_tit a:not(.reply_numbox)")
            posted = row.select_one("td.gall_date[title]")
            post_id = row.get("data-no", "")
            if not (number and link and posted) or number.get_text(strip=True) != post_id or not post_id.isdigit():
                continue
            try:
                published = datetime.strptime(posted["title"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            except ValueError:
                continue
            posts.append({"id": post_id, "title": link.get_text(strip=True), "published_at": published,
                          "url": urljoin(self.DCINSIDE_HTML_URL, link.get("href", ""))})
        return posts

    def _fetch_fmkorea(self) -> list[dict]:
        """Read the board's RSS feed, the only FMKorea listing with exact post times."""
        resp = requests.get(self.FMKOREA_RSS_URL, headers=self.HEADERS, timeout=8)
        resp.raise_for_status()
        posts = []
        for item in BeautifulSoup(resp.text, "xml").find_all("item"):
            title, link, posted = (item.find(name) for name in ("title", "link", "pubDate"))
            post_id = re.search(r"[0-9]{6,}", link.get_text()) if link else None
            if not (title and posted and post_id):
                continue
            try:
                published = parsedate_to_datetime(posted.get_text(strip=True))
            except (TypeError, ValueError):
                continue
            if published.tzinfo:
                posts.append({"id": post_id[0], "title": title.get_text(strip=True), "published_at": published,
                              "url": link.get_text(strip=True)})
        return posts

    @staticmethod
    def _read_source(name: str, fetch, max_posts: int = 30) -> tuple[dict, list[dict]]:
        """Return the source's state and its newest posts from the last 24 hours."""
        try:
            posts = fetch()
        except Exception as e:
            logger.warning(f"{name} crawl failed: {e}")
            return {"status": "error", "error": type(e).__name__, "latest_post_at": None}, []
        seen_at = datetime.now(timezone.utc)
        fresh = {}
        for post in sorted(posts, key=lambda post: post["published_at"], reverse=True):
            age = seen_at - post["published_at"]
            if len(post["title"]) > 2 and timedelta(0) <= age <= MAX_POST_AGE:
                fresh.setdefault(post["id"], {
                    **post, "source": name, "published_at": post["published_at"].astimezone(timezone.utc).isoformat(),
                    "seen_at": seen_at.isoformat(),
                })
        latest = max((post["published_at"] for post in posts), default=None)
        status = "ok" if fresh else "quarantined_stale" if posts else "empty"
        return (
            {"status": status, "error": None, "latest_post_at": latest.isoformat() if latest else None},
            list(fresh.values())[:max_posts],
        )

    def _analyze_sentiment(self, titles: list[str]) -> tuple[float | None, str]:
        """Analyze sentiment of post titles with the configured model.

        Returns (score, comment) tuple. The score is None when there is no usable answer.
        """
        if not titles:
            return None, "게시글 없음"
        try:
            from llm.client import create_llm_client
            llm = create_llm_client()
            titles_text = "\n".join(f"- {t}" for t in titles[:50])
            prompt = COMMUNITY_SENTIMENT_PROMPT.format(titles=titles_text)
            response = llm.chat(
                messages=[{"role": "user", "content": prompt}],
                model="sentiment",
                temperature=0.1,
                max_tokens=80,
            )
            raw = response.strip()
            if "|" in raw:
                parts = raw.split("|", 1)
                score = float(parts[0].strip())
                comment = parts[1].strip()
            else:
                score = float(raw)
                comment = ""
            score = max(0.0, min(1.0, score))
            return round(score, 4), comment
        except Exception as e:
            logger.warning(f"LLM sentiment analysis failed: {e}")
            return None, ""

    def score(self) -> dict:
        """Record community sentiment (0=fear, 1=greed) without scoring it.

        "score" is always None, so no caller can blend it into a ranking. The model's
        reading of fresh posts is in details["observed_score"].
        """
        now = datetime.now(KST)
        cache_key = now.strftime("%Y-%m-%d:%H:") + str(now.minute // 30)
        hit, cached = _community_cache.get(cache_key)
        if hit:
            return cached

        dcinside, dcinside_posts = self._read_source("dcinside", self._fetch_dcinside)
        time.sleep(self._request_delay)
        fmkorea, fmkorea_posts = self._read_source("fmkorea", self._fetch_fmkorea)

        posts = dcinside_posts + fmkorea_posts
        titles = [post["title"] for post in posts]
        observed, comment = self._analyze_sentiment(titles) if titles else (None, "")
        method = "no_fresh_posts" if not titles else "llm" if observed is not None else "llm_unavailable"
        result = {
            "score": None,
            "details": {
                "active_ranking": False,
                "observed_score": observed,
                "sources": {"dcinside": dcinside, "fmkorea": fmkorea},
                "dcinside_posts": len(dcinside_posts),
                "fmkorea_posts": len(fmkorea_posts),
                "post_count": len(posts),
                "posts_sample": titles,
                "posts": posts,
                "llm_comment": comment,
                "method": method,
                "crawled_at": now.isoformat(),
            },
        }
        _community_cache.set(cache_key, result)
        logger.info(f"Community sentiment: {observed} ({len(posts)} fresh posts, {method})")
        return result

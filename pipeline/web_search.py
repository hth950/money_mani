"""News input from DuckDuckGo, Naver News and a fixed list of publisher RSS feeds."""

import html
import logging
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import requests
from duckduckgo_search import DDGS
from duckduckgo_search.exceptions import RatelimitException
from lxml import etree

from utils.config_loader import get_env
from utils.private_http import private_http

logger = logging.getLogger("money_mani.pipeline.web_search")

KR_REGION = "kr-kr"
US_REGION = "us-en"


MAX_FEED_BYTES = 2_000_000
MAX_FEED_ITEMS = 150
MAX_FEED_REDIRECTS = 2
FEED_SECONDS = 20


@dataclass(frozen=True)
class Feed:
    """One publisher's own feed. Requests and redirects never leave ``hosts``."""

    publisher: str
    url: str
    hosts: frozenset[str]


FEEDS = {
    US_REGION: (
        Feed("wsj.com", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",
             frozenset({"feeds.content.dowjones.io"})),
        Feed("marketwatch.com", "https://feeds.marketwatch.com/marketwatch/topstories/",
             frozenset({"feeds.marketwatch.com", "feeds.content.dowjones.io"})),
        Feed("fortune.com", "https://fortune.com/feed/", frozenset({"fortune.com"})),
        Feed("fool.com", "https://www.fool.com/feeds/index.aspx", frozenset({"www.fool.com"})),
    ),
    KR_REGION: (
        Feed("yna.co.kr", "https://www.yna.co.kr/rss/economy.xml", frozenset({"www.yna.co.kr"})),
    ),
}

# Read in this order, and only when the regular sources fall short. Their publishers and
# hosts differ from FEEDS, so a limited site is not asked again.
# CNBC is last because it refused the production server with HTTP 403.
FALLBACK_FEEDS = {
    US_REGION: (
        Feed("bloomberg.com", "https://www.bloomberg.com/feeds/markets/news.rss", frozenset({"www.bloomberg.com"})),
        Feed("benzinga.com", "https://www.benzinga.com/feed", frozenset({"www.benzinga.com"})),
        Feed("cnbc.com", "https://www.cnbc.com/id/100003114/device/rss/rss.html", frozenset({"www.cnbc.com"})),
    ),
    KR_REGION: (
        Feed("fnnews.com", "https://www.fnnews.com/rss/r20/fn_realnews_stock.xml", frozenset({"www.fnnews.com"})),
        Feed("asiae.co.kr", "https://view.asiae.co.kr/rss/stock.htm", frozenset({"view.asiae.co.kr"})),
        Feed("newsis.com", "https://www.newsis.com/RSS/bank.xml", frozenset({"www.newsis.com"})),
    ),
}


class FeedRejected(RuntimeError):
    """A feed answer broke a size, time, redirect or format rule."""


class SourceRateLimited(RuntimeError):
    """The news source refused the request because of its rate limit."""


def _plain_text(value) -> str:
    """Naver marks query matches with <b> and escapes entities."""
    return html.unescape(re.sub(r"</?b>", "", value or "")).strip()


def _feed_text(value, limit: int) -> str:
    """Drop markup from a bounded part of a feed field."""
    text = re.sub(r"<[^<>]*>", " ", (value or "")[:limit * 10])
    return " ".join(html.unescape(text).split())[:limit]


def _download_feed(feed: Feed, limited: set[str]) -> bytes:
    """Read one allowlisted feed within fixed redirect, size and time bounds.

    ``limited`` collects the hosts that answered 429. They get no further request.
    """
    deadline = time.monotonic() + FEED_SECONDS
    url = feed.url
    for _ in range(MAX_FEED_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc not in feed.hosts:
            raise FeedRejected("redirect left the allowlist")
        if parts.netloc in limited:
            raise SourceRateLimited(feed.publisher)
        with requests.get(url, headers={"User-Agent": "Mozilla/5.0 (compatible; RSS reader)"},
                          timeout=(5, 10), stream=True, allow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, resp.headers.get("Location", ""))
                continue
            if resp.status_code == 429:
                limited.add(parts.netloc)
                raise SourceRateLimited(feed.publisher)
            if resp.status_code != 200:
                raise FeedRejected(f"HTTP {resp.status_code}")
            body = bytearray()
            for chunk in resp.iter_content(65536):
                body += chunk
                if len(body) > MAX_FEED_BYTES:
                    raise FeedRejected("feed is too large")
                if time.monotonic() > deadline:
                    raise FeedRejected("feed is too slow")
            return bytes(body)
    raise FeedRejected("too many redirects")


def _parse_feed(body: bytes, publisher: str) -> list[dict]:
    """Read RSS items as published. A missing date stays missing."""
    root = etree.fromstring(body, etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False))
    if root.getroottree().docinfo.doctype:
        raise FeedRejected("feed declares a document type")
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise FeedRejected("not an RSS feed")
    return [
        {
            "title": _feed_text(item.findtext("title"), 300),
            "url": (item.findtext("link") or "").strip(),
            "snippet": _feed_text(item.findtext("description"), 500),
            "date": (item.findtext("pubDate") or "").strip(),
            "source": publisher,
        }
        for item in channel.findall("item")[:MAX_FEED_ITEMS]
    ]


class WebSearcher:
    """Search the web for market news and issues using multiple sources.

    A ``private`` searcher logs only the provider, the outcome, the result count and the
    error type. Its queries can reveal what the owner holds. This covers Naver and the feeds,
    not what DuckDuckGo's own client logs.
    """

    def __init__(self, region: str = KR_REGION, *, private: bool = False):
        self._region = region
        self._private = private
        self._limited_hosts: set[str] = set()
        self._naver_client_id = get_env("NAVER_CLIENT_ID")
        self._naver_client_secret = get_env("NAVER_CLIENT_SECRET")
        self._naver_available = bool(
            self._naver_client_id and self._naver_client_secret
        )
        if self._naver_available:
            logger.info("Naver News API enabled")
        else:
            logger.info("Naver News API not configured, using DuckDuckGo only")

    def providers(self, region: str | None = None) -> list[str]:
        """Naver is a Korean index, so it never answers for another region."""
        korean = (region or self._region) == KR_REGION
        return ["naver", "duckduckgo"] if korean and self._naver_available else ["duckduckgo"]

    def feeds(self, region: str | None = None) -> tuple[Feed, ...]:
        return FEEDS.get(region or self._region, ())

    def fallback_feeds(self, region: str | None = None) -> tuple[Feed, ...]:
        return FALLBACK_FEEDS.get(region or self._region, ())

    def fetch_feed(self, feed: Feed) -> dict:
        """Read one publisher feed, reporting its status like ``fetch_news``."""
        return self._attempt(feed.publisher, "RSS", lambda: _parse_feed(
            _download_feed(feed, self._limited_hosts), feed.publisher))

    def fetch_news(self, provider: str, query: str, max_results: int = 10,
                   region: str | None = None, timelimit: str | None = None) -> dict:
        """Run one query and keep a failed source distinct from an empty answer.

        Returns a dict with status ("ok", "empty", "rate_limited" or "error"),
        error and results (title, url, snippet, date, source).
        """
        region = region or self._region
        if provider == "naver":
            return self._attempt(provider, query, lambda: self._naver_news(query, max_results))
        return self._attempt(
            provider, query, lambda: self._duckduckgo_news(query, max_results, region, timelimit))

    def _attempt(self, provider: str, query: str, request) -> dict:
        if self._private:
            query = "[private]"
        try:
            with private_http() if self._private else nullcontext():
                results = request()
        except (SourceRateLimited, RatelimitException) as exc:
            logger.warning("%s rate limited for '%s'", provider, query)
            return {"status": "rate_limited", "error": type(exc).__name__, "results": []}
        except Exception as exc:
            # The message of a request error contains the address with the query.
            detail = type(exc).__name__ if self._private else exc
            logger.error("%s news failed for '%s': %s", provider, query, detail)
            return {"status": "error", "error": type(exc).__name__, "results": []}
        logger.info("%s news '%s': %d results", provider, query, len(results))
        return {"status": "ok" if results else "empty", "error": None, "results": results}

    @staticmethod
    def _duckduckgo_news(query, max_results, region, timelimit) -> list[dict]:
        with DDGS() as ddgs:
            raw = ddgs.news(query, region=region, timelimit=timelimit, max_results=max_results)
        return [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "snippet": r.get("body", ""),
                "date": r.get("date", ""),
                "source": r.get("source", ""),
            }
            for r in raw
        ]

    def _naver_news(self, query, max_results) -> list[dict]:
        resp = requests.get(
            "https://openapi.naver.com/v1/search/news.json",
            params={"query": query, "display": min(max_results, 100), "sort": "date"},
            headers={
                "X-Naver-Client-Id": self._naver_client_id,
                "X-Naver-Client-Secret": self._naver_client_secret,
            },
            timeout=10,
        )
        if resp.status_code == 429:
            raise SourceRateLimited("Naver News")
        resp.raise_for_status()
        return [
            {
                "title": _plain_text(item.get("title")),
                # Naver sends an empty originallink when only its own copy exists.
                "url": item.get("originallink") or item.get("link") or "",
                "snippet": _plain_text(item.get("description")),
                "date": item.get("pubDate", ""),
                "source": "Naver",
            }
            for item in resp.json().get("items", [])
        ]

    def multi_search(self, queries: list[str], max_per_query: int = 5,
                     region: str | None = None) -> list[dict]:
        """Combine unique results of several queries across the region's sources."""
        seen_urls = set()
        all_results = []
        for query in queries:
            for provider in self.providers(region):
                for r in self.fetch_news(provider, query, max_per_query, region)["results"]:
                    if r["url"] and r["url"] not in seen_urls:
                        seen_urls.add(r["url"])
                        all_results.append(r)

        logger.info(f"Multi-search ({len(queries)} queries): {len(all_results)} unique results")
        return all_results

"""News sources, community quarantine and the legacy intel consumers. No network calls."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from duckduckgo_search.exceptions import RatelimitException

from pipeline import intel_price_tracker, web_search
from pipeline.intel_price_tracker import IntelPriceTracker
from scoring import community_sentiment, intel_scorer
from scoring.community_sentiment import CommunitySentimentCollector
from web.db import connection
from web.services.market_intel_service import MarketIntelService

UTC = timezone.utc


@pytest.fixture
def db_path(monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "intel.db")
    connection.init_db()
    intel_scorer._intel_accuracy_cache._store.clear()
    intel_scorer._intel_calibration_cache._store.clear()


def add_issue(scan_type="midday", ticker="005930", direction="up", confidence=0.8, category="earnings",
              created_at=None, detection_date=None, accuracy=None, baseline=None):
    created_at = created_at or datetime.now(UTC) - timedelta(minutes=1)
    detection_date = detection_date or created_at.astimezone(intel_scorer.KST).date().isoformat()
    with connection.get_db() as db:
        scan = db.execute("INSERT INTO market_intel_scans(scan_time, scan_type) VALUES ('08:00', ?)",
                          (scan_type,)).lastrowid
        return db.execute(
            """INSERT INTO market_intel_issues(scan_id, title, category, sentiment, confidence, affected_tickers_json,
                   detection_date, created_at, accuracy_score, price_at_detection_json)
               VALUES (?, 'Issue', ?, 'positive', ?, ?, ?, ?, ?, ?)""",
            (scan, category, confidence, json.dumps([{"ticker": ticker, "direction": direction}]), detection_date,
             created_at.strftime("%Y-%m-%d %H:%M:%S"), accuracy, json.dumps(baseline or {})),
        ).lastrowid


# --- Web search -----------------------------------------------------------

def searcher(monkeypatch, naver=True):
    monkeypatch.setattr(web_search, "get_env", lambda name: "key" if naver else None)
    return web_search.WebSearcher()


def test_us_search_uses_the_us_region_and_never_naver(monkeypatch):
    calls = []

    class DDGS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def news(self, query, **kwargs):
            calls.append(kwargs)
            return [{"title": "T", "url": "https://a.com/1", "body": "B", "date": "D", "source": "S"}]

    monkeypatch.setattr(web_search, "DDGS", DDGS)
    search = searcher(monkeypatch)
    monkeypatch.setattr(web_search.requests, "get", lambda *a, **k: pytest.fail("Naver has no US index"))
    assert search.providers() == ["naver", "duckduckgo"] and search.providers("us-en") == ["duckduckgo"]
    assert len(search.multi_search(["q"], region="us-en")) == 1
    assert calls[0]["region"] == "us-en"


def test_rate_limits_errors_and_empty_answers_stay_distinct(monkeypatch):
    search = searcher(monkeypatch)
    response = SimpleNamespace(status_code=429)
    monkeypatch.setattr(web_search.requests, "get", lambda *a, **k: response)
    assert search.fetch_news("naver", "q")["status"] == "rate_limited"
    for outcome, status in ((RatelimitException("202"), "rate_limited"), (OSError("down"), "error"), ([], "empty")):
        def news(*args, outcome=outcome):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        monkeypatch.setattr(search, "_duckduckgo_news", news)
        answer = search.fetch_news("duckduckgo", "q")
        assert answer["status"] == status and (answer["error"] is None) == (status == "empty")


def test_naver_falls_back_to_its_own_link_and_cleans_markup(monkeypatch):
    item = {"title": "<b>삼성</b> &quot;실적&quot;", "originallink": "", "link": "https://n.news.naver.com/1",
            "description": "a &amp; b", "pubDate": "Mon, 21 Dec 2026 08:00:00 +0900"}
    response = SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"items": [item]})
    monkeypatch.setattr(web_search.requests, "get", lambda *a, **k: response)
    result = searcher(monkeypatch).fetch_news("naver", "q")["results"][0]
    assert result["title"] == '삼성 "실적"' and result["snippet"] == "a & b"
    assert result["url"] == "https://n.news.naver.com/1"


# --- Publisher feeds ---

FEED = web_search.FEEDS["us-en"][1]
ITEM = """<item><title>Chip &amp;amp; <![CDATA[<b>stocks</b>]]></title><link>https://www.marketwatch.com/story/1</link>
<description><![CDATA[<p>Shares <img src="x">rose</p>]]></description>
<pubDate>Thu, 24 Dec 2026 05:41:02 GMT</pubDate></item>"""


def rss(items=ITEM, prolog=""):
    return f"<?xml version='1.0'?>{prolog}<rss><channel>{items}</channel></rss>".encode()


def serve(monkeypatch, *answers):
    """Answer each request in turn with (status, body or redirect target)."""
    asked, queue = [], list(answers)

    class Response:
        def __init__(self, status, content):
            self.status_code = status
            self.headers = {"Location": content} if 300 <= status < 400 else {}
            self.content = content

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_content(self, size):
            return (self.content[i:i + size] for i in range(0, len(self.content), size))

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False and kwargs["stream"] and kwargs["timeout"]
        asked.append(url)
        return Response(*queue.pop(0))

    monkeypatch.setattr(web_search.requests, "get", get)
    return asked


def test_feed_items_keep_the_published_fields_and_a_missing_date_stays_missing(monkeypatch):
    undated = "<item><title>No date</title><link>https://www.marketwatch.com/2</link></item>"
    serve(monkeypatch, (200, rss(ITEM + undated)))
    answer = searcher(monkeypatch).fetch_feed(FEED)
    assert answer["status"] == "ok" and answer["results"][0] == {
        "title": "Chip & stocks", "url": "https://www.marketwatch.com/story/1", "snippet": "Shares rose",
        "date": "Thu, 24 Dec 2026 05:41:02 GMT", "source": "marketwatch.com"}
    assert answer["results"][1]["date"] == ""


def test_feed_redirects_stay_on_the_allowlisted_hosts(monkeypatch):
    target = "https://feeds.content.dowjones.io/public/rss/mw_topstories"
    asked = serve(monkeypatch, (301, target), (200, rss()))
    assert searcher(monkeypatch).fetch_feed(FEED)["status"] == "ok" and asked == [FEED.url, target]
    for bad in ("https://evil.example/rss", "http://feeds.marketwatch.com/rss", "file:///etc/passwd",
                "https://feeds.marketwatch.com@evil.example/", "https://feeds.marketwatch.com:8443/"):
        asked = serve(monkeypatch, (302, bad))
        assert searcher(monkeypatch).fetch_feed(FEED)["status"] == "error" and asked == [FEED.url]
    asked = serve(monkeypatch, *[(301, FEED.url)] * 9)
    assert searcher(monkeypatch).fetch_feed(FEED)["status"] == "error" and len(asked) == 3


@pytest.mark.parametrize("status,body,expected", [
    (429, b"", "rate_limited"), (403, b"", "error"), (200, rss(""), "empty"), (200, b"<html></html>", "error"),
    (200, b"not xml", "error"), (200, b"<rss><channel>", "error"),
    (200, rss(prolog='<!DOCTYPE rss [<!ENTITY a "aaaa">]>'), "error"),
    (200, b" " * (web_search.MAX_FEED_BYTES + 1), "error"),
])
def test_bad_feed_answers_are_reported_without_articles(monkeypatch, status, body, expected):
    serve(monkeypatch, (status, body))
    answer = searcher(monkeypatch).fetch_feed(FEED)
    assert (answer["status"], answer["results"]) == (expected, [])


def test_feed_size_time_and_item_counts_are_bounded(monkeypatch):
    serve(monkeypatch, (200, rss(ITEM * 400)))
    assert len(searcher(monkeypatch).fetch_feed(FEED)["results"]) == web_search.MAX_FEED_ITEMS
    serve(monkeypatch, (200, rss()))
    ticks = iter([0, web_search.FEED_SECONDS + 1])
    monkeypatch.setattr(web_search, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    assert searcher(monkeypatch).fetch_feed(FEED)["error"] == "FeedRejected"


def test_each_region_has_only_its_own_fixed_https_feeds(monkeypatch):
    search = searcher(monkeypatch)
    assert [feed.publisher for feed in search.feeds("us-en")] == [
        "wsj.com", "marketwatch.com", "fortune.com", "fool.com"]
    assert [feed.publisher for feed in search.feeds()] == ["yna.co.kr"]
    assert all(feed.url.startswith("https://") for feeds in web_search.FEEDS.values() for feed in feeds)


def test_fallback_feeds_are_other_publishers_on_other_hosts(monkeypatch):
    search = searcher(monkeypatch)
    for region in ("us-en", "kr-kr"):
        regular, reserve = search.feeds(region), search.fallback_feeds(region)
        assert 1 < len(reserve) <= 3 and all(feed.url.startswith("https://") for feed in reserve)
        assert not {f.publisher for f in regular} & {f.publisher for f in reserve}
        assert not frozenset().union(*(f.hosts for f in regular)) & frozenset().union(*(f.hosts for f in reserve))
        assert all(web_search.urlsplit(feed.url).netloc in feed.hosts for feed in reserve)
    assert [f.publisher for f in search.fallback_feeds("us-en")] == ["bloomberg.com", "benzinga.com", "cnbc.com"]
    assert [f.publisher for f in search.fallback_feeds()] == ["fnnews.com", "asiae.co.kr", "newsis.com"]
    assert not {f.publisher for f in search.fallback_feeds("us-en")} & {f.publisher for f in search.fallback_feeds()}


def test_a_host_that_limited_one_feed_is_not_asked_again_through_another(monkeypatch):
    shared = "https://feeds.content.dowjones.io/public/rss/mw_topstories"
    asked = serve(monkeypatch, (429, b""), (301, shared))
    search = searcher(monkeypatch)
    wsj, marketwatch = search.feeds("us-en")[:2]
    assert search.fetch_feed(wsj)["status"] == search.fetch_feed(marketwatch)["status"] == "rate_limited"
    assert asked == [wsj.url, marketwatch.url]
    assert search.fetch_feed(wsj)["status"] == "rate_limited" and len(asked) == 2


# --- Community ------------------------------------------------------------

def dc_row(number, title, posted, shown=None):
    return (f'<tr class="ub-content" data-no="{number}"><td class="gall_num">{shown or number}</td>'
            f'<td class="gall_tit"><a href="/board/view/?id=stock&no={number}">{title}</a>'
            f'<a class="reply_numbox">[1]</a></td><td class="gall_date" title="{posted}">x</td></tr>')


def community(monkeypatch, rows):
    community_sentiment._community_cache._store.clear()

    def get(url, **kwargs):
        if "fmkorea" in url:
            raise OSError("HTTP 430")
        return SimpleNamespace(text=f"<table>{''.join(rows)}</table>", raise_for_status=lambda: None)

    monkeypatch.setattr(community_sentiment.requests, "get", get)
    collector = CommunitySentimentCollector()
    collector._request_delay = 0
    return collector


def test_archived_gallery_is_quarantined_without_a_model_call(monkeypatch):
    collector = community(monkeypatch, [dc_row(6641500, "이전 주식갤러리", "2011-09-26 15:09:00")])
    monkeypatch.setattr(collector, "_analyze_sentiment", lambda titles: pytest.fail("stale posts"))
    result = collector.score()
    details = result["details"]
    assert result["score"] is None and details["active_ranking"] is False
    assert details["sources"]["dcinside"]["status"] == "quarantined_stale"
    assert details["sources"]["dcinside"]["latest_post_at"].startswith("2011-09-26")
    assert details["sources"]["fmkorea"]["status"] == "error" and details["method"] == "no_fresh_posts"


def test_only_recent_numbered_posts_reach_the_model_and_never_the_score(monkeypatch):
    now = datetime.now(community_sentiment.KST)
    fresh, future, old = ((now + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S") for h in (-1, 1, -25))
    collector = community(monkeypatch, [
        dc_row(1, "공지 사항", fresh, shown="공지"), dc_row(2, "오늘 반등", fresh), dc_row(2, "오늘 반등", fresh),
        dc_row(3, "미래 게시글", future), dc_row(4, "어제 게시글", old),
    ])
    seen = []
    monkeypatch.setattr(collector, "_analyze_sentiment", lambda titles: seen.append(titles) or (0.7, "기대"))
    result = collector.score()
    assert seen == [["오늘 반등"]] and result["score"] is None and result["details"]["observed_score"] == 0.7
    post = result["details"]["posts"][0]
    assert post["id"] == "2" and post["source"] == "dcinside" and post["url"].endswith("no=2")
    assert post["published_at"] and post["seen_at"]


# --- Legacy intel scorer --------------------------------------------------

def test_scorer_separates_markets_and_ignores_zero_confidence(db_path):
    add_issue("us_midday", "AMD", "up")
    add_issue("midday", "AMD", "down")
    scorer = intel_scorer.IntelScorer()
    assert scorer.score("AMD", "US")["score"] == 1.0
    assert scorer.score("AMD", "KRX")["score"] == 0.0
    add_issue("us_midday", "NVDA", "up", confidence=0.0)
    assert scorer.score("NVDA", "US") == {
        "score": 0.5, "details": {"raw_score": 0, "issue_count": 1, "note": "all filtered"}}


def test_scorer_uses_each_issue_category_and_its_own_market_history(db_path):
    past = datetime.now(UTC) - timedelta(days=20)
    for _ in range(3):
        add_issue("us_midday", "OLD", category="earnings", accuracy=1.0, created_at=past)
        add_issue("midday", "OLD", category="earnings", accuracy=0.0, created_at=past)
    add_issue("us_midday", "AMD", "up", category="earnings")
    add_issue("us_midday", "AMD", "down", category="policy")
    result = intel_scorer.IntelScorer().score("AMD", "US")
    assert result["details"]["source_accuracy"] == {"earnings": 1.0}
    assert result["score"] > 0.6


def test_scorer_excludes_issues_recorded_after_now(db_path):
    today = datetime.now(intel_scorer.KST).date()
    add_issue(ticker="000001", detection_date=(today + timedelta(days=1)).isoformat())
    add_issue(ticker="000001", created_at=datetime.now(UTC) + timedelta(hours=1), detection_date=today.isoformat())
    assert intel_scorer.IntelScorer().score("000001", "KRX")["details"]["issue_count"] == 0


# --- Legacy price tracker -------------------------------------------------

def tracker(monkeypatch, now, closes):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    asked = []

    class Fetcher:
        def __init__(self, market):
            self.market = market

        def get_ohlcv(self, ticker, start, end):
            asked.append((self.market, ticker))
            days = pd.date_range(start, end)
            frame = pd.DataFrame({"Close": [closes.get(day.date().isoformat()) for day in days]}, index=days)
            return frame.dropna()

    import market_data.us_fetcher
    monkeypatch.setattr(intel_price_tracker, "datetime", Clock)
    monkeypatch.setattr(market_data.us_fetcher, "USFetcher", lambda: Fetcher("US"))
    result = IntelPriceTracker.__new__(IntelPriceTracker)
    result.krx = Fetcher("KRX")
    return result, asked


def prices(issue_id):
    with connection.get_db() as db:
        row = dict(db.execute("SELECT * FROM market_intel_issues WHERE id = ?", (issue_id,)).fetchone())
    return row, [json.loads(row[f"price_{key}_json"] or "{}") for key in
                 ("at_detection", "after_1d", "after_3d", "after_5d")]


def test_us_issue_follows_new_york_sessions_across_a_holiday(db_path, monkeypatch):
    # 02:30 on Thursday in Korea is still Wednesday 2026-12-23 in New York. Christmas is closed.
    issue = add_issue("us_midday", "AMD", created_at=datetime(2026, 12, 23, 17, 30, tzinfo=UTC))
    closes = {"2026-12-22": 100.0, "2026-12-24": 101.0, "2026-12-28": 102.0, "2026-12-29": 103.0,
              "2026-12-30": 104.0, "2026-12-31": 105.0}
    job, asked = tracker(monkeypatch, datetime(2027, 1, 4, tzinfo=UTC), closes)
    assert job.run() == {"updated": 1}
    row, observed = prices(issue)
    assert observed == [{"AMD": 100.0}, {"AMD": 101.0}, {"AMD": 103.0}, {"AMD": 105.0}]
    assert row["accuracy_score"] == 1.0 and {market for market, _ in asked} == {"US"}


def test_krx_target_waits_for_the_close_and_missing_bars_are_not_replaced(db_path, monkeypatch):
    # Thursday 2026-12-24 in Korea. The next session is Monday 2026-12-28.
    issue = add_issue("midday", "005930", created_at=datetime(2026, 12, 24, 2, tzinfo=UTC), baseline={"005930": 100})
    closes = {"2026-12-24": 100}
    job, asked = tracker(monkeypatch, datetime(2026, 12, 28, 6, 0, tzinfo=UTC), closes)
    assert job.run() == {"updated": 0} and asked == []
    job, asked = tracker(monkeypatch, datetime(2026, 12, 28, 7, 0, tzinfo=UTC), closes)
    assert job.run() == {"updated": 0} and asked == [("KRX", "005930")]
    closes["2026-12-28"] = 110
    assert job.run() == {"updated": 1}
    row, observed = prices(issue)
    assert observed == [{"005930": 100}, {"005930": 110}, {}, {}] and row["accuracy_score"] is None


def test_accuracy_needs_a_comparable_price():
    assert IntelPriceTracker._compute_accuracy([{"ticker": "A", "direction": "up"}], {"A": 1}, {"B": 2}) is None


# --- Service --------------------------------------------------------------

def test_issue_market_comes_from_the_scan_and_foreign_symbols_are_dropped(db_path):
    add_issue("us_midday", "005930", confidence=0.9)
    add_issue("midday", "AAPL", confidence=0.9)
    add_issue("us_midday", "AMD", confidence=0.9)
    service = MarketIntelService()
    assert {issue["market"] for issue in service.get_issues()} == {"KRX", "US"}
    picks = service.get_high_confidence_tickers()
    assert picks["KRX"] == [] and [row["ticker"] for row in picks["US"]] == ["AMD"]


def test_manual_scan_only_joins_the_scheduled_swing_window(monkeypatch):
    from pipeline import swing_clock
    asked = []
    monkeypatch.setattr(swing_clock, "tick", lambda m, group: asked.append((m, group)))
    MarketIntelService().run_scan_now("us_midday")
    MarketIntelService().run_scan_now("pre_market")
    assert asked == [("US", "news"), ("KRX", "news")]

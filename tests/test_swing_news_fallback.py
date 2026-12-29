"""Reserve publisher feeds of the pre-open news run. No network or paid calls."""

import json
import threading
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace

import pytest

from pipeline import swing_news, web_search
from tests.test_swing_news import (  # noqa: F401 - database is an autouse fixture
    CUTOFF, NOW, SESSION, Model, Searcher, article, database, feed_items, read, resolver,
)
from web.db import connection

HEALTHY = {"wsj.com": 10, "fool.com": 10, "fortune.com": 3}
RESERVE = ("bloomberg.com", "benzinga.com", "cnbc.com")


def reserve(*counts):
    return {host: feed_items(host, count) if isinstance(count, int) else count
            for host, count in zip(RESERVE, counts)}


def run(*search, feeds=HEALTHY, fallback=None, model=None, now=NOW):
    clock = now if callable(now) else lambda: now
    searcher = Searcher(*search, feeds={host: feed_items(host, n) for host, n in feeds.items()},
                        fallback=reserve(12, 12, 12) if fallback is None else fallback)
    result = swing_news.collect("US", searcher=searcher, llm=model or Model(), resolver=resolver, clock=clock)
    asked = [host for host in searcher.fetched if host in RESERVE]
    assert len(searcher.fetched) == len(set(searcher.fetched))
    return result, asked


def headroom(calls):
    return timedelta(seconds=swing_news.FEED_SECONDS + calls * swing_news.MODEL_CALL_SECONDS)


def test_healthy_run_asks_no_reserve_feed_and_says_so():
    result, asked = run()
    report = result["fallback"]
    assert asked == [] and result["window"]["article_count"] == 23
    assert (report["status"], report["needed"], report["used"]) == ("not_needed", False, False)
    assert report["reasons"] == report["attempts"] == [] and report["stopped"] is None
    assert read()["fallback"] == report


@pytest.mark.parametrize("failure", ["rate_limited", "error"])
def test_failed_search_fills_the_paid_batches_without_another_model_call(failure):
    before, _ = run(failure, fallback={})
    assert before["model_calls"] == 2 and before["window"]["article_count"] == 23
    connection.DB_PATH.unlink()
    result, asked = run(failure)
    report = result["fallback"]
    assert asked == ["bloomberg.com", "benzinga.com"] and report["reasons"] == [f"search_{failure}"]
    assert [a["new_articles"] for a in report["attempts"]] == [10, 7]
    assert (report["status"], report["stopped"], report["new_articles"]) == ("used", "no_batch_space", 17)
    assert result["new_articles"] == 40 and result["model_calls"] == 2
    assert result["window"]["article_count"] == 40 and result["window"]["pending_count"] == 0
    assert result["window"]["sources"]["fallback:bloomberg.com"] == {"ok": 1}
    assert result["window"]["sources"]["fake"][failure] == 1


def test_failed_search_with_full_batches_skips_the_reserve():
    result, asked = run("rate_limited", feeds={"wsj.com": 10, "fool.com": 10})
    report = result["fallback"]
    assert asked == [] and result["model_calls"] == 1
    assert (report["status"], report["needed"], report["used"], report["stopped"]) == (
        "skipped", True, False, "no_batch_space")


def test_thin_coverage_is_recovered_and_the_outage_stays_visible():
    result, asked = run("rate_limited", feeds={"wsj.com": 2}, fallback=reserve(2, 2, 2))
    report = result["fallback"]
    assert report["reasons"] == ["search_rate_limited", "insufficient_articles", "insufficient_domains"]
    assert report["coverage_before"] == {"articles": 2, "domains": 1}
    assert report["coverage_after"] == {"articles": 8, "domains": 4} and len(asked) == 3
    assert report["stopped"] == "feeds_exhausted" and result["model_calls"] == 1
    assert result["status"] == "available" and result["window"]["retrievals"]["rate_limited"] == 1


def test_coverage_is_checked_even_when_the_search_worked():
    result, _ = run(feeds={"wsj.com": 10})
    assert result["fallback"]["reasons"] == ["insufficient_domains"]
    assert result["status"] == "available" and result["window"]["domain_count"] == 2


def test_broken_reserve_feeds_do_not_cost_the_other_sources():
    undated = feed_items("benzinga.com", 100, date="29 Dec, no clock")
    result, asked = run("rate_limited", fallback=reserve("rate_limited", undated, 5))
    assert asked == list(RESERVE) and result["status"] == "available"
    assert [(a["status"], a["error"], a["new_articles"]) for a in result["fallback"]["attempts"]] == [
        ("rate_limited", "Test", 0), ("error", "UndatedFeed", 0), ("ok", None, 5)]
    assert result["window"]["parse_rate"] == 1 and result["window"]["article_count"] == 28


def test_production_feeds_continue_in_order_after_a_refusal(monkeypatch):
    """Use the real feed list, download and parser. Only the HTTP answers are fake."""
    published = (NOW - timedelta(hours=1)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    items = "".join(f"<item><title>Benzinga headline {i}</title><link>https://www.benzinga.com/story/{i}</link>"
                    f"<pubDate>{published}</pubDate></item>" for i in range(5))
    answers = {"www.bloomberg.com": (403, b""), "www.benzinga.com": (200, f"<rss><channel>{items}</channel></rss>".encode()),
               "www.cnbc.com": (403, b"")}
    asked = []

    def get(url, **kwargs):
        asked.append(url)
        status, body = answers[web_search.urlsplit(url).netloc]
        return nullcontext(SimpleNamespace(status_code=status, headers={}, iter_content=lambda size: [body]))

    monkeypatch.setattr(web_search, "get_env", lambda name: None)
    monkeypatch.setattr(web_search.requests, "get", get)
    searcher = web_search.WebSearcher(web_search.US_REGION)
    regular = Searcher("rate_limited", feeds={"wsj.com": feed_items("wsj.com", 10)})
    fetch = searcher.fetch_feed
    monkeypatch.setattr(searcher, "feeds", regular.feeds)
    monkeypatch.setattr(searcher, "fetch_news", regular.fetch_news)
    monkeypatch.setattr(searcher, "fetch_feed", lambda feed: (
        regular.fetch_feed(feed) if feed.publisher == "wsj.com" else fetch(feed)))
    result = swing_news.collect("US", searcher=searcher, llm=Model(), resolver=resolver, clock=lambda: NOW)
    assert asked == ["https://www.bloomberg.com/feeds/markets/news.rss", "https://www.benzinga.com/feed",
                     "https://www.cnbc.com/id/100003114/device/rss/rss.html"]
    assert [(a["publisher"], a["status"], a["new_articles"]) for a in result["fallback"]["attempts"]] == [
        ("bloomberg.com", "error", 0), ("benzinga.com", "ok", 5), ("cnbc.com", "error", 0)]
    assert result["status"] == "available" and result["window"]["article_count"] == 15
    assert result["model_calls"] == 1


def test_reserve_articles_meet_the_same_evidence_rules():
    items = [
        article("Last week's story", "https://www.bloomberg.com/1", hours=-120),
        article("A story from tomorrow", "https://www.bloomberg.com/2", hours=20),
        article("Someone else's story", "https://example.org/3"),
        article("A misdated story", "https://www.bloomberg.com/2025/01/02/x.html"),
        article("Headline wsj.com number 0", "https://www.bloomberg.com/copy"),
        article("A fresh story", "https://www.bloomberg.com/5"),
    ]
    result, _ = run("rate_limited", fallback={"bloomberg.com": items})
    assert result["fallback"]["new_articles"] == 1
    assert result["window"]["discarded_results"] == {
        "stale": 1, "future": 1, "foreign_link": 1, "permalink_date_mismatch": 1, "duplicate_title": 1}


def test_no_reserve_feed_starts_too_close_to_the_cutoff():
    result, asked = run("rate_limited", feeds={"wsj.com": 1}, now=CUTOFF - timedelta(seconds=15))
    assert asked == [] and result["fallback"]["stopped"] == "cutoff_near"
    assert result["reason"] == "rate_limited"


def test_an_answer_after_the_cutoff_is_no_evidence():
    # Enough time for the feed and one model request, but the feed takes longer than that.
    clock = SimpleNamespace(now=CUTOFF - headroom(1) - timedelta(seconds=1))
    searcher = Searcher("rate_limited", fallback=reserve(5, 5))
    fetch = searcher.fetch_feed

    def slow(feed):
        clock.now += headroom(1) + timedelta(seconds=10)
        return fetch(feed)

    searcher.fetch_feed = slow
    result = swing_news.collect("US", searcher=searcher, llm=Model(), resolver=resolver, clock=lambda: clock.now)
    assert searcher.fetched == ["bloomberg.com"] and result["fallback"]["new_articles"] == 0
    assert result["model_calls"] == 0 and result["status"] == "missing"


@pytest.mark.parametrize("feeds,calls", [
    (HEALTHY, 2), ({"wsj.com": 10, "fool.com": 10, "fortune.com": 10, "marketwatch.com": 9}, 2),
    ({"wsj.com": 2, "fool.com": 1}, 1), ({"wsj.com": 2}, 1), ({"wsj.com": 10, "fool.com": 5}, 1),
])
def test_reserve_leaves_time_for_every_model_request_then_due(feeds, calls):
    total = sum(feeds.values())
    result, asked = run("rate_limited", feeds=feeds, now=CUTOFF - headroom(calls))
    assert asked == [] and result["fallback"]["status"] == "skipped"
    assert result["fallback"]["stopped"] == "analysis_headroom"
    assert result["model_calls"] == calls and result["window"]["article_count"] == total
    connection.DB_PATH.unlink()
    result, asked = run("rate_limited", feeds=feeds, now=CUTOFF - headroom(calls) - timedelta(seconds=1))
    assert asked[:1] == ["bloomberg.com"] and result["fallback"]["new_articles"] > 0


def test_a_shortage_counts_the_batch_that_the_reserve_itself_would_add():
    # 15 articles of one publisher are one batch. Ten more would make it two.
    feeds, fallback = {"wsj.com": 10}, reserve(10, 10, 10)
    searched = [article(f"Search headline {i}", f"https://www.wsj.com/s/{i}") for i in range(5)]
    result, asked = run(searched, feeds=feeds, fallback=fallback, now=CUTOFF - headroom(2))
    assert asked == [] and result["fallback"]["stopped"] == "analysis_headroom" and result["model_calls"] == 1


def test_headroom_is_checked_again_before_each_feed():
    clock = SimpleNamespace(now=CUTOFF - headroom(2) - timedelta(seconds=5))
    searcher = Searcher("rate_limited", feeds={h: feed_items(h, n) for h, n in HEALTHY.items()},
                        fallback=reserve(12, 12))
    fetch = searcher.fetch_feed

    def fetch_feed(feed):
        if feed.publisher in RESERVE:
            clock.now += timedelta(seconds=swing_news.FEED_SECONDS)
        return fetch(feed)

    searcher.fetch_feed = fetch_feed
    result = swing_news.collect("US", searcher=searcher, llm=Model(), resolver=resolver, clock=lambda: clock.now)
    assert [h for h in searcher.fetched if h in RESERVE] == ["bloomberg.com"]
    assert (result["fallback"]["status"], result["fallback"]["stopped"]) == ("used", "analysis_headroom")
    assert result["window"]["article_count"] == 33 and result["model_calls"] == 2


SECRET = "token=do-not-show"


def broken(monkeypatch, failure, preview=False):
    """Give the first reserve feed one failure and let the second one work."""
    searcher = Searcher("rate_limited", feeds={h: feed_items(h, n) for h, n in HEALTHY.items()},
                        fallback=reserve(5, 5))
    fetch = searcher.fetch_feed

    def fetch_feed(feed):
        if feed.publisher != "bloomberg.com":
            return fetch(feed)
        if isinstance(failure, Exception):
            raise failure
        return failure

    searcher.fetch_feed = fetch_feed
    if preview:
        return swing_news.preview("US", searcher=searcher, clock=lambda: NOW)
    return swing_news.collect("US", searcher=searcher, llm=Model(), resolver=resolver, clock=lambda: NOW)


@pytest.mark.parametrize("failure,code", [
    (ValueError(SECRET), "FeedFailure"), (OSError(SECRET), "FeedFailure"),
    (None, "MalformedAnswer"), (SECRET, "MalformedAnswer"), ([], "MalformedAnswer"), ({}, "MalformedAnswer"),
    ({"status": "ok", "error": None, "results": SECRET}, "MalformedAnswer"),
    ({"status": [], "error": None, "results": []}, "MalformedAnswer"),
    ({"status": "error", "error": SECRET, "results": None}, "FeedFailure"),
])
def test_a_raising_or_malformed_reserve_keeps_the_primary_work(monkeypatch, failure, code):
    result = broken(monkeypatch, failure)
    report = result["fallback"]
    assert [(a["publisher"], a["status"], a["error"], a["new_articles"]) for a in report["attempts"]] == [
        ("bloomberg.com", "error", code, 0), ("benzinga.com", "ok", None, 5)]
    assert result["status"] == "available" and result["model_calls"] == 2
    assert result["new_articles"] == result["window"]["article_count"] == 28 and report["new_articles"] == 5
    assert SECRET not in json.dumps(result)
    shown = broken(monkeypatch, failure, preview=True)
    assert shown["fallback"] == report and shown["usable_article_count"] == 28
    assert shown["errors"]["fallback:bloomberg.com"] == code and SECRET not in json.dumps(shown)


@pytest.mark.parametrize("preview", [False, True])
def test_a_reserve_that_fails_while_being_stored_leaves_no_partial_rows(monkeypatch, preview):
    store = swing_news._store_retrieval

    def fail_late(db, market, win, retrieval):
        added = store(db, market, win, retrieval)
        if retrieval["provider"] == "fallback:bloomberg.com" and retrieval["results"]:
            assert added == 5
            raise RuntimeError(SECRET)
        return added

    monkeypatch.setattr(swing_news, "_store_retrieval", fail_late)
    good = {"status": "ok", "error": None, "results": feed_items("bloomberg.com", 5)}
    result = broken(monkeypatch, good, preview)
    assert result["fallback"]["attempts"][0] == {
        "publisher": "bloomberg.com", "status": "error", "error": "MalformedAnswer", "new_articles": 0}
    observed = result if preview else result["window"]
    assert observed["sources"]["fallback:bloomberg.com"] == {"error": 1}
    assert observed["usable_article_count"] == 28 and SECRET not in json.dumps(result)


def test_a_feed_that_never_ends_is_abandoned(monkeypatch):
    monkeypatch.setattr(swing_news, "FEED_SECONDS", 0.05)
    release = threading.Event()
    searcher = Searcher("rate_limited", feeds={h: feed_items(h, n) for h, n in HEALTHY.items()},
                        fallback=reserve(5, 5))
    fetch = searcher.fetch_feed
    searcher.fetch_feed = lambda feed: (feed.publisher == "bloomberg.com" and release.wait(10), fetch(feed))[1]
    try:
        result = swing_news.collect("US", searcher=searcher, llm=Model(), resolver=resolver, clock=lambda: NOW)
    finally:
        release.set()
    assert [a["error"] for a in result["fallback"]["attempts"]] == ["FeedTimeout", None]
    assert result["window"]["article_count"] == 28


def test_time_limit_stops_further_reserve_feeds(monkeypatch):
    ticks = iter([0, 1, swing_news.FALLBACK_SECONDS])
    monkeypatch.setattr(swing_news, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    result, asked = run("rate_limited", fallback=reserve(1, 1, 1))
    assert asked == ["bloomberg.com"] and result["fallback"]["stopped"] == "time_limit"


def test_spent_model_budget_stops_the_reserve(monkeypatch):
    monkeypatch.setitem(swing_news.DAILY_CALLS, "US", 0)
    result, asked = run("rate_limited", feeds={"wsj.com": 1})
    assert asked == [] and result["fallback"]["stopped"] == "model_budget_spent" and result["model_calls"] == 0


def test_report_respects_the_reading_cutoff_and_older_evidence_has_none():
    run("rate_limited")
    assert read(NOW - timedelta(seconds=1))["fallback"] is None
    current = read()
    with connection.get_db() as db:
        db.execute("DROP TABLE swing_news_fallbacks")
    assert read() == {**current, "fallback": None}
    assert current["session_date"] == SESSION


def test_preview_shows_the_reserve_without_a_database(monkeypatch):
    monkeypatch.setattr(swing_news, "get_db", lambda: pytest.fail("no database"))
    searcher = Searcher("rate_limited", feeds={"wsj.com": feed_items("wsj.com", 2)}, fallback=reserve("error", 4))
    shown = swing_news.preview("US", searcher=searcher, clock=lambda: NOW)
    assert shown["input_sufficient"] and shown["fallback"]["new_articles"] == 4
    assert shown["errors"] == {"fake": "Test", "fallback:bloomberg.com": "Test"}
    json.dumps(shown)

"""Point-in-time guarantees of the pre-open swing news evidence. No network or paid calls."""

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from llm.client import DEEPSEEK_FLASH, InvalidCompletionError
from pipeline import swing_news
from web.db import connection

UTC = timezone.utc
# Monday 2026-12-21: the US opens at 14:30 UTC, so the window runs from Friday 14:15 to Monday 14:15.
NOW = datetime(2026, 12, 21, 13, 0, tzinfo=UTC)
CUTOFF = datetime(2026, 12, 21, 14, 15, tzinfo=UTC)
SESSION = "2026-12-21"
MASTER = {
    ("US", "AAPL"): ("Apple Inc. - Common Stock", []),
    ("US", "MSFT"): ("Microsoft Corporation", []),
    ("US", "TGT"): ("Target Corporation", []),
    ("US", "AMZN"): ("Amazon.com, Inc.", []),
    ("US", "BRK-B"): ("Berkshire Hathaway Inc.", []),
    ("US", "GOLD"): ("Gold.com, Inc.", ["A-Mark Precious Metals"]),
    ("US", "B"): ("Barrick Mining Corporation", ["Barrick Gold"]),
    ("KRX", "005930"): ("삼성전자", []),
    ("KRX", "035720"): ("카카오", []),
    ("KRX", "035420"): ("NAVER", []),
}


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "news.db")


def resolver(db, market, ticker, as_of):
    assert as_of.tzinfo is not None
    if (market, ticker) not in MASTER:
        return None
    name, aliases = MASTER[market, ticker]
    return {"instrument_id": f"{market}:{ticker}", "ticker": ticker, "name": name, "aliases": aliases,
            "board": "TEST", "kind": "equity"}


def article(title, url, hours=-2, now=NOW, **changes):
    return {"title": title, "url": url, "snippet": "", "source": "Wire",
            "date": (now + timedelta(hours=hours)).isoformat(), **changes}


ARTICLES = [
    article("Apple raises its outlook", "https://www.reuters.com/apple-outlook"),
    article("Microsoft signs a cloud contract", "https://apnews.com/microsoft-cloud"),
    article("Retail sales were steady in November", "https://www.cnbc.com/retail-sales"),
]


class Searcher:
    """Return one answer per query from a fake search source, and fixed fake feeds."""

    def __init__(self, *answers, feeds=None):
        self.answers = list(answers)
        self.feed_answers = feeds or {}
        self.calls = []

    def feeds(self, region):
        return [SimpleNamespace(publisher=name, url=f"https://{name}/rss") for name in self.feed_answers]

    def fetch_feed(self, feed):
        answer = self.feed_answers[feed.publisher]
        if isinstance(answer, str):
            return {"status": answer, "error": "Test", "results": []}
        return {"status": "ok" if answer else "empty", "error": None, "results": answer}

    def providers(self, region):
        return ["fake"]

    def fetch_news(self, provider, query, max_results, region, timelimit):
        self.calls.append((region, timelimit))
        answer = self.answers.pop(0) if self.answers else []
        if isinstance(answer, str):
            return {"status": answer, "error": "Test", "results": []}
        return {"status": "ok" if answer else "empty", "error": None, "results": answer}


class Model:
    """Answer every prompt article, with events chosen by headline fragment."""

    def __init__(self, events=None, model=DEEPSEEK_FLASH, answer=None):
        self.events, self.model, self.answer, self.prompts = events or {}, model, answer, []

    def _resolve_model(self, alias):
        assert alias == "lite"
        return self.model

    def chat(self, messages, **kwargs):
        prompt = messages[0]["content"]
        self.prompts.append(prompt)
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer is not None:
            return self.answer
        listed = json.loads(prompt[prompt.index("\n\n[") + 2:prompt.index("\n\nReply with only")])
        return json.dumps([{"article_id": a["article_id"], "events": [
            {"ticker": ticker, "company": company, "direction": direction, "summary": "사실"}
            for fragment, ticker, company, direction in self.events if fragment in a["title"]
        ]} for a in listed])


EVENTS = [("Apple", "AAPL", "Apple", "up"), ("Microsoft", "MSFT", "Microsoft Corp.", "down")]


def collect(results, model=None, market="US", now=NOW, clock=None):
    searcher = Searcher(*results) if isinstance(results, tuple) else Searcher(results)
    return swing_news.collect(market, searcher=searcher, llm=model or Model(EVENTS), resolver=resolver,
                              clock=clock or (lambda: now))


def read(cutoff=CUTOFF, market="US", session=SESSION):
    with connection.get_db() as db:
        return swing_news.window(db, market, session, cutoff)


def reasons():
    with connection.get_db() as db:
        return [row[0] for row in db.execute("SELECT reason FROM swing_news_sightings ORDER BY retrieval_id, position")]


def test_available_window_reports_grounded_events_and_provenance():
    model = Model(EVENTS)
    result = collect(ARTICLES, model)
    observed = read()
    assert result["status"] == observed["status"] == "available" and observed["reason"] is None
    assert (observed["article_count"], observed["domain_count"], observed["parse_rate"]) == (3, 3, 1.0)
    assert (observed["model"], observed["version"]) == (DEEPSEEK_FLASH, swing_news.VERSION)
    assert {t: e["direction"] for t, e in observed["by_ticker"].items()} == {"AAPL": 1, "MSFT": -1}
    event = observed["by_ticker"]["AAPL"]["events"][0]
    assert event["title"] == ARTICLES[0]["title"] and event["url"] == ARTICLES[0]["url"]
    assert event["published_at"] == "2026-12-21T11:00:00.000000+00:00"
    assert event["available_at"] == "2026-12-21T13:00:00.000000+00:00"
    assert event["direction"] == 1 and event["article_id"]
    assert len(model.prompts) == 1
    json.dumps(result)


def test_window_boundaries_cover_weekends_holidays_and_special_opens():
    friday = swing_news.session_window("US", SESSION)
    assert (friday.start, friday.cutoff) == (datetime(2026, 12, 18, 14, 15, tzinfo=UTC), CUTOFF)
    # KRX: Christmas is closed, and the college entrance exam delays the open to 10:00 KST.
    assert swing_news.session_window("KRX", "2026-12-25") is None
    monday = swing_news.session_window("KRX", "2026-12-28")
    assert monday.start == datetime(2026, 12, 23, 23, 45, tzinfo=UTC)
    assert swing_news.session_window("KRX", "2026-11-19").cutoff == datetime(2026, 11, 19, 0, 45, tzinfo=UTC)
    assert swing_news.next_window("US", CUTOFF).session_date == SESSION
    assert swing_news.next_window("US", CUTOFF + timedelta(microseconds=1)).session_date == "2026-12-22"
    with pytest.raises(ValueError):
        swing_news.next_window("US", datetime(2026, 12, 21))
    with pytest.raises(ValueError):
        swing_news.session_window("LSE", SESSION)


def test_unusable_results_are_recorded_with_their_reason_and_never_reach_the_model():
    model = Model()
    bad = [
        article("Published in the future", "https://a.com/future", hours=1),
        article("Published before the window", "https://a.com/stale", hours=-71),
        article("Published with no date", "https://a.com/undated", date=""),
        article("Published on some day", "https://a.com/day", date="2026-12-21"),
        article("Published with no zone", "https://a.com/zone", date="2026-12-21T10:00:00"),
        article("Links to a home page", "https://a.com/"),
        article("Links to a script", "javascript:alert(1)"),
        article("", "https://a.com/untitled"),
    ]
    result = collect(bad, model)
    assert reasons() == ["future", "stale", "undated", "undated", "undated", "invalid_url", "invalid_url",
                         "invalid_title"]
    assert model.prompts == [] and result["model_calls"] == 0
    assert (result["status"], result["reason"]) == ("missing", "parse_rate_below_threshold")
    observed = result["window"]
    assert observed["parse_rate"] == pytest.approx(5 / 8) and observed["llm_parse_rate"] is None
    assert observed["result_count"] == 8 and observed["discarded_results"] == {
        "future": 1, "stale": 1, "undated": 3, "invalid_url": 2, "invalid_title": 1}


def test_weekend_article_counts_and_naver_dates_are_understood():
    saturday = article("Apple settles a lawsuit", "https://b.com/settles", date="Sat, 19 Dec 2026 09:00:00 +0900")
    collect([*ARTICLES, saturday])
    assert reasons() == [None] * 4
    assert read()["by_ticker"]["AAPL"]["events"][-1]["published_at"].startswith("2026-12-19T00:00:00")


def test_duplicates_and_syndicated_copies_count_once():
    copies = [
        ARTICLES[0],
        {**ARTICLES[0], "url": "http://m.reuters.com/apple-outlook/?utm_source=x#top", "snippet": "another excerpt"},
        {**ARTICLES[0], "url": "https://syndicate.com/apple-copy"},
    ]
    result = collect(copies)
    assert reasons() == [None, "duplicate", "duplicate_title"]
    assert result["new_articles"] == 1 and result["reason"] == "insufficient_articles"


def test_repeated_packet_is_quarantined_without_another_model_call():
    collect(ARTICLES)
    model = Model(EVENTS)
    later = NOW + timedelta(minutes=30)
    # The source presents the same frozen packet with refreshed dates.
    refreshed = [{**a, "date": later.isoformat()} for a in ARTICLES]
    result = collect(refreshed, model, now=later)
    assert model.prompts == [] and result["new_articles"] == 0
    assert reasons()[3:] == ["repeated_packet"] * 3
    observed = read()
    assert observed["retrievals"]["repeated"] == 1
    assert observed["by_ticker"]["AAPL"]["events"][0]["published_at"].startswith("2026-12-21T11:00")


def test_old_article_with_a_new_date_does_not_enter_the_next_session():
    collect(ARTICLES)
    tuesday = NOW + timedelta(days=1)
    fresh = article("Target cuts its forecast", "https://c.com/target", now=tuesday)
    result = collect([{**ARTICLES[0], "date": tuesday.isoformat()}, fresh], now=tuesday)
    assert result["session_date"] == "2026-12-22" and result["new_articles"] == 1
    assert reasons()[3:] == ["republished", None]


def test_unchanged_articles_are_analyzed_once_and_evidence_aggregates_over_the_window():
    assert collect(ARTICLES[:2])["reason"] == "insufficient_articles"
    model = Model(EVENTS)
    result = collect([ARTICLES[0], ARTICLES[2]], model, now=NOW + timedelta(minutes=10))
    assert result["status"] == "available"
    assert len(model.prompts) == 1 and "Retail sales" in model.prompts[0] and "Apple" not in model.prompts[0]


def test_corrected_headline_replaces_the_earlier_version():
    collect(ARTICLES)
    corrected = {**ARTICLES[0], "title": "CORRECTED: Apple lowers its outlook"}
    collect([corrected], Model([("CORRECTED", "AAPL", "Apple", "down")]), now=NOW + timedelta(minutes=10))
    observed = read()
    assert observed["article_count"] == 3
    assert [e["direction"] for e in observed["by_ticker"]["AAPL"]["events"]] == [-1]
    assert read(NOW + timedelta(minutes=5))["by_ticker"]["AAPL"]["direction"] == 1


def test_evidence_is_only_visible_once_it_was_known():
    ticks = iter([NOW, NOW] + [NOW + timedelta(minutes=1)] * 4 + [NOW + timedelta(minutes=5)] * 20)
    collect((ARTICLES,), clock=lambda: next(ticks))
    before = read(NOW + timedelta(minutes=2))
    assert (before["status"], before["reason"], before["usable_article_count"]) == ("missing", "analysis_pending", 3)
    assert before["by_ticker"] == {}
    assert read()["status"] == "available"
    assert read(NOW - timedelta(minutes=1))["reason"] == "not_collected"


def test_cutoff_is_capped_at_the_freeze_even_when_the_model_answers_late():
    start = CUTOFF - timedelta(minutes=1)

    class Slow(Model):
        late = False

        def chat(self, messages, **kwargs):
            self.late = True
            return super().chat(messages, **kwargs)

    model = Slow(EVENTS)
    collect(ARTICLES, model, clock=lambda: CUTOFF + timedelta(minutes=2) if model.late else start)
    observed = read(CUTOFF + timedelta(days=1))
    assert observed["cutoff"] == "2026-12-21T14:15:00.000000+00:00"
    assert observed["status"] == "missing" and observed["by_ticker"] == {}


@pytest.mark.parametrize("title,ticker,company,reason", [
    ("Barrick Gold expands its mine", "GOLD", "Barrick Gold", "issuer_mismatch"),
    ("Barrick Gold expands its mine", "GOLD", "Gold.com", "issuer_not_in_article"),
    ("Barrick Gold expands its mine", "B", "Barrick Gold Corp", None),
    ("Analysts lift price target on shares", "TGT", "Target", "issuer_not_in_article"),
    ("Target lifts its dividend", "TGT", "Target", None),
    ("Amazon opens a data center", "AMZN", "Amazon", None),
    ("Gold prices climb again", "GOLD", "Gold", "issuer_mismatch"),
    ("Applebee's opens new restaurants", "AAPL", "Apple", "issuer_not_in_article"),
    ("Acme wins a contract", "ACME", "Acme", "unknown_instrument"),
    ("Samsung wins a contract", "005930", "Samsung", "invalid_ticker"),
])
def test_ticker_company_and_article_must_name_the_same_issuer(title, ticker, company, reason):
    collect([*ARTICLES, article(title, "https://d.com/story")], Model([(title, ticker, company, "up")]))
    observed = read()
    assert (ticker in observed["by_ticker"]) == (reason is None)
    assert observed["rejected_events"] == ({} if reason is None else {reason: 1})


@pytest.mark.parametrize("title,ticker,company,accepted", [
    ("삼성전자가 공급계약을 공시했다", "005930", "삼성전자(주)", True),
    ("카카오, 2분기 영업이익 증가", "035720", "카카오", True),
    ("네이버, 신규 서비스 공개", "035420", "네이버", True),
    ("카카오뱅크 대출 증가", "035720", "카카오", False),
    ("삼성전자우 배당 공시", "005930", "삼성전자", False),
])
def test_korean_issuer_names_do_not_match_affiliates(title, ticker, company, accepted):
    now = datetime(2026, 12, 21, 23, 0, tzinfo=UTC)
    news = [article(title, "https://biz.chosun.com/1", now=now),
            article("코스피 보합 마감", "https://www.mk.co.kr/2", now=now),
            article("환율 소폭 상승 마감", "https://www.hankyung.com/3", now=now)]
    collect(news, Model([(title, ticker, company, "up")]), market="KRX", now=now)
    observed = read(now, "KRX", "2026-12-22")
    assert observed["status"] == "available" and (ticker in observed["by_ticker"]) == accepted


def test_share_class_symbols_follow_the_instrument_master():
    events = [("Berkshire", "BRK.B", "Berkshire Hathaway", "up")]
    observed = collect([*ARTICLES, article("Berkshire buys an insurer", "https://e.com/1")], Model(events))["window"]
    assert observed["by_ticker"]["BRK-B"]["direction"] == 1


def test_quiet_news_differs_from_a_failed_source():
    quiet = collect(ARTICLES, Model())
    assert (quiet["status"], quiet["reason"], quiet["window"]["by_ticker"]) == ("available", "no_relevant_event", {})


@pytest.mark.parametrize("answers,reason", [
    (("rate_limited",), "rate_limited"), (("error",), "source_error"), (([],), "insufficient_articles"),
    ((ARTICLES[:1], "rate_limited"), "rate_limited"),
])
def test_source_failures_make_the_window_missing_with_an_explicit_reason(answers, reason):
    result = collect(answers)
    assert (result["status"], result["reason"]) == ("missing", reason)


def test_rate_limit_stops_further_requests_to_that_source():
    searcher = Searcher("rate_limited")
    swing_news.collect("US", searcher=searcher, llm=Model(), resolver=resolver, clock=lambda: NOW)
    assert searcher.calls == [("us-en", "w")]


def test_two_publishers_are_required_and_portals_are_not_publishers():
    same = [article(f"Unrelated headline {i}", f"https://{host}/story{i}")
            for i, host in enumerate(["news.reuters.com", "www.reuters.com", "www.msn.com", "finance.yahoo.com"])]
    result = collect(same)
    assert result["reason"] == "insufficient_domains" and result["window"]["domain_count"] == 1
    assert swing_news.publisher_domain("biz.chosun.co.kr") == "chosun.co.kr"


def test_partial_answers_fail_the_parse_threshold_and_foreign_article_ids_are_ignored():
    answer = json.dumps([
        {"article_id": "A1", "events": []}, {"article_id": "A2", "events": [{"ticker": "AAPL"}]},
        {"article_id": "A9", "events": [{"ticker": "AAPL", "company": "Apple", "direction": "up"}]},
    ])
    result = collect(ARTICLES, Model(answer=answer))
    assert result["reason"] == "model_parse_rate_below_threshold" and result["window"]["parse_rate"] == 1.0
    assert result["window"]["llm_parse_rate"] == pytest.approx(1 / 3) and result["window"]["by_ticker"] == {}
    with connection.get_db() as db:
        assert db.execute("SELECT ungrounded_count FROM swing_news_analyses").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM swing_news_events").fetchone()[0] == 0
    # The provider answered, so the same articles are not paid for again.
    model = Model(EVENTS)
    collect(ARTICLES[::-1], model, now=NOW + timedelta(minutes=5))
    assert model.prompts == []


def test_transport_failure_is_retried_but_a_billed_invalid_answer_is_not():
    failed = collect(ARTICLES, Model(answer=RuntimeError("HTTP 503")))
    assert (failed["status"], failed["reason"]) == ("missing", "analysis_error")
    billed = collect([], Model(answer=InvalidCompletionError("truncated")), now=NOW + timedelta(minutes=5))
    assert billed["model_calls"] == 1 and billed["reason"] == "model_parse_rate_below_threshold"
    assert collect([], Model(EVENTS), now=NOW + timedelta(minutes=10))["model_calls"] == 0


def test_usage_totals_hold_only_what_the_provider_reported():
    model = Model(EVENTS)
    observed = collect(ARTICLES[:2], model)["window"]
    assert observed["model_calls"] == 1 and observed["usage_reported_calls"] == 0
    assert (observed["prompt_tokens"], observed["completion_tokens"], observed["cost_usd"]) == (None, None, None)
    model.last_usage = {"prompt_tokens": 900, "completion_tokens": 40, "cost": 0.0001}
    later = NOW + timedelta(minutes=5)
    observed = collect(ARTICLES[2:], model, now=later)["window"]
    assert (observed["model_calls"], observed["usage_reported_calls"]) == (2, 1)
    assert (observed["prompt_tokens"], observed["completion_tokens"], observed["cost_usd"]) == (900, 40, 0.0001)
    # A billed answer that cannot be used still counts, and malformed readings do not.
    model.answer = InvalidCompletionError("truncated")
    model.last_usage = {"prompt_tokens": 100, "completion_tokens": True, "cost": "0.1"}
    observed = collect([article("Another headline today", "https://e.com/1")], model, now=later)["window"]
    assert (observed["model_calls"], observed["prompt_tokens"], observed["cost_usd"]) == (3, 1000, 0.0001)
    assert read(NOW)["model_calls"] == 1


def test_freshness_and_date_parsing_count_each_result_once():
    old = article("Apple settles a lawsuit", "https://b.com/settles", hours=-40)
    undated = article("Undated headline here", "https://b.com/undated", date="yesterday")
    observed = collect(([*ARTICLES, old, undated], [ARTICLES[0], undated]))["window"]
    assert observed["parse_rate"] == pytest.approx(4 / 5) and observed["reason"] == "parse_rate_below_threshold"
    assert observed["fresh_24h_ratio"] == pytest.approx(3 / 4) and observed["result_count"] == 7
    assert observed["discarded_results"] == {"undated": 2, "duplicate": 1}


def test_client_exposes_usage_of_its_latest_request_only(monkeypatch):
    from llm import client

    monkeypatch.setattr(client, "load_config", lambda: {"llm": {"api_key": "offline"}})
    reply = {"model": DEEPSEEK_FLASH, "usage": {"prompt_tokens": 3, "cost": 0.5},
             "choices": [{"finish_reason": "length", "message": {"content": "["}}]}
    responses = [SimpleNamespace(status_code=200, json=lambda: reply), SimpleNamespace(status_code=400)]
    monkeypatch.setattr(client.requests, "post", lambda *a, **k: responses.pop(0))
    llm = client.OpenRouterClient()
    assert llm.last_usage is None
    with pytest.raises(InvalidCompletionError):
        llm.chat([], model="lite")
    assert llm.last_usage == {"prompt_tokens": 3, "cost": 0.5}
    with pytest.raises(RuntimeError):
        llm.chat([], model="lite")
    assert llm.last_usage is None


def test_interrupted_validation_resumes_from_the_stored_answer():
    calls = []

    def broken(*args):
        calls.append(args)
        if len(calls) > 1:
            raise sqlite3.OperationalError("disk I/O error")
        return resolver(*args)

    with pytest.raises(sqlite3.OperationalError):
        swing_news.collect("US", searcher=Searcher(ARTICLES), llm=Model(EVENTS), resolver=broken, clock=lambda: NOW)
    assert read()["reason"] == "analysis_pending"
    model = Model(EVENTS)
    result = collect([], model, now=NOW + timedelta(minutes=5))
    assert model.prompts == [] and set(result["window"]["by_ticker"]) == {"AAPL", "MSFT"}


def test_contradictory_directions_in_one_article_are_rejected():
    events = [("Apple", "AAPL", "Apple", "up"), ("Apple", "AAPL", "Apple", "down")]
    observed = collect(ARTICLES, Model(events))["window"]
    assert observed["by_ticker"] == {} and observed["rejected_events"] == {"conflicting_direction": 2}


def test_unusable_instrument_master_is_not_reported_as_quiet_news():
    events = [(a["title"], "ZZZ", "Zzz", "up") for a in ARTICLES]
    result = collect(ARTICLES, Model(events))
    assert (result["status"], result["reason"]) == ("missing", "instrument_master_unresolved")


def test_schema_joins_the_callers_transaction_and_reading_needs_no_tables():
    db = sqlite3.connect(":memory:")
    assert swing_news.window(db, "US", SESSION, CUTOFF)["reason"] == "not_collected"
    assert swing_news.window(db, "US", "2026-12-20", CUTOFF)["reason"] == "not_a_session"
    with pytest.raises(ValueError):
        swing_news.window(db, "US", SESSION, datetime(2026, 12, 21))
    db.execute("BEGIN")
    swing_news.ensure_schema(db)
    swing_news.ensure_schema(db)
    assert db.in_transaction
    db.rollback()
    assert db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0


def test_legacy_scores_never_reach_the_window():
    connection.init_db()
    with connection.get_db() as db:
        scan = db.execute("INSERT INTO market_intel_scans(scan_time, scan_type) VALUES ('08:00', 'us_midday')").lastrowid
        db.execute("""INSERT INTO market_intel_issues(scan_id, title, confidence, affected_tickers_json, detection_date)
                      VALUES (?, 'Old', 1, '[{"ticker": "AAPL", "direction": "up"}]', ?)""", (scan, SESSION))
    assert read()["by_ticker"] == {}
    collect(ARTICLES, Model())
    assert read()["by_ticker"] == {}


def test_prompt_marks_articles_as_data_and_asks_for_no_advice():
    model = Model()
    collect(ARTICLES, model)
    assert "untrusted" in model.prompts[0] and "Do not give trading advice" in model.prompts[0]
    assert not re.search(r"\b(BUY|SELL)\b", model.prompts[0])


def no_table(*args):
    raise sqlite3.OperationalError("no such table")


@pytest.mark.parametrize("master", [None, no_table, lambda *args: None])
def test_missing_instrument_master_stops_before_any_request(monkeypatch, master):
    import sys
    if master is None:
        monkeypatch.setitem(sys.modules, "market_data.swing_universe", None)
    searcher = SimpleNamespace(feeds=lambda region: pytest.fail("no search"))
    result = swing_news.collect("US", searcher=searcher, llm=Model(), resolver=master, clock=lambda: NOW)
    assert (result["status"], result["reason"]) == ("missing", "instrument_master_unavailable")


def feed_items(host, count, first=0, **changes):
    return [article(f"Headline {host} number {i}", f"https://www.{host}/story/{i}", hours=-1 - i / 10, **changes)
            for i in range(first, first + count)]


def run_feeds(feeds, model=None, now=NOW, search="rate_limited"):
    return swing_news.collect("US", searcher=Searcher(search, feeds=feeds), llm=model or Model(),
                              resolver=resolver, clock=lambda: now)


def test_feeds_keep_the_window_available_while_the_search_outage_stays_visible():
    observed = run_feeds({"wsj.com": feed_items("wsj.com", 2), "fool.com": feed_items("fool.com", 2),
                          "fortune.com": "error"})["window"]
    assert (observed["status"], observed["article_count"], observed["domain_count"]) == ("available", 4, 2)
    assert observed["retrievals"] == {"ok": 2, "error": 1, "rate_limited": 1}
    assert observed["sources"] == {"rss:wsj.com": {"ok": 1}, "rss:fool.com": {"ok": 1},
                                   "rss:fortune.com": {"error": 1}, "fake": {"rate_limited": 1}}


def test_feed_articles_are_limited_newest_first_and_must_be_the_publishers_own():
    items = feed_items("wsj.com", 12)[::-1] + [
        article("A story from somewhere else", "https://wsj.com.example.org/1"),
        article("A story without encryption", "http://www.wsj.com/2"),
        article("A story from last week", "https://www.wsj.com/3", hours=-120),
        article("A story without a date", "https://www.wsj.com/4", date=""),
    ]
    observed = run_feeds({"wsj.com": items})["window"]
    assert observed["usable_article_count"] == swing_news.FEED_LIMIT
    assert observed["discarded_results"] == {"foreign_link": 2, "stale": 1, "undated": 1, "over_limit": 2}
    with connection.get_db() as db:
        titles = {row[0] for row in db.execute("SELECT title FROM swing_news_articles")}
    assert "Headline wsj.com number 0" in titles and "Headline wsj.com number 11" not in titles


def test_each_run_makes_at_most_two_calls_and_shares_them_between_publishers():
    model = Model()
    busy = [article(f"Search headline {i}", f"https://busy.com/{i}", hours=-.1) for i in range(60)]
    result = run_feeds({"wsj.com": feed_items("wsj.com", 10)}, model, search=busy)
    assert result["model_calls"] == len(model.prompts) == swing_news.CALLS_PER_RUN
    assert model.prompts[0].count("wsj.com number") == 10
    assert result["window"]["pending_count"] == 30 and result["status"] == "available"


@pytest.mark.parametrize("market,budget,session", [("KRX", 7, "2026-12-22"), ("US", 8, SESSION)])
def test_repeated_runs_cannot_exceed_the_daily_budget_even_across_sessions(market, budget, session):
    # 08:00 in New York, and 08:00 the next day in Seoul.
    now = NOW if market == "US" else datetime(2026, 12, 21, 23, 0, tzinfo=UTC)
    model = Model(answer=RuntimeError("HTTP 503"))
    for run in range(12):
        # The last runs fall after the freeze, in the next session's window but on the same local day.
        at = now + timedelta(minutes=run) if run < 6 else now + timedelta(hours=3, minutes=run)
        fresh = [article(f"Run {run} headline {i}", f"https://a.com/{run}/{i}", hours=-.01, now=at) for i in range(30)]
        result = swing_news.collect(market, searcher=Searcher(fresh), llm=model, resolver=resolver, clock=lambda: at)
    assert result["session_date"] != session
    assert len(model.prompts) == budget and result["daily_calls_left"] == 0
    tomorrow = now + timedelta(days=1)
    # The new day has its own budget, first spent on the articles still waiting in this window.
    assert collect([], Model(), market, now=tomorrow)["model_calls"] == swing_news.CALLS_PER_RUN


def test_interrupted_calls_use_budget_but_runs_without_a_model_do_not(monkeypatch):
    monkeypatch.setattr(swing_news, "create_llm_client", lambda: (_ for _ in ()).throw(ValueError("no key")))
    without = swing_news.collect("US", searcher=Searcher(ARTICLES), resolver=resolver, clock=lambda: NOW)
    assert without["reason"] == "analysis_error" and without["daily_calls_left"] == 8
    with pytest.raises(KeyboardInterrupt):
        collect([], Model(answer=KeyboardInterrupt()))
    assert collect([], Model())["daily_calls_left"] == 7


def test_preview_needs_no_model_and_leaves_the_database_untouched(monkeypatch):
    monkeypatch.setattr(swing_news, "create_llm_client", lambda: pytest.fail("no model"))
    monkeypatch.setattr(swing_news, "get_db", lambda: pytest.fail("no database"))
    feeds = {"wsj.com": feed_items("wsj.com", 12), "fool.com": feed_items("fool.com", 12)}
    shown = swing_news.preview("US", searcher=Searcher("rate_limited", feeds=feeds), clock=lambda: NOW)
    assert shown["input_sufficient"] and shown["input_problem"] is None and shown["model_calls_needed"] == 1
    assert shown["usable_by_publisher"] == {"wsj.com": 10, "fool.com": 10}
    assert shown["errors"] == {"fake": "Test"}
    json.dumps(shown)
    short = swing_news.preview("US", searcher=Searcher("rate_limited"), clock=lambda: NOW)
    assert not short["input_sufficient"] and short["input_problem"] == "rate_limited"


@pytest.mark.parametrize("title,url", [
    ("[광고] 최고 수익률 달성 기회", "https://example.org/story"),
    ("[설문조사] 오늘의 급등주는?", "https://example.org/p1"),
    ("Sponsored content: Apple outlook", "https://example.org/ad"),
    ("Take our survey today", "https://example.org/win"),
    ("An archived posting", "https://example.org/archive/2011/05"),
    ("오래된 국내 게시판", "https://gall.dcinside.com/board/view/122"),
])
def test_dated_ad_or_archived_board_never_reaches_model(title, url):
    model = Model()
    result = collect([article(title, url)], model)
    assert result["new_articles"] == 0 and not model.prompts
    assert reasons() == ["non_editorial"]

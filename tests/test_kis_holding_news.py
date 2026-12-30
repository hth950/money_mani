"""One public news lookup for a held issuer. No network, credentials, database or model."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import logging
from urllib.parse import parse_qs, urlsplit

import pytest

from pipeline import kis_holding_news as holding, swing_candidate_news, web_search
from web.db import connection

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
KST = timezone(timedelta(hours=9))
# Shapes that market_data.swing_master.resolve_instrument returns.
CISCO = {"ticker": "CSCO", "board": "NASDAQ", "name": "Cisco Systems, Inc.",
         "aliases": ["CISCO SYSTEMS INC", "CISCO SYSTEMS, INC.", "Cisco Systems, Inc.", "시스코 시스템즈"],
         "kind": "common", "issuer_id": "858877", "halted": False, "source": "nasdaqtrader", "listed_on": None,
         "instrument_id": "US:5f1d0c9a4e3b4c1f9d5b0a7e6c2d1f00"}
SAMSUNG = {"ticker": "005930", "name": "삼성전자", "board": "KOSPI", "kind": "common", "aliases": ["삼성전자"],
           "issuer_id": "KR7005930003", "instrument_id": "KRX:KR7005930003", "halted": False,
           "source": "kis_master", "listed_on": "19750611"}


def us(name, ticker, cik, board="NYSE", **changes):
    return {**CISCO, "ticker": ticker, "name": name, "aliases": [name], "issuer_id": cik, "board": board, **changes}


def kr(name, ticker, isin, **changes):
    return {**SAMSUNG, "ticker": ticker, "name": name, "aliases": [name], "issuer_id": isin,
            "instrument_id": f"KRX:{isin}", **changes}


def yahoo(title, path, hours=2.0, snippet="", **changes):
    """One item as WebSearcher.fetch_feed returns it."""
    return {"title": title, "url": f"https://finance.yahoo.com/news/{path}.html?.tsrc=rss", "snippet": snippet,
            "date": format_datetime(NOW - timedelta(hours=hours)), "source": "yahoo.com", **changes}


def naver(title, url, hours=2.0, snippet="", **changes):
    """One item as WebSearcher.fetch_news returns it."""
    return {"title": title, "url": url, "snippet": snippet,
            "date": format_datetime((NOW - timedelta(hours=hours)).astimezone(KST)), "source": "Naver", **changes}


class Search:
    def __init__(self, answer, providers=("naver", "duckduckgo")):
        self.answer, self.names, self.queries = answer, list(providers), []

    def providers(self, region):
        assert region == "kr-kr"
        return self.names

    def fetch_feed(self, feed):
        url = urlsplit(feed.url)
        assert url.scheme == "https" and feed.hosts == {"feeds.finance.yahoo.com"} == {url.hostname}
        query = parse_qs(url.query)
        assert set(query) == {"s", "region", "lang"}
        return self._reply(query["s"][0])

    def fetch_news(self, provider, query, maximum, region):
        assert (provider, maximum, region) == ("naver", 100, "kr-kr")
        return self._reply(query)

    def _reply(self, query):
        self.queries.append(query)
        if isinstance(self.answer, Exception):
            raise self.answer
        if isinstance(self.answer, dict):
            return self.answer
        return {"status": "ok" if self.answer else "empty", "error": None, "results": self.answer}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def refuse(*args, **kwargs):
        raise AssertionError("no network or database in these tests")

    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "holding.db")
    monkeypatch.setattr("sqlite3.connect", refuse)
    monkeypatch.setattr(web_search.requests, "get", refuse)
    monkeypatch.setattr(web_search, "DDGS", refuse)
    monkeypatch.setattr(holding, "WebSearcher", refuse)
    monkeypatch.delenv("MONEY_MANI_SWING_PAUSED", raising=False)
    yield tmp_path
    assert not list(tmp_path.glob("*.db*"))


def look(market, instrument, answer, **kwargs):
    search = answer if isinstance(answer, Search) else Search(answer)
    result = holding.collect(market, instrument, clock=lambda: NOW, searcher=search, **kwargs)
    assert list(result) == ["status", "source", "checked_at", "articles", "summary"]
    assert result["status"] in {"available", "partial", "unavailable", "paused", "unsupported", "rate_limited"}
    assert result["checked_at"] == "2026-12-30T12:00:00.000000+00:00"
    assert json.loads(json.dumps(result)) == result
    assert len(result["articles"]) <= 5 and len(search.queries) <= 1
    stamps = [a["published_at"] for a in result["articles"]]
    assert stamps == sorted(stamps, reverse=True)
    for article in result["articles"]:
        assert set(article) - {"excerpt"} == {"title", "url", "publisher", "published_at", "topic"}
        assert "2026-12-23T12:00" < article["published_at"] <= result["checked_at"]
    return result


def titles(result):
    return [a["title"] for a in result["articles"]]


def test_us_articles_with_publisher_topic_and_excerpt():
    search = Search([
        yahoo("Cisco reports first-quarter revenue of $14.9 billion", "cisco-q1", 30,
              "Cisco Systems, Inc. said orders for data center switches grew 20% from a year earlier. Shares rose."),
        yahoo("Arista sues Cisco over switch patents", "x", 5, url="https://www.reuters.com/legal/arista-cisco-2026-12-30/"),
        yahoo("Networking stocks climb", "networking", 3, "The Nasdaq rose. Cisco wins $500 million Army contract."),
    ])
    result = look("US", CISCO, search)
    assert search.queries == ["CSCO"]
    assert (result["status"], result["source"]) == ("available", "Yahoo Finance 뉴스 피드")
    networking, lawsuit, earnings = result["articles"]
    assert (networking["topic"], networking["excerpt"]) == ("계약·수주", "Cisco wins $500 million Army contract.")
    assert lawsuit == {"title": "Arista sues Cisco over switch patents", "publisher": "reuters.com",
                       "url": "https://www.reuters.com/legal/arista-cisco-2026-12-30/",
                       "published_at": "2026-12-30T07:00:00.000000+00:00", "topic": "소송·분쟁"}
    assert (earnings["publisher"], earnings["topic"]) == ("Yahoo Finance", "실적")
    assert earnings["excerpt"] == ("Cisco Systems, Inc. said orders for data center switches grew 20% "
                                   "from a year earlier.")
    assert "최근 7일 Cisco Systems, Inc. 관련 소식 3건" in result["summary"]
    assert "실적 1건, 계약·수주 1건, 소송·분쟁 1건" in result["summary"]
    assert "사실 여부와 주가 영향은 판단하지 않았습니다" in result["summary"]


def test_krx_articles_keep_utc_dates_and_portal_names():
    search = Search([
        naver("삼성전자, 테슬라와 23조원 규모 공급계약 체결", "https://www.yna.co.kr/view/AKR20261230001", 1),
        naver("삼성전자 4분기 영업이익 12조원…전년比 80% 증가", "https://n.news.naver.com/mnews/article/001/0015", 20),
        naver("삼성전자 목표주가 상향", "https://www.hankyung.com/article/2026122900001", 26),
    ])
    result = look("KRX", SAMSUNG, search)
    assert search.queries == ["삼성전자"]
    assert (result["status"], result["source"]) == ("available", "네이버 뉴스 검색")
    assert [(a["publisher"], a["topic"]) for a in result["articles"]] == [
        ("yna.co.kr", "계약·수주"), ("네이버 뉴스", "실적"), ("hankyung.com", "의견·전망 기사")]
    assert result["articles"][0]["published_at"] == "2026-12-30T11:00:00.000000+00:00"
    assert not any("excerpt" in a for a in result["articles"])


def test_no_account_detail_reaches_the_query_or_the_result():
    search = Search([yahoo("Cisco names a new finance chief", "chief")])
    result = look("US", {**CISCO, "account_no": "12345678-01", "quantity": 777, "avg_price": 51.23}, search)
    assert search.queries == ["CSCO"]
    assert not any(secret in json.dumps(result) for secret in ("12345678", "777", "51.23"))


def test_rolling_window_excludes_stale_and_future():
    result = look("US", CISCO, [
        yahoo("Cisco opens an office in Austin", "in", 7 * 24 - .01),
        yahoo("Cisco opens an office in Boston", "edge", 7 * 24),
        yahoo("Cisco opens an office in Denver", "old", 24 * 30),
        *[yahoo(f"Market report number {i}", f"m{i}", i + 1) for i in range(10)],
        yahoo("Cisco opens an office in Miami", "future", -.01),
    ])
    assert titles(result) == ["Cisco opens an office in Austin"]
    assert result["status"] == "available"


def test_window_and_check_time_follow_the_end_of_the_request():
    times = iter([NOW, NOW + timedelta(seconds=9)])
    result = holding.collect("US", CISCO, clock=lambda: next(times), searcher=Search([
        yahoo("Cisco names a new finance chief", "chief", -5 / 3600)]))
    assert titles(result) == ["Cisco names a new finance chief"]
    assert result["checked_at"] == "2026-12-30T12:00:09.000000+00:00"


def test_reused_ticker_starts_at_its_first_session():
    brookfield = us("Brookfield Renewable Partners Inc.", "BEP", "2154631", history_from="2026-12-28")
    result = look("US", brookfield, [
        yahoo("Brookfield Renewable Partners to acquire a wind farm", "new", 24),
        yahoo("Brookfield Renewable Partners sues a turbine maker", "old", 24 * 3),
    ])
    assert titles(result) == ["Brookfield Renewable Partners to acquire a wind farm"]
    assert "2026-12-28 이후" in result["summary"] and "최근 7일" not in result["summary"]


@pytest.mark.parametrize("market,instrument,title", [
    ("US", CISCO, "Sysco raises its food distribution outlook"),
    ("US", CISCO, "San Cisco announces a tour"),
    ("US", us("Target Corporation", "TGT", "27419"), "Morgan Stanley Raises Price Target on Nike"),
    ("US", us("Fox Corporation", "FOXA", "1754301"), "Fox News Host Signs Book Contract"),
    ("US", us("Ball Corporation", "BALL", "9389"), "Crystal Ball Predicts Market Rally"),
    ("US", us("Affirm Holdings, Inc.", "AFRM", "1820953"), "Judges Affirm Ruling in Antitrust Lawsuit"),
    ("US", us("Oracle Corporation", "ORCL", "1341439"), "Oracle of Omaha Buys Bank Shares"),
    ("US", us("Merck & Co., Inc.", "MRK", "310158"), "Merck KGaA to acquire a chip supplier"),
    ("KRX", SAMSUNG, "삼성전자서비스, 새 대표 선임"),
    ("KRX", SAMSUNG, "삼성전기, 3분기 영업이익 2000억원 기록"),
    ("KRX", kr("LG", "003550", "KR7003550001"), "LG전자, 3분기 영업이익 1조원 기록"),
    ("KRX", kr("대상", "001680", "KR7001680008"), "수출기업 대상 공급계약 설명회 개최"),
    ("KRX", kr("기아", "000270", "KR7000270009"), "기아 타이거즈, 새 외국인 투수 계약"),
])
def test_other_issuers_are_not_borrowed(market, instrument, title):
    make = yahoo if market == "US" else lambda t, path: naver(t, f"https://www.yna.co.kr/view/{path}")
    result = look(market, instrument, [make(title, "one")])
    assert (result["status"], result["articles"]) == ("available", [])
    assert "찾지 못했습니다" in result["summary"]


@pytest.mark.parametrize("market,instrument,title", [
    ("US", us("Fox Corporation", "FOXA", "1754301"), "Fox Corp. signs a sports rights contract"),
    ("US", us("Ball Corporation", "BALL", "9389"), "Ball raises full-year outlook"),
    ("US", us("Affirm Holdings, Inc.", "AFRM", "1820953"), "Shoppers turn to Affirm (NASDAQ: AFRM) for holidays"),
    ("US", us("Merck & Co., Inc.", "MRK", "310158"), "Merck to acquire a biotech company"),
    ("KRX", kr("대상", "001680", "KR7001680008"), "[특징주] 대상, 3분기 영업이익 500억원 기록"),
    ("KRX", kr("대상", "001680", "KR7001680008"), "식품업계 대상(001680) 새 공장 가동"),
    ("KRX", kr("기아", "000270", "KR7000270009"), "기아, 미국서 차량 1만대 리콜"),
])
def test_everyday_names_match_with_corporate_context(market, instrument, title):
    make = yahoo if market == "US" else lambda t, path: naver(t, f"https://www.yna.co.kr/view/{path}")
    assert titles(look(market, instrument, [make(title, "one")])) == [title]


def test_passing_mention_is_not_evidence():
    result = look("US", CISCO, [yahoo("Networking stocks climb", "n", snippet="Peers such as Cisco were steady.")])
    assert (result["status"], result["articles"]) == ("available", [])


@pytest.mark.parametrize("url", [
    "http://news.example.com/x", "javascript:alert(1)", "https://user:secret@example.org/path",
    "https://127.0.0.1/a", "https://printer.local/a", "https://example.org:8443/a", "https://example.org/", "", None,
])
def test_untrusted_links_are_dropped_and_disclosed(url):
    result = look("US", CISCO, [
        yahoo("Cisco names a new finance chief", "x", url=url),
        yahoo("Arista sues Cisco over switch patents", "ok"),
    ])
    assert result["status"] == "partial"
    assert titles(result) == ["Arista sues Cisco over switch patents"]
    assert "관련 기사 1건은 안전한 원문 주소를 확인하지 못해" in result["summary"]
    assert not url or url not in json.dumps(result)


def test_unsafe_copy_of_a_listed_article_is_no_loss():
    title = "Cisco names a new finance chief"
    result = look("US", CISCO, [yahoo(title, "x", url="http://news.example.com/x"), yahoo(title, "ok")])
    assert (result["status"], titles(result)) == ("available", [title])


def test_same_link_title_or_event_is_listed_once():
    link = "https://www.reuters.com/cisco-army"
    result = look("US", CISCO, [
        yahoo("Cisco wins $500 million Army contract", "a", 5, url=link),
        yahoo("Cisco wins $500 million Army contract - update", "b", 4, url=link + "?utm_source=feed"),
        yahoo("CISCO WINS $500 MILLION ARMY CONTRACT", "c", 3),
        yahoo("Cisco Systems awarded Army contract worth $500 million", "d", 2),
        yahoo("Cisco wins $90 million hospital contract", "e", 1),
    ])
    assert titles(result) == ["Cisco wins $90 million hospital contract", "Cisco wins $500 million Army contract"]
    assert result["articles"][1]["url"] == link
    assert "관련 소식 2건" in result["summary"] and "기사 1건은 하나로 묶었습니다" in result["summary"]


def test_five_articles_prefer_concrete_events():
    cities = ["Austin", "Boston", "Denver", "Miami", "Seattle", "Chicago"]
    result = look("US", CISCO, [
        *[yahoo(f"Cisco opens an office in {city}", city, i + 1) for i, city in enumerate(cities)],
        yahoo("Cisco recalls 12,000 power adapters", "recall", 100),
    ])
    assert len(result["articles"]) == 5 and titles(result)[-1] == "Cisco recalls 12,000 power adapters"
    assert "관련 소식 7건" in result["summary"] and "5건만 표시합니다" in result["summary"]


def test_empty_answer_differs_from_failure():
    empty = look("US", CISCO, [])
    assert (empty["status"], empty["articles"]) == ("available", [])
    assert "조회는 마쳤지만" in empty["summary"] and "없다는 뜻은 아닙니다" in empty["summary"]
    failed = look("US", CISCO, {"status": "error", "error": "FeedRejected", "results": []})
    assert (failed["status"], failed["articles"]) == ("unavailable", [])
    assert "조회에 실패해" in failed["summary"]


@pytest.mark.parametrize("answer,status", [
    ({"status": "rate_limited", "error": "SourceRateLimited", "results": []}, "rate_limited"),
    ({"status": "error", "error": "HTTP 500 key=hunter2", "results": []}, "unavailable"),
    (RuntimeError("key=hunter2 /srv/private"), "unavailable"),
    ({"status": "ok", "results": "hunter2"}, "unavailable"),
    ({}, "unavailable"),
    (["hunter2", None, 3], "unavailable"),
])
def test_failures_never_show_raw_errors(answer, status, caplog):
    for market, instrument in (("US", CISCO), ("KRX", SAMSUNG)):
        result = look(market, instrument, answer)
        assert (result["status"], result["articles"]) == (status, [])
        assert "hunter2" not in json.dumps(result) + caplog.text


def test_slow_source_is_bounded(monkeypatch):
    import threading
    release = threading.Event()

    class Slow(Search):
        def fetch_feed(self, feed):
            release.wait(5)
            return super().fetch_feed(feed)

    monkeypatch.setattr(swing_candidate_news, "QUERY_SECONDS", .05)
    try:
        assert look("US", CISCO, Slow([]))["status"] == "unavailable"
    finally:
        release.set()


def test_unexpected_error_is_contained(monkeypatch, caplog):
    monkeypatch.setattr(holding, "_review", lambda *a: 1 / 0)
    result = look("US", CISCO, [])
    assert result["status"] == "unavailable" and "division" not in result["summary"] + caplog.text


def test_missing_fields_and_unverifiable_dates():
    dateless = [yahoo("Cisco wins $500 million Army contract", str(i), date=value)
                for i, value in enumerate(["", None, "yesterday", "2026-12-30", "2026-12-30T09:00:00"])]
    result = look("US", CISCO, dateless)
    assert (result["status"], result["articles"]) == ("unavailable", [])
    assert "발행 시각이나 형식을 확인할 수 없어" in result["summary"]
    assert look("US", CISCO, [{}, {"headline": "Cisco"}])["status"] == "unavailable"
    result = look("US", CISCO, [*dateless, {}, {"title": "Cisco"}, yahoo("Cisco recalls 12,000 adapters", "ok")])
    assert (result["status"], titles(result)) == ("partial", ["Cisco recalls 12,000 adapters"])
    assert "7건은 발행 시각이나 형식을" in result["summary"]


def test_link_that_contradicts_the_date_is_not_recent():
    result = look("US", CISCO, [
        yahoo("Cisco wins $500 million Army contract", "x", url="https://apnews.com/2024/03/05/cisco-army"),
        yahoo("Quiet day on Wall Street", "quiet")])
    assert (result["status"], result["articles"]) == ("partial", [])


def test_full_page_that_misses_the_window_start_is_partial():
    page = [yahoo(f"Market report number {i}", f"m{i}", i / 2 + 1) for i in range(20)]
    result = look("US", CISCO, page)
    assert (result["status"], result["articles"]) == ("partial", [])
    assert "한국 시각 2026-12-30 10:30 이전에 나온 기사는 빠졌을 수 있습니다" in result["summary"]
    assert look("US", CISCO, [*page, yahoo("Older market report", "old", 24 * 8)])["status"] == "available"
    crowded = [naver(f"삼성전자 소식 제{i}호", f"https://www.yna.co.kr/view/{i}", i / 60) for i in range(100)]
    assert look("KRX", SAMSUNG, crowded)["status"] == "partial"


def test_text_is_verbatim_but_free_of_control_characters():
    result = look("US", CISCO, [yahoo("Cisco names a \u202enew finance\x07 chief", "x", snippet=(
        "Cisco’s board said the change takes effect on February 1. More later."))])
    assert titles(result) == ["Cisco names a new finance chief"]
    assert result["articles"][0]["excerpt"] == "Cisco’s board said the change takes effect on February 1."


@pytest.mark.parametrize("snippet", [
    "Cisco names a new finance chief.", "Shares were flat in early trading today.", "Cisco fell.",
    "Cisco said on Tuesday that the board had not", "Cisco said " + "very " * 80 + "little.",
])
def test_pointless_or_cut_excerpts_are_left_out(snippet):
    result = look("US", CISCO, [yahoo("Cisco names a new finance chief", "x", snippet=snippet)])
    assert "excerpt" not in result["articles"][0]


@pytest.mark.parametrize("market,instrument", [
    ("US", None), ("US", {}), ("US", "CSCO"), ("JP", CISCO), (None, CISCO), (["US"], CISCO), ("KRX", CISCO),
    ("US", {**CISCO, "kind": "etf"}), ("US", {**CISCO, "issuer_id": None}), ("US", {**CISCO, "instrument_id": ""}),
    ("US", {**CISCO, "ticker": "CSCO&s=AAPL"}), ("US", {**CISCO, "kind": ["common"]}),
    ("KRX", {**SAMSUNG, "name": " "}), ("KRX", {**SAMSUNG, "instrument_id": "KRX:KR7000660001"}),
    ("KRX", kr("삼성전자우", "005935", "KR7005931001", kind="preferred")),
    ("KRX", kr("KODEX 200", "069500", "KR7069500007", kind="etf")),
])
def test_unsupported_instruments_are_not_searched(market, instrument):
    search = Search([])
    result = look(market, instrument, search)
    assert (result["status"], result["articles"], search.queries) == ("unsupported", [], [])


def test_listing_without_a_share_type_still_has_a_known_issuer():
    result = look("US", {**CISCO, "kind": "unclassified"}, [yahoo("Cisco names a new finance chief", "x")])
    assert result["status"] == "available" and len(result["articles"]) == 1


@pytest.mark.parametrize("pause", [".pause-swing", ".pause-swing-news", None])
def test_pause_stops_the_search(offline, monkeypatch, pause):
    if pause:
        (offline / pause).touch()
    else:
        monkeypatch.setenv("MONEY_MANI_SWING_PAUSED", "1")
    search = Search([yahoo("Cisco names a new finance chief", "x")])
    result = look("US", CISCO, search)
    assert (result["status"], result["articles"], search.queries) == ("paused", [], [])


def test_other_pauses_do_not_stop_the_search(offline):
    (offline / ".pause-swing-supplement").touch()
    assert look("US", CISCO, [])["status"] == "available"


def test_krx_without_naver_does_not_use_another_source():
    search = Search([], providers=["duckduckgo"])
    result = look("KRX", SAMSUNG, search)
    assert (result["status"], search.queries) == ("unavailable", [])


def test_default_searcher_is_built_only_when_needed(monkeypatch):
    regions = []

    def build(region, *, private):
        assert private is True
        regions.append(region)
        return Search([])

    monkeypatch.setattr(holding, "WebSearcher", build)
    assert holding.collect("US", {**CISCO, "kind": "etf"}, clock=lambda: NOW)["status"] == "unsupported"
    assert regions == []
    assert holding.collect("US", CISCO, clock=lambda: NOW)["status"] == "available"
    assert holding.collect("KRX", SAMSUNG, clock=lambda: NOW)["status"] == "available"
    assert regions == ["us-en", "kr-kr"]


class Response:
    def __init__(self, status=200, body=b"", data=None):
        self.status_code, self.body, self.data, self.headers = status, body, data, {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.body

    def json(self):
        return self.data

    def raise_for_status(self):
        assert self.status_code == 200


def test_real_searcher_with_wire_shapes(monkeypatch):
    """Parse a Yahoo feed and a Naver answer with the production client over a fake transport."""
    stamp = format_datetime(NOW - timedelta(hours=2))
    feed = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Yahoo! Finance: CSCO News</title>
      <item><title>Cisco &amp; Army sign $500 million contract</title><description>&lt;p&gt;Ignored&lt;/p&gt;</description>
      <link>https://finance.yahoo.com/news/cisco-army-100000123.html?.tsrc=rss</link><pubDate>{stamp}</pubDate></item>
      </channel></rss>""".encode()
    items = [{"title": "<b>삼성전자</b>, &quot;AI 반도체&quot; 공급계약 체결", "originallink": "",
              "link": "https://n.news.naver.com/mnews/article/001/0015", "description": "<b>삼성전자</b>는 ...",
              "pubDate": stamp}]
    requested = []

    def get(url, **kwargs):
        requested.append((url, kwargs.get("params")))
        return Response(data={"items": items}) if "naver" in url else Response(body=feed)

    monkeypatch.setattr(holding, "WebSearcher", web_search.WebSearcher)
    monkeypatch.setattr(web_search, "get_env", lambda key: "test")
    monkeypatch.setattr(web_search.requests, "get", get)
    american = holding.collect("US", CISCO, clock=lambda: NOW)
    korean = holding.collect("KRX", SAMSUNG, clock=lambda: NOW)
    assert (titles(american), titles(korean)) == (
        ["Cisco & Army sign $500 million contract"], ['삼성전자, "AI 반도체" 공급계약 체결'])
    # Neither the articles nor anything else beyond the two searches was requested.
    assert requested == [
        ("https://feeds.finance.yahoo.com/rss/2.0/headline?s=CSCO&region=US&lang=en-US", None),
        ("https://openapi.naver.com/v1/search/news.json", {"query": "삼성전자", "display": 100, "sort": "date"})]
    monkeypatch.setattr(web_search.requests, "get", lambda *a, **k: Response(429))
    for market, instrument in (("US", CISCO), ("KRX", SAMSUNG)):
        assert holding.collect(market, instrument, clock=lambda: NOW)["status"] == "rate_limited"


def _wire(monkeypatch, outcome):
    """Use the real WebSearcher. The fake transport logs addresses the way urllib3 does."""
    def get(url, params=None, **kwargs):
        address = web_search.requests.Request("GET", url, params=params).prepare().url
        path = address.partition(".com")[2]
        logging.getLogger("urllib3.connectionpool").debug('%s "GET %s HTTP/1.1" 200 None', url, path)
        logging.getLogger("urllib3.connection").warning("Failed to parse headers (url=%s)", address)
        logging.getLogger("urllib3.util.retry").debug("Incremented Retry for (url='%s')", path)
        if outcome == "ok":
            body = b"<rss><channel><item><title>Cisco opens an office</title></item></channel></rss>"
            return Response(body=body, data={"items": [{"title": "삼성전자 소식"}]})
        if outcome == "rate_limited":
            return Response(429)
        raise web_search.requests.ConnectionError(f"Max retries exceeded with url: {address} key=hunter2")

    monkeypatch.setattr(holding, "WebSearcher", web_search.WebSearcher)
    monkeypatch.setattr(web_search, "get_env", lambda key: "hunter2")
    monkeypatch.setattr(web_search.requests, "get", get)


@pytest.mark.parametrize("market,instrument,provider", [("US", CISCO, "yahoo.com"), ("KRX", SAMSUNG, "naver")])
@pytest.mark.parametrize("outcome,logged", [
    ("ok", "news '[private]': 1 results"), ("rate_limited", "rate limited for '[private]'"),
    ("error", "news failed for '[private]': ConnectionError"),
])
def test_holding_never_reaches_the_logs(monkeypatch, caplog, market, instrument, provider, outcome, logged):
    caplog.set_level(logging.DEBUG)
    _wire(monkeypatch, outcome)
    result = holding.collect(market, instrument, clock=lambda: NOW)
    # The undated fake result cannot be verified, so a parsed answer is unavailable too.
    assert result["status"] == ("rate_limited" if outcome == "rate_limited" else "unavailable")
    assert f"{provider} {logged}" in caplog.text
    everything = caplog.text + repr([(r.msg, r.args, r.exc_info) for r in caplog.records])
    for secret in ("CSCO", "Cisco", "858877", "005930", "삼성전자", "%EC%82%BC", "http", "query=", "hunter2"):
        assert secret not in everything
    assert not any(r.name.startswith("urllib3") for r in caplog.records)


def test_other_searches_keep_their_logs(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _wire(monkeypatch, "error")
    # A private search must not leave its silence behind in the same thread.
    web_search.WebSearcher(private=True).fetch_news("naver", "삼성전자")
    assert "삼성전자" not in caplog.text
    web_search.WebSearcher().fetch_news("naver", "코스피 특징주")
    assert "naver news failed for '코스피 특징주': Max retries exceeded with url: https://openapi" in caplog.text
    assert [r.name for r in caplog.records if r.name.startswith("urllib3")] == [
        "urllib3.connectionpool", "urllib3.connection", "urllib3.util.retry"]
    _wire(monkeypatch, "rate_limited")
    web_search.WebSearcher().fetch_news("naver", "코스피 특징주")
    assert "naver rate limited for '코스피 특징주'" in caplog.text
    _wire(monkeypatch, "ok")
    web_search.WebSearcher().fetch_news("naver", "코스피 특징주")
    assert "naver news '코스피 특징주': 1 results" in caplog.text


def test_clock_needs_a_time_zone():
    with pytest.raises(ValueError):
        holding.collect("US", CISCO, clock=lambda: NOW.replace(tzinfo=None), searcher=Search([]))

"""Exercise the complete one-shot job, frozen inputs and public projections offline."""
from datetime import timedelta
import json
import sqlite3
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import pytest

from pipeline import swing_candidate_news as trial, swing_clock, swing_inputs as inputs, swing_news, swing_session
from tests.test_swing_board import app_for_test, demo_db
from tests.test_swing_news import Model, Searcher, article, resolver
from tests.test_swing_session import E, prices
from web.db import connection
from web.services import swing_board, swing_store as store

DAY = "2026-12-30"
CUTOFF = inputs.clocks("US", DAY)[0]
CLAIM = CUTOFF - timedelta(minutes=15)
NAMES = {"AAPL": "Apple Inc.", "MSFT": "Microsoft Corporation", "AMZN": "Amazon.com, Inc.",
         "CSCO": "Cisco Systems, Inc.", "064400": "LG씨엔에스"}


@pytest.fixture
def book(monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "trial.db")
    monkeypatch.setattr(inputs, "configured_version", lambda m: "demo")
    monkeypatch.setattr(inputs, "policy", lambda m: ("demo", {"model": "demo"}, E()))
    demo_db()
    return tmp_path


def prepare(market="US", *, changes=None, version="demo", delay=-1):
    cutoff = inputs.clocks(market, DAY)[0]
    data = prices(market, DAY, changes or {"CSCO": .21, "AAPL": .19, "MSFT": .15, "AMZN": .12}, cutoff)
    if len(data["members"]) == 30:
        data.update(weekly_screen={"complete": True, "resolved": 120, "expected": 120},
                    weekly_observed_at=data["observed_at"], weekly_turnover={"confirmed": True})
        for member in data["members"]:
            member["in_weekly_universe"] = True
    data["prices"] = {t: inputs.encode_bars(df) for t, df in data.pop("bars").items()}
    for m in data["members"]:
        m["name"] = NAMES.get(m["ticker"], m["ticker"])
        m["issuer_id"] = {"CSCO": "858877", "064400": "KR7064400005"}.get(m["ticker"], m["ticker"])
    seen = cutoff - timedelta(minutes=15) + timedelta(seconds=delay)
    assert inputs.save_preparation(market, DAY, version, data, seen, cutoff)
    return {**data, "received_at": store.iso(seen)}


def story(name, index, *, now=CLAIM, **kwargs):
    return article(name, f"https://wire{index}.example/item", now=now, **kwargs)


class TargetSearch:
    def __init__(self, answers):
        self.answers = answers
        self.queries = []

    def providers(self, region):
        return ["naver"]

    def fetch_feed(self, feed):
        url = urlsplit(feed.url)
        assert url.scheme == "https" and url.hostname == trial.YAHOO_HOST
        assert feed.hosts == {url.hostname}
        return self._answer(parse_qs(url.query)["s"][0])

    def fetch_news(self, provider, query, maximum, region):
        assert (provider, maximum, region) == ("naver", 100, "kr-kr")
        return self._answer(query)

    def _answer(self, key):
        self.queries.append(key)
        with connection.get_db() as db:
            db.execute("BEGIN IMMEDIATE")  # no reader holds a transaction across I/O
        answer = self.answers.get(key, [])
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return {"status": answer, "results": []}
        return {"status": "ok" if answer else "empty", "results": answer}


def general(monkeypatch, search, count=40, *, stories=None, model=None):
    stories = stories or [story(f"Market report for item {i}", i) for i in range(count)]
    model = model or Model(model="demo")
    real = swing_news.collect

    def instrument(db, market, ticker, as_of):
        result = resolver(db, market, ticker, as_of)
        return {**result, "instrument_id": f"{market}-{ticker}"} if result else None

    def primary(market, clock):
        return real(market, clock=clock, llm=model, searcher=Searcher(stories), resolver=instrument)

    monkeypatch.setattr(swing_news, "collect", primary)
    monkeypatch.setattr(trial, "WebSearcher", lambda region: search)
    return model


def snapshot():
    with connection.get_db() as db:
        record = db.execute("SELECT * FROM swing_candidate_news").fetchone()
        return json.loads(record["snapshot_json"]) if record else None


def freeze_and_view(market="US"):
    cutoff, opening, _ = inputs.clocks(market, DAY)
    assert swing_session.freeze(market, DAY, clock=lambda: cutoff)["status"] == "complete"
    card = next(m for m in swing_board.board(now=opening, owner=False)["markets"] if m["market"] == market)
    return card, swing_board.validation(market, now=opening)["candidate_news"]["days"][0]


def test_primary_model_unmodified_and_shadow_caps_six(book, monkeypatch):
    prepare()
    search = TargetSearch({ticker: [
        story(f"{name} reports quarterly earnings and revenue", 50+i),
        story(f"{name} wins a major supply contract", 60+i),
        story(f"{name} faces a new antitrust lawsuit", 70+i),
    ] for i, (ticker, name) in enumerate([("CSCO", "Cisco"), ("AAPL", "Apple"), ("MSFT", "Microsoft")])})
    model = general(monkeypatch, search)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    swing_clock.tick("US", "news", clock=lambda: CLAIM + timedelta(minutes=1))
    assert search.queries == ["CSCO", "AAPL", "MSFT"]
    data = snapshot()
    assert data["status"] == "complete" and len(model.prompts) == 2
    assert all(p.count("Market report for item") == 20 and "lawsuit" not in p for p in model.prompts)
    comparison = data["comparison"]
    assert comparison["capacity"] == 40 and comparison["added"] == 6
    assert comparison["shadow"][6:] == comparison["baseline"][:34]
    assert comparison["omitted"] == comparison["baseline"][34:]
    assert all(sum(a["selected"] for a in c["articles"]) == 2 for c in data["companies"])
    with connection.get_db() as db:
        window = swing_news.window(db, "US", DAY, CUTOFF)
        assert window["article_count"] == 40 and window["by_ticker"] == {}
        assert window["model_calls"] == 2 and window["domain_count"] == 40
        for command in ("UPDATE swing_candidate_news SET version='later'", "DELETE FROM swing_candidate_news"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(command)
    card, report = freeze_and_view()
    assert all(not c["events"] for c in card["observations"])
    assert report["added"] == 6 and report["lost"] == 0 and report["available"]
    assert all(c["baseline"] == 0 and c["shadow"] == 2 and c["unparsed"] == 3 for c in report["companies"])


def test_cutoff_republication_duplicates_and_event_misses(book, monkeypatch):
    prepare()
    existing = [story(f"Markets in Europe {i}", i, hours=-1) for i in range(19)]
    existing.append(story("Amazon posts a result", 20))
    event = Model([("Amazon", "AMZN", "Amazon", "up")], model="demo")
    title = "Cisco reports quarterly earnings"
    target = TargetSearch({"CSCO": [
        story(title, 31), story(title, 32), story("Cisco reports quarterly earnings", 31),
        story("Cisco loses a major lawsuit", 33, hours=1), story("Cisco recalled devices", 34, hours=-72),
        story("Other company gets a contract", 35), story("Cisco has a new contract", 36, date="unknown"),
        story("Private link", 37, snippet="Cisco is in the news"), existing[0],
    ], "AAPL": ValueError("private response"), "MSFT": []})
    general(monkeypatch, target, stories=existing, model=event)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    data = snapshot()
    assert data["status"] == "incomplete"
    csco, apple, msft = data["companies"]
    assert apple["status"] == "error" and msft["status"] == "empty"
    assert len(csco["articles"]) == 2 and csco["rejected"]["duplicate"] == 3
    assert all(csco["rejected"][r] == 1 for r in ("future", "stale", "undated", "unrelated"))
    comparison = data["comparison"]
    assert comparison["added"] == 1 and comparison["capacity"] == 20
    assert comparison["omitted_events"] == comparison["baseline"][-1:]
    card, report = freeze_and_view()
    assert report["lost"] == 1 and report["event_articles"] == 1
    assert report["lost_sources"][0]["url"] == "https://wire20.example/item"
    assert [r["company_news"]["label"] for r in card["observations"]] == [
        "기업 사건 미확인", "종목 조회 실패", "관련 기사 없음"]


def test_reads_only_as_of_claim_and_preserves_frozen_membership(book, monkeypatch):
    prepare()
    prepare(changes={"AMZN": .4, "MSFT": .3, "AAPL": .12}, delay=4)
    search = TargetSearch({"CSCO": [story("Cisco reports Q1 earnings", 81)]})
    general(monkeypatch, search, count=5)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    assert search.queries == ["CSCO", "AAPL", "MSFT"]
    card, report = freeze_and_view()
    assert report["initial"] == search.queries
    assert [c["ticker"] for c in report["displaced"]] == ["CSCO"]
    assert report["displaced"][0]["links"][0]["added"]
    assert [r["ticker"] for r in card["observations"]] == ["AMZN", "MSFT", "AAPL"]
    assert card["observations"][0]["company_news"]["status"] == "untargeted"
    assert "Cisco reports" not in json.dumps(card)


@pytest.mark.parametrize("version,delay", [("other", -60), ("demo", 1)])
def test_late_or_wrong_version_preparation_never_triggers_live_lookup(book, monkeypatch, version, delay):
    prepare(version=version, delay=delay)
    search = TargetSearch({})
    model = general(monkeypatch, search, count=8)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    assert not search.queries and len(model.prompts) == 1
    assert snapshot()["status"] == "no_preparation"


def test_bad_bar_proxy_and_nonpositive_scores_do_not_trigger_search(book):
    data = prepare()
    data["members"][0]["observed_at"] = store.iso(CLAIM + timedelta(seconds=1))
    data["members"][1]["ret20"] = .71
    data["members"][2]["index_ret20"] = .23
    assert [m["ticker"] for m in trial.shortlist(data, "US", DAY, CLAIM)] == ["AMZN"]
    data = prepare("KRX", changes={"064400": .22, "005930": .12})
    kr = inputs.clocks("KRX", DAY)[0] - timedelta(minutes=15)
    data["members"][0]["liquidity_method"] = "close_times_shares_proxy"
    assert [m["ticker"] for m in trial.shortlist(data, "KRX", DAY, kr)] == ["005930"]


def test_krx_source_exact_filing_hit_and_no_portal_domain_credit(book, monkeypatch):
    kr = inputs.clocks("KRX", DAY)[0] - timedelta(minutes=15)
    data = prepare("KRX", changes={"064400": .2})
    url = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261230000000"
    with connection.get_db() as db:
        for i, key in enumerate((data["members"][0]["instrument_id"], "previous-id")):
            db.execute("""INSERT INTO swing_disclosures
                (market,ticker,instrument_id,provider,filing_id,first_seen_at,original_at,precision,url,description)
                VALUES ('KRX','064400',?,'dart',?,?,?,'date',?,'계약')""",
                (key, str(i), store.iso(kr - timedelta(minutes=3)), DAY, url))
    search = TargetSearch({"LG CNS": [
        article("LG CNS가 주요사항을 공시했다", url, now=kr),
        article("LG CNS, 클라우드 공급계약 체결", "https://n.news.naver.com/1", now=kr),
        article("LG, 신제품 발표", "https://news.example/2", now=kr),
    ]})
    general(monkeypatch, search, stories=[story(f"Korean report {i}", i, now=kr) for i in range(3)])
    swing_clock.tick("KRX", "news", clock=lambda: kr)
    assert search.queries == ["LG CNS"]
    result = snapshot()["companies"][0]
    assert result["filing_count"] == 1 and len(result["articles"]) == 2
    first, second = result["articles"]
    assert first["filing"] and first["selected"]
    assert second["publisher_domain"] is None
    card, report = freeze_and_view("KRX")
    assert report["provider"] == "네이버 뉴스"
    assert card["quality"]["news"]["domain_count"] == 3
    assert card["observations"][0]["company_news"]["mentions"] == 2


def test_unavailable_krx_source_is_not_empty_and_quota_stops_later_requests(book, monkeypatch):
    win = swing_news.session_window("KRX", DAY)
    members = prepare("KRX", changes={"064400": .12, "005930": .11})["members"]
    search = TargetSearch({"LG CNS": "rate_limited"})

    def statuses(limited=False):
        return [r[2] for r in trial._search(search, "KRX", win, members,
                                            lambda: win.cutoff - timedelta(minutes=10), limited)]

    assert statuses(True) == ["rate_limited", "rate_limited"] and search.queries == []
    assert statuses() == ["rate_limited", "blocked"] and search.queries == ["LG CNS"]
    monkeypatch.setattr(search, "providers", lambda region: [])
    assert statuses() == ["no_source", "no_source"] and len(search.queries) == 1


def test_supplemental_timeout_is_bounded_and_late_data_cannot_enter(book, monkeypatch):
    import threading
    lock = threading.Event()
    search = TargetSearch({})
    monkeypatch.setattr(search, "fetch_feed", lambda feed: lock.wait(timeout=1))
    monkeypatch.setattr(trial, "QUERY_SECONDS", .02)
    win = swing_news.session_window("US", DAY)
    members = prepare()["members"][:3]
    try:
        states = [r[2] for r in trial._search(search, "US", win, members, lambda: CLAIM, False)]
        assert states == ["timeout", "timeout", "timeout"]
    finally:
        lock.set()
    near = CUTOFF - timedelta(seconds=5)
    records = list(trial._search(search, "US", win, members, lambda: near, False))
    assert all(r[2] == "skipped" and not r[-1] for r in records)
    times = iter([CLAIM, CUTOFF + timedelta(seconds=1)])
    late = TargetSearch({"CSCO": [story("Cisco reports earnings", 12)]})
    result = list(trial._search(late, "US", win, members[:1], lambda: next(times), False))
    assert result[0][2] == "timeout" and not result[0][-1]


@pytest.mark.parametrize("reason", ["pause", "exception"])
def test_optional_search_cannot_fail_the_market_job(book, monkeypatch, reason):
    prepare()
    target = TargetSearch({})
    general(monkeypatch, target, count=3)
    if reason == "pause":
        (book / ".pause-swing-supplement").touch()
    else:
        def fail(*args, **kwargs):
            raise RuntimeError("sensitive provider error")
        monkeypatch.setattr(trial, "collect", fail)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    with connection.get_db() as db:
        result = db.execute("SELECT state,result_json FROM swing_jobs WHERE phase='news'").fetchone()
        assert result["state"] == "done" and "sensitive" not in result["result_json"]
        assert json.loads(result["result_json"])["article_count"] == 3
    assert snapshot() is None and not target.queries


@pytest.mark.parametrize("value", (
    "http://news.example/x", "javascript:alert(1)", "https://user:secret@example.org/path",
    "https://127.0.0.1/story", "https://news.example\\@local/path", "https://news.internal/x",
    "https://news.example/\nattack", "https://example.org:9443/test", "https://[bad/port",
))
def test_supplement_urls_are_not_executable_or_private(value):
    assert trial.source_url(value) is None


def test_viewer_sees_links_no_snippets_owner_sees_comparison_without_new_calls(book, monkeypatch):
    prepare()
    control = [story("Apple publishes its press release", 1), story("Analyst discussion", 2),
               story("Additional markets", 3)]
    model = Model([("Apple", "AAPL", "Apple", "neutral")], model="demo")
    target = TargetSearch({"CSCO": [
        story("Cisco reports quarterly earnings <script>alert(1)</script>", 77, snippet="private snippet"),
        article("Cisco first quarter update", "https://127.0.0.1/unsafe", now=CLAIM),
    ]})
    general(monkeypatch, target, stories=control, model=model)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    card, _ = freeze_and_view()
    assert card["observations"][1]["company_news"]["label"] == "기업 사건 1건 · 중립"
    old, old_validation = swing_board.board, swing_board.validation
    stamp = CUTOFF + timedelta(minutes=15)
    monkeypatch.setattr(swing_board, "board", lambda **kw: old(now=stamp, **kw))
    monkeypatch.setattr(swing_board, "validation", lambda *a, **k: old_validation(*a, now=stamp, **k))
    owner, viewer = TestClient(app_for_test("owner")), TestClient(app_for_test("viewer"))
    ui = viewer.get("/signals")
    assert ui.status_code == 200 and "기업 사건 1건 · 중립" in ui.text
    assert "https://wire77.example/item" in ui.text and 'rel="noopener noreferrer"' in ui.text
    assert "127.0.0.1/unsafe" not in ui.text and "<script>alert(1)" not in ui.text
    assert "private snippet" not in viewer.get("/api/swing").text
    assert "종목별 뉴스 비교" not in ui.text and "종목별 뉴스 비교" in owner.get("/signals").text
    assert viewer.get("/api/swing/validation?market=US").status_code == 403
    check = owner.get("/validation?venue=US")
    assert check.status_code == 200 and 'id="candidate-news"' in check.text and "종목별 뉴스 비교" in check.text
    assert len(target.queries) == 3 and len(model.prompts) == 1


def test_general_41st_item_can_be_promoted_and_source_identity_never_repeated(book, monkeypatch):
    prepare()
    extra = story("Cisco reports quarterly earnings", 80, hours=-5)
    stories = [story(f"General market update {i}", i, hours=-1) for i in range(40)] + [extra]
    target = TargetSearch({"CSCO": [extra]})
    model = general(monkeypatch, target, stories=stories)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    data = snapshot()
    first = data["companies"][0]
    assert len(first["articles"]) == 1 and first["rejected"]["duplicate"] == 1
    source = first["articles"][0]
    assert not source["targeted"] and not source["submitted"] and source["selected"]
    assert data["comparison"]["added"] == 1 and len(data["comparison"]["shadow"]) == 40
    assert all("Cisco" not in prompt for prompt in model.prompts)
    _, report = freeze_and_view()
    assert report["companies"][0]["links"][0]["added"]


def test_empty_budget_does_not_invent_a_model_comparison(book, monkeypatch):
    prepare()
    search = TargetSearch({"CSCO": [story("Cisco reports quarterly earnings", 66)]})
    monkeypatch.setattr(swing_news, "_calls_left", lambda *args: 0)
    model = general(monkeypatch, search, count=8)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    assert not model.prompts and not snapshot()["comparison"]["shadow"]
    card, report = freeze_and_view()
    assert not report["available"] and report["capacity"] == 0 and report["lost"] is None
    company = card["observations"][0]["company_news"]
    assert company["unparsed"] == 1 and company["shadow"] is None


def test_republished_hit_across_sessions_is_excluded_from_comparison(book, monkeypatch):
    prepare()
    item = story("Cisco wins new contract", 77)
    win = swing_news.session_window("US", DAY)
    previous = swing_news._examine("US", item, CLAIM, win)
    with connection.get_db() as db:
        before = store.iso(win.start - timedelta(minutes=15))
        payload = {"companies": [{"articles": [{"article_id": previous["article_id"]}]}]}
        db.execute("""INSERT INTO swing_candidate_news VALUES ('US','2026-12-29','demo',?,?,?,?,?,?,?,?)""",
                   (trial.EXPERIMENT, before, before, before, before, store.iso(win.start), store.dumps(payload), b""))
    general(monkeypatch, TargetSearch({"CSCO": [item]}), count=5)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    with connection.get_db() as db:
        today = json.loads(db.execute("SELECT snapshot_json FROM swing_candidate_news WHERE session_date=?",
                                      (DAY,)).fetchone()[0])
    assert today["companies"][0]["rejected"]["republished"] == 1 and not today["comparison"]["added"]


def test_pre_feature_record_shows_only_frozen_mentions_no_backfill(book, monkeypatch):
    prepare()
    target = TargetSearch({})
    general(monkeypatch, target, stories=[story("Cisco Systems announces results", 10),
                                         story("Headline from market", 11), story("Other company", 12)])
    (book / ".pause-swing-supplement").touch()
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    assert not target.queries
    card, report = freeze_and_view()
    company = card["observations"][0]["company_news"]
    assert company["status"] == "unrecorded" and company["mentions"] == company["parsed"] == 1
    assert report["status"] == "unrecorded" and report["companies"][0]["shadow"] is None
    assert snapshot() is None


def test_same_frozen_recommendations_and_primary_inputs_with_trial_on_and_off(tmp_path, monkeypatch):
    def run(enabled):
        root = tmp_path / str(enabled)
        root.mkdir()
        with monkeypatch.context() as patch:
            book.__wrapped__(patch, root)
            with connection.get_db() as db:
                db.execute("UPDATE positions SET created_at=?,updated_at=?", (store.iso(CLAIM), store.iso(CLAIM)))
            prepare(changes={"CSCO": .21, "AAPL": .19, "MSFT": .15, **{f"T{i}": -.02 for i in range(27)}})
            target = TargetSearch({"CSCO": [story("Cisco wins a large supply contract", 60)]})
            model = general(patch, target)
            if not enabled:
                (root / ".pause-swing-supplement").touch()
            swing_clock.tick("US", "news", clock=lambda: CLAIM)
            assert bool(target.queries) is enabled
            card, _ = freeze_and_view()
            assert card["recommendations"]["status"] == "ready"
            assert len(card["observations"]) == 3 and not any(r["entry_allowed"] for r in card["observations"])
            with connection.get_db() as db:
                results = [model.prompts]
                for table in ("swing_runs", "swing_members", "swing_ranks", "swing_decisions",
                              "swing_news_articles", "swing_news_events", "swing_news_analyses",
                              "swing_news_analysis_articles", "swing_notices", "positions", "paper_positions"):
                    results.append([tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")])
                return results

    assert run(False) == run(True)


def test_two_titles_for_one_url_keep_real_input_count_but_show_latest_once(book, monkeypatch):
    prepare()
    stories = [story("Cisco Systems reports preliminary earnings", 8),
               story("Cisco Systems reports final earnings", 8),
               story("Unrelated report 10", 10), story("Unrelated report 11", 11)]
    target = TargetSearch({"MSFT": [story("Microsoft wins a cloud contract", 40)]})
    general(monkeypatch, target, stories=stories)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    data = snapshot()
    assert data["status"] == "complete" and len(target.queries) == 3
    assert len(data["comparison"]["baseline"]) == 4 and len(data["comparison"]["shadow"]) == 5
    assert len(data["companies"][0]["articles"]) == 1


@pytest.mark.parametrize("market,limit", [("KRX", 100), ("US", 20)])
def test_full_provider_page_is_a_lower_bound_and_private_replay_is_preserved(book, monkeypatch, market, limit):
    import zlib

    win = swing_news.session_window(market, DAY)
    claimed = win.cutoff - timedelta(minutes=15)
    name, ticker = ("LG CNS", "064400") if market == "KRX" else ("Cisco", "CSCO")
    member = prepare(market, changes={ticker: .12})["members"][0]
    query = name if market == "KRX" else ticker
    company = [story(f"{name} release {i}", i + 10, now=claimed, snippet="not in public data")
               for i in range(limit)]
    search = TargetSearch({query: company})
    general(monkeypatch, search, stories=[story(f"Markets {i}", i, now=claimed) for i in range(3)])
    swing_clock.tick(market, "news", clock=lambda: claimed)
    data = snapshot()
    assert data["status"] == "incomplete" and data["companies"][0]["status"] == "partial"
    assert data["matcher_sha256"] == trial.RULES and len(trial.RULES) == 64
    with connection.get_db() as db:
        record = db.execute("SELECT sources_zlib FROM swing_candidate_news").fetchone()
        raw = json.loads(zlib.decompress(record[0]))
        assert len(raw[market + "-" + ticker]) == limit
        assert raw[market + "-" + ticker][0]["snippet"] == "not in public data"
    card, report = freeze_and_view(market)
    assert "not in public data" not in json.dumps([card, report])
    assert report["companies"][0]["status"] == "partial"
    assert report["companies"][0]["oldest"].startswith("2026.")
    assert report["companies"][0]["additional"] == limit
    company[-1]["date"] = win.start.isoformat()
    test = trial._issuer(market, win, member, query, "ok", claimed, company, {}, [], set(), [], set())
    assert test["status"] == "ok" and test["rejected"]["stale"] == 1


def test_original_candidate_event_near_end_keeps_a_seat_even_if_an_alternative_is_duplicate(book, monkeypatch):
    prepare()
    stories = [story(f"General news {i}", i, hours=-1) for i in range(39)]
    stories.append(story("Apple reports Q1 earnings", 40))
    model = Model([("Apple", "AAPL", "Apple", "neutral")], model="demo")
    target = TargetSearch({"CSCO": [story("Cisco cuts revenue guidance", 51),
                                     story("Cisco wins a networking contract", 52)],
                           "AAPL": [story("Apple posts Q1 earnings", 53)],
                           "MSFT": [story("Microsoft announces quarterly earnings", 54)]})
    general(monkeypatch, target, stories=stories, model=model)
    swing_clock.tick("US", "news", clock=lambda: CLAIM)
    data = snapshot()
    result = data["comparison"]
    assert result["added"] == 3 and len(set(result["shadow"])) == 40
    assert result["baseline"][-1] in result["shadow"]
    assert result["event_articles"] == 1 and result["omitted_events"] == []
    assert data["companies"][1]["rejected"]["same_event"] == 1
    card, report = freeze_and_view()
    assert card["observations"][1]["company_news"]["events"] == 1
    assert report["companies"][1]["shadow"] == 1


def test_frozen_issuer_event_never_disappears_when_supplement_matcher_is_more_conservative(book, monkeypatch):
    win = swing_news.session_window("US", DAY)
    company = {"ticker": "TGT", "name": "Target Corporation", "instrument_id": "US-TGT"}
    article = swing_news._examine("US", story("Target cuts full-year profit forecast", 19), CLAIM, win)
    ref = article["article_id"]
    monkeypatch.setattr(trial.match, "classify", lambda *args: None)
    item = trial._issuer("US", win, company, "TGT", "empty", CLAIM, [], {ref: article},
                         [ref], {ref}, [], set(), verified={ref})
    assert len(item["articles"]) == 1
    assert item["articles"][0]["parsed"] and item["articles"][0]["match"] == "title"
    other_id = trial._issuer("US", win, company, "TGT", "empty", CLAIM, [], {ref: article},
                             [ref], {ref}, [], set())
    assert not other_id["articles"]


def test_first_slow_provider_does_not_cost_another_issuer_its_query(book, monkeypatch):
    win = swing_news.session_window("US", DAY)
    members = prepare()["members"][:3]
    replies = iter([("timeout", []), ("ok", [story("Apple reports earnings", 19)]), ("empty", [])])
    monkeypatch.setattr(trial, "_request", lambda *a: next(replies))
    found = list(trial._search(TargetSearch({}), "US", win, members, lambda: CLAIM, False))
    assert [reply[2] for reply in found] == ["timeout", "ok", "empty"]


@pytest.mark.parametrize("ticker,name,original,excerpt,copy,verified", [
    ("CSCO", "Cisco Systems, Inc.", "Technology companies in the news",
     "Cisco wins $500 million contract with US Army",
     "Cisco wins $500 million US Army contract for network security", False),
    ("TGT", "Target Corporation", "Target cuts full-year profit forecast", "",
     "Target Corp. cuts full-year profit forecast on weak demand", True),
])
def test_search_does_not_repeat_a_submitted_issuer_event(ticker, name, original, excerpt, copy, verified):
    member = {"ticker": ticker, "name": name, "issuer_id": "858877" if ticker == "CSCO" else "42",
              "instrument_id": "US-" + ticker, "board": "NASDAQ" if ticker == "CSCO" else "NYSE"}
    win = swing_news.session_window("US", DAY)
    raw = story(original, 28, snippet=excerpt)
    submitted = swing_news._examine("US", raw, CLAIM, win)
    ref = submitted["article_id"]
    replacement = story(copy, 29)
    company = trial._issuer("US", win, member, ticker, "ok", CLAIM, [replacement], {ref: submitted},
                            [ref], {ref}, [], set(), verified={ref} if verified else set())
    assert company["rejected"]["same_event"] == 1
    assert [c["article_id"] for c in company["picks"]] == [ref]
    result = trial.compare([company], [ref], {ref}, 20)
    assert not result["added"] and result["shadow"] == [ref]

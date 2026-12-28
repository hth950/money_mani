"""HTTP read paths share the frozen store. The board never queries a broker."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pipeline import swing_inputs as inputs, swing_session, swing_alerts
from web.db import connection
from web.db.migrate import run_schema_migrations
from web.routers.pages import router
from web.services import swing_board
from tests.test_swing_session import prices, DAY, E


def demo_db():
    connection.init_db()
    run_schema_migrations()
    with connection.get_db() as db:
        db.execute("""INSERT INTO positions (ticker,market,strategy_name,entry_price,entry_date,ticker_name)
                    VALUES ('AMZN','US','demo',100,'2026-11-23','테스트 보유 종목')""")


def app_for_test(role):
    app = FastAPI()

    @app.middleware("http")
    async def principal(request, call_next):
        request.state.user = SimpleNamespace(role=role, username="테스트")
        request.state.csrf_token = "test"
        return await call_next(request)

    app.include_router(router)
    return app


def seed_market(market, changes, monkeypatch, *, complete=False):
    version = "test-" + market
    cutoff = inputs.clocks(market, DAY)[0]
    if complete:
        changes = {**changes, **{f"T{i:02}": -.02 for i in range(30 - len(changes))}}
    prepared = prices(market, DAY, changes, cutoff)
    if complete:
        prepared.update(market=market, weekly_screen={"complete": True, "resolved": 120, "expected": 120},
                        weekly_observed_at=prepared["observed_at"], weekly_turnover={"confirmed": True})
        for row in prepared["members"]:
            row["in_weekly_universe"] = True
    prepared["prices"] = {t: inputs.encode_bars(df) for t, df in prepared.pop("bars").items()}
    inputs.save_preparation(market, DAY, version, prepared, cutoff - timedelta(minutes=12), cutoff)
    monkeypatch.setattr(inputs, "policy", lambda m: ("test-" + m, {"model": "demo"}, E()))
    monkeypatch.setattr(swing_session.swing_news, "window", lambda *a: dict(
        status="available", parse_rate=1., fresh_24h_ratio=1., model="demo", model_calls=1,
        usage_reported_calls=1, cost_usd=0., article_count=4, domain_count=2,
        by_ticker={"NVDA": {"direction": 1, "instrument_id": "US-NVDA", "events": [
            dict(article_id="x", title="실적 발표 원문 (테스트)", publisher="example.org",
                 published_at="2026-12-24T12:34:00+00:00", url="https://example.org/release")]}},
    ))
    return swing_session.freeze(market, DAY, clock=lambda: cutoff)


@pytest.fixture
def board_db(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "board.db")
    demo_db()
    run_schema_migrations()
    return connection.DB_PATH


def test_board_renders_empty_and_does_not_query_kis_or_news(board_db, monkeypatch):
    monkeypatch.setattr(swing_session.swing_news, "collect", lambda *a: pytest.fail("paid call"))
    monkeypatch.setattr(inputs.swing_universe, "fetch_history", lambda *a: pytest.fail("price call"))
    owner = TestClient(app_for_test("owner"))
    for path in ("/", "/signals", "/validation", "/validation?venue=US&period=20"):
        result = owner.get(path)
        assert result.status_code == 200
        assert "/api/paper-trading/orders" not in result.text
    assert owner.get("/api/swing").json()["entry_allowed"] is False
    assert owner.get("/api/swing/validation?market=US&version=bogus").status_code == 404
    assert owner.get("/api/swing/validation?market=OTHER").status_code == 422
    guest = TestClient(app_for_test("viewer"))
    assert "테스트 보유 종목" not in guest.get("/signals").text
    assert guest.get("/api/swing").json()["holdings"] == []


@pytest.mark.parametrize("error,label", [
    ("CompletionLengthError", "응답 길이 제한으로 중단"),
    ("UnconfirmedCompletionError", "모델 응답 수신 미확인"),
])
def test_failed_batch_reservations_are_visible_without_repeating_the_news_job(board_db, monkeypatch, error, label):
    from llm import client
    from pipeline import swing_clock, swing_news
    from tests.test_swing_news import Model, Searcher, article, resolver

    now = inputs.clocks("US", DAY)[0] - timedelta(minutes=15)
    stories = [article(f"Demo story {n}", f"https://example{n}.com/story", now=now) for n in range(20)]
    failed = Model(answer=getattr(client, error)("private description"))
    collect = swing_news.collect
    monkeypatch.setattr(swing_news, "collect", lambda market, clock: collect(
        market, searcher=Searcher(stories), llm=failed, resolver=resolver, clock=clock))
    swing_clock.tick("US", "news", clock=lambda: now)
    swing_clock.tick("US", "news", clock=lambda: now + timedelta(minutes=1))
    original = swing_board.board
    monkeypatch.setattr(swing_board, "board", lambda **kw: original(now=now + timedelta(minutes=2), **kw))
    owner = TestClient(app_for_test("owner"))
    quality = owner.get("/api/swing").json()["markets"][1]["quality"]["news"]
    assert quality["requested_max_tokens"] == 16_384 and quality["model_calls"] == 1
    assert quality["article_count"] == 0 and quality["usable_article_count"] == 20
    html = owner.get("/signals").text
    assert label in html and "유효한 모델 응답 없음" in html and "private description" not in html
    assert len(failed.prompts) == 1


def test_closed_session_status_is_distinct_from_next_open_and_never_discloses_job_details(board_db, monkeypatch):
    from web.services import swing_store

    now = datetime.fromisoformat("2026-12-24T18:46Z")

    def us(when):
        return swing_board.board(now=when, owner=False)["markets"][1]

    result = {"counts": {"NYSE": 60, "private": 1}, "ranking_sources": {"private": "internal-only"}}
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_jobs(market,session_date,phase,claimed_at,finished_at,state,result_json)
            VALUES('US',?,'turnover',?,?,'deferred',?)""",
            (DAY, DAY+"T18:30:02+00:00", DAY+"T18:30:05+00:00", swing_store.dumps(result)))
        db.execute("""INSERT INTO swing_jobs(market,session_date,phase,claimed_at,finished_at,state,result_json)
            VALUES('US',?,'settle',?,?,'done',?)""",
            (DAY, DAY+"T18:45:01+00:00", DAY+"T18:45:02+00:00", swing_store.dumps(
                {"entries":{"inserted": 0, "unavailable": 0}, "exits":{"sensitive": "internal-only"}})))
    monkeypatch.setattr(inputs, "configured_version", lambda market: "active")
    assert us(datetime.fromisoformat(DAY+"T18:29Z"))["closing_jobs"] is None
    running = us(datetime.fromisoformat(DAY+"T18:30:03Z"))["closing_jobs"]
    assert running["turnover"]["state"] == "running" and not running["turnover"]["counts"]
    assert "settle" not in running
    market = us(now)
    assert market["session"] == "2026-12-28" and market["completed_session"] == DAY
    status = market["closing_jobs"]
    assert status["turnover"]["counts"] == {"NYSE": 60} and status["turnover"]["retry"] == "12.25 06:30"
    assert status["settle"]["inserted"] == 0 and "internal-only" not in str(market)
    assert not market["jobs"] and not market["observations"]
    board = swing_board.board(now=now)
    monkeypatch.setattr(swing_board, "board", lambda **kw: board)
    html = TestClient(app_for_test("viewer")).get("/signals").text
    assert "2026-12-24 장후 점검" in html and "거래대금 순위 · 공개 대기" in html
    assert "12.25 06:30" in html and "한미 합계" in html and "NYSE 60개" in html and "internal-only" not in html


def test_turnover_history_summarizes_only_known_fields_for_owner_after_completion(board_db, monkeypatch):
    from web.services import swing_store

    now = datetime.fromisoformat(DAY + "T21:31Z")
    result = {"counts": {"NASDAQ": 60}, "ranking_sources": {
        "NYSE": {"rejected": {"kis_trade_pbmn": "provider_5xx", "naver_priceTop_usd": "private-raw"}},
        "NASDAQ": {"source": "kis_dated_trade_pbmn_usd", "daily_checks": 60, "independent_checks": 3,
                   "recovered_request": {"stage": "daily", "reason": "provider_connection_failed"},
                   "rejected": {"private-field": "private-raw"}},
        "private-exchange": "private-raw"}}
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_jobs(market,session_date,phase,claimed_at,finished_at,state,attempts,result_json)
            VALUES('US',?,'turnover',?,?,'deferred',2,?)""",
            (DAY, DAY+"T21:30:01+00:00", DAY+"T21:30:50+00:00", swing_store.dumps(result)))
    monkeypatch.setattr(inputs, "configured_version", lambda market: "active")

    def get(when, owner):
        return swing_board.board(now=when, owner=owner)

    past = get(now - timedelta(seconds=20), True)["markets"][1]["closing_jobs"]["turnover"]
    assert not past.get("history") and past["state"] == "running"
    guest, owner = get(now, False), get(now, True)
    assert "history" not in guest["markets"][1]["closing_jobs"]["turnover"]
    assert "provider_5xx" not in str(guest) and "private-" not in str(owner)
    checks = owner["markets"][1]["closing_jobs"]["turnover"]["history"]
    assert len(checks) == 1 and checks[0]["attempt"] == 2
    monkeypatch.setattr(swing_board, "board", lambda **kw: owner)
    html = TestClient(app_for_test("owner")).get("/signals").text
    assert "거래소별 확인 이력" in html and "공급자 서버 오류" in html
    assert "일봉 60개 대조" in html and "일봉 재조회 성공" in html
    assert "보통주 3개 정규장 표본 대조" in html
    assert "private-" not in html and "provider_5xx" not in html and "kis_dated_trade_pbmn_usd" not in html


def test_configuration_readout_has_no_comparator_or_provider_calls(board_db, monkeypatch):
    for market in ("US", "KRX"):
        before = inputs.policy(market)[0]
        with monkeypatch.context() as m:
            m.setattr(inputs, "LegacyComparator", lambda *a, **kw: pytest.fail("read path built a scorer"))
            m.setattr(inputs.swing_news, "collect", lambda *a: pytest.fail("called model"))
            assert inputs.configured_version(market) == before


def test_previous_version_is_identified_without_rewriting_its_report(board_db, monkeypatch):
    seed_market("US", {"NVDA": .18}, monkeypatch)
    when = datetime.fromisoformat(DAY + "T18:46Z")
    from web.services import decision_label_service
    monkeypatch.setattr(decision_label_service, "observation_cutoff", lambda value: min(when, value))
    monkeypatch.setattr(inputs, "configured_version", lambda market: "next-version")
    original = swing_board.validation("US", now=when)
    assert original["previous_version"] and original["version"] == "test-US"
    assert original["window"]["recorded"] == 1 and original["gates"]["B"]["status"] == "collecting"
    assert original["window"]["maturity_kst"] == "2027.04.22 05:00"
    customer = TestClient(app_for_test("owner"))
    with monkeypatch.context() as m:
        m.setattr(swing_board, "validation", lambda *a: original)
        result = customer.get("/validation?venue=US")
        assert "이전 버전의 관측 기록" in result.text and "2027.04.22 05:00" in result.text
        assert "next-version" in result.text
    monkeypatch.setattr(inputs, "configured_version", lambda market: "test-US")
    same = swing_board.validation("US", now=when)
    assert not same["previous_version"] and same["window"] == original["window"]
    monkeypatch.setattr(inputs, "configured_version", lambda market: 1 / 0)
    missing = swing_board.validation("US", now=when)
    assert missing["configured_version"] is None and not missing["previous_version"]
    assert missing["window"] == original["window"]


def test_board_links_only_active_evidence_and_withholds_incomplete_notice(board_db, monkeypatch):
    seed_market("KRX", {"0126Z0": .12}, monkeypatch)
    first = seed_market("US", {"NVDA": .18, "LMT": .17, "TSLA": .12, "AMD": -.02}, monkeypatch)
    now = datetime(2026,12,24,15,tzinfo=timezone.utc)
    from web.services import decision_label_service
    # Advance only the synthetic clock. Production rejects future report inputs.
    monkeypatch.setattr(decision_label_service, "observation_cutoff", lambda value: min(now, value))
    board = swing_board.board(now=now, owner=True)
    kr, us = board["markets"]
    assert not kr["observations"] and kr["latest_session"] == DAY and kr["session"] == "2026-12-28"
    assert us["count"] == 2 and len(us["observations"]) == 3
    assert us["validation"]["window"]["recorded"] == 1
    assert us["quality"]["coverage"]["news"] == 4
    monkeypatch.setattr(swing_board, "board", lambda **k: board)
    owner = TestClient(app_for_test("owner"))
    html = owner.get("/").text
    assert "실적 발표 원문 (테스트)" in html and "https://example.org/release" in html
    assert "주간 심사 확인" in html and "주간 종목 범위 미확인" in html and "성과 비교 제외" in html
    assert "0.00000" in html and "테스트 보유 종목" in html and "진입 보류" in html
    assert "기존 관심주만 확인했습니다" in html
    assert swing_alerts.observations(first["run_id"], send=lambda **k: pytest.fail("incomplete"), now=now) == "unavailable"
    with connection.get_db() as db:
        assert not db.execute("SELECT 1 FROM swing_notices").fetchone()


@pytest.mark.parametrize("complete", [False, True])
def test_missing_weekly_scope_is_distinct_from_a_verified_cash_day(board_db, monkeypatch, complete):
    seed_market("US", {"NVDA": -.04}, monkeypatch, complete=complete)
    now = datetime(2026, 12, 24, 15, tzinfo=timezone.utc)
    board = swing_board.board(now=now)
    monkeypatch.setattr(swing_board, "board", lambda **k: board)
    html = TestClient(app_for_test("viewer")).get("/signals").text
    assert ("이번 거래일은 현금 보유로 기록합니다." in html) == complete
    assert ("이번 거래일은 평가할 수 없습니다." in html) == (not complete)


def test_verified_observations_never_send_twice(board_db, monkeypatch):
    first = seed_market("US", {"NVDA": .18, "LMT": .17, "TSLA": .12}, monkeypatch, complete=True)
    now = datetime(2026, 12, 24, 15, tzinfo=timezone.utc)
    notices = []
    def sender(**kw):
        notices.append(kw["content"])
        return True
    assert swing_alerts.observations(first["run_id"], send=sender, now=now) == "sent"
    assert swing_alerts.observations(first["run_id"], send=sender, now=now) == "duplicate"
    assert len(notices) == 1 and "NVDA" in notices[0] and "LMT" not in notices[0]
    assert "매수" not in notices[0]


@pytest.mark.parametrize("legacy", [False, True])
def test_frozen_board_distinguishes_share_basis_and_legacy_records(board_db, monkeypatch, legacy):
    assess = swing_session.assess

    def with_history(*args, **kwargs):
        members, ranks = assess(*args, **kwargs)
        for m in members:
            info = m["indicator_history"]
            if legacy:
                del m["indicator_history"]
            elif m["ticker"] == "NVDA":
                info["splits"] = [{"date": "2026-07-02", "factor": 4}]
            else:
                info.update({"from": "2026-06-17", "trimmed": 3})
        return members, ranks

    monkeypatch.setattr(swing_session, "assess", with_history)
    seed_market("US", {"NVDA": .18, "AMD": -.02}, monkeypatch)
    html = TestClient(app_for_test("owner")).get("/signals").text
    if legacy:
        assert "주식 수 환산 기록이 없는 회차" in html and "분할·병합 1건 반영" not in html
    else:
        assert "분할·병합을 반영한 종목 1개" in html and "과거 자료 일부를 제외한 종목 1개" in html
        assert "분할·병합 1건 반영" in html and "장기 지표는 2026-06-17부터 계산" in html


def test_company_filing_coverage_does_not_disclose_held_instrument_types(board_db, monkeypatch):
    from web.services import swing_store

    now = datetime(2026, 12, 24, 15, tzinfo=timezone.utc)
    result = dict(status="partial", available=2, applicable=3, total=4, etf_excluded=1,
                  issues={"no_sec_cik": 1})
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_jobs (market,session_date,phase,claimed_at,state,result_json)
            VALUES('US',?,'filings:10',?,'done',?)""", (DAY, now.isoformat(), swing_store.dumps(result)))
    original = swing_board.board
    monkeypatch.setattr(swing_board, "board", lambda **kw: original(now=now, **kw))
    html = TestClient(app_for_test("owner")).get("/signals").text
    assert "기업 공시 확인 2 / 3" in html and "ETF 1개는 기업 공시 대상 밖" in html
    assert "SEC 발행사 번호 없음 1개" in html
    guest = TestClient(app_for_test("viewer"))
    assert "ETF 1개는 기업 공시 대상 밖" not in guest.get("/signals").text
    assert guest.get("/api/swing").json()["markets"][1]["jobs"]["filings:10"]["result"] == {"status": "partial"}


def test_recovered_turnover_evidence_keeps_the_original_error_on_screen(board_db, monkeypatch):
    seed_market("KRX", {"0126Z0": .12}, monkeypatch)
    original = swing_board.board

    def snapshot(**kwargs):
        board = original(**kwargs)
        board["markets"][0]["quality"]["rankings"] = {
            "KOSPI": dict(source="kis_krx_dated_turnover", verified=60, currency="KRW",
                          recovered_request=dict(stage="daily", reason="provider_connection_failed")),
            "KOSDAQ": dict(source="kis_krx_dated_turnover", verified=60, currency="KRW"),
        }
        return board

    monkeypatch.setattr(swing_board, "board", snapshot)
    html = TestClient(app_for_test("owner")).get("/signals").text
    assert html.count("일봉 재조회 성공 · 공급자 연결 실패") == 1
    assert html.count("60종목 확인 · KRW") == 2


def test_krx_board_explains_use_of_regular_close(board_db, monkeypatch):
    original = inputs.save_preparation

    def save(market, day, version, data, *args, **kwargs):
        data["members"][0].update(close_source="naver_krx_regular", close_corrected=True,
                                  fundamental={"status": "partial", "details": {"recalculated_metrics": ["pbr"]}},
                                  krx_history_checks={"2026-01-02": {"kind": "cash"},
                                                      "2026-03-27": {"kind": "prior_close"}})
        return original(market, day, version, data, *args, **kwargs)

    monkeypatch.setattr(inputs, "save_preparation", save)
    seed_market("KRX", {"0126Z0": .12}, monkeypatch)
    html = TestClient(app_for_test("owner")).get("/signals").text
    assert "정규장 종가 확인</dt><dd>1 / 1" in html
    assert "정규장 종가 사용 · 네이버와 Yahoo 일치" in html
    assert html.count("장후 가격과 종가 구분") == 1
    assert "정규장 종가로 PER 또는 PBR 재계산</dt><dd>1종목" in html
    assert "정규장 종가로 투자 배수 1개 재계산" in html
    assert "장기 지표용 과거 현금배당 확인</dt><dd>1건" in html
    assert "전일 가격이 반복된 시세 대조</dt><dd>1건" in html


def test_owner_sees_per_instrument_sensitivity_table(board_db, monkeypatch):
    base = swing_board.validation("US")
    row = {"ticker": "GOLD (2026-02-03)", "passed": False, "days": {"basket": 58},
           "mean_pct": {"net": 2.2, "index": .12, "basket": -.41, "price": .05}}
    base["horizons"]["10"]["D"]["leave_one_out"] = {
        "tested": 1, "failed": [row["ticker"]], "worst_mean_pct": {"basket": -.41}, "rows": [row],
    }
    monkeypatch.setattr(swing_board, "validation", lambda *a: base)
    screen = TestClient(app_for_test("owner")).get("/validation?venue=US&period=10")
    assert screen.status_code == 200
    assert "GOLD (2026-02-03)" in screen.text and "58일" in screen.text
    assert "현금일에도 전체 적격" in screen.text and "제외 종목" in screen.text


@pytest.fixture
def article_db(board_db, monkeypatch):
    from tests.test_swing_news import article, Model, Searcher, resolver
    from pipeline import swing_news
    from web.services import decision_label_service
    cutoff = inputs.clocks("US", DAY)[0]
    seen = cutoff - timedelta(minutes=15)
    changes = {"QQQA": .21, "QQQB": .15, "QQQC": .10, "AAPL": .09, "MSFT": -.02}

    def instrument(db, market, ticker, as_of):
        entry = resolver(db, market, ticker, as_of)
        return {**entry, "instrument_id": f"{market}-{ticker}"} if entry else None

    stories = [
        article("Apple and Target announce a deal", "https://news.example/apple", now=seen),
        article("Microsoft update", "https://press.example/microsoft", now=seen, hours=-1),
        article("Unrelated <b>markets</b> story", "https://press.example/market", now=seen,
                snippet="Raw text must stay out of the response."),
        article("Stale story", "https://press.example/old", now=seen, hours=-30),
    ]
    model = Model([("Apple", "AAPL", "Apple", "up"), ("Target", "TGT", "Target", "up"),
                   ("Microsoft", "MSFT", "Microsoft", "down")])
    response = swing_news.collect("US", searcher=Searcher(stories), llm=model, resolver=instrument,
                                  clock=lambda: seen)
    assert response["status"] == "available" and len(model.prompts) == 1
    with connection.get_db() as db:
        frozen = swing_news.window(db, "US", DAY, cutoff)
    prepared = prices("US", DAY, changes, cutoff)
    prepared["prices"] = {t: inputs.encode_bars(df) for t, df in prepared.pop("bars").items()}
    inputs.save_preparation("US", DAY, "trace", prepared, seen, cutoff)
    monkeypatch.setattr(inputs, "policy", lambda m: ("trace", {"model": frozen["model"]}, E()))
    assert swing_session.freeze("US", DAY, clock=lambda: cutoff)["status"] == "complete"
    monkeypatch.setattr(decision_label_service, "observation_cutoff", lambda value: value)
    monkeypatch.setattr(swing_news, "collect", lambda *a, **kw: pytest.fail("unexpected news collection"))
    original = swing_board.board
    monkeypatch.setattr(swing_board, "board", lambda **kw: original(now=cutoff + timedelta(minutes=10), **kw))
    return cutoff


def test_owner_can_trace_analyzed_articles_outside_the_three_picks(article_db):
    owner = TestClient(app_for_test("owner"))
    us = owner.get("/api/swing").json()["markets"][1]
    assert "AAPL" not in [m["ticker"] for m in us["observations"]]
    review = us["quality"]["article_review"]
    assert review["cutoff_kst"] == "2026.12.24 23:15:00"
    assert review["last_fetch_kst"] == "2026.12.24 23:00:00"
    assert len(review["linked"]) == 2 and len(review["other"]) == 1
    msft, apple = review["linked"]
    assert msft["links"][0]["ticker"] == "MSFT" and msft["links"][0]["price_rank"] is None
    assert apple["published_kst"] == "2026.12.24 21:00:00"
    assert apple["seen_kst"] == apple["completed_kst"] == review["last_fetch_kst"]
    picked, discovery = apple["links"]
    assert (picked["ticker"], picked["price_rank"], picked["news_rank"]) == ("AAPL", 4, 3)
    assert discovery["ticker"] == "TGT" and discovery["discovery"] and discovery["news_rank"] is None
    html = owner.get("/signals").text
    assert "기업 연결 기사 2건" in html and "가격 4위 → 뉴스 반영 3위" in html
    assert "가격 조건 미달" in html and "탐색 목록 · 순위 제외" in html
    assert "Unrelated &lt;b&gt;markets&lt;/b&gt;" in html and "Stale story" not in html
    assert "Raw text must stay" not in html and "Raw text must stay" not in str(review)
    viewer = TestClient(app_for_test("viewer"))
    assert viewer.get("/api/swing").json()["markets"][1]["quality"]["article_review"] is None
    assert "Apple and Target" not in viewer.get("/signals").text


def test_article_review_uses_only_frozen_revision_and_rejects_a_gap(article_db):
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_news_articles
            SELECT 'late-id',market,session_date,url,url_key,publisher,publisher_domain,'After cutoff revision',
                   'late',snippet,published_at,?,?,content_hash FROM swing_news_articles
            WHERE url='https://news.example/apple'""", ((article_db + timedelta(minutes=2)).isoformat(),)*2)
        db.execute("UPDATE swing_news_articles SET url='javascript:alert(0)' WHERE url='https://press.example/market'")
    owner = TestClient(app_for_test("owner"))
    html = owner.get("/signals").text
    assert "After cutoff revision" not in html and "Apple and Target" in html and "javascript:" not in html
    with connection.get_db() as db:
        db.execute("UPDATE swing_news_analyses SET completed_at=?", ((article_db + timedelta(seconds=1)).isoformat(),))
    html = owner.get("/signals").text
    assert "확정 당시의 기사 목록을 대조할 수 없어" in html and "Apple and Target" not in html
    assert "신규 진입 잠금" in html


@pytest.mark.parametrize("change", [
    "UPDATE swing_news_analyses SET model='other'",
    "UPDATE swing_news_analyses SET version='unrelated'",
    "UPDATE swing_news_articles SET published_at='2011-12-24T12:00:00.000000+00:00'",
    "UPDATE swing_news_articles SET published_at='2026-12-24T12:00:00.000000'",
    "UPDATE swing_news_articles SET seen_at='2026-12-24T14:20:00.000000+00:00'",
    "UPDATE swing_news_articles SET url='https://other.example/' WHERE url='https://news.example/apple'",
])
def test_invalid_news_trace_never_hides_frozen_prices_or_owner_holdings(article_db, change):
    with connection.get_db() as db:
        db.execute(change)
    response = TestClient(app_for_test("owner")).get("/api/swing").json()
    us = response["markets"][1]
    assert us["quality"]["article_review"] == {"status": "unverified"}
    assert len(us["observations"]) == 3
    assert len(response["holdings"]) == 1 and response["entry_allowed"] is False


def test_krx_board_never_labels_provisional_amounts_as_a_verified_us_screen(board_db, monkeypatch):
    original = inputs.save_preparation

    def save(market, day, version, data, *args, **kwargs):
        data["weekly_turnover"] = dict(method="reported_krw_v1", confirmed=False, checked=29, unconfirmed=4)
        data["reason"] = "weekly_turnover_unconfirmed"
        return original(market, day, version, data, *args, **kwargs)

    monkeypatch.setattr(inputs, "save_preparation", save)
    seed_market("KRX", {"0126Z0": .12}, monkeypatch)
    html = TestClient(app_for_test("owner")).get("/signals").text
    assert "국내 20거래일 원화 거래대금 확인 29종목 · 미확인 4종목" in html
    assert "추정액이 편입 순위를 바꿀 수 있어 주간 선정을 보류했습니다." in html
    assert "평균가가 당일 가격 범위를" not in html

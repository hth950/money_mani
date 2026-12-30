"""Real-account positions are private, all-or-nothing per market and never orders."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
import requests
from fastapi.testclient import TestClient

from market_data import kis_balance as kis
from market_data.calendar import completed_sessions
from pipeline import kis_holding_review as review, scheduler, swing_clock
from tests.test_kis_balance import DOMESTIC, FOREIGN
from tests.test_kis_holding_news import SAMSUNG, CISCO
from tests.test_swing_board import app_for_test, demo_db
from web.db import connection
from web.routers import portfolio as routes
from web.services import portfolio_service as service

NOW = datetime(2026, 12, 30, 3, 45, tzinfo=timezone.utc)


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "owner.db")
    monkeypatch.setattr(service, "utc_now", lambda: NOW)
    monkeypatch.setattr(kis, "account_scope", lambda: "test-scope")
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("external request"))
    demo_db()
    return service.PortfolioService()


def balance(market):
    return [kis._position(market, DOMESTIC if market == "KRX" else FOREIGN)]


def frame(market, ticker, start, end, **opts):
    assert opts["holding_mark"] is True
    dates = completed_sessions(market, NOW, 90)
    assert dates[0] == start and dates[-1] == end
    scale = 500 if market == "KRX" else 1
    values = [scale * (100 - (89 - i) * 0.08) for i in range(90)]
    return pd.DataFrame(
        {
            "Open": values,
            "Close": values,
            "High": values,
            "Low": values,
            "Stock Splits": 0.0,
            "Volume": 12000,
        },
        index=pd.DatetimeIndex(dates),
    )


def listing(db, market, ticker, now):
    return dict(SAMSUNG if market == "KRX" else CISCO)


def news(market, item, *, clock):
    assert not ({"avg_price", "account", "quantity", "current_price", "pnl_pct"} & item.keys())
    return {
        "status": "available",
        "checked_at": clock().isoformat(),
        "source": "공개 기사",
        "summary": "계약 관련 기사 1건을 확인했습니다.",
        "articles": [
            {
                "title": "회사 소식 <script>unsafe()</script>",
                "topic": "계약·수주",
                "url": "https://example.org/news",
                "published_at": NOW.isoformat(),
                "publisher": "보도기관",
            }
        ],
    }


def sec(*args):
    return {
        "status": "available",
        "details": {
            "cik": "858877",
            "events": [
                {"id": "0000858877-26-000001", "accepted_at": NOW.isoformat(), "form": "8-K", "items": "2.02"}
            ],
        },
    }


def dart(*args):
    return {
        "status": "available",
        "details": {
            "disclosure_type": "B",
            "events": [{"id": "20261230000001", "receipt_date": "20261230", "title": "주요사항 보고서"}],
        },
    }


def analyze(market, rows, previous, *, clock):
    return review.review_positions(
        market,
        rows,
        previous,
        clock=clock,
        news=news,
        fetch=frame,
        source=SimpleNamespace(dart=dart, sec=sec),
        policy={},
    )


def basic(market, rows, previous, *, clock):
    return rows


def refresh(book, when=NOW, fetch=balance, evaluate=basic):
    return book.refresh(clock=lambda: when, fetch=fetch, analyze=evaluate)


def client_for(role):
    app = app_for_test(role)
    app.include_router(routes.router)
    return TestClient(app)


def test_no_old_ticker_fallback_and_confirmed_liquidation(book):
    with connection.get_db() as db:
        db.execute("INSERT INTO portfolio_snapshots(ticker,market,quantity) VALUES ('OLD','US',10)")
    assert book.get_latest_snapshot() == []
    assert {m["status"] for m in book.snapshot()["markets"]} == {"waiting"}
    assert refresh(book)
    assert [r["ticker"] for r in book.get_latest_snapshot()] == ["005930", "CSCO"]
    assert len(book.list_snapshots("CSCO")) == 1
    assert refresh(book, NOW + timedelta(minutes=31), lambda _: [])
    later = book.snapshot(now=NOW + timedelta(minutes=31))
    assert all(m["verified"] and m["count"] == 0 for m in later["markets"])
    assert all("OLD" not in str(m) for m in later["markets"])
    assert len(book.list_snapshots()) == 2


def test_failure_after_empty_is_not_another_confirmed_empty(book, monkeypatch):
    assert refresh(book, fetch=lambda m: [])
    later = NOW + timedelta(minutes=2)
    monkeypatch.setattr(service, "utc_now", lambda: later)

    def unavailable(m):
        raise kis.BalanceError("connection")

    assert refresh(book, later, unavailable)
    us = book.snapshot()["markets"][1]
    assert us["status"] == "failed" and us["stale"] and not us["verified"]
    page = client_for("owner").get("/portfolio")
    assert "이전 조회 당시" in page.text and "조회 실패" in page.text
    assert "보유한 미국 주식이 없습니다" not in page.text


def test_partial_outage_keeps_last_record_and_never_returns_it_as_current(book, monkeypatch, caplog):
    monkeypatch.setattr(review.universe, "resolve_instrument", listing)
    assert refresh(book, evaluate=analyze)
    later = NOW + timedelta(minutes=1)
    monkeypatch.setattr(service, "utc_now", lambda: later)

    def update(m):
        if m == "US":
            raise ValueError("forbidden value in broker error")
        return []

    assert refresh(book, later, update)
    kr, us = book.snapshot()["markets"]
    assert kr["verified"] and kr["count"] == 0
    assert us["stale"] and not us["verified"] and us["status"] == "failed"
    assert us["positions"][0]["ticker"] == "CSCO" and us["positions"][0]["review"] is None
    assert book.get_latest_snapshot() == []
    assert "forbidden value" not in str(us) + caplog.text
    assert not book.snapshot(now=later + timedelta(days=2))["markets"][0]["verified"]


def test_disconnected_and_changed_account_cannot_inherit_old_account(book, monkeypatch):
    assert refresh(book)
    monkeypatch.setattr(kis, "account_scope", lambda: "different")
    assert book.get_latest_snapshot() == [] and book.list_snapshots() == []
    monkeypatch.setattr(kis, "account_scope", lambda: None)
    assert not book.snapshot()["configured"]
    assert not refresh(book, fetch=lambda *_: pytest.fail("not configured"))
    assert "Cisco" not in client_for("owner").get("/portfolio").text


def test_overlapping_refreshes_and_late_worker_cannot_overwrite_newer_check(book):
    first = book.reserve(clock=lambda: NOW)
    assert not book.reserve(clock=lambda: NOW + timedelta(seconds=31))
    assert book.snapshot()["busy"]
    later = NOW + service.LEASE + timedelta(seconds=1)
    assert refresh(book, later, lambda m: [])
    book.run(first, clock=lambda: later + timedelta(seconds=1), fetch=balance, analyze=basic)
    assert all(m["count"] == 0 for m in book.snapshot(now=later)["markets"])
    assert not book.reserve(clock=lambda: later + timedelta(seconds=10))


def test_analysis_failure_keeps_exact_balances_and_legacy_ledgers_untouched(book, caplog):
    def fail(*args, **kw):
        raise RuntimeError("sensitive provider details")

    def existing():
        with connection.get_db() as db:
            return [
                db.execute("SELECT count(*) FROM " + t).fetchone()[0]
                for t in (
                    "positions",
                    "paper_positions",
                    "swing_notices",
                    "swing_disclosures",
                    "swing_runs",
                    "swing_holding_events",
                    "portfolio_snapshots",
                )
            ]

    before = existing()
    assert refresh(book, evaluate=fail)
    assert len(book.get_latest_snapshot()) == 2
    assert all(m["issue"] for m in book.snapshot()["markets"])
    assert existing() == before and "sensitive" not in caplog.text


def test_private_dashboard_and_html_use_saved_evidence_only(book, monkeypatch):
    monkeypatch.setattr(review.universe, "resolve_instrument", listing)
    assert refresh(book, evaluate=analyze)
    monkeypatch.setattr(kis, "fetch", lambda *_: pytest.fail("GET contacted broker"))
    owner = client_for("owner")
    page = owner.get("/portfolio")
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    assert "0.025주" in page.text and "매도 검토" in page.text and "보유 관찰" in page.text
    assert "손실 점검선" in page.text and "20일 등락" in page.text
    assert "계약 관련" in page.text and "&lt;script&gt;unsafe()" in page.text
    assert "dart.fss.or.kr" in page.text and "sec.gov" in page.text
    assert "테스트 보유 종목" not in page.text
    for path in ("/", "/signals"):
        page = owner.get(path)
        assert "한투 실계좌" in page.text and "Cisco Systems" in page.text and "전략·모의 장부" in page.text
    for path in ("live", "status", "snapshots"):
        response = owner.get("/api/portfolio/" + path)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert "test-scope" not in response.text and "Cisco Systems" in response.text
    viewer = client_for("viewer")
    for url in ("/portfolio", "/api/portfolio/status", "/api/portfolio/live", "/api/portfolio/snapshots"):
        assert viewer.get(url).status_code == 403
    assert viewer.post("/api/portfolio/refresh").status_code == 403
    for url in ("/signals", "/api/swing"):
        text = viewer.get(url).text
        assert "Cisco Systems" not in text and "/portfolio" not in text and "한투 실계좌" not in text


def test_existing_scheduler_slot_runs_only_one_exchange_after_claim(book, monkeypatch):
    calls = []
    monkeypatch.setattr(service.PortfolioService, "refresh", lambda self, markets: calls.append(markets))
    monkeypatch.setattr(swing_clock, "tick", lambda *a: None)
    assert scheduler._swing_tick("US", "holdings") is None
    result = {"status": "done"}
    monkeypatch.setattr(swing_clock, "tick", lambda *a: result)
    assert scheduler._swing_tick("US", "news") is result
    assert scheduler._swing_tick("KRX", "holdings") is result
    assert calls == [("KRX",)] and result == {"status": "done"}


def test_manual_refresh_is_private_and_returns_no_holding_details(book, monkeypatch):
    async def fake_job(name, func, claims):
        assert name == "portfolio_refresh"
        result = func(claims, clock=lambda: NOW, fetch=balance, analyze=basic)
        assert "Cisco" not in result
        return 42

    monkeypatch.setattr(routes.job_service, "run_background", fake_job)
    owner = client_for("owner")
    response = owner.post("/api/portfolio/refresh")
    assert response.status_code == 200 and response.json()["job_id"] == 42
    assert "test-scope" not in response.text and "Cisco" not in response.text
    assert owner.post("/api/portfolio/refresh").json()["job_id"] is None


def test_between_sessions_keeps_last_close_through_new_year_then_expires(book, monkeypatch):
    from market_data.calendar import session_times

    monkeypatch.setattr(review.universe, "resolve_instrument", listing)
    close = session_times("KRX", "2026-12-30")[1]
    opening = session_times("KRX", "2027-01-04")[0]
    checked = close + timedelta(minutes=30)
    assert book.refresh(("KRX",), clock=lambda: checked, fetch=balance, analyze=analyze)
    for now in (checked, checked + timedelta(days=2), opening - timedelta(seconds=1)):
        kr = book.snapshot(now=now)["markets"][0]
        assert kr["verified"] and kr["positions"][0]["review"]["action"] == "exit"
    expired = book.snapshot(now=opening + timedelta(minutes=21))["markets"][0]
    assert expired["stale"] and expired["positions"][0]["review"] is None
    archive = expired["positions"][0]["archive"]
    assert "action" not in archive and archive["news"]["articles"] and archive["filings"]["items"]
    assert service._expired("KRX", checked + timedelta(seconds=1), checked)
    assert service._expired("KRX", close - timedelta(minutes=40), checked + timedelta(days=2))


def test_no_empty_flicker_and_no_old_decision_on_changed_balance(book, monkeypatch):
    monkeypatch.setattr(service, "resolve_instrument", listing)
    monkeypatch.setattr(review.universe, "resolve_instrument", listing)
    assert refresh(book, evaluate=analyze)
    now = NOW + timedelta(minutes=1)
    claims = book.reserve(clock=lambda: now)
    snap = book.snapshot(now=now)
    assert snap["busy"] and all(m["verified"] and m["count"] == 1 for m in snap["markets"])

    def revised(market):
        return [{**balance(market)[0], "quantity": 2}]

    def pending(market, rows, previous, *, clock):
        state = next(m for m in book.snapshot(now=now)["markets"] if m["market"] == market)
        assert state["status"] == "analyzing" and state["verified"]
        row = state["positions"][0]
        assert row["quantity"] == 2 and not row.get("review")
        assert row["archive"]["news"]["articles"] and "action" not in row["archive"]
        return analyze(market, rows, previous, clock=clock)

    book.run(claims, clock=lambda: now, fetch=revised, analyze=pending)
    assert all(m["issue"] is None and m["positions"][0]["review"] for m in book.snapshot(now=now)["markets"])


def test_bad_review_output_cannot_modify_or_clear_broker_balance(book):
    assert refresh(book, evaluate=lambda *a, **kw: [])
    assert all(m["count"] == 1 and m["issue"] for m in book.snapshot()["markets"])
    assert refresh(
        book, NOW + timedelta(minutes=1), evaluate=lambda m, rows, *a, **kw: [dict(rows[0], quantity=500)]
    )
    assert [
        m["positions"][0]["quantity"] for m in book.snapshot(now=NOW + timedelta(minutes=1))["markets"]
    ] == [3, 0.025]


def test_scoped_retention_preserves_last_good_balance_through_many_errors(book, monkeypatch):
    monkeypatch.setattr(service, "KEEP_CHECKS", 3)
    assert refresh(book)

    def fail(*args):
        raise kis.BalanceError("connection")

    for i in range(1, 7):
        now = NOW + timedelta(minutes=i)
        assert book.refresh(("US",), clock=lambda: now, fetch=fail, analyze=basic)
    assert book.snapshot(now=now)["markets"][1]["positions"][0]["quantity"] == 0.025
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM kis_portfolio_checks WHERE market='US'").fetchone()[0] == 4
        assert db.execute("SELECT count(*) FROM kis_portfolio_checks WHERE market='KRX'").fetchone()[0] == 1
    assert refresh(book, NOW + timedelta(minutes=8), lambda m: [])
    with connection.get_db() as db:
        assert db.execute("SELECT count(*) FROM kis_portfolio_checks WHERE market='US'").fetchone()[0] == 3


def test_time_budget_still_preserves_loss_checks(book, monkeypatch):
    monkeypatch.setattr(review.universe, "resolve_instrument", listing)
    times = iter([0, 211])
    monkeypatch.setattr(review, "time", SimpleNamespace(monotonic=lambda: next(times)))
    kr = analyze("KRX", balance("KRX"), [], clock=lambda: NOW)[0]
    assert kr["review"]["action"] == "exit" and "다음 점검" in kr["review"]["note"]


def test_job_creation_failure_releases_markets_and_summary_never_contains_positions(book, monkeypatch):
    async def unavailable(*args):
        raise RuntimeError("private failure")

    monkeypatch.setattr(routes.job_service, "run_background", unavailable)
    owner = client_for("owner")
    assert owner.post("/api/portfolio/refresh").status_code == 503
    assert not book.snapshot()["busy"] and all(m["status"] == "failed" for m in book.snapshot()["markets"])
    assert refresh(book, NOW + timedelta(minutes=1))
    summary = owner.get("/api/portfolio/status?summary=true")
    assert summary.status_code == 200 and "positions" not in summary.text and "Cisco" not in summary.text


def test_backtest_job_api_does_not_return_legacy_private_portfolio_data(book):
    from web.routers import backtest

    app = app_for_test("owner")
    app.include_router(backtest.router)
    client = TestClient(app)
    job = routes.job_service.create_job("portfolio_refresh")
    routes.job_service.complete_job(job, "private balance")
    response = client.get(f"/api/backtest/jobs/{job}")
    assert response.status_code == 404 and "private balance" not in response.text
    valid = routes.job_service.create_job("backtest_22")
    assert client.get(f"/api/backtest/jobs/{valid}").status_code == 200


def test_owner_authorization_same_origin_csrf_and_viewer_with_real_middleware(book, monkeypatch):
    from tests.test_auth import PASSWORD, _login
    from web.auth import service as auth
    from web.auth.config import get_auth_settings
    from web.auth.middleware import AuthMiddleware
    from web.db.migrate import run_schema_migrations
    from web.routers.auth import router as login_router
    from fastapi import FastAPI

    monkeypatch.setenv("MONEY_MANI_ENV", "test")
    monkeypatch.setenv("MONEY_MANI_SESSION_SECURE", "false")
    monkeypatch.setenv("MONEY_MANI_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("MONEY_MANI_ALLOWED_ORIGINS", "http://testserver")
    run_schema_migrations()
    app = FastAPI()
    app.add_middleware(AuthMiddleware, settings=get_auth_settings())
    app.include_router(login_router)
    app.include_router(routes.router)
    reached = []

    async def run(name, func, claims):
        reached.append(len(claims))
        func(claims, fetch=lambda m: [], clock=lambda: NOW)
        return 22

    monkeypatch.setattr(routes.job_service, "run_background", run)
    path = "/api/portfolio/refresh"
    for role in ("owner", "viewer"):
        auth.create_user(role, PASSWORD, role)
        with TestClient(app, follow_redirects=False, client=("127.0.0.1", 50000)) as user:
            assert user.get("/api/portfolio/status").status_code == 401
            assert _login(user, role).status_code == 303
            headers = {"Origin": "http://testserver", "X-CSRF-Token": user.cookies["money_mani_csrf"]}
            assert user.post(path, headers={"Origin": "http://testserver"}).status_code == 403
            assert user.post(path, headers={**headers, "Origin": "https://untrusted.test"}).status_code == 403
            assert user.post(path, headers=headers).status_code == (200 if role == "owner" else 403)
    assert reached == [2]


def test_cli_shows_fractional_positions_and_failed_read_separately(book, monkeypatch, capsys):
    from main import cmd_portfolio

    def fetch(market):
        if market == "KRX":
            raise kis.BalanceError("sensitive broker error")
        return balance(market)

    monkeypatch.setattr(kis, "fetch", fetch)
    cmd_portfolio(None)
    output = capsys.readouterr().out
    assert "KRX balance unavailable" in output and "sensitive" not in output
    assert "0.025" in output and "$100.5000" in output

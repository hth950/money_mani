"""The preview is recorded separately from both the original pre-open packet and final labels."""

from datetime import timedelta
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from market_data import swing_opening as feed
from market_data.calendar import session_times
from pipeline import swing_clock, swing_opening
from tests.test_swing_board import app_for_test, demo_db
from tests.test_swing_recommendations import seed, DAY, OPEN, CLOSE
from web.db import connection
from web.services import swing_board, swing_openings as checks, swing_store as store


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "test.db")
    demo_db()
    monkeypatch.setattr(feed, "kis_quote", lambda *a: pytest.fail("real KIS request"))
    monkeypatch.setattr(feed, "get", lambda *a, **k: pytest.fail("real web request"))


def us_candle(**changes):
    return dict(
        {
            "tymd": "20261224",
            "xymd": "20261224",
            "xhms": "093000",
            "open": "110.0050",
            "high": "112",
            "low": "109",
            "last": "111.45",
            "evol": "500",
        },
        **changes,
    )


def kr_candle(**changes):
    return dict(
        {
            "stck_bsop_date": "20261224",
            "stck_oprc": "11000",
            "stck_clpr": "11200",
            "stck_hgpr": "11300",
            "stck_lwpr": "10900",
            "acml_vol": "454600",
            "flng_cls_code": "00",
            "prtt_rate": "0.00",
        },
        **changes,
    )


def kr_minute(**changes):
    return (
        dict(
            stck_cntg_hour="090000",
            stck_prpr="11050",
            cntg_vol="45000",
            **kr_candle(),
        )
        | changes
    )


def use_chart(monkeypatch, candle):
    def get(url, params, headers):
        assert url.endswith("/chart/AAA")
        assert params["includePrePost"] == "false" and params["interval"] == "1d"
        assert params["events"] == "splits"
        return SimpleNamespace(json=lambda: {"chart": {"result": [candle]}})

    monkeypatch.setattr(feed, "get", get)
    monkeypatch.setattr(feed, "utc_now", lambda: OPEN + timedelta(minutes=1))


def test_overseas_uses_exact_regular_open_with_subcents(monkeypatch):
    def kis(path, tr, params):
        if tr == "HHDFS76240000":
            return {"output1": {"rsym": "DNASAAA"}, "output2": [{"xymd": "20261223"}]}
        assert path.endswith("/quotations/inquire-time-itemchartprice") and tr == "HHDFS76950200"
        assert params["NMIN"] == "1" and params["PINC"] == "0" and params["EXCD"] == "NAS"
        return {
            "output1": {"rsym": "DNASAAA"},
            "output2": [
                us_candle(xhms="093100", open="109"),
                us_candle(),
                us_candle(xhms="092900", open="99"),
            ],
        }

    monkeypatch.setattr(feed, "kis_quote", kis)
    daily = chart()
    daily["indicators"]["quote"][0]["open"][-1] = 110.00499725341797
    use_chart(monkeypatch, daily)
    assert feed.fetch("US", DAY, "AAA", "NASDAQ") == feed.Opening("kis_us_minute", 110.005, 500, OPEN)


@pytest.mark.parametrize(
    "rsym,rows",
    [
        ("DNYSAAA", [us_candle()]),
        ("DNASBBB", [us_candle()]),
        ("DNASAAA", [us_candle(xhms="093100")]),
        ("DNASAAA", [us_candle(xhms="092900")]),
        ("DNASAAA", [us_candle(), us_candle()]),
        ("DNASAAA", [us_candle(tymd="20261223")]),
        ("DNASAAA", [us_candle(xymd="20261223")]),
        ("DNASAAA", [us_candle(evol="0")]),
        ("DNASAAA", [us_candle(evol="1.2")]),
        ("DNASAAA", [us_candle(open="nan")]),
        ("DNASAAA", [us_candle(open="inf")]),
        ("DNASAAA", [us_candle(open=True)]),
        ("DNASAAA", [us_candle(high="105")]),
    ],
)
def test_overseas_does_not_approximate_missing_or_invalid_first_minute(monkeypatch, rsym, rows):
    monkeypatch.setattr(feed, "kis_quote", lambda *a: {"output1": {"rsym": rsym}, "output2": rows})
    with pytest.raises(ValueError):
        feed._overseas("AAA", "NASDAQ", "20261224", OPEN)


@pytest.mark.parametrize("day,local", [(DAY, "090000"), ("2027-01-04", "100000")])
def test_krx_dated_exchange_specific_bar(monkeypatch, day, local):
    code = day.replace("-", "")

    def kis(path, tr, params):
        assert params["FID_COND_MRKT_DIV_CODE"] == "J" and params["FID_INPUT_ISCD"] == "123456"
        if tr == "FHKST03010200":
            assert path.endswith("/quotations/inquire-time-itemchartprice")
            assert params["FID_INPUT_HOUR_1"] == local and params["FID_PW_DATA_INCU_YN"] == "N"
            return {"output2": [kr_minute(stck_bsop_date=code, stck_cntg_hour=local)]}
        assert path.endswith("/quotations/inquire-daily-itemchartprice") and tr == "FHKST03010100"
        assert params["FID_INPUT_DATE_1"] == params["FID_INPUT_DATE_2"] == code
        assert params["FID_ORG_ADJ_PRC"] == "1"
        return {"output1": {"stck_shrn_iscd": "123456"}, "output2": [kr_candle(stck_bsop_date=code)]}

    monkeypatch.setattr(feed, "kis_quote", kis)
    assert feed.fetch("KRX", day, "123456", "KOSPI") == feed.Opening(
        "kis_krx_minute", 11000, 45000, session_times("KRX", day)[0]
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"flng_cls_code": "05"},
        {"prtt_rate": "100"},
        {"flng_cls_code": ""},
        {"prtt_rate": None},
        {"prtt_rate": False},
        {"prtt_rate": "nan"},
    ],
)
def test_corporate_action_never_repaired_with_other_quote(monkeypatch, changes, ledger):
    monkeypatch.setattr(
        feed,
        "kis_quote",
        lambda *a: {"output1": {"stck_shrn_iscd": "123456"}, "output2": [kr_candle(**changes)]},
    )
    with pytest.raises(feed.UnsafeBasis):
        feed.fetch("KRX", DAY, "123456", "KOSPI")


@pytest.mark.parametrize(
    "minutes",
    [
        [kr_minute(stck_oprc="11050")],
        [kr_minute(stck_cntg_hour="085900")],
        [kr_minute(stck_cntg_hour="090100")],
        [kr_minute(stck_bsop_date="20261223")],
        [kr_minute(cntg_vol="0")],
        [kr_minute(), kr_minute()],
        [],
    ],
)
def test_krx_requires_matching_day_and_opening_minute(monkeypatch, ledger, minutes):
    def kis(path, tr, params):
        if tr == "FHKST03010200":
            return {"output2": minutes}
        return {"output1": {"stck_shrn_iscd": "123456"}, "output2": [kr_candle()]}

    monkeypatch.setattr(feed, "kis_quote", kis)
    with pytest.raises(ValueError):
        feed.fetch("KRX", DAY, "123456", "KOSPI")


def test_krx_cooldown_cannot_bypass_action_check_across_retries(ledger, monkeypatch):
    seed(monkeypatch, "KRX")
    bell = session_times("KRX", DAY)[0]

    def kis(path, tr, params):
        if minute == 1:
            return {
                "output1": {"stck_shrn_iscd": params["FID_INPUT_ISCD"]},
                "output2": [kr_candle(flng_cls_code="01")],
            }
        raise ValueError("KIS unavailable")

    monkeypatch.setattr(feed, "kis_quote", kis)
    for minute in (1, 5, 21):
        result = swing_clock.tick("KRX", "opening", clock=lambda: bell + timedelta(minutes=minute))
        assert result["status"] == "missing"
        assert result["reasons"] == {("corporate_action" if minute == 1 else "missing_quote"): 3}
    with connection.get_db() as db:
        assert not db.execute("SELECT 1 FROM swing_opening_checks").fetchone()


@pytest.mark.parametrize(
    "market,board,ticker",
    [
        ("US", "KOSPI", "AAA"),
        ("US", "NASDAQ", "a.b"),
        ("KRX", "KOSDAQ", "123456.KQ"),
        ("US", "NYSE", ""),
        ("KRX", "KOSPI", "123"),
    ],
)
def test_no_requests_for_wrong_venue_or_untrusted_ticker(market, board, ticker, ledger):
    with pytest.raises(ValueError):
        feed.fetch(market, DAY, ticker, board)


def chart():
    bell = OPEN.timestamp()
    return {
        "meta": {
            "symbol": "AAA",
            "exchangeTimezoneName": "America/New_York",
            "instrumentType": "EQUITY",
            "currency": "USD",
            "dataGranularity": "1d",
            "exchangeName": "NMS",
            "regularMarketTime": bell + 27,
        },
        "timestamp": [bell - 86400, bell],
        "indicators": {
            "quote": [
                {
                    "open": [100, 110],
                    "close": [100, 111],
                    "high": [112, 112],
                    "low": [96, 109],
                    "volume": [3000, 40000],
                }
            ]
        },
    }


def us_day(**changes):
    return dict(xymd="20261224", open="110", high="113", low="108", clos="110.89", tvol="90000") | changes


def test_confirmed_regular_daily_has_priority_over_first_minute(monkeypatch):
    use_chart(monkeypatch, chart())

    def broker(path, tr, params):
        assert path.endswith("/quotations/dailyprice") and tr == "HHDFS76240000"
        assert params == dict(AUTH="", EXCD="NAS", SYMB="AAA", GUBN="0", BYMD="20261224", MODP="0")
        return {"output1": {"rsym": "DNASAAA"}, "output2": [us_day(), us_day(xymd="20261223")]}

    monkeypatch.setattr(feed, "kis_quote", broker)
    price = feed.fetch("US", DAY, "AAA", "NASDAQ")
    assert price == feed.Opening(
        "kis_us_day",
        110,
        90000,
        OPEN + timedelta(seconds=27),
    )


@pytest.mark.parametrize(
    "symbol,days",
    [
        ("DNYSAAA", [us_day()]),
        ("DNASBAD", [us_day()]),
        ("DNASAAA", [us_day(), us_day()]),
        ("DNASAAA", [us_day(tvol="0")]),
        ("DNASAAA", [us_day(clos="118")]),
        ("DNASAAA", [us_day(open="110.01")]),
    ],
)
def test_bad_or_conflicting_us_day_never_replaced_by_another_price(monkeypatch, symbol, days):
    use_chart(monkeypatch, chart())

    def broker(path, tr, params):
        assert tr == "HHDFS76240000"
        return {"output1": {"rsym": symbol}, "output2": days}

    monkeypatch.setattr(feed, "kis_quote", broker)
    with pytest.raises(ValueError):
        feed.fetch("US", DAY, "AAA", "NASDAQ")


def test_broker_outage_after_disagreement_does_not_turn_into_an_entry(ledger, monkeypatch):
    seed(monkeypatch)

    def get(url, params, headers):
        data = chart()
        data["meta"]["symbol"] = url.rsplit("/", 1)[-1]
        return SimpleNamespace(json=lambda: {"chart": {"result": [data]}})

    def broker(path, tr, params):
        if minute == 1:
            return {"output1": {"rsym": "DNAS" + params["SYMB"]}, "output2": [us_day(open="112")]}
        raise TimeoutError()

    monkeypatch.setattr(feed, "get", get)
    monkeypatch.setattr(feed, "kis_quote", broker)
    monkeypatch.setattr(feed, "utc_now", lambda: OPEN + timedelta(minutes=1))
    for minute in (1, 5, 21):
        result = swing_clock.tick("US", "opening", clock=lambda: OPEN + timedelta(minutes=minute))
        assert result["reasons"] == {("opening_disagreement" if minute == 1 else "missing_quote"): 2}
        assert result["pending"] == 2
    with connection.get_db() as db:
        assert not db.execute("SELECT 1 FROM swing_opening_checks").fetchone()


def test_us_split_or_unavailable_chart_blocks_even_an_in_range_broker_price(ledger, monkeypatch):
    seed(monkeypatch)

    def kis(path, tr, params):
        return {"output1": {"rsym": "DNAS" + params["SYMB"]}, "output2": [us_candle(open="110")]}

    def get(url, params, headers):
        if url.endswith("BBB"):
            raise TimeoutError("offline")
        candle = chart()
        candle["events"] = {"splits": {"a": {"date": OPEN.timestamp(), "numerator": 3, "denominator": 2}}}
        return SimpleNamespace(json=lambda: {"chart": {"result": [candle]}})

    monkeypatch.setattr(feed, "kis_quote", kis)
    monkeypatch.setattr(feed, "get", get)
    r = swing_clock.tick("US", "opening", clock=lambda: OPEN + timedelta(minutes=1))
    assert r["reasons"] == {"corporate_action": 1, "missing_quote": 1} and r["pending"] == 2
    assert not r["inside"] and not r["outside"]


def test_us_different_openings_are_not_published(monkeypatch):
    use_chart(monkeypatch, chart())
    monkeypatch.setattr(
        feed,
        "kis_quote",
        lambda path, tr, params: {
            "output1": {"rsym": "DNASAAA"},
            "output2": [] if tr == "HHDFS76240000" else [us_candle()],
        },
    )
    with pytest.raises(ValueError, match="opening_disagreement"):
        feed.fetch("US", DAY, "AAA", "NASDAQ")


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b["meta"].update(exchangeTimezoneName="UTC"),
        lambda b: b["meta"].update(symbol="BBB"),
        lambda b: b["meta"].update(currency="EUR"),
        lambda b: b["meta"].update(instrumentType="ETF"),
        lambda b: b["meta"].update(exchangeName="NYQ"),
        lambda b: b["meta"].update(dataGranularity="5m"),
        lambda b: b["meta"].update(regularMarketTime=OPEN.timestamp() - 1),
        lambda b: b["meta"].update(regularMarketTime=OPEN.timestamp() + 61),
        lambda b: b["meta"].update(regularMarketTime=CLOSE.timestamp()),
        lambda b: b.update(timestamp=[OPEN.timestamp(), OPEN.timestamp()]),
        lambda b: b.update(timestamp=[OPEN.timestamp() - 180000, OPEN.timestamp() - 86400]),
        lambda b: b.update(events={"splits": {"a": {"date": 123}}}),
        lambda b: b["indicators"]["quote"][0].update(open=[110]),
        lambda b: b["indicators"]["quote"][0].update(volume=[120, 0]),
    ],
)
def test_fallback_does_not_trust_stale_or_malformed_data(change, monkeypatch):
    candles = chart()
    change(candles)
    monkeypatch.setattr(feed, "kis_quote", lambda *a: {})
    use_chart(monkeypatch, candles)
    with pytest.raises(ValueError):
        feed.fetch("US", DAY, "AAA", "NASDAQ")


@pytest.mark.parametrize(
    "market,day", [("US", "2026-06-16"), ("US", DAY), ("KRX", DAY), ("KRX", "2027-01-04")]
)
def test_scheduler_slots_follow_real_open(market, day):
    bell, close = session_times(market, day)
    for m, slot in [(0, None), (1, 1), (4, 1), (5, 5), (20, 5), (21, 21), (29, 21), (30, None)]:
        instant = bell + timedelta(minutes=m)
        assert checks.slot(bell, instant) == slot
        assert swing_clock.due(market, "opening", instant) == ((day, "opening") if slot else None)
    assert swing_clock.due(market, "opening", close) is None
    assert swing_clock.due("KRX", "opening", OPEN.replace(day=31, hour=0)) is None


def test_scheduler_retry_and_first_success_are_per_name(ledger, monkeypatch):
    seed(monkeypatch)
    calls = []

    def fetch(market, day, ticker, board):
        assert (market, day, board) == ("US", DAY, "NASDAQ")
        calls.append(ticker)
        if ticker == "BBB" and calls.count(ticker) < 3:
            raise TimeoutError("private provider details")
        return feed.Opening("kis_us_minute", 109.44 if ticker == "AAA" else 111.0001, 90, OPEN)

    monkeypatch.setattr(feed, "fetch", fetch)

    def tick(m):
        return swing_clock.tick("US", "opening", clock=lambda: OPEN + timedelta(minutes=m))

    assert tick(0) is None
    first = tick(1)
    assert first["status"] == "partial" and first["pending"] == 1 and first["inside"] == 1
    assert tick(1) is None and tick(4) is None
    assert tick(5)["pending"] == 1 and tick(7) is None
    last = tick(21)
    assert last["inside"] == last["outside"] == 1 and last["status"] == "available"
    assert tick(22) is tick(31) is None
    assert calls == ["AAA", "BBB", "BBB", "BBB"]
    with connection.get_db() as db:
        job = db.execute("SELECT * FROM swing_jobs WHERE phase='opening'").fetchone()
        assert job["attempts"] == 3 and job["state"] == "done"
        assert "private" not in job["result_json"]
        assert db.execute("SELECT COUNT(*) FROM swing_opening_checks").fetchone()[0] == 2
        for table in ("swing_labels", "swing_notices", "paper_positions"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()
        assert not db.execute("SELECT 1 FROM swing_account_marks WHERE session_date=?", (DAY,)).fetchone()
        assert db.execute("SELECT count(*) FROM positions").fetchone()[0] == 1
        for sql in ("UPDATE swing_opening_checks SET opening=1", "DELETE FROM swing_opening_checks"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(sql)


def test_crashed_claim_pauses_and_late_start(ledger, monkeypatch):
    def claim(m):
        return swing_clock._claim("US", DAY, "opening", OPEN + timedelta(minutes=m))

    assert claim(2)
    assert not claim(3)
    assert claim(20) and not claim(20)
    assert claim(21) and not claim(30)
    monkeypatch.setenv("MONEY_MANI_SWING_PAUSED", "1")
    assert (
        swing_clock.tick("KRX", "opening", clock=lambda: session_times("KRX", DAY)[0] + timedelta(minutes=1))
        is None
    )
    monkeypatch.delenv("MONEY_MANI_SWING_PAUSED")
    for pause in ("performance", "screening"):
        path = connection.DB_PATH.parent / (".pause-swing-" + pause)
        path.touch()
        assert (
            swing_clock.tick(
                "KRX", "opening", clock=lambda: session_times("KRX", DAY)[0] + timedelta(minutes=1)
            )
            is None
        )
        path.unlink()


def test_board_explains_only_remaining_attempts_and_honors_pauses(ledger, monkeypatch):
    seed(monkeypatch)

    def display(m):
        board = swing_board.board(now=OPEN + timedelta(minutes=m))
        return board["markets"][1]["observations"][0]["opening_check"]

    def unavailable(*args):
        raise TimeoutError()

    monkeypatch.setattr(feed, "fetch", unavailable)
    marker = connection.DB_PATH.parent / ".pause-swing-performance"
    marker.touch()
    assert display(-1)["status"] == display(1)["status"] == "paused"
    assert "개장 1분" not in display(-1)["detail"]
    marker.unlink()
    assert display(-1)["status"] == "scheduled"
    assert "개장 1분" in display(0)["detail"]
    for m, remaining in [(1, 5), (5, 21), (21, None)]:
        swing_clock.tick("US", "opening", clock=lambda: OPEN + timedelta(minutes=m))
        card = display(m)
        if remaining:
            assert card["status"] == "pending" and f"개장 {remaining}분" in card["detail"]
        else:
            assert card["status"] == "unavailable" and "조회합니다" not in card["detail"]
    # A read projected before the last claim cannot use its later outcome.
    assert display(20)["status"] == "pending"


def test_no_picks_and_missed_sessions_never_start_a_feed(ledger, monkeypatch):
    assert swing_opening.capture("US", DAY, clock=lambda: OPEN)["status"] == "skipped"
    assert (
        swing_opening.capture("US", DAY, clock=lambda: OPEN + timedelta(minutes=1))["reason"]
        == "no_current_run"
    )
    seed(monkeypatch, empty=True)
    assert swing_opening.capture("US", DAY, clock=lambda: OPEN + timedelta(minutes=1))["status"] == "empty"
    assert swing_opening.capture("US", DAY, clock=lambda: CLOSE)["reason"] == "outside_window"


@pytest.mark.parametrize(
    "quote",
    [
        feed.Opening("kis_krx_minute", 110, 123, OPEN),
        feed.Opening("kis_us_minute", 110, 55, OPEN + timedelta(minutes=1)),
        feed.Opening("kis_us_day", 110, 45, OPEN + timedelta(minutes=2)),
        feed.Opening("kis_us_day", 110, 45, OPEN - timedelta(seconds=1)),
        feed.Opening("yahoo_regular_day", 110, 45, OPEN),
        feed.Opening("kis_us_minute", 1000, 45, OPEN),
        feed.Opening("kis_us_minute", float("nan"), 45, OPEN),
        feed.Opening("kis_us_minute", 110, False, OPEN),
    ],
)
def test_never_publish_future_or_untrusted_quotes(ledger, monkeypatch, quote):
    seed(monkeypatch)
    res = swing_opening.capture("US", DAY, clock=lambda: OPEN + timedelta(minutes=1), fetch=lambda *a: quote)
    assert res["status"] == "missing" and res["pending"] == 2
    with connection.get_db() as db:
        assert not db.execute("SELECT 1 FROM swing_opening_checks").fetchone()


def test_quote_after_deadline_is_discarded(ledger, monkeypatch):
    seed(monkeypatch)
    now = SimpleNamespace(at=OPEN + timedelta(minutes=29))

    def late(*args):
        now.at = OPEN + timedelta(minutes=30)
        return feed.Opening("kis_us_minute", 112, 40, OPEN)

    res = swing_opening.capture("US", DAY, clock=lambda: now.at, fetch=late)
    assert res["status"] == "missing" and res["pending"] == 2
    assert res["reasons"] == {"unverified_quote": 1, "window_closed": 1}


def test_board_api_and_final_evidence_have_separate_meanings(ledger, monkeypatch):
    rid = seed(monkeypatch)
    instant = OPEN + timedelta(minutes=1)
    # Compare at the real lower/upper boundaries. Float32 cents are normalized;
    # an actual sub-cent above the high must stay outside.
    import struct

    def fetch(market, day, ticker, board):
        p = struct.unpack("!f", struct.pack("!f", 109.44))[0] if ticker == "AAA" else 111.0001
        return feed.Opening("kis_us_minute", p, 100, OPEN)

    res = swing_opening.capture("US", DAY, clock=lambda: instant, fetch=fetch)
    assert res["inside"] == 1 and res["outside"] == 1
    board, validation = swing_board.board, swing_board.validation

    def view(stamp):
        return board(now=stamp)["markets"][1]["observations"]

    assert view(OPEN - timedelta(seconds=1))[0]["opening_check"]["status"] == "scheduled"
    assert view(instant - timedelta(microseconds=1))[0]["opening_check"]["status"] == "pending"
    a, b, c = view(instant)
    assert a["opening_check"]["opening"] == 109.44 and a["opening_check"]["status"] == "inside"
    assert b["opening_check"]["status"] == "outside" and b["opening_check"]["opening"] == 111.0001
    assert "opening_check" not in c and not any(i["entry_allowed"] for i in (a, b, c))
    assert view(CLOSE) == []
    monkeypatch.setattr(swing_board, "board", lambda **kw: board(now=CLOSE, **kw))
    for role in ("owner", "viewer"):
        client = TestClient(app_for_test(role))
        history = client.get("/api/swing").json()["markets"][1]["last_closed"]
        assert history["observations"][0]["opening_check"] == a["opening_check"]
        assert history["observations"][1]["opening_check"] == b["opening_check"]
        html = client.get("/signals").text
        assert "지난 추천 · 장 마감" in html and "12.25 03:00" in html
        assert "다음 확정 예정 12.28 23:15" in html and "시가 조건은 종료" in html
        assert "시가 $109.44 · 조건 충족" in html and "시가 $111.0001 · 범위 밖" in html
        assert 'data-open-market="US"' not in html and "data-open-ticker" not in html
        assert ("추천 성과 ↗" in html) == (role == "owner")
    live = validation("US", now=instant)["recommendations"]
    assert {r["entry"] for r in live["recent"]} == {"unknown"}
    assert live["tiers"][0]["triggered"] == live["tiers"][1]["unfilled"] == 0
    assert "opening_check" not in validation("US", now=OPEN)["recommendations"]["recent"][0]
    assert live["recent"][0]["opening_check"] == a["opening_check"]
    monkeypatch.setattr(swing_board, "board", lambda **kw: board(now=instant, **kw))
    monkeypatch.setattr(
        swing_board, "validation", lambda market, version: validation(market, version, now=instant)
    )
    viewer = TestClient(app_for_test("viewer"))
    page = viewer.get("/signals").text
    assert "시가 $109.44 · 조건 충족" in page and "시가 $111.0001 · 범위 밖" in page
    assert "잠정 판정" in page and 'data-open-market="US"' in page and "swing-opening.js" in page
    assert "portfolios" not in viewer.get("/api/swing").text
    assert viewer.get("/api/swing/validation?market=US").status_code == 403
    owner = TestClient(app_for_test("owner"))
    assert "일봉 확인 전" in owner.get("/validation?venue=US").text
    with connection.get_db() as db:
        assert (
            "opening_check"
            not in db.execute("SELECT details_json FROM swing_runs WHERE id=?", (rid,)).fetchone()[0]
        )
        for tick, price in (("AAA", 113.29), ("BBB", 110)):
            db.execute(
                "INSERT INTO swing_account_marks VALUES('US',?,?,?,?,?,?,'fixture')",
                (DAY, "US-" + tick, tick, price, 109, store.iso(CLOSE + timedelta(minutes=1))),
            )
    assert validation("US", now=CLOSE)["recommendations"]["recent"][0]["entry"] == "unknown"
    settled = CLOSE + timedelta(minutes=1)
    report = validation("US", now=settled)["recommendations"]
    assert [(r["entry"], r["opening_check"]["status"]) for r in report["recent"]] == [
        ("unfilled", "inside"),
        ("filled", "outside"),
    ]
    assert report["tiers"][0]["unfilled"] == report["tiers"][1]["triggered"] == 1
    assert all(h["valid"] == 0 for t in report["tiers"] for h in t["horizons"])
    monkeypatch.setattr(
        swing_board, "validation", lambda market, version: validation(market, version, now=settled)
    )
    assert owner.get("/validation?venue=US").text.count("일봉 기준으로 정정했습니다.") == 2


def test_krx_no_record_is_not_a_miss(ledger, monkeypatch):
    seed(monkeypatch, "KRX")
    bell, _ = session_times("KRX", DAY)

    def fetch(market, day, ticker, board):
        if ticker == "123456":
            return feed.Opening("kis_krx_minute", 10944, 123, bell)
        raise feed.UnsafeBasis("action")

    def tick(n):
        return swing_clock.tick("KRX", "opening", clock=lambda: bell + timedelta(minutes=n))

    monkeypatch.setattr(feed, "fetch", fetch)
    # Unlike the US fixture all three Korean names are actionable.
    result = tick(21)
    assert result["total"] == 3 and result["inside"] == 1 and result["outside"] == 0
    assert result["reasons"] == {"corporate_action": 2}
    assert tick(22) is None
    viewed = swing_board.board(now=bell + timedelta(minutes=31))["markets"][0]["observations"]
    assert "10,944원" in viewed[0]["opening_check"]["title"]
    assert viewed[1]["opening_check"]["status"] == "unavailable"
    assert viewed[2]["opening_check"]["status"] == "unavailable"
    with connection.get_db() as db:
        assert db.execute("SELECT state,attempts FROM swing_jobs WHERE phase='opening'").fetchone()[:] == (
            "done",
            1,
        )


@pytest.mark.parametrize("changed", ["instrument_id", "ticker", "session_date", "source", "quote_at"])
def test_wrong_evidence_cannot_attach_by_ticker_or_time(ledger, monkeypatch, changed):
    rid = seed(monkeypatch)
    stamp = store.iso(OPEN + timedelta(minutes=2))
    with connection.get_db() as db:
        mid = db.execute("SELECT id FROM swing_members WHERE run_id=? AND ticker='AAA'", (rid,)).fetchone()[0]
        entry = dict(
            member_id=mid,
            run_id=rid,
            session_date=DAY,
            ticker="AAA",
            instrument_id="US-AAA",
            source="kis_us_minute",
            opening=111,
            volume=10,
            quote_at=store.iso(OPEN),
            requested_at=stamp,
            observed_at=stamp,
        )
        entry[changed] = "bad"
        db.execute("INSERT INTO swing_opening_checks VALUES(?,?,?,?,?,?,?,?,?,?,?)", tuple(entry.values()))
        assert not checks.observations(db, "US", [rid], CLOSE)


def test_news_coverage_is_explained_in_both_views(ledger, monkeypatch):
    seed(monkeypatch)
    b = swing_board.board(now=OPEN)
    news = b["markets"][1]["quality"]["news"]
    news.update(
        sources={"duckduckgo": {"rate_limited": 1}, "fallback:cnbc.com": {"ok": 1}},
        fallback={
            "needed": True,
            "used": True,
            "new_articles": 1,
            "reasons": ["search_rate_limited"],
            "attempts": [{"publisher": "cnbc.com", "status": "ok", "new_articles": 1}],
            "stopped": "no_batch_space",
        },
    )
    monkeypatch.setattr(swing_board, "board", lambda **kw: b)
    for role in ("owner", "viewer"):
        text = TestClient(app_for_test(role)).get("/signals").text
        assert "DuckDuckGo" in text and "기사 1건 추가" in text and "분석 묶음에 빈자리 없음" in text
    news["fallback"].update(used=False, attempts=[], stopped="analysis_headroom")
    text = TestClient(app_for_test("owner")).get("/signals").text
    assert "기존 기사 분석 시간 확보" in text and "건너뜀" in text

"""KIS review decisions are explanatory. Unverified evidence never becomes a trend signal."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from market_data.calendar import completed_sessions
from pipeline import kis_holding_review as review
from tests.test_kis_portfolio import NOW, CISCO, SAMSUNG, balance, frame, news, sec, dart


def price(pnl=0.0):
    return dict(avg_price=100, current_price=100 + pnl, pnl_pct=pnl)


def trend(weak=False):
    return dict(day="2026-12-29", close=100, ema5=98 if weak else 100, ema20=99, ret5=-3 if weak else 1)


@pytest.mark.parametrize(
    "profit,weak,negative,action",
    [
        (-5, False, False, "exit"),
        (-5.01, True, True, "exit"),
        (-4.99, True, False, "caution"),
        (15, True, False, "profit"),
        (14.99, True, False, "caution"),
        (15, False, False, "observe"),
        (0, False, True, "caution"),
        (0, False, False, "observe"),
        (0, True, True, "caution"),
    ],
)
def test_broker_levels_and_confirmed_trend(profit, weak, negative, action):
    actual = review._decide(price(profit), trend(weak), [{"direction": -1}] if negative else [], {})
    assert actual["action"] == action
    assert actual["stop"] == 95 and actual["take"] == pytest.approx(115)


def test_thresholds_follow_configuration_and_sensitive_prices_are_not_guessed():
    config = {"stop_loss_pct": -0.1, "take_profit_pct": 0.2}
    assert review._decide(price(-9), trend(), [], config)["action"] == "caution"
    assert review._decide(price(-10), None, [], config)["action"] == "exit"
    assert review._decide(price(18), trend(True), [], config)["action"] == "caution"
    assert review._decide(price(-20), trend(), [], {"enabled": False})["action"] == "unknown"
    for row in [price(-55), dict(price(-7), avg_price=None), dict(price(-7), pnl_pct=None)]:
        assert review._decide(row, trend(), [], config)["action"] == "unknown"
    assert review._decide(price(18), None, [], {})["action"] == "unknown"


def evaluate(
    market="KRX", *, fetch=frame, item=SAMSUNG, previous=None, news_fetch=news, source=None, when=NOW
):
    return review._review(
        market,
        balance(market)[0],
        item,
        previous or {},
        [],
        completed_sessions(market, NOW, 90),
        lambda: when,
        source or SimpleNamespace(sec=sec, dart=dart),
        {},
        fetch,
        news_fetch,
    )


def test_loss_is_visible_without_a_price_feed_and_halts_keep_news_and_filings():
    def offline(*a, **kw):
        raise RuntimeError("unsupported ticker")

    for entry in (None, SAMSUNG):
        actual = evaluate(item=entry, fetch=offline)
        assert actual["action"] == "exit" and actual["stop"] == 52250
        assert "손실 점검선" in actual["reason"] and actual["note"]
    halted = evaluate(
        item=dict(SAMSUNG, halted=True), fetch=lambda *a, **kw: pytest.fail("halted price request")
    )
    assert halted["action"] == "unknown" and "거래 정지" in halted["reason"]
    assert "손실 점검선" in halted["reason"]
    assert halted["filings"]["count"] == 1 and halted["news"]["articles"]


@pytest.mark.parametrize(
    "column,value,action",
    [
        ("Corporate Action", True, "exit"),
        ("Stock Splits", 2, "unknown"),
        ("Provider Mismatch", True, "unknown"),
    ],
)
def test_ex_date_splits_and_conflicting_sources(column, value, action):
    def adjusted(*args, **kwargs):
        df = frame(*args, **kwargs)
        df.loc[df.index[-1], column] = value
        return df

    actual = evaluate(fetch=adjusted)
    assert actual["trend"] is None and actual["action"] == action
    assert "손실 점검선" in actual["reason"]
    if column == "Corporate Action":
        assert "기준가 변동" in actual["note"]


def test_only_explicitly_withheld_latest_bar_can_use_previous_day_for_context():
    def delayed(*args, **kwargs):
        df = frame(*args, **kwargs).iloc[:-1].copy()
        df.attrs["withheld_unfinalized_session"] = "2026-12-29"
        return df

    actual = evaluate("US", fetch=delayed, item=CISCO)
    assert actual["action"] == "unknown" and actual["trend"]["day"] == "2026-12-28"
    assert actual["trend"]["pending_session"] == "2026-12-29" and "참고용" in actual["note"]
    final = evaluate("US", previous=actual, item=CISCO)
    assert final["action"] == "observe" and final["trend"]["day"] == "2026-12-29"
    for index in (-1, -3):

        def missing(*args, **kwargs):
            df = frame(*args, **kwargs)
            return df.drop(df.index[index])

        assert evaluate("US", fetch=missing, item=CISCO)["trend"] is None


def test_cache_is_tied_to_identity_session_time_and_pause(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("should not call cached or paused source")

    original = evaluate("US", item=CISCO)
    no_source = SimpleNamespace(sec=blocked)
    cached = evaluate(
        "US",
        item=CISCO,
        previous=original,
        fetch=blocked,
        news_fetch=blocked,
        source=no_source,
        when=NOW + timedelta(minutes=59),
    )
    assert cached["news"] == original["news"] and cached["filings"] == original["filings"]
    later = evaluate("US", item=CISCO, previous=original, fetch=blocked, when=NOW + timedelta(hours=1))
    assert later["news"]["checked_at"] != original["news"]["checked_at"]
    wrong = evaluate(
        "US", item=dict(CISCO, instrument_id="US:changed"), previous=original, when=NOW + timedelta(minutes=2)
    )
    assert wrong["news"]["checked_at"] != original["news"]["checked_at"]
    monkeypatch.setattr(review, "paused", lambda _: True)
    paused = evaluate(
        "US", item=CISCO, previous=original, fetch=blocked, news_fetch=blocked, source=no_source
    )
    assert paused["news"]["status"] == paused["filings"]["status"] == "paused"


def test_listing_exchange_mismatch_and_invalid_issuer_do_not_attach_unrelated_evidence():
    result = evaluate("US", item=dict(CISCO, board="NYSE"))
    assert result["action"] == "unknown" and "거래소" in result["reason"] and not result.get("news")
    result = evaluate("US", item=dict(CISCO, issuer_id="12345"))
    assert result["filings"]["status"] == "unavailable"
    assert "공시를 확인하지 못했습니다" in result["note"]


def test_partial_filing_keeps_other_dated_public_evidence_and_limits_display():
    def mixed(*args):
        data = sec()
        sample = data["details"]["events"][0]
        data["details"]["events"] = [
            dict(sample, id=f"0000858877-26-{i:06d}", accepted_at=(NOW - timedelta(hours=i)).isoformat())
            for i in range(7)
        ]
        data["details"]["events"] += [
            dict(sample, accepted_at="bad"),
            {},
            dict(sample, accepted_at=(NOW + timedelta(hours=2)).isoformat()),
        ]
        return data

    result = evaluate("US", item=dict(CISCO, kind="depositary_receipt"), source=SimpleNamespace(sec=mixed))
    filings = result["filings"]
    assert filings["status"] == "partial" and filings["count"] == 7 and len(filings["items"]) == 5
    assert all("www.sec.gov" in item["url"] for item in filings["items"])
    assert "원문" in result["note"]


def test_risk_headline_does_not_issue_a_sell_or_get_converted_to_negative_sentiment():
    def recall(*args, **kwargs):
        packet = news(*args, **kwargs)
        packet["articles"][0]["topic"] = "리콜"
        return packet

    result = evaluate("US", item=CISCO, news_fetch=recall)
    assert result["action"] == "observe" and "리콜" in result["note"] and not result["events"]

"""Versioned, pre-market guidance. No order, position or price lookup lives here."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
from statistics import fmean
from struct import pack, unpack

VERSION = "swing-guidance-v1"
HORIZON = 10
ACTIONABLE = ("BUY", "CONDITIONAL")
TITLES = {
    "BUY": "매수 추천", "CONDITIONAL": "조건부 추천", "INTEREST": "관심",
    "HOLD_OFF": "진입 보류", "UNAVAILABLE": "확인 불가",
}


def number(value, low, high):
    return type(value) in (float, int) and low <= value <= high and math.isfinite(value)


def comparable_price(market, price):
    """Undo an exact float32 encoding of US cents, retaining genuine sub-cent prices."""
    if market == "US" and number(price, 1e-6, 1e12):
        cents = round(price, 2)
        if unpack("!f", pack("!f", cents))[0] == price:
            return cents
    return price


def price_setup(close, history, atr_pct):
    """Last 20 completed sessions only. History includes the reference close."""
    if (not number(close, 1e-6, 1e12) or not number(atr_pct, 1e-8, 100)
            or not isinstance(history, (tuple, list)) or len(history) < 20
            or not all(number(x, 1e-6, 1e12) for x in history[-20:])
            or not math.isclose(history[-1], close, rel_tol=1e-9)):
        return "missing"
    if atr_pct > .05:
        return "volatile"
    if close <= fmean(history[-20:]):
        return "trend"
    return "ready"


def levels(market, close, atr_pct, tier):
    """Indicative currency amounts, not exchange orders. Round the band inward."""
    if (market not in ("KRX", "US") or tier not in ACTIONABLE
            or not number(close, 1e-6, 1e12) or not number(atr_pct, 1e-8, .05)):
        return None
    unit = Decimal("1" if market == "KRX" else "0.01")
    ref = Decimal(str(comparable_price(market, close)))
    atr = ref * Decimal(str(atr_pct))

    def at(offset, rounding):
        return float((ref + Decimal(offset) * atr).quantize(unit, rounding=rounding))

    lower, upper = ("-0.5", "0.25") if tier == "BUY" else ("-0.75", "0")
    low, high = at(lower, ROUND_CEILING), at(upper, ROUND_FLOOR)
    stop, target = at("-1.5", ROUND_CEILING), at("2", ROUND_FLOOR)
    if not 0 < stop < low < high < target:
        return None
    return {"low": low, "high": high, "stop": stop, "target": target}


def usable(proof):
    return (isinstance(proof, dict) and proof.get("weekly_complete") is True
            and type(proof.get("weekly_selected")) is int and proof["weekly_selected"] == 30
            and number(proof.get("coverage_pct"), 90, 100))


def _news_direction(member, cutoff):
    """Require the per-company sign to agree with the events known at the decision cutoff."""
    news, events = member.get("news"), member.get("events")
    if type(news) is not int or news not in (-1, 0, 1) or not isinstance(events, list):
        return None
    net = 0
    for event in events:
        if not isinstance(event, dict):
            return None
        direction = event.get("direction")
        if type(direction) is not int or direction not in (-1, 0, 1):
            return None
        try:
            published = datetime.fromisoformat(event["published_at"])
            available = datetime.fromisoformat(event["available_at"])
            if not published <= available <= cutoff:
                return None
        except (KeyError, TypeError, ValueError):
            return None
        net += direction
    return news if (net > 0) - (net < 0) == news else None


def _filing_count(market, data, cutoff):
    """No assumed direction for a disclosure. Recent filings require review."""
    if not isinstance(data, dict):
        return None
    provider = "dart" if market == "KRX" else "sec"
    details = data.get("details")
    if (data.get("provider") != provider or data.get("status") != "available"
            or not isinstance(details, dict) or details.get("window_days") != 7):
        return None
    try:
        observed = datetime.fromisoformat(data["observed_at"])
        if not observed.tzinfo or not cutoff - timedelta(hours=1) <= observed <= cutoff:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    count = details.get("event_count")
    events = details.get("events")
    if type(count) is int and isinstance(events, list) and count == len(events):
        return count
    return None


def _evaluate(market, m, cutoff):
    """Use only the already checked axes. Do not upgrade a blocked observation."""
    close = m.get("close")
    base = {"reference": close, "horizon": HORIZON, "low": None, "high": None,
            "stop": None, "target": None}

    def result(tier, *reasons):
        return {**base, "tier": tier, "reasons": list(reasons)}

    action = m.get("action")
    if action == "HOLD_OFF" or m.get("sell_consensus"):
        return result("HOLD_OFF", "상승 후보와 매도 신호가 충돌합니다.")
    if action == "WATCH":
        return result("INTEREST", "신규 추천 대상에서 제외했습니다.")
    risk = m.get("risk") or {}
    if (action != "OBSERVE" or m.get("eligible") is not True or m.get("direction") != "LONG"
            or risk.get("status") != "available" or risk.get("hard_block_reason")
            or not number(risk.get("risk_score"), 0, 100)):
        return result("UNAVAILABLE", "가격 또는 위험 평가를 확인할 수 없습니다.")
    if risk.get("risk_level") in ("HIGH", "VERY_HIGH", "EXTREME") or risk["risk_score"] > 60:
        return result("HOLD_OFF", "위험 등급이 높아 이번 장전 추천을 보류합니다.")
    level = risk.get("risk_level")
    atr = (risk.get("volatility") or {}).get("atr_pct")
    setup = price_setup(close, m.get("close_history"), atr)
    if setup == "missing" or level not in ("LOW", "MEDIUM"):
        return result("UNAVAILABLE", "변동폭 또는 위험 등급 자료가 부족합니다.")
    if setup == "volatile":
        return result("HOLD_OFF", f"14일 평균 변동폭이 종가의 {atr:.1%}로 5%를 초과합니다.")
    news = _news_direction(m, cutoff)
    if m.get("news") is not None and news is None:
        return result("UNAVAILABLE", "뉴스 사건의 시각 또는 방향을 확인할 수 없습니다.")
    if news == -1:
        return result("HOLD_OFF", "검증한 기업 뉴스에 부정적 사건이 우세합니다.")
    if setup == "trend":
        return result("INTEREST", "종가가 20거래일 평균을 넘지 못했습니다.")
    axes = risk.get("axes") or {}
    rsi, macro = axes.get("rsi"), axes.get("macro")
    if not number(rsi, 0, 100) or not number(axes.get("technical"), 0, 1):
        return result("UNAVAILABLE", "기술 지표를 확인하지 못했습니다.")
    if rsi >= 80:
        return result("HOLD_OFF", f"RSI가 {rsi:.1f}로 과열 기준 80 이상입니다.")
    if number(macro, 0, .2):
        return result("HOLD_OFF", "직전 미국 변동성 지표가 시장 위험 경보 구간입니다.")
    if (not number(m.get("ret20"), -1, 1e5) or not number(m.get("index_ret20"), -1, 1e5)
            or m["ret20"] <= max(0, m["index_ret20"])):
        return result("UNAVAILABLE", "상대 강도와 가격 순위가 일치하지 않습니다.")

    missing = []
    if ((m.get("comparison") or {}).get("status") != "available"
            or m.get("sell_consensus") is not False or type(m.get("buy_consensus")) is not bool):
        missing.append("기존 전략의 매수·매도 신호")
    filings = _filing_count(market, m.get("filings"), cutoff)
    if filings is None:
        missing.append("최근 7일 공시")
    if not number(macro, 0, 1):
        missing.append("시장 변동성")
    flow = m.get("flow")
    if market == "KRX" and not number(flow, -1, 1):
        missing.append("5일 순매수 금액")
    if market == "US" and news is None:
        missing.append("미국 뉴스")
    if missing:
        return result("UNAVAILABLE", "확인하지 못한 자료가 있습니다. " + " · ".join(missing))
    if filings:
        return result("INTEREST", f"최근 7일 공시 {filings}건의 영향을 먼저 확인해야 합니다.")

    # A positive market-specific signal or a separate buy consensus is required.
    support = flow > 0 if market == "KRX" else news == 1
    if not (support or m["buy_consensus"]):
        return result("INTEREST", "가격 외 추가 상승 근거가 부족합니다.")
    context = (f"외국인·기관 5일 순매수 비율 {flow:+.2%}" if market == "KRX"
               else "긍정적 기업 뉴스 우세" if support else "기업 뉴스의 뚜렷한 방향 없음")
    reasons = [context, "기존 전략 매수 합의" if m["buy_consensus"] else "기존 전략 매수 합의 없음"]
    caution = []
    if level != "LOW" or risk["risk_score"] > 35:
        caution.append("진입 위험 보통")
    if rsi >= 70:
        caution.append(f"RSI {rsi:.1f}")
    if m["index_ret20"] <= 0:
        caution.append("기준 지수 20일 수익률 0% 이하")
    if macro < .5:
        caution.append("시장 변동성 주의")
    if market == "KRX" and news is None:
        caution.append("뉴스 미확인")
    tier = "BUY" if support and m["buy_consensus"] and not caution else "CONDITIONAL"
    prices = levels(market, close, atr, tier)
    if not prices:
        return result("UNAVAILABLE", "표시 단위로 유효한 진입 범위를 만들 수 없습니다.")
    return {**base, **prices, "tier": tier, "reasons": [*reasons, *caution]}


def freeze(market, members, ranks, proof, cutoff):
    """Attach a versioned adjunct before the immutable observation transaction."""
    packet = {"version": VERSION, "status": "unavailable", "items": {}}
    if market not in ("US", "KRX") or not usable(proof):
        return packet
    selected = {r.ticker for r in ranks if r.arm == "B" and r.selected}
    items = {m["ticker"]: _evaluate(market, m, cutoff) for m in members if m["ticker"] in selected}
    if selected != items.keys() or len(items) > 3:
        return packet
    return {**packet, "status": "ready", "items": items}

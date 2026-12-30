"""Private explanations for real balances. No trade, alert or strategy-table writes."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from math import isfinite
import time

import pandas as pd

from market_data import swing_indicators, swing_universe as universe
from market_data.calendar import KST, completed_sessions
from market_data.selection_shadow_sources import ShadowSources
from pipeline import swing_disclosures, swing_inputs, swing_news
from pipeline.swing_candidate_news import source_url
from pipeline.swing_controls import paused
from scoring.exit_scorer import ExitScorer
from utils.private_http import private_http
from web.db.connection import get_db
from web.services import swing_labels, swing_store as store


def _recent_events(db, market, now):
    """Only reuse events that passed the original premarket validation."""
    events = defaultdict(list)
    if paused("news"):
        return events
    start = now - timedelta(days=7)
    for row in db.execute(
        """
        SELECT session_date,cutoff_at FROM swing_runs WHERE market=? AND state='complete'
          AND decided_at BETWEEN ? AND ? AND json_extract(details_json,'$.news.status')='available'
        ORDER BY session_date DESC""",
        (market, store.iso(start), store.iso(now)),
    ):
        cutoff = datetime.fromisoformat(row["cutoff_at"])
        window = swing_news.window(db, market, row["session_date"], cutoff)
        if window["status"] != "available" or cutoff > now:
            continue
        for ticker, item in window["by_ticker"].items():
            found = events[ticker, item["instrument_id"]]
            for event in item["events"]:
                if (
                    len(found) >= 5
                    or not source_url(event["url"])
                    or not start
                    <= datetime.fromisoformat(event["published_at"])
                    <= datetime.fromisoformat(event["available_at"])
                    <= cutoff
                    or any(existing["url"] == event["url"] for existing in found)
                ):
                    continue
                found.append(
                    {
                        key: event.get(key)
                        for key in ("title", "summary", "url", "publisher", "published_at", "direction")
                    }
                )
    return events


def _filings(source, market, item, clock):
    if paused("filings"):
        return {"status": "paused", "items": []}
    if item.get("kind") not in {"common", "reit", "preferred", "depositary_receipt", "spac"}:
        return {"status": "unsupported", "items": []}
    data = swing_inputs.disclosure(source, market, item["ticker"], clock, issuer_id=item.get("issuer_id"))
    if data.get("status") not in ("available", "partial"):
        return {"status": "unavailable", "items": []}
    seen = datetime.fromisoformat(data["observed_at"])
    if not seen.tzinfo or seen > clock():
        return {"status": "unavailable", "items": []}
    details = data["details"]
    status = data["status"]
    items = {}
    for event in details["events"]:
        try:
            result = swing_disclosures._filing(market, event, details, seen)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            result = None
        if not result:
            status = "partial"
            continue
        key, when, precision, url, title = result
        if precision == "date":
            if when < str(seen.astimezone(KST).date() - timedelta(days=6)):
                continue
        elif datetime.fromisoformat(when) < seen - timedelta(days=7):
            continue
        items[key] = {"title": title, "url": url, "published_at": when, "precision": precision}
    return {
        "status": status,
        "checked_at": data["observed_at"],
        "count": len(items),
        "items": sorted(items.values(), key=lambda r: r["published_at"], reverse=True)[:5],
    }


def _trend(market, item, days, fetch):
    """Only completed regular sessions, including split and issuer continuity checks."""
    ticker = item["ticker"]
    frame = fetch(market, ticker, days[0], days[-1], board=item["board"], holding_mark=True)
    history = swing_labels.History(frame)
    # Only an explicitly withheld final bar may fall back one session. It is for
    # reference only. Never skip a problem *inside* the series to recover a signal.
    pending = frame.attrs.get("withheld_unfinalized_session")
    if pending == days[-1] and days[-1] not in history.rows:
        days = days[:-1]
    else:
        pending = None
    pair, reason = history.prices(swing_labels.Plan(tuple(days[-21:]), "", ""))
    if not pair:
        raise ValueError(reason)
    df = frame.copy()
    df.index = pd.to_datetime(df.index.astype(str).str[:10])
    df = df.loc[df.index <= pd.Timestamp(days[-1])].sort_index()
    for start in (item.get("history_from"), item.get("listed_on")):
        if start:
            df = df.loc[start:]
    df, _ = swing_indicators.for_indicators(df, swing_indicators.action_evidence(df), days)
    closes = df["Close"].astype(float)
    last = float(closes.iloc[-1])
    fast = float(closes.ewm(span=5, adjust=False).mean().iloc[-1])
    slow = float(closes.ewm(span=20, adjust=False).mean().iloc[-1])
    delta = closes.diff().tail(14)
    gain, loss = float(delta.clip(lower=0).sum()), -float(delta.clip(upper=0).sum())
    return {
        "day": days[-1],
        "pending_session": pending,
        "close": last,
        "ema5": fast,
        "ema20": slow,
        "rsi": 100 * gain / (gain + loss) if gain + loss else 50.0,
        "ret5": float(100 * (last / closes.iloc[-6] - 1)),
        "ret20": float(100 * (last / closes.iloc[-21] - 1)),
        "peak20": float(closes.tail(20).max()),
    }


def review_limits(policy=None):
    policy = ExitScorer().config if policy is None else policy
    loss = policy.get("stop_loss_pct", -0.05)
    gain = policy.get("take_profit_pct", 0.15)
    if (
        not policy.get("enabled", True)
        or not all(type(n) in (int, float) and isfinite(n) for n in (loss, gain))
        or not -1 < loss < 0 < gain
    ):
        return None
    return {"loss_pct": loss * 100, "gain_pct": gain * 100}


def _decide(row, trend, events, policy, *, issue=None):
    """Evaluate KIS price levels even when supporting sources are unavailable."""
    avg, price, pnl = row["avg_price"], row["current_price"], row["pnl_pct"]
    limits = review_limits(policy)
    if not limits or not avg or not price or pnl is None or not all(isfinite(n) for n in (price, avg, pnl)):
        return {"action": "unknown", "reason": "평가가, 평균 매입가 또는 점검 기준을 확인하지 못했습니다."}
    loss, gain = limits["loss_pct"] / 100, limits["gain_pct"] / 100
    levels = {**limits, "stop": avg * (1 + loss), "take": avg * (1 + gain)}
    hit_loss, hit_gain = pnl <= limits["loss_pct"], pnl >= limits["gain_pct"]
    breached = (
        f"한투 평가손익률이 손실 점검선({loss:+.1%}) 이하입니다. "
        if hit_loss
        else f"한투 평가손익률이 수익 점검선({gain:+.1%}) 이상입니다. "
        if hit_gain
        else ""
    )
    if trend and not 1 / 1.8 <= price / trend["close"] <= 1.8:
        issue = "한투 평가가와 정규장 종가 사이에 큰 차이가 있습니다. 가격 단위를 확인하세요."
    if issue:
        return {**levels, "action": "unknown", "reason": breached + issue}
    if hit_loss:
        return {
            **levels,
            "action": "exit",
            "reason": breached + "보유 규모와 감당할 수 있는 손실을 다시 확인하세요.",
        }
    if not trend or trend.get("pending_session"):
        return {
            **levels,
            "action": "unknown",
            "reason": breached + "최신 정규장 추세를 확인할 때까지 판단을 보류합니다.",
        }
    weak = trend["ema5"] < trend["ema20"]
    negative = any(e["direction"] == -1 for e in events)
    if hit_gain and weak:
        action, reason = (
            "profit",
            breached + "5일 지수이동평균이 20일선 아래여서 이익 실현을 검토할 구간입니다.",
        )
    elif weak and trend["ret5"] < 0 and price < trend["ema20"]:
        action, reason = (
            "caution",
            "최근 5거래일 수익률이 음수이고 단기 추세가 약합니다. 다음 종가가 20일선을 회복하는지 확인하세요.",
        )
    elif negative:
        action, reason = (
            "caution",
            "장전 분석에서 부정적인 기업 사건이 확인됐습니다. 원문과 이후 정정 공시를 확인하세요.",
        )
    elif weak or price < trend["ema20"]:
        action, reason = (
            "caution",
            "5일 지수이동평균 또는 평가가가 20일선 아래입니다. 다음 정규장 종가를 확인하세요.",
        )
    elif hit_gain:
        action, reason = (
            "observe",
            breached + "단기 추세는 유지되고 있습니다. 5일선이 20일선 아래로 내려가는지 확인하세요.",
        )
    else:
        action, reason = (
            "observe",
            "평가가와 5일 지수이동평균이 20일선 이상입니다. 손실 점검선과 추세 변화를 살펴보세요.",
        )
    return {**levels, "action": action, "reason": reason}


def basic_review(row, policy, note, *, issue=None):
    return {**_decide(row, None, [], policy, issue=issue), "note": note}


def _context_note(news, filings):
    notes = []
    if filings.get("items"):
        notes.append("최근 주요 공시가 있습니다. 원문을 확인하세요.")
    if any(a.get("topic") in ("소송·분쟁", "리콜") for a in news.get("articles", [])):
        notes.append("소송 또는 리콜 관련 기사의 대상과 영향을 확인하세요.")
    missing = {"unavailable", "rate_limited", "paused"}
    if news["status"] in missing:
        notes.append("뉴스를 확인하지 못했습니다.")
    if filings["status"] in missing:
        notes.append("공시를 확인하지 못했습니다.")
    return " ".join(notes)


def _recent(packet, now):
    if not packet or packet.get("status") not in ("available", "partial"):
        return False
    try:
        return timedelta(0) <= now - datetime.fromisoformat(packet["checked_at"]) < timedelta(hours=1)
    except (TypeError, ValueError, KeyError):
        return False


def _review(market, row, item, previous, events, days, clock, source, policy, fetch, news):
    if not item or not item.get("instrument_id") or item.get("ticker") != row["ticker"]:
        return basic_review(row, policy, "상장 정보를 확인하지 못해 한투 잔고만 반영했습니다.")
    exchange = row.get("exchange")
    if (
        market == "US"
        and exchange
        and exchange
        not in {
            "NASDAQ": ("NASD", "NAS", "NASDAQ"),
            "NYSE": ("NYSE", "NYS"),
            "NYSE_ARCA": ("AMEX", "AMS", "ARCA"),
        }.get(item["board"], ())
    ):
        return basic_review(
            row,
            policy,
            "거래소 확인 전까지 종목별 자료는 연결하지 않습니다.",
            issue="한투 거래소와 상장 정보가 일치하지 않습니다.",
        )
    identity = item["instrument_id"]
    if previous.get("instrument_id") != identity:
        previous = {}
    trend = previous.get("trend")
    note = ""
    issue = None
    if item.get("halted"):
        trend = None
        issue = "거래 정지 표시가 있습니다. 거래 재개 여부와 공시를 확인하세요."
    elif not trend or trend.get("day") != days[-1] or trend.get("pending_session"):
        try:
            trend = _trend(market, item, days, fetch)
            if trend.get("pending_session"):
                note = f"{days[-1]} 종가 확인 대기 중입니다. 직전 거래일 자료는 참고용입니다."
        except Exception as exc:
            trend = None
            reason = str(exc) if isinstance(exc, ValueError) else ""
            if reason in {
                "split_or_unknown_action",
                "unverified_price_discontinuity",
                "halt_stale_or_provider_mismatch",
            }:
                issue = "주식 수 변동이나 시세 불일치 가능성이 있어 매매 판단을 보류합니다."
            elif reason == "corporate_action":
                note = "배당락 등 기준가 변동이 있어 추세를 제외했습니다. 한투 평가손익과 공시를 함께 확인하세요."
            else:
                note = "최근 21거래일 가격을 검증하지 못해 한투 잔고만으로 가격 기준을 점검했습니다."
    try:
        if paused("news"):
            headlines = {"status": "paused", "articles": []}
        elif _recent(previous.get("news"), clock()):
            headlines = previous["news"]
        else:
            headlines = news(market, item, clock=clock)
    except Exception:
        headlines = {"status": "unavailable", "articles": []}
    try:
        if not paused("filings") and _recent(previous.get("filings"), clock()):
            filings = previous["filings"]
        else:
            filings = _filings(source, market, item, clock)
    except Exception:
        filings = {"status": "unavailable", "items": []}
    decision = _decide(row, trend, events, policy, issue=issue)
    note = " ".join(filter(None, (note, _context_note(headlines, filings))))
    return {
        **decision,
        "instrument_id": identity,
        "trend": trend,
        "events": events,
        "note": note,
        "news": headlines,
        "filings": filings,
        "reviewed_at": store.iso(clock()),
    }


@private_http()
def review_positions(market, rows, previous, *, clock, fetch=None, news=None, source=None, policy=None):
    """Only a public listing reaches providers. Never send account fields or quantities."""
    if news is None:
        from pipeline.kis_holding_news import collect as news
    now = clock()
    deadline = time.monotonic() + 210
    days = completed_sessions(market, now, 90)
    policy = ExitScorer().config if policy is None else policy
    prior = {row["ticker"]: row.get("review") or {} for row in previous}
    with get_db() as db:
        entities = {r["ticker"]: universe.resolve_instrument(db, market, r["ticker"], now) for r in rows}
        try:
            events = _recent_events(db, market, now)
        except Exception:
            events = {}
    owned = source is None
    source = source or ShadowSources()
    try:
        # When a very large portfolio exceeds this check's time budget, start with
        # the outstanding symbols next time and keep the entire balance visible.
        result = {}
        for row in sorted(rows, key=lambda r: prior.get(r["ticker"], {}).get("reviewed_at", "")):
            ticker = row["ticker"]
            item = entities[ticker]
            evidence = events.get((ticker, (item or {}).get("instrument_id")), [])
            try:
                if time.monotonic() >= deadline:
                    review = basic_review(
                        row, policy, "이번 회차 분석 시간이 끝나 다음 점검에서 먼저 확인합니다."
                    )
                else:
                    review = _review(
                        market,
                        row,
                        item,
                        prior.get(ticker, {}),
                        evidence,
                        days,
                        clock,
                        source,
                        policy,
                        fetch or universe.fetch_history,
                        news,
                    )
            except Exception:
                review = basic_review(row, policy, "이 종목의 추가 자료를 확인하지 못했습니다.")
            result[ticker] = review
        return [{**row, "review": result[row["ticker"]]} for row in rows]
    finally:
        if owned:
            source.close()

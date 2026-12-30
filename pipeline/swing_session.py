"""One immutable decision at T−15 for each trading venue and session."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import logging
import math

import pandas as pd

from market_data import swing_indicators
from market_data.calendar import completed_sessions
from pipeline import swing_exposure, swing_inputs as inputs, swing_news
from pipeline.swing_controls import paused
from scoring.entry_risk_scorer import EntryRiskScorer
from scoring import swing_recommendations
from scoring.swing_policy import Action, Snapshot, decide
from scoring.swing_ranking import rank
from scoring.technical_scorer import TechnicalScorer
from web.db.connection import get_db
from web.services import swing_store as store

log = logging.getLogger(__name__)

EXCLUSIONS = {
    "not_common_stock": "보통주 대상에서 제외된 종목입니다.",
    "halted": "거래정지 종목입니다.",
    "below_price_floor": "최소 주가 기준 미달",
    "below_turnover_floor": "20거래일 거래대금 중앙값 기준 미달",
    "insufficient_price_history": "일봉 60거래일 미만",
    "recent_split": "최근 분할·병합",
    "recent_corporate_action": "최근 권리 변동",
    "halted_or_invalid_volume": "거래정지 또는 거래량 오류",
}


def _by_cutoff(raw, cutoff):
    if not raw:
        return False
    try:
        stamp = datetime.fromisoformat(raw)
        return bool(stamp.tzinfo and stamp <= cutoff)
    except (ValueError, TypeError):
        return False


def _usable(value, cutoff):
    return value.get("status") in ("available", "partial") and _by_cutoff(value.get("observed_at"), cutoff)


def _unit(value):
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and 0 <= value <= 1):
        return float(value)
    return None


def _risk_axes(member, frame, macro, fund):
    """Keep absent axes out of the dispersion estimate, even when E cannot run."""
    scores = {"fundamental": fund, "macro": macro}
    for source, axis in (("flow", "flow"), ("news", "intel")):
        if member[source] is not None:
            scores[axis] = (1 + member[source]) / 2
    try:
        technical = TechnicalScorer().score(member["ticker"], frame)
        if not technical["details"].get("error"):
            scores["technical"] = _unit(technical["score"])
            rsi = technical["details"].get("rsi")
            if isinstance(rsi, (int, float)) and not isinstance(rsi, bool) and 0 <= rsi <= 100:
                scores["rsi"] = rsi
    except Exception as exc:
        log.warning("Technical axis unavailable for %s (%s)", member["ticker"], type(exc).__name__)
    return {k: v for k, v in scores.items() if v is not None}


def _news_for(member, news):
    if news.get("status") != "available":
        return None, []
    row = news.get("by_ticker", {}).get(member["ticker"])
    if not row:
        return 0, []
    if (not isinstance(row, dict) or row.get("instrument_id") != member["instrument_id"]
            or type(row.get("direction")) is not int or row["direction"] not in (-1, 0, 1)
            or not isinstance(row.get("events"), list)):
        return None, []
    return row["direction"], row["events"]


def _risk(scorer, market, member, frame, macro, portfolios, sector, fund):
    scores = _risk_axes(member, frame, macro, fund)
    quality = {
        "price_available": True, "current_price": member["close"],
        "technical_available": "technical" in scores,
        "fundamentals_available": fund is not None and member["fundamental"]["status"] == "available",
        "flow_available": market != "KRX" or member["flow"] is not None,
        "intel_available": member["news"] is not None, "macro_available": macro is not None,
    }
    try:
        prev = frame.Close.shift()
        tr = pd.concat([frame.High - frame.Low, (frame.High - prev).abs(),
                        (frame.Low - prev).abs()], axis=1).max(axis=1)
        vol = {"atr_pct": float(tr.tail(14).mean() / member["close"]),
               "gap_pct": float(frame.Open.iloc[-1] / prev.iloc[-1] - 1)}
        assessment = swing_exposure.assess_books(
            scorer, portfolios, opportunity_score=None,
            market=market, ticker=member["ticker"], data_quality=quality,
            sector=sector, component_scores=scores,
            volatility=vol, macro_event={"macro_score": macro},
        )
        summary = {key: assessment[key] for key in (
            "risk_level", "risk_score", "risk_breakdown", "risk_model_version", "hard_block_reason", "portfolios"
        )}
        return {**summary, "quality": quality, "volatility": vol, "axes": scores, "status": "available"}
    except Exception as exc:
        log.warning("Risk unavailable for %s (%s)", member["ticker"], type(exc).__name__)
        return {"status": "error", "reason": type(exc).__name__, "quality": quality}


def _validate(member, frame, sessions, cutoff):
    if not member.get("instrument_id") or member.get("kind") != "common" or member.get("halted"):
        return "listing_unresolved"
    if not all(_by_cutoff(member.get(key), cutoff) for key in ("observed_at", "benchmark_observed_at")):
        return "inputs_outside_cutoff"
    if (not frame.index.is_unique or not frame.index.is_monotonic_increasing
            or member.get("as_of_session") != sessions[-1]
            or frame.index[-60:].strftime("%Y-%m-%d").tolist() != sessions):
        return "incomplete_session_history"
    # Preparation already checks corporate actions. Recheck the stored prices
    # themselves before computing indicators, gaps or volatility from them.
    recent = frame.tail(60)
    if (not all(math.isfinite(x) and x > 0 for x in recent.to_numpy().flat)
            or (recent.Low > recent[["Open", "Close"]].min(axis=1)).any()
            or (recent.High < recent[["Open", "Close"]].max(axis=1)).any()):
        return "invalid_price"
    for key in ("close", "ret20", "index_ret20", "liquidity"):
        value = member.get(key)
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            return "invalid_price"
    if (member["close"] <= 0 or member["liquidity"] <= 0
            or not math.isclose(member["close"], frame.Close.iloc[-1])
            or frame.Close.iloc[-21] <= 0
            or not math.isclose(member["ret20"], frame.Close.iloc[-1] / frame.Close.iloc[-21] - 1,
                                abs_tol=1e-10)):
        return "price_feature_mismatch"


def price_frame(market, member, data, history, cutoff):
    """Apply the same eligibility checks at the search and decision clocks."""
    if market == "KRX" and member.get("liquidity_method") == "close_times_shares_proxy":
        return None, None, "reported_turnover_missing"
    try:
        bars = data["prices"][member["ticker"]]
        frame = inputs.decode_bars(bars)
        problem = _validate(member, frame, history[-60:], cutoff)
        if problem:
            return None, None, problem
        frame, audit = swing_indicators.for_indicators(frame, bars["actions"], history)
        return frame, audit, None
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError):
        return None, None, "invalid_price"


def assess(data, news, market, cutoff, comparator, positions, scorer):
    members = data.get("members", [])
    history = completed_sessions(market, cutoff, 265)
    sessions = history[-60:]
    frames, funds = {}, {}
    macro_input = swing_exposure.mapping(data.get("macro"))
    latest_us = completed_sessions("US", cutoff, 1)[0]
    macro = (_unit(macro_input.get("score")) if _usable(macro_input, cutoff)
             and macro_input.get("provider") == "cboe_daily"
             and swing_exposure.mapping(macro_input.get("details")).get("session") == latest_us else None)
    for m in members:
        t = m["ticker"]
        m.update(flow=None, news=None, legacy_score=None, events=[], risk={"status": "not_applicable"})
        if not m["eligible"]:
            continue
        frame, audit, problem = price_frame(market, m, data, history, cutoff)
        if problem:
            m.update(eligible=False, reason=problem)
            continue
        m["indicator_history"] = audit
        m["close_history"] = frame.Close.tail(21).astype(float).tolist()
        m["news"], m["events"] = _news_for(m, news)
        source = swing_exposure.mapping(m.get("flow_input"))
        details = swing_exposure.mapping(source.get("details"))
        flow = details.get("krx_flow_5d")
        if (market == "KRX" and source.get("provider") == "kis"
                and _usable(source, cutoff) and source["status"] == "available"
                and details.get("unit") == "KRW" and details.get("sessions") == sessions[-5:]
                and isinstance(flow, (int, float)) and not isinstance(flow, bool) and -1 <= flow <= 1):
            m["flow"] = flow
        fundamental = swing_exposure.verified_fundamental(m, sessions[-1], cutoff)
        funds[t] = fund = _unit(fundamental.get("score"))
        try:
            if comparator is None:
                raise RuntimeError("missing_comparator")
            result = comparator.evaluate(market, t, frame, flow=m["flow"], news=m["news"],
                                         as_of=cutoff, fundamental=fund, macro=macro)
            info = result["details"]
            technical = info.get("axis_availability", {}).get("technical", {})
            ok = (not info.get("strategy_errors") and info.get("strategy_count", 1) > 0
                  and technical.get("status", "available") == "available"
                  and (not result["buy_consensus"] or result["score"] is not None))
            result["status"] = "available" if ok else "missing"
            m.update(legacy_score=result["score"] if ok else None, buy_consensus=result["buy_consensus"],
                     sell_consensus=result["sell_consensus"], comparison=result)
        except Exception as exc:
            log.warning("E unavailable %s (%s)", t, type(exc).__name__)
            m["comparison"] = {"status": "missing", "reason": type(exc).__name__}
        frames[t] = frame
    portfolios = swing_exposure.books(positions, members, data, market, sessions[-1], cutoff)
    for m in members:
        if m["eligible"]:
            sector = swing_exposure.verified_sector(m, sessions[-1], cutoff)
            t = m["ticker"]
            m["risk"] = _risk(scorer, market, m, frames[t], macro, portfolios, sector, funds[t])
    ranks = rank(market, members)
    selected = {r.ticker for r in ranks if r.arm == "B" and r.selected}
    held = {p["ticker"] for p in positions if p["market"] == market}
    for m in members:
        risk = m["risk"]
        exclusion = EXCLUSIONS.get(m.get("reason"), "")
        missing = "" if m["eligible"] or exclusion else "종목 또는 시세 자료를 검증할 수 없습니다."
        if risk.get("hard_block_reason"):
            missing = risk["hard_block_reason"]
        primary = m["ticker"] in selected
        sell = bool(m.get("sell_consensus"))
        buy = bool(m.get("buy_consensus") or primary)
        m["direction"] = "CONFLICT" if sell and buy else "LONG" if primary else "FLAT"
        # Actual exit decisions are recorded per position in swing_holding_events.
        decision = decide(Snapshot(
            eligible=m["eligible"], price=m.get("close"), selected=primary,
            risk_ok=risk["status"] == "available", unavailable_reason=missing,
            exclusion=exclusion, buy_signal=buy, sell_signal=sell,
            held=m["ticker"] in held and not sell,
        ))
        m["action"] = decision.action.value
        m["decision_reason"] = decision.reason
    return members, ranks


def price_evidence(data, members, watchlist, cutoff):
    """Quality before ranking, including missing symbols outside the surviving basket."""
    screen = swing_exposure.mapping(data.get("weekly_screen"))
    weekly = {m["ticker"] for m in members if m.get("in_weekly_universe")}
    amounts = swing_exposure.mapping(data.get("weekly_turnover"))
    if data.get("market") == "KRX":
        confirmed = (amounts.get("confirmed") is True and amounts.get("method") == "reported_krw_v1"
                     and amounts.get("unconfirmed") == 0 and all(
                         m.get("liquidity_method") == "reported_traded_amount"
                         for m in members if m.get("eligible")))
    else:
        confirmed = amounts.get("confirmed") is True if amounts else not (
            data.get("market") == "US" and any(
                m.get("liquidity_method") == "close_times_shares_proxy" and m["ticker"] in weekly for m in members))
    universe = weekly | set(watchlist)
    present = {m["ticker"] for m in members}
    ready = (screen.get("complete") is True and confirmed and len(weekly) == 30
             and screen.get("expected") == 120 and type(screen.get("resolved")) is int
             and 0 <= screen["resolved"] <= 120
             and _by_cutoff(data.get("weekly_observed_at"), cutoff)
             and universe == present and len(members) == len(present))
    resolved = sum(bool(m["eligible"] or m.get("reason") in inputs.swing_universe.KNOWN_EXCLUSIONS)
                   for m in members)
    pct = min(screen["resolved"] / 120, resolved / len(members)) * 100 if ready else 0.0
    return {"weekly_complete": ready, "weekly_selected": len(weekly), "screen_resolved": screen.get("resolved", 0),
            "weekly_turnover": amounts, "weekly_confirmation": data.get("weekly_confirmation"),
            "members": len(members), "resolved": resolved, "coverage_pct": pct}


def _save(market, session, version, cutoff, decided, state, reason, details, members, ranks):
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = _existing(db, market, session)
        if prior:
            return prior
        run_id = db.execute("""INSERT INTO swing_runs
            (market,session_date,version,cutoff_at,decided_at,state,reason,details_json)
            VALUES(?,?,?,?,?,?,?,?)""", (
                market, session, version, store.iso(cutoff), store.iso(decided),
                state, reason or "", store.dumps(inputs.plain(details)),
            )).lastrowid
        ids = {}
        for raw in members:
            m = inputs.plain(raw)
            code = m["ticker"]
            identity = m.get("instrument_id") or f"UNVERIFIED:{market}:{code}"
            mid = db.execute("""INSERT INTO swing_members
                (run_id,ticker,instrument_id,name,board,benchmark,eligible,reason,close,ret20,
                 index_ret20,liquidity,flow,news,legacy_score,features_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    run_id, code, identity, m.get("name") or code, m.get("board"), m.get("benchmark"),
                    int(m["eligible"]), m.get("reason") or "", m.get("close"), m.get("ret20"),
                    m.get("index_ret20"), m.get("liquidity"), m["flow"], m["news"],
                    m["legacy_score"], store.dumps({k: v for k, v in m.items() if k != "risk"}),
                )).lastrowid
            ids[code] = mid
            db.execute("""INSERT INTO swing_decisions
                (member_id,direction,action,reason,risk_json) VALUES(?,?,?,?,?)""", (
                    mid, m["direction"], m["action"], m["decision_reason"], store.dumps(m["risk"]),
                ))
        db.executemany("""INSERT INTO swing_ranks
            (run_id,member_id,arm,score,rank,selected) VALUES(?,?,?,?,?,?)""", [
                (run_id, ids[r.ticker], r.arm, r.score, r.rank, int(r.selected)) for r in ranks
            ])
        return {"run_id": run_id, "version": version, "status": state, "reason": reason,
                "eligible": sum(bool(m["eligible"]) for m in members),
                "observations": sum(m["action"] == Action.OBSERVE.value for m in members)}


def _existing(db, market, session):
    row = db.execute("""SELECT id AS run_id,version,state AS status,reason FROM swing_runs
                        WHERE market=? AND session_date=? ORDER BY id LIMIT 1""",
                     (market, session)).fetchone()
    return {**dict(row), "replay": True} if row else None


def _news_policy_problem(db, market, session, cutoff, spec):
    """Verify every paid batch in the decision window, including earlier runs."""
    if spec["prompt"] != inputs.prompt_digest(market):
        return "prompt_changed"
    batches = list(db.execute("""SELECT id,model,messages_json FROM swing_news_analyses
        WHERE market=? AND session_date=? AND completed_at<=? AND version=? AND status='parsed'""",
        (market, session, store.iso(cutoff), spec["news"])))
    if not batches:
        return "news_batch_unverified"
    for batch in batches:
        if batch["model"] != spec["model"]:
            return "model_changed"
        originals = list(db.execute("""SELECT m.prompt_ref,a.title,a.publisher,a.published_at,a.snippet
            FROM swing_news_analysis_articles m JOIN swing_news_articles a ON a.article_id=m.article_id
            WHERE m.analysis_id=? AND a.market=? AND a.session_date=? AND a.available_at<=?
            ORDER BY CAST(substr(m.prompt_ref,2) AS INTEGER)""",
            (batch["id"], market, session, store.iso(cutoff))))
        if not originals or any(a["prompt_ref"] != f"A{i}" for i, a in enumerate(originals, 1)):
            return "news_batch_unverified"
        if json.loads(batch["messages_json"]) != swing_news._messages(market, originals):
            return "prompt_changed"
    return None


def read_news(db, market, session, cutoff, spec):
    if paused("news"):
        return {"status": "missing", "reason": "disabled", "by_ticker": {}}
    try:
        news = swing_news.window(db, market, session, cutoff)
        if news.get("model") and news["model"] != spec["model"]:
            return {**news, "status": "missing", "reason": "model_changed", "by_ticker": {}}
        if news["status"] == "available" and "prompt" in spec:
            problem = _news_policy_problem(db, market, session, cutoff, spec)
            if problem:
                return {**news, "status": "missing", "reason": problem, "by_ticker": {}}
        return news
    except Exception as exc:
        log.warning("News unavailable at freeze (%s)", type(exc).__name__)
        return {"status": "missing", "reason": "news_window_error", "by_ticker": {}}


def freeze(market, session, *, clock=inputs.utc_now):
    cutoff, opening, _ = inputs.clocks(market, session)
    if clock() < cutoff:
        raise ValueError("Decision inputs are still arriving")
    with get_db() as db:
        store.ensure_schema(db)
        prior = _existing(db, market, session)
    if prior:
        return prior
    version, spec, comparator = inputs.policy(market)
    with get_db() as db:
        db.execute("BEGIN")
        data = inputs.read_preparation(db, market, session, version, cutoff)
        news = read_news(db, market, session, cutoff, spec)
        positions = swing_exposure.held_rows(db, market, cutoff)
    try:
        scorer = EntryRiskScorer(spec["risk"]) if "risk" in spec else EntryRiskScorer()
    except Exception:
        log.exception("Risk service unavailable")
        scorer = None
    missing = not data or data.get("status") == "missing"
    members, ranks = assess(data, news, market, cutoff, comparator, positions, scorer)
    details = {k: v for k, v in data.items() if k not in ("members", "prices", "holding_sectors", "study")}
    details["price_evidence"] = price_evidence(data, members, spec.get("watchlist", []), cutoff)
    details.update(policy=spec, news={k: v for k, v in news.items() if k != "by_ticker"},
                   counts=dict(Counter(m["action"] for m in members)),
                   discovery=[{"ticker": key, "events": result["events"]}
                              for key, result in news.get("by_ticker", {}).items()
                              if key not in {m["ticker"] for m in members}])
    # The price basket, decisions, portfolio risk and A–E ranks are already
    # fixed. A failed auxiliary check must not remove that independent audit.
    if data.get("study") and not paused("supplement"):
        try:
            from scoring import swing_study
            details["study"] = swing_study.freeze(data, members, ranks, cutoff, filings=not paused("filings"))
        except Exception as exc:
            log.warning("Study unavailable for %s (%s)", market, type(exc).__name__)
    if "study" not in details:
        for member in members:
            member.pop("study", None)
    # Recommendations have their own version. Never rewrite B, the observation
    # action or any previous day, even when this optional analysis is missing.
    try:
        details["recommendations"] = swing_recommendations.freeze(
            market, members, ranks, details["price_evidence"], cutoff,
        )
    except Exception as exc:
        log.warning("Recommendation unavailable for %s (%s)", market, type(exc).__name__)
        details["recommendations"] = {
            "version": swing_recommendations.VERSION, "status": "unavailable", "items": {},
        }
    decided = clock()
    reason = ""
    if decided >= opening:
        reason = "missed_premarket_decision"
    elif missing:
        reason = data.get("reason") or "preparation_missing"
    elif not members or all(m["action"] == "UNAVAILABLE" for m in members if not m["eligible"]) and not any(
            m["eligible"] for m in members):
        reason = "no_verifiable_universe"
    if reason:
        # Failed or late runs remain in coverage denominators. They are never
        # backdated, counted as cash, or published as candidates.
        for m in members:
            m.update(eligible=False, action="UNAVAILABLE", direction="FLAT",
                     decision_reason="장전 자료 또는 확정 시각을 검증하지 못했습니다.")
        ranks = []
        details.pop("study", None)
        details.pop("recommendations", None)
        for m in members:
            m.pop("study", None)
        details["counts"] = {"UNAVAILABLE": len(members)}
    result = _save(market, session, version, cutoff, decided, "unavailable" if reason else "complete",
                   reason, details, members, ranks)
    if not reason and not result.get("replay"):
        try:
            from web.services import swing_account_data
            swing_account_data.capture(result["run_id"])
        except Exception as exc:
            log.warning("Research account input unavailable for run %s (%s)",
                        result["run_id"], type(exc).__name__)
    return result

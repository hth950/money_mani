"""Track existing strategy and paper positions without creating new exposure."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
from zoneinfo import ZoneInfo

import pandas as pd

from market_data import swing_indicators, swing_universe as universe
from market_data.calendar import completed_sessions, schedule, session_times
from market_data.swing_master import continuous_listing, get
from market_data.swing_prices import ZONES
from pipeline.swing_alerts import clean, send_once
from pipeline.swing_inputs import plain, utc_now
from scoring.exit_scorer import ExitScorer
from scoring.swing_policy import Action, Snapshot, decide
from web.db.connection import get_db
from web.services import swing_labels as labels, swing_store as store
from web.services.paper_trading_service import PaperTradingService

log = logging.getLogger(__name__)


def open_rows(db, market):
    sql = """
        SELECT 'strategy' AS ledger,id AS position_id,market,ticker,ticker_name,
               entry_price,entry_date,max_holding_days,strategy_name FROM positions
         WHERE market=? AND status='open'
        UNION ALL
        SELECT 'paper',id,market,ticker,ticker_name,avg_price,opened_at,NULL,NULL
          FROM paper_positions WHERE market=? AND status='open'
        ORDER BY ledger,position_id
    """
    rows = []
    for raw in db.execute(sql, (market, market)):
        row = dict(raw)
        try:
            raw_date = row["entry_date"]
            if len(raw_date) == 10:
                # A date already refers to a venue day. Shifting midnight UTC
                # would move every US strategy entry one day back.
                row["entry_date"] = date.fromisoformat(raw_date).isoformat()
            else:
                opened = datetime.fromisoformat(raw_date)
                if not opened.tzinfo:
                    opened = opened.replace(tzinfo=timezone.utc)
                row["entry_date"] = opened.astimezone(ZoneInfo(ZONES[market])).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            # Isolate a malformed legacy position from the rest of both books.
            row["entry_date"] = None
        rows.append(row)
    return rows


def holding_instrument(db, row, now):
    market, ticker = row["market"], row["ticker"]
    item = universe.resolve_instrument(db, market, ticker, now)
    if not item or not row["entry_date"]:
        return None
    listed = (item.get("listed_on") or "").strip()
    try:
        floor = max(item.get("history_from") or "", date.fromisoformat(listed).isoformat() if listed else "")
    except ValueError:
        return None
    if floor > row["entry_date"]:
        return None
    first = db.execute("""SELECT instrument_id FROM swing_holding_events
        WHERE ledger=? AND position_id=? AND market=? AND ticker=?
        AND instrument_id NOT LIKE 'UNVERIFIED:%' ORDER BY observed_at,id LIMIT 1""",
        (row["ledger"], row["position_id"], market, ticker)).fetchone()
    if first and first[0] != item["instrument_id"]:
        return None
    return item


def valuation_session(market, now):
    today = now.astimezone(ZoneInfo(ZONES[market])).date().isoformat()
    times = session_times(market, today)
    return today if times and now >= times[0] else completed_sessions(market, now, 1)[0]


def live_bar(market, ticker, board, opening, now, *, clock=None):
    """Use the publisher's exchange timestamp. Never date an old trade at retrieval time."""
    code = ticker
    if market == "KRX":
        code += {"KOSPI": ".KS", "KOSDAQ": ".KQ"}[board]
    body = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{code}", params={
        "range": "1d", "interval": "5m", "includePrePost": "false", "events": "splits",
    }, headers={"User-Agent": "Mozilla/5.0"}).json()["chart"]["result"][0]
    meta = body["meta"]
    observed = datetime.fromtimestamp(int(meta["regularMarketTime"]), tz=timezone.utc)
    # A trade can occur while the daily and intraday requests are in flight.
    # Use receipt as the time ceiling, never as the timestamp of the trade.
    received = clock() if clock is not None else now
    session = session_times(market, opening.astimezone(ZoneInfo(ZONES[market])).date())
    if (meta.get("symbol", "").upper() != code or meta.get("exchangeTimezoneName") != ZONES[market]
            or not session or session[0] != opening or not opening <= now <= received < session[1]
            or not opening <= observed <= received or received - observed > timedelta(minutes=20)
            or body.get("events", {}).get("splits")):
        raise ValueError("unverified_intraday_price")
    quote = body["indicators"]["quote"][0]
    bars = [i for i, t in enumerate(body["timestamp"]) if opening.timestamp() <= t <= observed.timestamp()
            and quote["open"][i] is not None]
    if not bars:
        raise ValueError("empty_intraday_bars")
    price = float(meta["regularMarketPrice"])
    values = {
        "Open": float(quote["open"][bars[0]]),
        "High": max(price, *(float(quote["high"][i]) for i in bars)),
        "Low": min(price, *(float(quote["low"][i]) for i in bars)),
        "Close": price, "Volume": float(meta["regularMarketVolume"]),
    }
    if (any(not math.isfinite(v) or v <= 0 for v in values.values())
            or not values["Low"] <= values["Open"] <= values["High"]):
        raise ValueError("invalid_intraday_price")
    return values, observed


def _mark_history(*args, **kwargs):
    return universe.fetch_history(*args, **kwargs, holding_mark=True)


def _bars(market, session, row, item, now, fetch, live=None, *, clock=None):
    if not item or item.get("halted"):
        raise ValueError("instrument_unavailable")
    if not row["entry_date"] or row["entry_date"] > session:
        raise ValueError("unverified_holding_period")
    calendar = schedule(market)
    start = int(calendar.index.searchsorted(pd.Timestamp(row["entry_date"])))
    held = int(calendar["close"].searchsorted(now, side="right")) - start
    sessions = completed_sessions(market, now, max(140, held))
    end = sessions[-1]
    opening, closing = session_times(market, session)
    frame = fetch(market, row["ticker"], sessions[0], end, board=item["board"])
    prices = labels.History(frame)
    days = tuple(sessions[-21:])
    pair, reason = prices.prices(labels.Plan(days, "", ""))
    if not pair:
        raise ValueError(reason)
    # Avoid evaluating unadjusted entry basis across a split after the position opened.
    for day in sessions[:-21]:
        if day >= row["entry_date"] and (day not in prices.rows or prices.rows[day][2]):
            raise ValueError("unverified_holding_period")
    if item.get("history_from") and item["history_from"] > days[0]:
        raise ValueError("unverified_issuer_history")
    df = frame.copy()
    df.index = pd.to_datetime(df.index.astype(str).str[:10])
    df = df.loc[df.index <= pd.Timestamp(end)].sort_index()
    if not df.index.is_unique:
        raise ValueError("duplicate_daily_bars")
    if item.get("history_from"):
        df = df.loc[item["history_from"]:]
    source = df.attrs.get("source", "verified_daily")
    # The entry basis was verified above. Only correct earlier history for indicators.
    df, basis = swing_indicators.for_indicators(df, swing_indicators.action_evidence(df), sessions)
    if basis["trimmed"] and basis["from"] > row["entry_date"]:
        raise ValueError("unverified_holding_period")
    price_at = session_times(market, end)[1]
    if opening <= now < closing:
        args = (market, row["ticker"], item["board"], opening, now)
        daily, price_at = live(*args) if live else live_bar(*args, clock=clock)
        if clock is not None:
            now = clock()
            if not opening <= price_at <= now < closing or now - price_at > timedelta(minutes=20):
                raise ValueError("unverified_intraday_price")
        if not 1/1.8 < daily["Open"] / df.Close.iloc[-1] < 1.8:
            raise ValueError("unverified_price_discontinuity")
        df.loc[pd.Timestamp(session)] = daily
        source = "yahoo_regular"
    quote = {"price": float(df.Close.iloc[-1]), "source": source, "price_at": store.iso(price_at),
             "is_delayed": source != "yahoo_regular" or now - price_at > timedelta(minutes=1)}
    if source != "yahoo_regular" and frame.attrs.get("last_close_source") == "yahoo_us_regular_close":
        quote.update(source="yahoo_us_regular_close", regular_print=frame.attrs["us_regular_print"])
    if basis["splits"] or basis["trimmed"]:
        quote["indicator_history"] = basis
    return df, quote


def _evaluate(row, item, session, sell, now, scorer, fetch, live=None, *, clock=None):
    market, code = row["market"], row["ticker"]
    details = {"board": (item or {}).get("board"), "sell_consensus": sell}
    warning = ""
    unavailable = ""
    try:
        entry = row["entry_price"]
        if not math.isfinite(entry) or entry <= 0:
            raise ValueError("missing_entry_price")
        df, quote = _bars(market, session, row, item, now, fetch, live, clock=clock)
        details.update(quote=quote, pnl_pct=100 * (quote["price"] / entry - 1))
        result = scorer.evaluate(code, market, entry, row["entry_date"], df, session_date=session)
        details["exit"] = plain(result)
        if result["decision"] in ("SELL_EXECUTE", "SELL_WATCH"):
            warning = "보유 위험 기준 도달" if result["decision"] == "SELL_EXECUTE" else "추세 약화 주의"
        limit = row.get("max_holding_days")
        if limit and (date.fromisoformat(session) - date.fromisoformat(row["entry_date"])).days > limit:
            warning = "전략 장부 최대 보유 기간 경과"
            details["expired"] = True
    except Exception as exc:
        details["error"] = type(exc).__name__
        if isinstance(exc, ValueError) and str(exc).replace("_", "").isalpha():
            details["error"] = str(exc)[:100]
        unavailable = "최신 시세 또는 청산 기준을 확인하지 못했습니다."
    decision = decide(Snapshot(held=True, exit_warning=warning, sell_signal=sell,
                               price=details.get("quote", {}).get("price"), unavailable_reason=unavailable))
    return decision, details


def _record(row, item, session, stamp, decision, details, paper, refresh_source="scheduled"):
    ledger, pid = row["ledger"], row["position_id"]
    table = "positions" if ledger == "strategy" else "paper_positions"
    identity = (item or {}).get("instrument_id") or f"UNVERIFIED:{row['market']}:{row['ticker']}"
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        active = db.execute(f"SELECT * FROM {table} WHERE id=? AND status='open' AND ticker=? AND market=?",
                            (pid, row["ticker"], row["market"])).fetchone()
        if not active:
            return False
        inserted = db.execute("""INSERT OR IGNORE INTO swing_holding_events
            (market,ticker,instrument_id,ledger,position_id,observed_at,session_date,action,reason,details_json)
            VALUES(?,?,?,?,?,?,?,?,?,?)""", (
                row["market"], row["ticker"], identity, ledger, pid, store.iso(stamp), session,
                decision.action.value, decision.reason, store.dumps(plain(details)),
            ))
        if not inserted.rowcount:
            return False
        if ledger == "paper":
            if details.get("quote"):
                paper._insert_mark(db, dict(active), details["quote"], {"decision": "WATCH"},
                                   details.get("exit"), refresh_source)
            db.execute("""UPDATE paper_positions SET last_refresh_attempt_at=?,last_refresh_error=?
                          WHERE id=?""", (store.iso(stamp), details.get("error"), pid))
    return True


def _sells(db, market, session):
    return {r[0] for r in db.execute("""
        SELECT m.instrument_id FROM swing_members m JOIN swing_runs r ON r.id=m.run_id
        WHERE r.market=? AND r.session_date=? AND r.state='complete'
          AND json_extract(m.features_json,'$.sell_consensus')=1""", (market, session))}


def mark_paper_positions(paper, source, *, clock=utc_now):
    """Use the same checks and append-only decisions on manual refresh, without extra alerts."""
    jobs = []
    now = clock()
    with get_db() as db:
        store.ensure_schema(db)
        universe.ensure_schema(db)
        for market in ("KRX", "US"):
            session = valuation_session(market, now)
            sells = _sells(db, market, session)
            for row in open_rows(db, market):
                if row["ledger"] == "paper":
                    item = holding_instrument(db, row, now)
                    jobs.append((row, item, session, (item or {}).get("instrument_id") in sells))
    errors = []
    scorer = paper._exit_scorer or ExitScorer()
    for row, item, session, sell in jobs:
        try:
            action, details = _evaluate(row, item, session, sell, clock(), scorer,
                                         _mark_history, clock=clock)
            current = _record(row, item, session, clock(), action, details, paper, source)
            if not current or not details.get("error"):
                continue
            error = details["error"]
        except Exception as exc:
            log.exception("Paper valuation failed for %s", row["ticker"])
            error = type(exc).__name__
        errors.append({**{k: row[k] for k in ("position_id", "market", "ticker")}, "error": error})
    return {"total": len(jobs), "succeeded": len(jobs) - len(errors), "failed": len(errors), "errors": errors}


def refresh(market, session, *, clock=utc_now, fetch=None, live=None, send=None):
    """The holding loop has its own transactions and runs even if screening fails."""
    with get_db() as db:
        store.ensure_schema(db)
        universe.ensure_schema(db)
        rows = open_rows(db, market)
        entities = {(r["ledger"], r["position_id"]): holding_instrument(db, r, clock()) for r in rows}
        sells = _sells(db, market, session)
    counts = Counter()
    paper = PaperTradingService()
    scorer = ExitScorer()
    for row in rows:
        item = entities[row["ledger"], row["position_id"]]
        key = (item or {}).get("instrument_id")
        try:
            decision, details = _evaluate(row, item, session, key in sells, clock(), scorer,
                                          fetch or _mark_history, live, clock=clock)
            stamp = clock()
            if not _record(row, item, session, stamp, decision, details, paper):
                continue
            counts[decision.action.value] += 1
            if decision.action == Action.EXIT_REVIEW:
                name = "모의" if row["ledger"] == "paper" else "전략"
                content = (f"{market} · {session} {name} 장부 청산 검토\n"
                           f"{clean(row['ticker'])} · {decision.reason}\n자동 주문 없음")
                send_once(market, session, f"exit:{row['ledger']}:{row['position_id']}",
                          content, send=send, now=stamp)
        except Exception:
            log.exception("Cannot record holding check for %s", row["ticker"])
            counts["UNAVAILABLE"] += 1
    return {"total": len(rows), "actions": dict(counts),
            "status": "partial" if counts["UNAVAILABLE"] else "available"}


def refresh_exit_labels(market, *, now=None, fetch=None, clock=None):
    """Compare a next-open sale to continuing to hold, with no short exposure.

    One first alert per position and session. Both scenarios pay the same
    proportional sell cost, so it cancels in the ratio of terminal values.
    """
    if clock is None and (fetch is None or now is None):
        clock = utc_now
    current = now or utc_now()
    cal = schedule(market)
    jobs = defaultdict(list)
    measured = missing = 0
    with get_db() as db:
        store.ensure_schema(db)
        universe.ensure_schema(db)
        rows = db.execute("""WITH first_review AS (
               SELECT *,ROW_NUMBER() OVER(PARTITION BY ledger,position_id,session_date
                       ORDER BY observed_at,id) AS n FROM swing_holding_events
               WHERE market=? AND action='EXIT_REVIEW')
             SELECT e.*,h.horizon FROM first_review e
             CROSS JOIN (SELECT 5 AS horizon UNION ALL SELECT 10 UNION ALL SELECT 20) h
             LEFT JOIN swing_exit_labels l ON l.event_id=e.id AND l.horizon=h.horizon
                      AND l.label_version=?
             WHERE n=1 AND l.event_id IS NULL""", (market, labels.VERSION))
        for row in rows:
            observed = datetime.fromisoformat(row["observed_at"])
            position = int(cal.open.searchsorted(observed, side="right"))
            if position + row["horizon"] > len(cal):
                continue
            plan = labels.plan_for(cal, position, row["horizon"])
            if datetime.fromisoformat(plan.exit_at) <= current:
                board = json.loads(row["details_json"]).get("board")
                if board and not row["instrument_id"].startswith("UNVERIFIED:"):
                    if not continuous_listing(db, market, row["ticker"], row["instrument_id"],
                                              board, observed, current):
                        missing += 1
                        continue
                    jobs[row["ticker"], board, row["instrument_id"]].append((dict(row), plan))
    for (ticker, board, identity), tasks in jobs.items():
        start, end = min(p.dates[0] for _, p in tasks), max(p.dates[-1] for _, p in tasks)
        try:
            with get_db() as db:
                item = universe.resolve_instrument(db, market, ticker, current)
            if not item or item["instrument_id"] != identity:
                raise ValueError("issuer_changed")
            history = labels.History((fetch or universe.fetch_history)(market, ticker, start, end, board=board))
        except Exception:
            missing += len(tasks)
            continue
        received = labels.recorded_at(current, clock)
        with get_db() as db:
            for row, plan in tasks:
                pair, reason = history.prices(plan)
                if reason:
                    missing += 1
                    continue
                a, b = pair
                measured += db.execute("""INSERT OR IGNORE INTO swing_exit_labels
                    VALUES(?,?,?,?,?,?,?,?,?)""", (row["id"], row["horizon"], labels.VERSION,
                    plan.dates[0], plan.dates[-1], a, b, (1 - b / a) * 100, store.iso(received))).rowcount
    return {"measured": measured, "missing": missing}

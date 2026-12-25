"""Point-in-time listing, price evidence and weekly turnover universe for swing research."""

from __future__ import annotations

import io
import json
import zlib
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from market_data import swing_security, swing_us_turnover as us_value
from market_data.swing_master import (
    BOARDS,
    ensure_master_schema,
    refresh_master,
    resolve_instrument,
    stamp,
    symbol,
    utc_now,
)
from market_data.swing_prices import (
    _PROVIDER_ERRORS,
    BENCH,
    FIELDS,
    KRX_CLOSE_BASIS,
    US_CLOSE_BASIS,
    KrxHistoryRequests,
    ZONES,
    fetch_history,
)
from market_data.swing_ranks import fetch_ranks, krx_daily_amounts
from web.db.connection import get_db
from web.services.decision_label_service import exchange_schedule

__all__ = [
    "capture_turnover",
    "ensure_schema",
    "fetch_history",
    "prepare",
    "refresh_master",
    "resolve_instrument",
]


def ensure_schema(db):
    ensure_master_schema(db)
    db.execute("""CREATE TABLE IF NOT EXISTS swing_quote_evidence (
        id INTEGER PRIMARY KEY, market TEXT NOT NULL, instrument_id TEXT NOT NULL, ticker TEXT NOT NULL,
        start_session TEXT NOT NULL, end_session TEXT NOT NULL, observed_at TEXT NOT NULL,
        attributes TEXT NOT NULL, bars_zlib BLOB NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS swing_quote_lookup ON swing_quote_evidence
        (market,instrument_id,end_session,observed_at)""")
    db.execute("""CREATE TABLE IF NOT EXISTS swing_turnover_screens (
        market TEXT NOT NULL, session TEXT NOT NULL, board TEXT NOT NULL, observed_at TEXT NOT NULL,
        ranking TEXT NOT NULL, diagnostics TEXT NOT NULL, PRIMARY KEY(market,session,board,observed_at))""")
    db.execute("""CREATE TABLE IF NOT EXISTS swing_weekly_universe (
        market TEXT NOT NULL, week_start TEXT NOT NULL, cutoff_session TEXT NOT NULL, observed_at TEXT NOT NULL,
        status TEXT NOT NULL, reasons TEXT NOT NULL, members TEXT NOT NULL, screen_evidence TEXT NOT NULL,
        PRIMARY KEY(market,week_start))""")
    us_value.ensure_schema(db)


def _encode(frame):
    raw = frame.reset_index().copy()
    raw["Date"] = frame.index.strftime("%Y-%m-%d")
    return zlib.compress(raw.to_json(orient="split", index=False, double_precision=15).encode())


def _decode(blob, attrs, market):
    raw = pd.read_json(io.StringIO(zlib.decompress(blob).decode()), orient="split", convert_dates=False)
    raw.index = pd.DatetimeIndex(pd.to_datetime(raw.pop("Date"))).tz_localize(ZONES[market])
    raw.attrs.update(json.loads(attrs))
    return raw


def _attach_krx_turnover(frame, item, sessions, reports):
    if item["ticker"].startswith("^") or frame.empty or frame.index.has_duplicates:
        return
    recent = frame.tail(20)
    if len(recent) < 20 or recent.index.strftime("%Y-%m-%d").tolist() != sessions[-20:]:
        return
    if "Amount" in recent and recent.Amount.notna().all() and recent.Amount.gt(0).all():
        return
    observations, amounts = {}, []
    for day in sessions[-20:]:
        if day not in reports:
            try:
                reports[day] = krx_daily_amounts(day)
            except _PROVIDER_ERRORS:
                reports[day] = None
        if reports[day] is None:
            return
        securities, source, observed = reports[day]
        r = securities.get(item["ticker"])
        if not r or r.get("isin") != item["issuer_id"] or r["board"] != item["board"]:
            return
        amounts.append(r["amount"])
        observations[day] = (source, observed)
    frame.loc[recent.index, "Amount"] = amounts
    frame.attrs["amount_observations"] = observations
    frame.attrs["amount_source"] = "dated_krx_market_reports"


def _frame_for(market, item, sessions, cutoff, live, *, krx_reports=None, krx_batch=None):
    start, end = sessions[0], sessions[-1]
    listed_on = item.get("listed_on")
    if listed_on and len(listed_on) == 8 and listed_on.isdigit() and not listed_on.startswith("0000"):
        start = max(start, f"{listed_on[:4]}-{listed_on[4:6]}-{listed_on[6:]}")
    start = max(start, item.get("history_from") or start)
    if start > end:
        return pd.DataFrame()
    with get_db() as db:
        row = db.execute(
            """SELECT id,attributes,bars_zlib,observed_at FROM swing_quote_evidence
            WHERE market=? AND instrument_id=? AND end_session=? AND start_session<=? AND observed_at<=?
            ORDER BY observed_at DESC LIMIT 1""",
            (market, item["instrument_id"], end, start, stamp(cutoff)),
        ).fetchone()
    if row:
        frame = _decode(row[2], row[1], market)
        if item.get("history_from") or listed_on:
            # An earlier request may have predated discovery of a listing boundary.
            dates = frame.index.strftime("%Y-%m-%d")
            frame = frame.loc[(dates >= start) & (dates <= end)].copy()
        retry = _quality(frame, sessions, index=item["ticker"].startswith("^")) in {
            "latest_completed_bar_missing",
            "invalid_price",
            "duplicate_or_unordered_bars",
            "price_provider_disagreement",
            "corporate_action_status_unknown",
            "missing_or_unexpected_sessions",
        }
        basis = KRX_CLOSE_BASIS if market == "KRX" else US_CLOSE_BASIS
        obsolete = (live and not item["ticker"].startswith("^")
                    and frame.attrs.get("source") in ("kis_daily_raw", "yahoo_chart")
                    and frame.attrs.get(f"{market.lower()}_close_basis") != basis)
        if live and market == "KRX" and krx_reports is not None and len(frame) >= 60:
            retry |= "Amount" not in frame or not frame.Amount.tail(20).gt(0).all()
        if not obsolete and (not retry or not live or cutoff - datetime.fromisoformat(row[3]) < timedelta(minutes=10)):
            frame.attrs["evidence_id"] = row[0]
            return frame
    if not live:
        return pd.DataFrame()
    options = {"krx_batch": krx_batch} if krx_batch is not None else {}
    frame = fetch_history(market, item["ticker"], start, end, board=item["board"], **options)
    if frame.empty:
        return frame
    # Archive only the requested, completed session range. Keep duplicate rows
    # for the quality gate, alongside provider discrepancies and split flags.
    frame = frame.loc[start:end].copy()
    if frame.empty:
        return frame
    frame.attrs["price_observed_at"] = frame.attrs.get("observed_at")
    if market == "KRX" and krx_reports is not None:
        _attach_krx_turnover(frame, item, sessions, krx_reports)
    observed = stamp(utc_now())
    frame.attrs["observed_at"] = observed
    blob = _encode(frame)
    with get_db() as db:
        cursor = db.execute(
            """INSERT INTO swing_quote_evidence(
            market,instrument_id,ticker,start_session,end_session,observed_at,attributes,bars_zlib)
            VALUES(?,?,?,?,?,?,?,?)""",
            (
                market,
                item["instrument_id"],
                item["ticker"],
                start,
                end,
                observed,
                json.dumps(frame.attrs, ensure_ascii=False),
                blob,
            ),
        )
        frame.attrs["evidence_id"] = cursor.lastrowid
    return frame


def _quality(frame, sessions, *, index=False):
    if frame.empty or not set(FIELDS) <= set(frame):
        return "price_history_missing"
    dates = frame.index.strftime("%Y-%m-%d")
    if dates.has_duplicates or not dates.is_monotonic_increasing:
        return "duplicate_or_unordered_bars"
    if dates[-1] != sessions[-1]:
        return "latest_completed_bar_missing"
    length = 21 if index else 60
    if len(dates) < length:
        return "insufficient_price_history"
    if dates[-length:].tolist() != sessions[-length:]:
        return "missing_or_unexpected_sessions"
    latest = frame.tail(length)
    values = latest[FIELDS].apply(pd.to_numeric, errors="coerce")
    if not np.isfinite(values[FIELDS[:4]]).all().all() or (values[FIELDS[:4]] <= 0).any().any():
        return "invalid_price"
    if (
        (values["Low"] > values[["Open", "Close"]].min(axis=1))
        | (values["High"] < values[["Open", "Close"]].max(axis=1))
    ).any():
        return "inconsistent_ohlc"
    if not index and (not np.isfinite(values.Volume).all() or (values.Volume <= 0).any()):
        return "halted_or_invalid_volume"
    window = latest.tail(21)
    for col in ("Stock Splits", "Corporate Action", "Provider Mismatch"):
        if col in window and window[col].fillna(0).astype(float).ne(0).any():
            return {
                "Stock Splits": "recent_split",
                "Corporate Action": "recent_corporate_action",
                "Provider Mismatch": "price_provider_disagreement",
            }[col]
    if not index:
        verified = pd.Series(False, index=window.index)
        for key in ("Stock Splits", "Corporate Action"):
            if key in window:
                verified |= window[key].notna()
        if not verified.all():
            return "corporate_action_status_unknown"
    ratio = window.Open / window.Close.shift()
    if ((ratio > 1.8) | (ratio < 1 / 1.8)).any():
        return "unverified_price_discontinuity"
    return None


def _stock_stats(item, frame, sessions, market):
    out = {
        **item,
        "eligible": False,
        "reason": None,
        "benchmark": BENCH.get(item["board"]),
        "close": None,
        "ret20": None,
        "index_ret20": None,
        "liquidity": None,
        "liquidity_unit": "KRW" if market == "KRX" else "USD",
        "as_of_session": sessions[-1],
        "observed_at": frame.attrs.get("observed_at"),
        "quote_evidence_id": frame.attrs.get("evidence_id"),
        "price_source": frame.attrs.get("source"),
        "close_source": frame.attrs.get("last_close_source"),
        "close_corrected": frame.attrs.get("reported_close") is not None,
        "close_error": frame.attrs.get("last_close_error"),
        "krx_history_checks": frame.attrs.get("krx_history_checks", {}),
        "krx_history_unavailable": frame.attrs.get("krx_history_unavailable"),
    }
    if not item.get("instrument_id"):
        out["reason"] = "listing_unresolved"
    elif item["kind"] == "unclassified":
        out["reason"] = "security_type_unverified"
    elif item["kind"] != "common":
        out["reason"] = "not_common_stock"
    elif item["halted"]:
        out["reason"] = "halted"
    else:
        out["reason"] = _quality(frame, sessions)
    if out["reason"]:
        return out
    window = frame.tail(21)
    out["close"] = float(window.Close.iloc[-1])
    out["ret20"] = out["close"] / float(window.Close.iloc[0]) - 1
    amounts = window.tail(20).get("Amount")
    if amounts is not None and amounts.notna().all() and (amounts > 0).all():
        ratio = amounts / (window.Close.tail(20) * window.Volume.tail(20))
        if not (np.isfinite(ratio).all() and ratio.between(0.4, 2.5).all()):
            out["reason"] = "turnover_units_unverified"
            return out
        method = "reported_traded_amount"
    else:
        amounts = window.Close.tail(20) * window.Volume.tail(20)
        method = "close_times_shares_proxy"
    out.update(
        liquidity=float(amounts.median()),
        liquidity_method=method,
        liquidity_source=frame.attrs.get("amount_source", frame.attrs.get("source")),
        return_sessions=[sessions[-21], sessions[-1]],
    )
    if out["close"] < (1000 if market == "KRX" else 5):
        out["reason"] = "below_price_floor"
    elif market == "KRX" and method == "close_times_shares_proxy":
        # Keep the estimate for diagnosis. It cannot qualify or disqualify
        # a stock on the KRW floor or decide the 30th position.
        out["reason"] = "reported_turnover_missing"
    elif out["liquidity"] < (5_000_000_000 if market == "KRX" else 20_000_000):
        out["reason"] = "below_turnover_floor"
    return out


def _unresolved(ticker):
    return dict(
        ticker=ticker,
        name=ticker,
        aliases=[],
        board=None,
        kind="unclassified",
        instrument_id=None,
        halted=False,
    )


def _ranks_for(market, session, cutoff, live):
    ranks, diagnostics = {}, {}
    with get_db() as db:
        rows = db.execute(
            """SELECT board,ranking,diagnostics FROM swing_turnover_screens
            WHERE market=? AND session=? AND observed_at<=? ORDER BY observed_at""",
            (market, session, stamp(cutoff)),
        )
        for board, ranking, info in rows:
            ranks[board], diagnostics[board] = json.loads(ranking), json.loads(info)
    missing = [board for board in BOARDS[market] if board not in ranks]
    problems = []
    if live and missing:
        fresh, problems, provenance = fetch_ranks(market, session, missing)
        diagnostics.update(provenance)
        with get_db() as db:
            for board, ranking in fresh.items():
                if board not in ranks:
                    db.execute(
                        "INSERT OR IGNORE INTO swing_turnover_screens VALUES(?,?,?,?,?,?)",
                        (
                            market,
                            session,
                            board,
                            ranking["observed_at"],
                            json.dumps(ranking),
                            json.dumps(provenance[board]),
                        ),
                    )
                    ranks[board] = ranking
    return ranks, problems, diagnostics


def capture_turnover(market: str, session_date: str, *, now: datetime | None = None) -> dict:
    """Archive dated regular-session ranking evidence independently of a weekly decision."""
    if market not in BOARDS:
        raise ValueError("unsupported market")
    date.fromisoformat(session_date)
    started = utc_now()
    clock = min(now, started) if now is not None else started
    schedule = exchange_schedule(market)
    result = {
        "market": market,
        "session_date": session_date,
        "observed_at": stamp(clock),
        "status": "missing",
        "reason": None,
        "counts": {},
        "ranking_sources": {},
    }
    if session_date not in schedule.index or schedule.loc[session_date, "close"] > clock:
        return {**result, "reason": "session_not_completed"}
    latest = schedule.loc[schedule.close <= clock].index[-1].date().isoformat()
    live = latest == session_date and started - clock < timedelta(seconds=60)
    with get_db() as db:
        ensure_schema(db)
    ranks, problems, sources = _ranks_for(market, session_date, clock, live)
    status = "available" if len(ranks) == len(BOARDS[market]) else ("partial" if ranks else "missing")
    if status != "available" and not problems:
        problems = ["dated_board_snapshot_unavailable"]
    return {
        **result,
        "status": status,
        "reason": ",".join(problems) or None,
        "observed_at": max((r["observed_at"] for r in ranks.values()), default=stamp(clock)),
        "counts": {b: len(r["rows"]) for b, r in ranks.items()},
        "ranking_sources": sources,
    }


def _screen_boards(market, session, rankings):
    by_board = {}
    for board in BOARDS[market]:
        ranking = rankings.get(board, {})
        rows = ranking.get("rows", []) if ranking.get("session") == session else []
        tickers = {item["ticker"] for item in rows if item.get("ticker")}
        by_board[board] = tickers if len(tickers) == len(rows) == 60 else set()
    return by_board


def _screen_summary(market, session, audit, selected):
    """Reconstruct the weekly denominator from both archived venue screens."""
    by_board = _screen_boards(market, session, audit.get("rankings", {}))
    candidates = audit.get("candidates", [])
    ranked = set().union(*by_board.values())
    # A known exclusion is a resolved screening decision. Unknown symbols,
    # provider failures and unverifiable volumes cannot count toward coverage.
    resolved = {r["ticker"] for r in candidates if r.get("instrument_id") and
                (not r.get("reason") or r["reason"] in KNOWN_EXCLUSIONS)}
    eligible_ids = {r["ticker"]: r["instrument_id"] for r in candidates
                    if r.get("instrument_id") and not r.get("reason")}
    chosen = {item["ticker"] for item in selected}
    return {
        "boards": {board: len(v) for board, v in by_board.items()},
        "expected": 60 * len(by_board), "resolved": len(ranked & resolved),
        "complete": (len(ranked) == 60 * len(by_board) and len(chosen) == len(selected) == 30
                     and chosen <= (ranked & resolved)
                     and all(s.get("instrument_id") and eligible_ids.get(s["ticker"]) == s["instrument_id"]
                             for s in selected)),
    }


KNOWN_EXCLUSIONS = {
    "not_common_stock", "halted", "below_price_floor", "below_turnover_floor",
    "insufficient_price_history", "recent_split", "recent_corporate_action",
}


def _top_members(rows):
    qualified = sorted((r for r in rows if not r["reason"]),
                       key=lambda r: (-r["liquidity"], r["ticker"]))[:30]
    return [{"ticker": r["ticker"], "instrument_id": r["instrument_id"],
             "liquidity": r["liquidity"], "liquidity_method": r["liquidity_method"],
             "evidence_id": r["quote_evidence_id"], "security_proof": r.get("security_proof")}
            for r in qualified]


def _krx_turnover(candidates):
    """Unknown amounts below an estimated rank can also change membership."""
    pool = [r for r in candidates if r.get("reason") in (
        None, "below_turnover_floor", "reported_turnover_missing", "turnover_units_unverified")]
    checked = sum(1 for r in pool if r.get("liquidity_method") == "reported_traded_amount"
                  and r.get("reason") in (None, "below_turnover_floor")
                  and type(r.get("liquidity")) in (int, float)
                  and np.isfinite(r["liquidity"]) and r["liquidity"] > 0)
    return {"method": "reported_krw_v1", "confirmed": checked == len(pool) and checked >= 30,
            "checked": checked, "unconfirmed": len(pool) - checked}


def _weekly(db, market, week, cutoff, *, revision=None):
    row = db.execute(
        """SELECT cutoff_session,observed_at,status,reasons,members,screen_evidence FROM swing_weekly_universe
        WHERE market=? AND week_start=? AND observed_at<=?""",
        (market, week, stamp(cutoff)),
    ).fetchone()
    if row:
        selected, audit = json.loads(row[4]), json.loads(row[5])
        observed = row[1]
        if market == "US" and not revision:
            confirmation = db.execute("""SELECT observed_at,evidence FROM swing_weekly_confirmations
                WHERE market=? AND week_start=? AND original_at=? AND observed_at<=?""",
                (market, week, observed, stamp(cutoff))).fetchone()
            if confirmation:
                observed, revision = confirmation[0], json.loads(confirmation[1])
        if revision:
            if (market != "US" or revision["original_at"] != row[1]
                    or revision["observed_at"] > stamp(cutoff)):
                raise ValueError("confirmation_source_changed")
            selected, audit = revision["members"], revision["audit"]
            observed = max(observed, revision["observed_at"])
        return {
            "session": row[0],
            "observed_at": observed,
            "amounts": audit.get("amounts", {}),
            "turnover": (_krx_turnover(audit["candidates"]) if market == "KRX" else audit.get("turnover", {})),
            "status": row[2],
            "reasons": json.loads(row[3]),
            "members": selected, "screen": _screen_summary(market, row[0], audit, selected),
            "ranking_sources": audit.get("ranking_sources", {}),
        }
    return None


def prepare(market: str, session_date: str, watchlist: list[str], *, now: datetime | None = None,
            allow_filings: bool = True, revision=None) -> dict:
    """Build the pre-open input set, or replay only evidence already observed by a historical cutoff."""
    if market not in BOARDS:
        raise ValueError("unsupported market")
    started = utc_now()
    clock = min(now, started) if now is not None else started
    day = date.fromisoformat(session_date)
    week = (day - timedelta(days=day.weekday())).isoformat()
    schedule = exchange_schedule(market)
    base = {
        "status": "missing",
        "reason": None,
        "market": market,
        "session_date": session_date,
        "observed_at": stamp(clock),
        "members": [],
        "bars": {},
        "week_start": week,
    }
    if pd.Timestamp(day) not in schedule.index:
        return {**base, "reason": "non_trading_session"}
    target_open = schedule.at[pd.Timestamp(day), "open"].to_pydatetime()
    before = schedule.loc[schedule.index < pd.Timestamp(day)].tail(265)
    if len(before) < 60 or before.close.iloc[-1] > clock:
        return {**base, "reason": "preceding_session_not_completed"}
    live = started < target_open and started - clock < timedelta(seconds=60)
    # A late call can only replay evidence acquired before this decision's open.
    cutoff = min(clock, target_open - timedelta(microseconds=1))
    sessions = before.index.strftime("%Y-%m-%d").tolist()
    base["as_of_session"] = sessions[-1]

    def evidence_cutoff():
        return min(utc_now(), target_open - timedelta(microseconds=1)) if live else cutoff

    def master_info(db):
        return db.execute(
            """SELECT observed_at,warnings FROM swing_listing_refresh WHERE market=?
            AND observed_at<=? ORDER BY observed_at DESC LIMIT 1""",
            (market, stamp(evidence_cutoff())),
        ).fetchone()

    with get_db() as db:
        ensure_schema(db)
        master = master_info(db)
    if live and (not master or clock - datetime.fromisoformat(master[0]) > timedelta(days=1)):
        refresh_master(market)
        with get_db() as db:
            master = master_info(db)
    watch = list(dict.fromkeys(symbol(market, t) or str(t) for t in watchlist))
    if not master or cutoff - datetime.fromisoformat(master[0]) > timedelta(days=8):
        return {
            **base,
            "reason": "listing_master_missing_or_stale",
            "members": [_stock_stats(_unresolved(t), pd.DataFrame(), sessions, market) for t in watch],
        }
    frames, stats, identity, krx_reports = {}, {}, {}, {}
    reasons = []
    if market == "US" and "nasdaq_current_halts_unavailable" in json.loads(master[1]):
        reasons.append("halt_status_source_unavailable")
    with get_db() as db:
        weekly = _weekly(db, market, week, evidence_cutoff(), revision=revision)
    ranks, candidates, ranking_sources = {}, [], {}
    if not weekly:
        ranks, rank_problems, ranking_sources = _ranks_for(market, sessions[-1], evidence_cutoff(), live)
        reasons.extend(rank_problems)
        boards = _screen_boards(market, sessions[-1], ranks)
        if len(set().union(*boards.values())) == 60 * len(boards):
            candidates = [row["ticker"] for b in boards for row in ranks[b]["rows"]]
        else:
            # Keep any valid venue in the archive for retry. A single venue
            # must not supply a country's entire weekly observation pool.
            reasons.append("weekly_universe_unavailable")
    if weekly:
        candidates = [r["ticker"] for r in weekly["members"]]
    all_tickers = list(dict.fromkeys(watch + candidates))
    with get_db() as db:
        for t in all_tickers:
            identity[t] = resolve_instrument(db, market, t, evidence_cutoff()) or _unresolved(t)
    rank_meta = {r["ticker"]: (board, r) for board, v in ranks.items() for r in v["rows"]} if candidates else {}
    securities = {m["ticker"]: m.get("security_proof") for m in (weekly or {}).get("members", [])}
    krx_batch = KrxHistoryRequests(target_open - timedelta(minutes=15)) if live and market == "KRX" else None
    for t, item in identity.items():
        metadata = rank_meta.get(t)
        problem = None
        if metadata:
            ranked_board, r = metadata
            if item["board"] != ranked_board or (r.get("isin") and r["isin"] != item.get("issuer_id")):
                problem = "ranking_identity_mismatch"
            elif r.get("halted"):
                item = {**item, "halted": True}
        frame = pd.DataFrame()
        if (market == "US" and not problem and item.get("instrument_id") and not item["halted"]
                and item.get("kind") in ("common", "unclassified")
                and (item.get("history_from") or "") > sessions[-60]):
            # Even an otherwise eligible issue cannot yet have 60 sessions.
            problem = "insufficient_price_history"
        if market == "US" and not problem and item.get("kind") == "unclassified":
            deadline = target_open - timedelta(minutes=15)
            item = swing_security.resolve(item, securities.get(t), deadline if live else min(cutoff, deadline),
                                          fetch=allow_filings and live)
        if item["kind"] == "common" and not item["halted"] and not problem:
            frame = _frame_for(
                market,
                item,
                sessions,
                evidence_cutoff(),
                live and utc_now() < target_open,
                krx_reports=krx_reports,
                krx_batch=krx_batch,
            )
        supplement = (weekly or {}).get("amounts", {}).get(t)
        if supplement and weekly["session"] == sessions[-1]:
            us_value.attach(frame, item, supplement)
        stats[t] = _stock_stats(item, frame, sessions, market)
        if market == "US" and stats[t].get("liquidity_method") == "reported_traded_amount":
            proof = supplement if weekly and weekly["session"] == sessions[-1] else None
            stats[t]["turnover_range"] = us_value.sensitivity(frame, proof)
        if problem:
            stats[t]["reason"] = problem
        if not frame.empty:
            frames[t] = frame
    if not weekly and ranks and live:
        selected = _top_members(stats[t] for t in set(candidates))
        if any(stats[t]["reason"] and stats[t]["reason"] not in KNOWN_EXCLUSIONS for t in candidates):
            reasons.append("preliminary_candidates_missing_evidence")
        if candidates and len(selected) < 30:
            reasons.append("fewer_than_30_eligible")
        check = _screen_summary(market, sessions[-1],
                                {"rankings": ranks, "candidates": [stats[t] for t in candidates]}, selected)
        if market == "KRX":
            turnover = _krx_turnover([stats[t] for t in candidates])
            if candidates and not turnover["confirmed"]:
                # Do not lock a proxy-based basket for the week. Keep the
                # dated screens and the quote evidence for a later attempt.
                reasons.append("weekly_turnover_unconfirmed")
                selected = []
        if candidates and check["resolved"] < .9 * check["expected"]:
            reasons.append("weekly_price_coverage_low")
            selected = []
        elif not check["complete"]:
            reasons.append("weekly_universe_unavailable")
            selected = []
        complete = check["complete"] and len(selected) == 30
        weekly = {
            "session": sessions[-1],
            "observed_at": stamp(utc_now()),
            "members": selected,
            "status": "partial" if reasons else "available",
            "reasons": sorted(set(reasons)),
            "ranking_sources": ranking_sources,
        }
        if not complete:
            weekly["screen"] = {**check, "complete": False}
        if market == "KRX":
            weekly["turnover"] = turnover
            if not complete:
                weekly["provisional"] = [
                    {k: stats[t].get(k) for k in ("ticker", "instrument_id", "reason", "liquidity",
                                                  "liquidity_method", "quote_evidence_id")} for t in candidates]
        if complete and utc_now() < target_open:
            audit = {
                "rankings": ranks,
                "ranking_sources": ranking_sources,
                "candidates": [
                    {
                        k: stats[t].get(k)
                        for k in (
                            "ticker",
                            "instrument_id",
                            "reason",
                            "liquidity",
                            "liquidity_method",
                            "quote_evidence_id",
                            "security_proof",
                            "history_from",
                            "history_proof",
                            "turnover_range",
                        )
                    }
                    for t in candidates
                ],
            }
            if market == "US":
                audit["turnover"] = us_value.boundary(audit["candidates"], selected)
            else:
                audit["turnover"] = turnover
            with get_db() as db:
                db.execute(
                    "INSERT OR IGNORE INTO swing_weekly_universe VALUES(?,?,?,?,?,?,?,?)",
                    (
                        market,
                        week,
                        weekly["session"],
                        weekly["observed_at"],
                        weekly["status"],
                        json.dumps(weekly["reasons"]),
                        json.dumps(selected),
                        json.dumps(audit),
                    ),
                )
                weekly = _weekly(db, market, week, evidence_cutoff()) or weekly
    if not weekly:
        reasons.append("weekly_universe_unavailable")
    else:
        reasons.extend(weekly["reasons"])
    selected = {r["ticker"]: r["instrument_id"] for r in (weekly or {}).get("members", [])}
    final_tickers = list(dict.fromkeys(watch + list(selected)))
    indices, members = {}, []
    for t in final_tickers:
        row = stats.get(t) or _stock_stats(_unresolved(t), pd.DataFrame(), sessions, market)
        row["in_watchlist"], row["in_weekly_universe"] = t in watch, t in selected
        if t in selected and selected[t] != row["instrument_id"]:
            row["reason"] = "weekly_listing_identity_changed"
        if not row["reason"]:
            b = row["benchmark"]
            if b not in indices:
                idx = {"ticker": b, "instrument_id": "INDEX:" + b, "board": row["board"]}
                bench = _frame_for(
                    market, idx, sessions, evidence_cutoff(), live and utc_now() < target_open
                )
                why = _quality(bench, sessions, index=True)
                if not bench.empty:
                    frames[b] = bench
                indices[b] = (
                    None if why else float(bench.Close.iloc[-1] / bench.Close.iloc[-21] - 1),
                    bench.attrs.get("evidence_id"),
                    bench.attrs.get("observed_at"),
                    why,
                )
            ret, ref, observed, why = indices[b]
            row.update(index_ret20=ret, benchmark_evidence_id=ref, benchmark_observed_at=observed)
            row["reason"] = "benchmark_" + why if why else None
        row["eligible"] = row["reason"] is None
        if row["observed_at"] and row["observed_at"] >= stamp(target_open):
            row.update(eligible=False, reason="observation_after_open")
        members.append(row)
    if live and utc_now() >= target_open:
        reasons.append("collection_past_open")
        for row in members:
            row.update(eligible=False, reason="collection_past_open")
    missing_codes = {
        "price_history_missing",
        "listing_unresolved",
        "security_type_unverified",
        "latest_completed_bar_missing",
        "missing_or_unexpected_sessions",
        "corporate_action_status_unknown",
        "price_provider_disagreement",
        "weekly_listing_identity_changed",
        "duplicate_or_unordered_bars",
        "invalid_price",
        "inconsistent_ohlc",
        "turnover_units_unverified",
        "reported_turnover_missing",
        "unverified_price_discontinuity",
    }
    if any(r["reason"] in missing_codes or str(r["reason"]).startswith("benchmark_") for r in members):
        reasons.append("member_evidence_incomplete")
    eligible = sum(r["eligible"] for r in members)
    status = "available" if not reasons else "partial"
    if not eligible and (reasons or not members):
        status = "missing"
    retained = {t: f for t, f in frames.items() if t in final_tickers or t in indices}
    proven_times = [master[0]] + [f.attrs.get("observed_at") for f in retained.values()]
    proven_times.append((weekly or {}).get("observed_at"))
    return {
        **base,
        "status": status,
        "reason": ",".join(sorted(set(reasons))) or None,
        "observed_at": max(t for t in proven_times if t),
        "prepared_at": stamp(utc_now()),
        "master_observed_at": master[0],
        "master_warnings": json.loads(master[1]),
        "ranking_sources": (weekly or {}).get("ranking_sources", ranking_sources),
        "weekly_cutoff_session": (weekly or {}).get("session"),
        "weekly_observed_at": (weekly or {}).get("observed_at"),
        "weekly_screen": (weekly or {}).get("screen"),
        "weekly_turnover": (weekly or {}).get("turnover", {}),
        "krx_quote_batch": ({"requests": krx_batch.requests, "retries": krx_batch.retries,
                             "interrupted": krx_batch.interrupted, "rejected": krx_batch.rejected,
                             "provisional": (weekly or {}).get("provisional", [])} if krx_batch else None),
        "members": members,
        "bars": retained,
    }

"""Read pre-open evidence and preserve verified daily marks for research only.

A mark from a later snapshot or a matured label can value a position. It can
never supply a feature for an earlier signal. All data here is local.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import math
import zlib

import pandas as pd

from scoring import swing_account_rules as rules
from scoring.swing_accounts import Asset, Bar, POLICIES, VERSION
from web.db.connection import get_db
from web.services import decision_label_service as calendar
from web.services import swing_labels as labels
from web.services import swing_store as store

log = logging.getLogger(__name__)


def _read_bars(row, dates, index):
    """Validate the actual sessions, not just the length of a trailing array."""
    raw = json.loads(zlib.decompress(row["bars_zlib"]))
    frame = pd.DataFrame(raw["data"], columns=raw["columns"])
    frame.index = frame.pop("Date")
    if (frame.empty or frame.index.has_duplicates or not frame.index.is_monotonic_increasing
            or frame.index[-1] != dates[-1]):
        return (), None
    history = labels.History(frame.tail(60), index=index)
    closes = []
    next_open = None
    for day in reversed(dates):
        bar = history.rows.get(day)
        if not bar or bar[2]:
            break
        opening, close, _ = bar
        if next_open is not None and not 1 / 1.8 <= next_open / close <= 1.8:
            break
        closes.append(float(close))
        next_open = opening
    if len(closes) < 2:
        return (), None
    mark = history.rows[dates[-1]]
    return tuple(reversed(closes)), (float(mark[0]), float(mark[1]))


def _quotes(db, market, members, previous_close, cutoff, dates):
    required = {}
    for item in members:
        source = json.loads(item["features_json"])
        for field, symbol, identity in (
            ("quote_evidence_id", item["ticker"], item["instrument_id"]),
            ("benchmark_evidence_id", item["benchmark"], "INDEX:" + str(item["benchmark"])),
        ):
            ref = source.get(field)
            if type(ref) is not int or (ref in required and required[ref] != (symbol, identity)):
                return {}, []
            required[ref] = (symbol, identity)
    if not required:
        return {}, []
    placeholders = ",".join("?" for _ in required)
    rows = db.execute(f"""SELECT id, instrument_id, ticker, end_session, observed_at, bars_zlib
        FROM swing_quote_evidence WHERE market=? AND id IN ({placeholders})""", (market, *required))
    closes, marks = {}, []
    for row in rows:
        symbol, identity = required[row["id"]]
        observed = labels.utc_timestamp(row["observed_at"])
        if (row["ticker"] != symbol or row["instrument_id"] != identity
                or row["end_session"] != dates[-1] or observed is None
                or not previous_close <= observed <= cutoff):
            continue
        index = symbol.startswith("^")
        values, mark = _read_bars(row, dates, index)
        if symbol in closes and closes[symbol] != values:
            return {}, []
        closes[symbol] = values
        if mark:
            marks.append((market, dates[-1], symbol if index else identity, symbol,
                          *mark, row["observed_at"], f"quote:{row['id']}"))
    return closes, marks


def snapshot(db, run, schedule):
    """Produce a small immutable research input from only this run's linked observations."""
    day, market = run["session_date"], run["market"]
    cutoff = labels.utc_timestamp(run["cutoff_at"])
    decided = labels.utc_timestamp(run["decided_at"])
    pos = labels.entry_position(schedule, run)
    if (pos is None or pos < 60 or pos >= len(schedule) or cutoff > decided
            or cutoff != schedule["open"].iloc[pos] - timedelta(minutes=15)
            or schedule.index[pos].date().isoformat() != day):
        return {"reason": "clock"}, []
    if run["state"] != "complete":
        return {"reason": "incomplete"}, []
    members = [dict(row) for row in db.execute("""SELECT ticker, instrument_id, board, benchmark,
        close, ret20, index_ret20, liquidity, features_json FROM swing_members
        WHERE run_id=? AND eligible=1 ORDER BY id""", (run["id"],))]
    if not members:
        return {"reason": "universe"}, []
    dates = schedule.index[pos-60:pos].strftime("%Y-%m-%d").tolist()
    closes, marks = _quotes(db, market, members, schedule["close"].iloc[pos-1], cutoff, dates)
    proof = json.loads(run["details_json"]).get("price_evidence") or {}
    coverage = proof.get("coverage_pct")
    if (proof.get("weekly_complete") is not True or proof.get("weekly_selected") != 30
            or type(coverage) not in (float, int) or not 90 <= coverage <= 100):
        return {"reason": "universe"}, marks
    for member in members:
        price = closes.get(member["ticker"], ())
        index = closes.get(member["benchmark"], ())
        if (len(price) < 21 or len(index) < 21 or member["close"] is None
                or member["ret20"] is None or member["index_ret20"] is None
                or not math.isclose(price[-1], member["close"], rel_tol=1e-9)
                or not math.isclose(price[-1] / price[-21] - 1, member["ret20"], abs_tol=1e-9)
                or not math.isclose(index[-1] / index[-21] - 1, member["index_ret20"], abs_tol=1e-9)):
            return {"reason": "evidence"}, marks
    ranked = rules.rank_session(market, members, closes)
    actual = list(db.execute("""SELECT m.ticker, k.rank, k.selected FROM swing_ranks k
        JOIN swing_members m ON k.member_id=m.id AND k.run_id=m.run_id
        WHERE k.run_id=? AND k.arm='B' ORDER BY k.rank""", (run["id"],)))
    if (ranked["base"] is None or tuple(x["ticker"] for x in actual) != ranked["base"]
            or any(x["rank"] != i or x["selected"] != int(i <= 3) for i, x in enumerate(actual, 1))):
        return {"reason": "rank"}, marks
    assets = {v["ticker"]: Asset(v["instrument_id"], v["ticker"], v["benchmark"]) for v in members}
    orders = {}
    for rule, tickers in ranked.items():
        if tickers is not None:
            orders[rule] = [assets[t]._replace(benchmark=rules.KOSPI) if rule == "common"
                            else assets[t] for t in tickers]
    payload = {"orders": orders, "eligible": len(members), "as_of": dates[-1]}
    if market == "KRX" and "trendmix" not in orders:
        payload["reason"] = "trend_history"
    return payload, marks


def _marks(db, rows):
    db.executemany("""INSERT INTO swing_account_marks
        (market,session_date,instrument_id,ticker,opening,closing,observed_at,source)
        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(market,session_date,instrument_id) DO NOTHING""", rows)


def _run(db, run_id):
    return db.execute("SELECT * FROM swing_runs WHERE id=?", (run_id,)).fetchone()


def capture(run_id):
    """Only after the original transaction commits. No research error can veto an observation."""
    with get_db() as db:
        run = _run(db, run_id)
        payload, marks = snapshot(db, run, calendar.exchange_schedule(run["market"]))
        stamp = store.iso(datetime.now(timezone.utc))
        db.execute("""INSERT INTO swing_account_signals(run_id,rules_version,captured_at,snapshot)
            VALUES(?,?,?,?) ON CONFLICT(run_id,rules_version) DO NOTHING""",
            (run_id, VERSION, stamp, store.dumps(payload)))
        _marks(db, marks)


def label_marks(market, row, plan, prices, index, observed):
    """Use only paths that passed the full existing listing and label checks."""
    for day in plan.dates:
        for identity, ticker, series in (
            (row["instrument_id"], row["ticker"], prices),
            (row["benchmark"], row["benchmark"], index),
        ):
            opening, close, _ = series.rows[day]
            yield (market, day, identity, ticker, float(opening), float(close), observed,
                   f"label:{row['id']}:{len(plan.dates)}")


def save_label_marks(rows):
    with get_db() as db:
        _marks(db, rows)


def _restore(market, payload):
    orders = {}
    for key, values in payload.get("orders", {}).items():
        if key not in rules.RULES[market] or not isinstance(values, list):
            raise ValueError("Unknown account rule or malformed order")
        assets = tuple(Asset(*v) for v in values)
        if (any(not all(isinstance(s, str) and s for s in a)
                or a.benchmark not in rules.BENCHMARKS[market].values()
                or a.instrument.startswith("^") for a in assets)
                or len({a.instrument for a in assets}) != len(assets)
                or len({a.ticker for a in assets}) != len(assets)):
            raise ValueError("Invalid research account identities")
        orders[key] = assets
    return orders


def valuation_limit(schedule, market, last):
    """Exclusive last close, including a possible one-day-delayed final entry."""
    horizon = max(p.horizon for p in POLICIES[market])
    return min(len(schedule), int(schedule.index.searchsorted(last)) + horizon + 1)


def inputs(db, market, version, now, schedule):
    """Pull just one policy version. Old runs may be reconstructed but never written back."""
    stamp = store.iso(now)
    # Full run details may include a large evidence archive. Only missing
    # captures need it, and even then only one run at a time.
    runs = db.execute("""SELECT r.id, r.session_date, r.decided_at, r.state, s.snapshot, s.captured_at,
            EXISTS(SELECT 1 FROM swing_account_signals a WHERE a.run_id=r.id
                   AND julianday(a.captured_at)<=julianday(?)) AS other_version
        FROM swing_runs r LEFT JOIN swing_account_signals s ON r.id=s.run_id AND s.rules_version=?
        WHERE r.market=? AND r.version=? AND julianday(r.decided_at)<=julianday(?)
        ORDER BY r.session_date""", (stamp, VERSION, market, version, stamp))
    signals, marks, latest = {}, {}, {}
    recovered = 0
    for run in runs:
        day = run["session_date"]
        decided = labels.utc_timestamp(run["decided_at"])
        if decided is None or decided > now or day not in schedule.index:
            continue
        try:
            captured = labels.utc_timestamp(run["captured_at"])
            if run["state"] != "complete":
                latest = {"reason": "incomplete"}
            elif run["snapshot"] is not None and captured is not None and captured <= now:
                latest = json.loads(run["snapshot"])
            elif run["other_version"] and run["snapshot"] is None:
                latest = {"reason": "version"}
            else:
                latest, back = snapshot(db, _run(db, run["id"]), schedule)
                recovered += int(bool(latest.get("orders")))
                for _, date, identity, ticker, opening, close, observed, _ in back:
                    marks.setdefault((date, identity), (ticker, Bar(opening, close), labels.utc_timestamp(observed)))
            signals[day] = _restore(market, latest)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError, ArithmeticError, zlib.error) as exc:
            log.warning("Unreadable research snapshot %s (%s)", run["id"], type(exc).__name__)
            signals[day] = {}
            latest = {"reason": "evidence"}
    if not signals:
        return signals, {}, latest, recovered
    limit = valuation_limit(schedule, market, max(signals))
    until = min(now.date(), schedule.index[limit-1].date())
    rows = db.execute("""SELECT session_date, instrument_id, ticker, opening, closing, observed_at
        FROM swing_account_marks WHERE market=? AND session_date>=?
        AND session_date<=? AND julianday(observed_at)<=julianday(?)""",
        (market, min(signals), until.isoformat(), stamp))
    closings = {d.date().isoformat(): t for d, t in schedule.loc[min(signals):until, "close"].items()}
    for row in rows:
        key = (row["session_date"], row["instrument_id"])
        observed = labels.utc_timestamp(row["observed_at"])
        if observed is None or key[0] not in closings or not closings[key[0]] <= observed <= now:
            continue
        if key not in marks or marks[key][2] > observed:
            marks[key] = (row["ticker"], Bar(row["opening"], row["closing"]), observed)
    prices = {}
    symbols = {(asset.instrument, asset.ticker) for orders in signals.values()
               for ranked in orders.values() for asset in ranked}
    symbols.update((index, index) for index in rules.BENCHMARKS[market].values())
    for (day, identity), (ticker, bar, observed) in marks.items():
        if day in closings and (identity, ticker) in symbols and closings[day] <= observed <= now:
            prices.setdefault(day, {})[identity] = bar._replace(ticker=ticker)
    return signals, prices, latest, recovered

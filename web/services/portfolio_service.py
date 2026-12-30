"""Owner-only, read-only KIS holdings. A check replaces exactly one whole market."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from market_data import kis_balance as kis
from market_data.calendar import KST, schedule
from market_data.swing_master import resolve_instrument
from web.db.connection import get_db
from web.services.swing_store import dumps, iso

log = logging.getLogger(__name__)
LEASE = timedelta(minutes=10)
COOLDOWN = timedelta(seconds=30)
KEEP_CHECKS = 60
ISSUES = {
    "account": "계좌 연결 설정을 확인해 주세요.",
    "rejected": "한투가 요청을 승인하지 않았습니다. 접근 권한이나 요청 한도를 확인해 주세요.",
    "connection": "한투 응답을 받지 못했습니다.",
    "invalid": "잔고 응답의 필수 항목을 검증하지 못했습니다.",
    "currency": "미국 주식의 표시 통화를 확인할 수 없습니다.",
    "partial": "잔고 전체 페이지를 확인하지 못했습니다.",
    "duplicate": "동일 종목의 수량을 대조해야 합니다.",
    "interrupted": "이전 조회가 끝나지 않았습니다.",
    "analysis": "일부 종목 분석을 완료하지 못했습니다.",
}


def utc_now():
    return datetime.now(timezone.utc)


def _kst(raw):
    return datetime.fromisoformat(raw).astimezone(KST).strftime("%Y.%m.%d %H:%M") if raw else None


def _latest(db, scope, market, *, successful=False):
    condition = "AND balance_at IS NOT NULL" if successful else ""
    return db.execute(
        f"""SELECT * FROM kis_portfolio_checks WHERE scope=? AND market=? {condition}
                       ORDER BY id DESC LIMIT 1""",
        (scope, market),
    ).fetchone()


def _expired(market, at, now):
    """Keep last checks between sessions. Never label an old balance as current."""
    if at > now:
        return True
    calendar = schedule(market)
    i = int(calendar["open"].searchsorted(now, side="right")) - 1
    if i < 0:
        return True
    opened, closed = calendar.iloc[i][["open", "close"]]
    if now >= closed + timedelta(minutes=45):
        return at < closed
    if now < opened + timedelta(minutes=20):
        return i == 0 or at < calendar.iloc[i - 1]["close"]
    return now - at > timedelta(minutes=50)


def _prior_evidence(db, scope, market, before, now, rows):
    """Keep dated evidence readable during reanalysis. Don't reuse an old decision or price levels."""
    prior = db.execute(
        """
        SELECT positions_json FROM kis_portfolio_checks
        WHERE scope=? AND market=? AND id<? AND balance_at IS NOT NULL
        ORDER BY id DESC LIMIT 1""",
        (scope, market, before),
    ).fetchone()
    if not prior:
        return {}
    previous = {p["ticker"]: p.get("review") for p in json.loads(prior[0])}
    evidence = {}
    for row in rows:
        ticker = row["ticker"]
        review = previous.get(ticker)
        if not review or not review.get("instrument_id"):
            continue
        try:
            listing = resolve_instrument(db, market, ticker, now)
        except Exception:
            continue
        if listing and listing.get("instrument_id") == review["instrument_id"]:
            evidence[ticker] = review
    return evidence


def _reading(db, scope, market, now):
    last = _latest(db, scope, market) if scope else None
    saved = _latest(db, scope, market, successful=True) if last else None
    status = last["status"] if last else ("waiting" if scope else "unconfigured")
    issue = last["issue"] if last else None
    if status in ("fetching", "analyzing") and now - datetime.fromisoformat(last["started_at"]) >= LEASE:
        status, issue = "failed", "interrupted"
    stamp = saved["balance_at"] if saved else None
    stale = bool(saved and (status == "failed" or _expired(market, datetime.fromisoformat(stamp), now)))
    rows = json.loads(saved["positions_json"]) if saved else []
    prior = (
        _prior_evidence(db, scope, market, saved["id"], now, rows) if rows and status == "analyzing" else {}
    )
    total = (
        sum(r["quantity"] * r["current_price"] for r in rows)
        if all(r["current_price"] for r in rows)
        else None
    )
    for row in rows:
        reference = row.get("review") if stale else prior.get(row["ticker"])
        if reference:
            row["archive"] = {
                k: reference.get(k) for k in ("reviewed_at", "trend", "events", "news", "filings")
            }
        if stale:
            row["review"] = None
        row["weight"] = 100 * row["quantity"] * row["current_price"] / total if total else None
        row["value"] = row["quantity"] * row["current_price"] if row["current_price"] else None
        row["pnl_amount"] = (
            (row["current_price"] - row["avg_price"]) * row["quantity"]
            if row["current_price"] and row["avg_price"]
            else None
        )
    # Put actionable checks ahead of watch-only holdings, without mixing exchanges.
    priority = {"exit": 0, "profit": 1, "caution": 2, "observe": 4}
    rows.sort(
        key=lambda r: (
            priority.get((r.get("review") or {}).get("action"), 3),
            -(r["value"] or 0),
            r["ticker"],
        )
    )
    return {
        "market": market,
        "label": "한국" if market == "KRX" else "미국",
        "status": status,
        "stale": stale,
        "verified": bool(saved and not stale),
        "issue": ISSUES.get(issue),
        "balance_at": stamp,
        "checked": _kst(stamp),
        "attempted": _kst(last["started_at"]) if last else None,
        "positions": rows,
        "count": len(rows) if saved else None,
        "total": total if saved else None,
    }


def _save(check_id, status, now, *, rows=None, issue=None):
    # A slower, superseded worker cannot publish into a newer generation.
    with get_db() as db:
        updated = (
            db.execute(
                """
            UPDATE kis_portfolio_checks
            SET status=?, issue=?, finished_at=?,
                balance_at=CASE WHEN ? IS NOT NULL THEN coalesce(balance_at,?) ELSE balance_at END,
                positions_json=coalesce(?,positions_json)
            WHERE id=? AND status IN ('fetching','analyzing')
              AND NOT EXISTS (SELECT 1 FROM kis_portfolio_checks later
                   WHERE later.scope=kis_portfolio_checks.scope AND later.market=kis_portfolio_checks.market
                   AND later.id>kis_portfolio_checks.id)
            """,
                (
                    status,
                    issue,
                    None if status == "analyzing" else iso(now),
                    1 if rows is not None else None,
                    iso(now),
                    dumps(rows) if rows is not None else None,
                    check_id,
                ),
            ).rowcount
            == 1
        )
        if updated and status in ("complete", "failed"):
            scope, market = db.execute(
                "SELECT scope,market FROM kis_portfolio_checks WHERE id=?", (check_id,)
            ).fetchone()
            # Keep a bounded series per account and market, including the latest
            # good snapshot during a prolonged outage. Leave legacy records intact.
            db.execute(
                """DELETE FROM kis_portfolio_checks WHERE scope=? AND market=?
                        AND id IN (SELECT id FROM kis_portfolio_checks WHERE scope=? AND market=?
                                   ORDER BY id DESC LIMIT -1 OFFSET ?)
                        AND id != coalesce((SELECT max(id) FROM kis_portfolio_checks
                                   WHERE scope=? AND market=? AND balance_at IS NOT NULL),-1)""",
                (scope, market, scope, market, KEEP_CHECKS, scope, market),
            )
        return updated


class PortfolioService:
    def release(self, claims, *, clock=None):
        clock = clock or utc_now
        for check_id, _, _ in claims:
            _save(check_id, "failed", clock(), issue="interrupted")

    def reserve(self, markets=kis.MARKETS, *, clock=None):
        scope = kis.account_scope()
        if not scope:
            return []
        clock = clock or utc_now
        claims = []
        with get_db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = clock()
            for market in markets:
                if market not in kis.MARKETS:
                    raise ValueError("unsupported market")
                last = _latest(db, scope, market)
                if last:
                    busy = last["status"] in ("fetching", "analyzing")
                    if now - datetime.fromisoformat(last["started_at"]) < (LEASE if busy else COOLDOWN):
                        continue
                cursor = db.execute(
                    """
                    INSERT INTO kis_portfolio_checks(scope,market,started_at,status)
                    VALUES (?,?,?,'fetching')""",
                    (scope, market, iso(now)),
                )
                claims.append((cursor.lastrowid, market, scope))
        return claims

    def run(self, claims, *, clock=None, fetch=None, analyze=None):
        """Publish the balances first. Public evidence cannot block or erase a balance."""
        clock = clock or utc_now
        queued = []
        for check_id, market, scope in claims:
            try:
                if scope != kis.account_scope():
                    raise kis.BalanceError("account")
                rows = (fetch or kis.fetch)(market)
                if not isinstance(rows, list):
                    raise kis.BalanceError("invalid")
                with get_db() as db:
                    old = _latest(db, scope, market, successful=True)
                previous = json.loads(old["positions_json"]) if old else []
                if _save(check_id, "analyzing" if rows else "complete", clock(), rows=rows) and rows:
                    queued.append((check_id, market, rows, previous))
            except kis.BalanceError as exc:
                code = str(exc)
                _save(check_id, "failed", clock(), issue=code if code in ISSUES else "invalid")
            except Exception:
                _save(check_id, "failed", clock(), issue="connection")
        for check_id, market, rows, previous in queued:
            try:
                from pipeline.kis_holding_review import review_positions

                reviewed = (analyze or review_positions)(market, rows, previous, clock=clock)
                if len(reviewed) != len(rows) or any(
                    any(new.get(key) != value for key, value in old.items())
                    for old, new in zip(rows, reviewed, strict=True)
                ):
                    raise ValueError("analysis changed balance")
                _save(check_id, "complete", clock(), rows=reviewed)
            except Exception:
                # No exception text, request URLs, symbols or account values in job logs.
                log.warning("KIS holding review unavailable for %s", market)
                _save(check_id, "complete", clock(), issue="analysis")
        # JobService stores a string representation. Never return account data to it.
        return "잔고 점검 종료"

    def refresh(self, markets=kis.MARKETS, *, clock=None, fetch=None, analyze=None):
        claims = self.reserve(markets, clock=clock)
        if claims:
            self.run(claims, clock=clock, fetch=fetch, analyze=analyze)
        return bool(claims)

    def snapshot(self, *, now=None):
        scope = kis.account_scope()
        now = now or utc_now()
        with get_db() as db:
            db.execute("BEGIN")
            markets = [_reading(db, scope, market, now) for market in kis.MARKETS]
        return {
            "configured": bool(scope),
            "markets": markets,
            "busy": any(m["status"] in ("fetching", "analyzing") for m in markets),
            "as_of": _kst(iso(now)),
            "entry_allowed": False,
        }

    def get_latest_snapshot(self):
        """Compatibility list. Only complete, fresh market balances are current."""
        return [
            {**row, "snapshot_at": m["balance_at"]}
            for m in self.snapshot()["markets"]
            if m["verified"]
            for row in m["positions"]
        ]

    def list_snapshots(self, ticker=None, limit=50):
        # The old table has no account identity or successful-empty marker.
        scope = kis.account_scope()
        if not scope:
            return []
        with get_db() as db:
            rows = db.execute(
                """
                SELECT c.balance_at, j.value FROM kis_portfolio_checks c,
                    json_each(c.positions_json) j
                WHERE c.scope=? AND c.balance_at IS NOT NULL
                  AND (? IS NULL OR json_extract(j.value,'$.ticker')=?)
                ORDER BY c.id DESC LIMIT ?""",
                (scope, ticker, ticker, limit),
            )
            return [{**json.loads(row["value"]), "snapshot_at": row["balance_at"]} for row in rows]

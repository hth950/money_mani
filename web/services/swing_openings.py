"""Provisional regular opens. A read never contacts a feed or changes settled performance."""

from __future__ import annotations

from datetime import datetime, timedelta

from market_data.calendar import KST, session_times
from pipeline.swing_controls import paused
from scoring import swing_recommendations as guidance
from web.services import swing_store as store

CHECK_MINUTES = (1, 5, 21)
END_MINUTE = 30
PROVIDERS = {"KRX": ("kis_krx_minute",), "US": ("kis_us_minute", "kis_us_day")}


def slot(bell, now):
    minutes = (now - bell).total_seconds() / 60
    if minutes < END_MINUTE:
        return next((m for m in reversed(CHECK_MINUTES) if minutes >= m), None)
    return None


def valid(market, bell, ref, requested, received, source, price, volume, quote_at):
    if not (
        source in PROVIDERS[market]
        and slot(bell, requested)
        and slot(bell, received)
        and requested <= received
        and guidance.number(price, 1e-6, 1e12)
        and guidance.number(ref, 1e-6, 1e12)
        and 1 / 1.8 <= price / ref <= 1.8
        and type(volume) is int
        and 0 < volume < 10**15
    ):
        return False
    if market == "KRX" and not float(price).is_integer():
        return False
    if source in ("kis_krx_minute", "kis_us_minute"):
        return quote_at == bell
    return quote_at is not None and bell <= quote_at <= received


def observations(db, market, run_ids, now):
    """Only show evidence available at the requested instant and bound to its original listing."""
    if not run_ids:
        return {}
    rows = db.execute(
        """
        SELECT o.*,m.close FROM json_each(?) wanted
        JOIN swing_opening_checks o ON o.run_id=wanted.value
        JOIN swing_runs r ON r.id=o.run_id AND r.session_date=o.session_date AND r.market=?
        JOIN swing_members m ON m.id=o.member_id AND m.run_id=o.run_id
             AND m.ticker=o.ticker AND m.instrument_id=o.instrument_id
        WHERE o.observed_at<=?
    """,
        (store.dumps(sorted(run_ids)), market, store.iso(now)),
    )
    found = {}
    for row in rows:
        try:
            bell, _ = session_times(market, row["session_date"])
            requested = datetime.fromisoformat(row["requested_at"])
            received = datetime.fromisoformat(row["observed_at"])
            quoted = datetime.fromisoformat(row["quote_at"]) if row["quote_at"] is not None else None
            if received <= now and valid(
                market,
                bell,
                row["close"],
                requested,
                received,
                row["source"],
                row["opening"],
                row["volume"],
                quoted,
            ):
                found[row["run_id"], row["ticker"]] = row
        except (TypeError, ValueError, OverflowError):
            continue
    return found


def check(market, levels, record):
    if record is None:
        return None
    price = guidance.comparable_price(market, record["opening"])
    within = levels["low"] <= price <= levels["high"]
    amount = (
        f"{price:,.0f}원"
        if market == "KRX"
        else (f"${price:,.2f}" if price == round(price, 2) else f"${price:,.4f}")
    )
    provider = "한국투자증권" if market == "KRX" else "한국투자증권 · Yahoo Finance"
    stamp = datetime.fromisoformat(record["observed_at"]).astimezone(KST).strftime("%m.%d %H:%M")
    return {
        "status": "inside" if within else "outside",
        "opening": price,
        "provisional": True,
        "title": f"시가 {amount} · {'조건 충족' if within else '범위 밖'}",
        "detail": f"잠정 판정 · {provider} · {stamp} 한국 시각",
        "source": record["source"],
        "observed_at": record["observed_at"],
        "quote_at": record["quote_at"],
    }


def _waiting(db, run, bell, now):
    unavailable = (
        "unavailable",
        "시가 미확인",
        "검증된 일봉을 기다립니다. 조건 충족 여부는 아직 알 수 없습니다.",
    )
    if now >= bell + timedelta(minutes=END_MINUTE):
        return unavailable
    job = db.execute(
        """SELECT state,claimed_at,finished_at FROM swing_jobs
           WHERE market=? AND session_date=? AND phase='opening' AND claimed_at<=?""",
        (run["market"], run["session_date"], store.iso(now)),
    ).fetchone()
    if job and job["finished_at"] and job["finished_at"] <= store.iso(now):
        last = slot(bell, datetime.fromisoformat(job["claimed_at"]))
        if job["state"] == "done" or last == CHECK_MINUTES[-1]:
            return unavailable
    if paused("opening"):
        return "paused", "시가 확인 일시 중지", "확인 시간 안에 작업이 재개되면 시가를 조회합니다."
    if now < bell:
        return "scheduled", "정규장 개장 전", "개장 1분 후부터 시가를 확인합니다."
    future = [m for m in CHECK_MINUTES if bell + timedelta(minutes=m) > now]
    detail = (
        f"시가가 확인되지 않으면 개장 {future[0]}분 후에 조회합니다."
        if future
        else "마지막 조회를 기다립니다. 시가를 확인하지 못하면 일봉으로 검증합니다."
    )
    return "pending", "정규장 시가 확인 중", detail


def attach(db, run, rows, now):
    """Add to the board view only. Frozen tiers and the entry lock stay intact."""
    picks = [r for r in rows if r["recommendation_tier"] in guidance.ACTIONABLE]
    if not picks:
        return
    market = run["market"]
    bell, _ = session_times(market, run["session_date"])
    found = observations(db, market, [run["id"]], now) if now >= bell else {}
    waiting = None
    for row in picks:
        record = found.get((run["id"], row["ticker"]))
        if record:
            row["opening_check"] = check(market, row["recommendation"], record)
        else:
            waiting = waiting or _waiting(db, run, bell, now)
            status, title, detail = waiting
            row["opening_check"] = {"status": status, "opening": None, "title": title, "detail": detail}

"""One pre-open summary per venue. Never submit an order or register a callback."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import re

from alerts.discord_webhook import DiscordNotifier
from scoring.swing_recommendations import ACTIONABLE
from web.db.connection import get_db
from web.services import swing_store as store

log = logging.getLogger(__name__)


def clean(value):
    return re.sub(r"[\r\n\t@<>*_~|`]+", " ", str(value))[:130]


def send_once(market, session, key, content, *, send=None, now=None):
    """Claim before dispatch. Ambiguous failures are visible and never auto-replayed."""
    stamp = store.iso(now or datetime.now(timezone.utc))
    with get_db() as db:
        inserted = db.execute("""INSERT OR IGNORE INTO swing_notices
            (market,session_date,notice_key,created_at,state) VALUES (?,?,?,?,'claimed')""",
                              (market, session, key, stamp))
        if not inserted.rowcount:
            return "duplicate"
    try:
        delivered = (send or DiscordNotifier().send)(content=content[:1950])
        state = "sent" if delivered else "failed"
    except Exception:
        state = "failed"
        log.exception("Swing notification delivery failed")
    with get_db() as db:
        db.execute("""UPDATE swing_notices SET state=?
                      WHERE market=? AND session_date=? AND notice_key=?""",
                   (state, market, session, key))
    return state


def _summary(market, day, rows, guidance):
    def price(value):
        return f"{value:,.0f}원" if market == "KRX" else f"${value:,.2f}"

    counts = guidance["counts"]
    actionable = [m for m in rows if m["recommendation_tier"] in ACTIONABLE]
    lines = [f"{market} · {day} 장전 추천 · 검증 중"]
    if not actionable:
        if counts["UNAVAILABLE"]:
            lines.append("확정한 추천 없음 · 일부 자료 확인 불가")
        else:
            lines.append("오늘 추천 없음")
    else:
        lines.append("오늘 정규장 시가가 범위 안일 때만 유효 · 자동 주문 없음")
    for m in sorted(actionable, key=lambda r: ACTIONABLE.index(r["recommendation_tier"])):
        rec = m["recommendation"]
        lines.extend([
            f"{rec['label']} · {clean(m['ticker_name'])} ({clean(m['ticker'])})",
            f"시가 {price(rec['low'])}~{price(rec['high'])} · 기준 종가 {price(rec['reference'])}",
            f"목표 {price(rec['target'])} · 손절 참고 {price(rec['stop'])} · {rec['horizon']}거래일",
            f"지수 대비 {(m['ret20'] - m['index_ret20'])*100:+.1f}%p · "
            + clean(" · ".join(rec["reasons"])),
        ])
    if not actionable and rows:
        lines.append("관찰 기록 · " + ", ".join(clean(m["ticker"]) for m in rows))
    return "\n".join(lines)


def observations(run_id, *, send=None, now=None):
    stamp = now or datetime.now(timezone.utc)
    with get_db() as db:
        run = db.execute("SELECT * FROM swing_runs WHERE id=?", (run_id,)).fetchone()
        if not store.is_current(run, stamp):
            return "unavailable"
        details = store.read_object(run["details_json"])
        proof = details.get("price_evidence")
        if not isinstance(proof, dict) or proof.get("weekly_complete") is not True:
            return "unavailable"
        selected = store.observations(db, run_id)
        guidance = store.recommendations(run, details, selected)
        rows = [m for m in selected if m["action"] == "OBSERVE"]
    market, day = run["market"], run["session_date"]
    if guidance["status"] == "ready" and stamp < datetime.fromisoformat(guidance["opening_at"]):
        return send_once(market, day, "observations", _summary(market, day, rows, guidance),
                         send=send, now=stamp)
    if not rows:
        return "empty"
    # Observations remain valid through the close. A late notice must never
    # invite someone to act on a price condition that expired at the open.
    lines = [f"{market} · {day} 장전 관찰 목록", "선별력 검증 중 · 신규 진입 잠금"]
    for m in rows:
        gap = (m["ret20"] - m["index_ret20"]) * 100
        lines.append(f"{m['rank']}. {clean(m['ticker_name'])} ({clean(m['ticker'])})  "
                     f"20일 {m['ret20']:+.1%} · 지수 대비 {gap:+.1f}%p")
    return send_once(market, day, "observations", "\n".join(lines), send=send, now=stamp)

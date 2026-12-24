"""One observation-only policy. A research result cannot authorize an order."""

from dataclasses import dataclass
from enum import Enum
import math

ENTRY_LOCK_REASON = "전략 검증 기간에는 신규 매수와 추가 매수가 잠겨 있습니다."


class Action(str, Enum):
    OBSERVE = "OBSERVE"
    WATCH = "WATCH"
    HOLD_OFF = "HOLD_OFF"
    EXIT_REVIEW = "EXIT_REVIEW"
    UNAVAILABLE = "UNAVAILABLE"
    EXCLUDED = "EXCLUDED"


@dataclass(frozen=True)
class Snapshot:
    eligible: bool = False
    selected: bool = False
    price: float | None = None
    risk_ok: bool = False
    unavailable_reason: str = ""
    exclusion: str = ""
    buy_signal: bool = False
    sell_signal: bool = False
    held: bool = False
    exit_warning: str = ""


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str


def decide(snapshot: Snapshot) -> Decision:
    """An exit can still be reviewed while an entry input is unavailable."""
    if snapshot.held and (snapshot.exit_warning or snapshot.sell_signal):
        return Decision(Action.EXIT_REVIEW, snapshot.exit_warning or "보유 종목에 매도 신호가 있습니다.")
    if snapshot.unavailable_reason:
        return Decision(Action.UNAVAILABLE, snapshot.unavailable_reason)
    if snapshot.exclusion:
        return Decision(Action.EXCLUDED, snapshot.exclusion)
    if not snapshot.price or not math.isfinite(snapshot.price) or snapshot.price <= 0:
        return Decision(Action.UNAVAILABLE, "유효한 가격을 확인할 수 없습니다.")
    if snapshot.held:
        return Decision(Action.WATCH, "보유 중인 종목입니다.")
    if not snapshot.eligible:
        return Decision(Action.EXCLUDED, "선별 기준 미충족")
    if not snapshot.risk_ok:
        return Decision(Action.UNAVAILABLE, "위험 평가를 완료하지 못했습니다.")
    if snapshot.sell_signal and (snapshot.buy_signal or snapshot.selected):
        return Decision(Action.HOLD_OFF, "상승 후보와 매도 신호가 충돌합니다.")
    if not snapshot.selected:
        return Decision(Action.WATCH, "가격 또는 순위 기준 미충족")
    return Decision(Action.OBSERVE, "20거래일 상승률이 양수이며 기준 지수를 앞섰습니다.")

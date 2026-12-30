"""Owner-only KIS account views. A GET never triggers a broker or news call."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from web.services.job_service import JobService
from web.services.portfolio_service import PortfolioService


def _owner(request: Request, response: Response):
    if getattr(getattr(request.state, "user", None), "role", None) != "owner":
        raise HTTPException(403)
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/api/portfolio", tags=["portfolio"], dependencies=[Depends(_owner)])
service = PortfolioService()
job_service = JobService()


@router.get("/live")
def live_holdings():
    return service.get_latest_snapshot()


@router.get("/status")
def portfolio_status(summary: bool = False):
    state = service.snapshot()
    if summary:
        state["markets"] = [
            {key: m[key] for key in ("market", "label", "status", "balance_at", "verified", "count")}
            for m in state["markets"]
        ]
    return state


@router.post("/refresh")
async def refresh_portfolio():
    claims = service.reserve()
    if not claims:
        overview = service.snapshot()
        if not overview["configured"]:
            raise HTTPException(409, "한투 계좌 연결 설정을 확인해 주세요.")
        return {
            "job_id": None,
            "busy": overview["busy"],
            "message": "조회 중입니다."
            if overview["busy"]
            else "최근 조회 후 30초 뒤 다시 확인할 수 있습니다.",
        }
    try:
        job_id = await job_service.run_background("portfolio_refresh", service.run, claims)
    except Exception:
        service.release(claims)
        raise HTTPException(503, "잔고 조회를 시작할 수 없습니다.") from None
    return {"job_id": job_id, "busy": True, "message": "한투 잔고와 보유 종목을 확인하고 있습니다."}


@router.get("/snapshots")
def list_snapshots(ticker: str = None):
    return service.list_snapshots(ticker=ticker)

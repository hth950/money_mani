"""Portfolio-level risk management gate."""

import logging
import math
from datetime import datetime, timedelta, timezone

import yaml
from pathlib import Path
from web.db.connection import get_db

KST = timezone(timedelta(hours=9))
logger = logging.getLogger("money_mani.scoring.risk_manager")


def _load_risk_config() -> dict:
    try:
        config_path = Path(__file__).parent.parent / "config" / "risk.yaml"
        if config_path.exists():
            with open(config_path) as f:
                return yaml.safe_load(f)
    except Exception as e:
        logger.warning(f"Failed to load risk config: {e}")
    return {
        "enabled": True,
        "max_positions": 10,
        "max_single_weight": 0.20,
        "max_sector_weight": 0.30,
        "max_daily_loss": -0.03,
    }


class PortfolioRiskManager:
    """Check portfolio-level risk constraints before allowing new positions."""

    def __init__(self):
        self.config = _load_risk_config()
        self._sector_cache = {}  # (market, ticker) -> sector

    @property
    def enabled(self) -> bool:
        return self.config.get("enabled", True)

    def check_can_buy(self, ticker: str, market: str = "KRX") -> tuple[bool, str]:
        """Check if a new BUY is allowed given current portfolio risk state.

        Returns: (allowed: bool, reason: str)
        """
        if not self.enabled:
            return True, "risk management disabled"

        try:
            # Get current open positions
            positions = self._get_open_positions()

            # Check 1: Max positions
            max_pos = self.config.get("max_positions", 10)
            if len(positions) >= max_pos:
                return False, f"포지션 한도 초과 ({len(positions)}/{max_pos})"

            # Check 2: Duplicate ticker
            open_tickers = {(p["market"], p["ticker"]) for p in positions}
            if (market, ticker) in open_tickers:
                return False, f"이미 포지션 보유 중: {ticker}"

            # Check 3: Sector concentration
            sector = self._get_sector(ticker, market)
            portfolio_sectors = [self._get_sector(p["ticker"], p["market"]) for p in positions]
            if sector == "Unknown" or "Unknown" in portfolio_sectors:
                return False, "섹터 정보 부족"
            sector_count = portfolio_sectors.count(sector)
            sector_weight = (sector_count + 1) * self.config.get("max_single_weight", 0.20)
            max_sector = self.config.get("max_sector_weight", 0.30)
            if sector_weight > max_sector:
                return False, f"섹터 집중도 초과: {sector} ({sector_weight:.0%} > {max_sector:.0%})"

            # Check 4: Daily loss limit
            max_loss = self.config.get("max_daily_loss", -0.03)
            daily_pnl = self._get_daily_pnl()
            if not math.isfinite(daily_pnl):
                return False, "일일 손익 정보 부족"
            if daily_pnl < max_loss:
                return False, f"일일 손실 한도 초과 ({daily_pnl:.1%} < {max_loss:.1%})"

            return True, "OK"

        except Exception:
            logger.exception("Risk check failed for %s/%s", market, ticker)
            return False, "위험 평가 실패"

    def get_risk_status(self) -> dict:
        """Get current portfolio risk status summary."""
        max_pos = self.config.get("max_positions", 10)
        try:
            positions = self._get_open_positions()
        except Exception:
            logger.exception("Portfolio positions unavailable")
            positions = None
        try:
            daily_pnl = self._get_daily_pnl()
            if not math.isfinite(daily_pnl):
                daily_pnl = None
        except Exception:
            logger.exception("Daily portfolio P&L unavailable")
            daily_pnl = None

        # Sector breakdown
        sectors = {}
        for p in positions or []:
            s = self._get_sector(p["ticker"], p.get("market", "KRX"))
            sectors[s] = sectors.get(s, 0) + 1

        return {
            "positions_count": len(positions) if positions is not None else None,
            "position_count": len(positions) if positions is not None else None,
            "max_positions": max_pos,
            "position_limit": max_pos,
            "daily_pnl": round(daily_pnl, 4) if daily_pnl is not None else None,
            "max_daily_loss": self.config.get("max_daily_loss", -0.03),
            "sector_breakdown": sectors,
            "sector_positions": sectors,
            "max_sector_weight": self.config.get("max_sector_weight", 0.30),
            "risk_enabled": self.enabled,
        }

    def _get_open_positions(self) -> list[dict]:
        """Get open positions grouped by unique ticker (not per-strategy)."""
        with get_db() as db:
            rows = db.execute("""
                SELECT ticker, ticker_name, market,
                       AVG(entry_price) as entry_price,
                       MIN(entry_date) as entry_date
                FROM positions WHERE status = 'open'
                GROUP BY market, ticker
            """).fetchall()
        return [dict(r) for r in rows]

    def _get_daily_pnl(self) -> float:
        """Get today's realized + unrealized P&L as a fraction."""
        today = datetime.now(KST).strftime("%Y-%m-%d")
        with get_db() as db:
            row = db.execute("""
                SELECT COALESCE(SUM(pnl_pct), 0) / 100.0 as total_pnl
                FROM signal_performance
                WHERE signal_date = ?
            """, (today,)).fetchone()
        return row["total_pnl"]

    def _get_sector(self, ticker: str, market: str) -> str:
        key = (market, ticker)
        if key in self._sector_cache:
            return self._sector_cache[key]

        sector = "Unknown"
        try:
            if market == "KRX":
                from market_data.fdr_fetcher import FDRFetcher
                from market_data.krx_fetcher import krx_listing_records

                if not hasattr(self, "_krx_listings"):
                    self._krx_listings = krx_listing_records(FDRFetcher().get_krx_listings("KRX-DESC"))
                code = str(ticker).strip().zfill(6)
                if code in self._krx_listings.index:
                    sector = self._krx_listings.loc[code].get("Sector")
            else:
                from market_data.us_fetcher import USFetcher
                info = USFetcher().get_fundamentals(ticker)
                sector = info.get("sector", "Unknown")
        except Exception:
            logger.debug("Sector lookup failed for %s/%s", market, ticker, exc_info=True)
        if isinstance(sector, str) and sector.strip().casefold() not in {"", "unknown", "미상"}:
            self._sector_cache[key] = sector.strip()
            return self._sector_cache[key]
        return "Unknown"

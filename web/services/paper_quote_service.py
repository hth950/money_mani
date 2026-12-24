"""Read-only, timestamped prices for closing existing paper holdings."""

from __future__ import annotations

import logging

from web.db.connection import get_db

logger = logging.getLogger("money_mani.web.services.paper_quote")


class PaperQuoteUnavailable(RuntimeError):
    """A quote could not be tied to the held instrument and correct trading session."""


class PaperQuoteService:
    """Require the last completed close outside regular hours and a dated trade during them."""

    def get_quote(self, market: str, ticker: str) -> dict:
        from pipeline import swing_holdings as holdings

        market, ticker = market.strip().upper(), ticker.strip().upper()
        if market not in ("KRX", "US"):
            raise ValueError(f"Unsupported market: {market}")
        now = holdings.utc_now()
        try:
            session = holdings.valuation_session(market, now)
            with get_db() as db:
                row = next((r for r in holdings.open_rows(db, market)
                            if r["ledger"] == "paper" and r["ticker"] == ticker), None)
                if not row:
                    raise ValueError("no_paper_position")
                item = holdings.holding_instrument(db, row, now)
            frame, quote = holdings._bars(market, session, row, item, now,
                                           holdings.universe.fetch_history, clock=holdings.utc_now)
            # Keep the exact validated frame private to order-time exit evaluation.
            return {**quote, "_bars": frame, "_session": session, "_entry_date": row["entry_date"]}
        except Exception as exc:
            logger.info("No verified paper quote for %s %s (%s)", market, ticker, type(exc).__name__)
            raise PaperQuoteUnavailable(
                f"{market} {ticker}의 보유 종목과 거래 시각이 확인된 시세를 구할 수 없습니다."
            ) from exc

    def get_ohlcv(self, market: str, ticker: str, lookback_days: int = 180):
        return self.get_quote(market, ticker)["_bars"]

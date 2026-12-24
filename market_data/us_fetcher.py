"""US stock data fetcher using yfinance."""

import logging
import math
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

import pandas as pd
import yfinance as yf

logger = logging.getLogger("money_mani.market_data.us")


class USFetcher:
    """Fetch OHLCV data for US stocks via yfinance."""

    def get_ohlcv(self, ticker: str, start: str, end: str = None) -> pd.DataFrame:
        """Get OHLCV data for a US ticker.

        Args:
            ticker: US ticker symbol (e.g. 'AAPL', 'MSFT')
            start: Start date 'YYYY-MM-DD'
            end: End date (default: today)
        Returns:
            DataFrame with columns: Open, High, Low, Close, Volume
        """
        end = end or datetime.now(KST).strftime("%Y-%m-%d")
        logger.info(f"Fetching US OHLCV: {ticker} ({start}~{end})")
        stock = yf.Ticker(ticker)
        df = stock.history(start=start, end=end)
        if df.empty:
            logger.warning(f"No OHLCV data for {ticker}")
            return df
        df = df[["Open", "High", "Low", "Close", "Volume"]]
        df.index.name = "Date"
        df.index = df.index.tz_localize(None)
        df.attrs.update(source="yfinance", symbol=ticker)
        return df

    def get_fundamentals(self, ticker: str) -> dict:
        """Get current Yahoo fundamentals. DIV is in percentage points."""
        fields = {
            "PER": "trailingPE", "PBR": "priceToBook", "DIV": "dividendYield",
            "ROE": "returnOnEquity", "profit_margin": "profitMargins",
        }
        metrics = dict.fromkeys(fields)
        provenance = {"source": "yfinance", "symbol": ticker, "dividend_unit": "percentage_points"}
        try:
            info = yf.Ticker(ticker).info
            for metric, source_field in fields.items():
                try:
                    value = float(info.get(source_field))
                except (TypeError, ValueError):
                    continue
                if math.isfinite(value):
                    metrics[metric] = value
            observed = sum(value is not None for value in metrics.values())
            return {
                **metrics,
                **provenance,
                "sector": info.get("sector") or "Unknown",
                "status": "available" if observed == len(metrics) else "partial" if observed else "unavailable",
                "observed_at": datetime.now(timezone.utc).isoformat(),
            }
        except Exception as e:
            logger.warning(f"Failed to get fundamentals for {ticker}: {e}")
            return {
                **metrics, **provenance, "sector": "Unknown", "status": "error",
                "reason": type(e).__name__,
            }

    def get_info(self, ticker: str) -> dict:
        """Get basic stock info (name, sector, market cap, etc.)."""
        stock = yf.Ticker(ticker)
        info = stock.info
        return {
            "name": info.get("shortName", ""),
            "sector": info.get("sector", ""),
            "market_cap": info.get("marketCap", 0),
            "currency": info.get("currency", "USD"),
        }

    def get_vix(self, *, raise_errors: bool = False) -> float | None:
        """Fetch latest VIX close via yfinance."""
        try:
            vix = yf.Ticker("^VIX")
            hist = vix.history(period="5d")
            if hist.empty:
                return None
            return float(hist["Close"].iloc[-1])
        except Exception as e:
            if raise_errors:
                raise
            logger.warning(f"VIX fetch failed: {e}")
            return None

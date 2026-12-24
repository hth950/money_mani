"""Intel price tracker: update post-detection prices and compute accuracy."""

import json
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from market_data.krx_fetcher import KRXFetcher
from web.db.connection import get_db
from web.services.decision_label_service import exchange_schedule
from web.services.market_intel_service import scan_market

HORIZONS = (1, 3, 5)
EXCHANGE_ZONES = {"KRX": ZoneInfo("Asia/Seoul"), "US": ZoneInfo("America/New_York")}
logger = logging.getLogger("money_mani.pipeline.intel_price_tracker")


class IntelPriceTracker:
    """Track post-detection price changes and compute prediction accuracy."""

    def __init__(self):
        self.krx = KRXFetcher(delay=0.5)

    def run(self) -> dict:
        """Update price tracking for all eligible issues."""
        return {"updated": self._track("i.detection_date IS NOT NULL")}

    def backfill_missing(self) -> dict:
        """Recover issues detected 5+ days ago that still have no accuracy score."""
        return {"backfilled": self._track("i.detection_date <= date('now', '-5 days')")}

    def _track(self, condition: str) -> int:
        now = datetime.now(timezone.utc)
        with get_db() as conn:
            rows = conn.execute(
                f"""SELECT i.id, i.affected_tickers_json, i.price_at_detection_json,
                           i.price_after_1d_json, i.price_after_3d_json, i.price_after_5d_json,
                           i.detection_date, i.created_at, s.scan_type
                    FROM market_intel_issues i JOIN market_intel_scans s ON s.id = i.scan_id
                    WHERE i.accuracy_score IS NULL AND {condition}"""
            ).fetchall()
        updated = 0
        for row in rows:
            try:
                updates = self._issue_updates(dict(row), now)
                if updates:
                    self._update_issue(row["id"], updates)
                    updated += 1
                    logger.info("Issue #%s updated: %s", row["id"], ", ".join(updates))
            except Exception as e:
                logger.error(f"Price tracking error for issue {row['id']}: {e}")
        logger.info(f"Price tracker done: {updated} of {len(rows)} pending issues updated")
        return updated

    def _issue_updates(self, row: dict, now: datetime) -> dict:
        """Collect the prices of completed exchange sessions that are still missing."""
        market = scan_market(row["scan_type"])
        tickers = json.loads(row["affected_tickers_json"] or "[]")
        codes = [t["ticker"] for t in tickers if t.get("ticker")]
        if not codes:
            return {}

        updates = {}
        detected_at = self._detected_at(row, market)
        baseline = json.loads(row["price_at_detection_json"] or "{}")
        if not baseline:
            # US scans store no price, so use the last close known at detection.
            baseline = self._fetch_closes(market, codes, self._last_session(market, detected_at))
            if baseline:
                updates["price_at_detection_json"] = json.dumps(baseline, ensure_ascii=False)

        after = {}
        for days in HORIZONS:
            field = f"price_after_{days}d_json"
            after[days] = json.loads(row[field] or "{}")
            session = self._session_after(market, detected_at, days, now)
            if after[days] or session is None:
                continue
            after[days] = self._fetch_closes(market, codes, session)
            if after[days]:
                updates[field] = json.dumps(after[days], ensure_ascii=False)

        accuracy = self._compute_accuracy(tickers, baseline, after[5])
        if accuracy is not None:
            updates["accuracy_score"] = accuracy
        return updates

    @staticmethod
    def _detected_at(row: dict, market: str) -> datetime:
        """Use the recorded UTC instant; detection_date alone is a Korean calendar date."""
        if row["created_at"]:
            value = datetime.fromisoformat(row["created_at"])
            return value.replace(tzinfo=value.tzinfo or timezone.utc)
        return datetime.combine(date.fromisoformat(row["detection_date"]), datetime.min.time(),
                                tzinfo=EXCHANGE_ZONES[market])

    @staticmethod
    def _last_session(market: str, detected_at: datetime) -> date:
        """Return the last session that had closed when the issue was detected."""
        schedule = exchange_schedule(market)
        return schedule.index[int(schedule["close"].searchsorted(detected_at, side="right")) - 1].date()

    @staticmethod
    def _session_after(market: str, detected_at: datetime, days: int, now: datetime) -> date | None:
        """Return the Nth session after the exchange-local detection day, once it has closed."""
        schedule = exchange_schedule(market)
        local_day = pd.Timestamp(detected_at.astimezone(EXCHANGE_ZONES[market]).date())
        position = int(schedule.index.searchsorted(local_day, side="right")) + days - 1
        if position >= len(schedule) or schedule["close"].iloc[position] > now:
            return None
        return schedule.index[position].date()

    def _fetch_closes(self, market: str, tickers: list[str], session: date) -> dict:
        """Fetch closes of exactly this session; a missing bar is not replaced by an older one."""
        prices = {}
        for ticker in tickers:
            try:
                start = (session - timedelta(days=3)).isoformat()
                end = (session + timedelta(days=1)).isoformat()
                if market == "US":
                    from market_data.us_fetcher import USFetcher
                    df = USFetcher().get_ohlcv(ticker, start, end)
                else:
                    df = self.krx.get_ohlcv(ticker, start, end)
                closes = df["Close"][[day.date() == session for day in pd.to_datetime(df.index)]] if len(df) else df
                if len(closes) == 0 or pd.isna(closes.iloc[-1]):
                    logger.warning(f"No {market} close for {ticker} on {session}")
                    continue
                prices[ticker] = float(closes.iloc[-1]) if market == "US" else int(closes.iloc[-1])
            except Exception as e:
                logger.warning(f"Price fetch for {ticker} at {session}: {e}")
        return prices

    @staticmethod
    def _compute_accuracy(tickers, detection_prices, after_prices) -> float | None:
        """Return the share of correct directions, or None when nothing can be compared."""
        results = []
        for t in tickers:
            code, predicted = t.get("ticker", ""), t.get("direction", "")
            if predicted in ("up", "down") and code in detection_prices and code in after_prices:
                change = after_prices[code] - detection_prices[code]
                results.append(change > 0 if predicted == "up" else change < 0)
        return sum(results) / len(results) if results else None

    def _update_issue(self, issue_id, updates):
        """Update issue fields in DB."""
        with get_db() as conn:
            conn.execute(
                f"UPDATE market_intel_issues SET {', '.join(f'{field} = ?' for field in updates)} WHERE id = ?",
                [*updates.values(), issue_id],
            )

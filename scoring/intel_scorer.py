"""Intel sentiment scorer using market_intel_issues DB data.

Legacy axis only: the swing observation never reads these scores.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from web.db.connection import get_db
from utils.cache import TTLCache

KST = timezone(timedelta(hours=9))
logger = logging.getLogger("money_mani.scoring.intel_scorer")

# Module-level caches: persist across IntelScorer instances created per scan
_intel_accuracy_cache: TTLCache = TTLCache(ttl=3600, maxsize=8)  # 1 hour
_intel_calibration_cache: TTLCache = TTLCache(ttl=3600, maxsize=8)  # 1 hour

# Every US scan type is named us_*; the issue table has no market column.
_MARKET_SCANS = "(CASE WHEN s.scan_type GLOB 'us_*' THEN 'US' ELSE 'KRX' END) = ?"


class IntelScorer:
    """Score ticker sentiment from market intelligence data."""

    def _category_history(self, market: str, days: int) -> list[dict]:
        """Average the scored issues of each category in one market."""
        cutoff = (datetime.now(KST) - timedelta(days=days)).strftime("%Y-%m-%d")
        with get_db() as db:
            rows = db.execute(f"""
                SELECT i.category, AVG(i.accuracy_score) AS avg_accuracy, AVG(i.confidence) AS avg_confidence
                FROM market_intel_issues i JOIN market_intel_scans s ON s.id = i.scan_id
                WHERE i.accuracy_score IS NOT NULL AND i.detection_date >= ? AND {_MARKET_SCANS}
                GROUP BY i.category HAVING COUNT(*) >= 3
            """, (cutoff, market)).fetchall()
        return [dict(r) for r in rows]

    def _get_source_accuracy(self, market: str, days: int = 30) -> dict:
        """Get avg accuracy grouped by category from recent issues."""
        cache_key = f"accuracy:{market}:{days}"
        hit, cached = _intel_accuracy_cache.get(cache_key)
        if hit:
            return cached
        try:
            result = {r["category"]: round(r["avg_accuracy"], 4) for r in self._category_history(market, days)}
            _intel_accuracy_cache.set(cache_key, result)
            logger.info(f"Loaded {market} source accuracy: {result}")
            return result
        except Exception as e:
            logger.warning(f"Source accuracy query failed: {e}")
            return {}

    def _get_calibration_factors(self, market: str, days: int = 30) -> dict:
        """카테고리별 calibration factor 계산 (accuracy/confidence 비율)."""
        cache_key = f"calibration:{market}:{days}"
        hit, cached = _intel_calibration_cache.get(cache_key)
        if hit:
            return cached
        try:
            rows = [r for r in self._category_history(market, days) if r["avg_confidence"]]
            factors = {
                r["category"]: round(max(0.3, min(1.0, r["avg_accuracy"] / r["avg_confidence"])), 4) for r in rows
            }
            # 전체 평균 factor (데이터 부족 카테고리용 fallback)
            default_factor = 0.5
            if rows:
                overall = sum(r["avg_accuracy"] for r in rows) / sum(r["avg_confidence"] for r in rows)
                default_factor = max(0.3, min(1.0, overall))
            result = {"_factors": factors, "_default": round(default_factor, 4)}
            _intel_calibration_cache.set(cache_key, result)
            logger.info(f"Loaded {market} calibration factors: {factors}, default={default_factor:.4f}")
            return result
        except Exception as e:
            logger.warning(f"Calibration factor query failed: {e}")
            return {"_factors": {}, "_default": 0.5}

    def score(self, ticker: str, market: str = "KRX") -> dict:
        """Calculate intel sentiment score for a ticker.

        Queries the market's issues from the last 7 days.
        Applies temporal decay (0.85^days) and accuracy filter (>= 0.5).

        Returns: {"score": 0.0~1.0, "details": {"raw_score": -1~1, "issue_count": N, ...}}
        """
        try:
            issues = self._get_recent_issues(ticker, market, days=7)
            if not issues:
                return {"score": 0.5, "details": {"raw_score": 0, "issue_count": 0, "note": "no intel data"}}

            raw = 0.0
            total_weight = 0.0
            used_count = 0
            today = datetime.now(KST).date()
            source_accuracy = self._get_source_accuracy(market)
            calibration = self._get_calibration_factors(market)

            for issue in issues:
                # Accuracy filter: skip issues with known low accuracy
                accuracy = issue["accuracy_score"]
                if accuracy is not None and accuracy < 0.5:
                    continue

                used_count += 1
                age_days = (today - datetime.strptime(issue["detection_date"], "%Y-%m-%d").date()).days
                category = issue["category"]
                weight = (
                    issue["confidence"]
                    * calibration["_factors"].get(category, calibration["_default"])
                    * 0.85 ** age_days
                    * source_accuracy.get(category, 0.5)
                )
                if issue["direction"] == "up":
                    raw += weight
                elif issue["direction"] == "down":
                    raw -= weight
                total_weight += weight

            if total_weight == 0:
                return {"score": 0.5, "details": {"raw_score": 0, "issue_count": len(issues), "note": "all filtered"}}

            intel_raw = raw / total_weight  # -1 ~ 1
            intel_score = (intel_raw + 1) / 2  # 0 ~ 1

            return {
                "score": round(intel_score, 4),
                "details": {
                    "raw_score": round(intel_raw, 4),
                    "issue_count": len(issues),
                    "used_issues": used_count,
                    "total_weight": round(total_weight, 4),
                    "source_accuracy": source_accuracy,
                }
            }
        except Exception as e:
            logger.warning(f"Intel scoring failed for {ticker}: {e}")
            return {"score": 0.5, "details": {"error": str(e)}}

    def _get_recent_issues(self, ticker: str, market: str, days: int = 7) -> list[dict]:
        """Query the market's issues known now that mention the ticker."""
        now = datetime.now(timezone.utc)
        today = now.astimezone(KST).date()
        with get_db() as db:
            rows = db.execute(f"""
                SELECT i.id, i.title, i.category, i.sentiment, i.confidence,
                       i.affected_tickers_json, i.accuracy_score, i.detection_date
                FROM market_intel_issues i JOIN market_intel_scans s ON s.id = i.scan_id
                WHERE i.detection_date BETWEEN ? AND ?
                  AND julianday(i.created_at) <= julianday(?) AND {_MARKET_SCANS}
                ORDER BY i.detection_date DESC
            """, ((today - timedelta(days=days)).isoformat(), today.isoformat(), now.isoformat(), market)).fetchall()

        # Filter issues that mention this ticker
        result = []
        for row in rows:
            try:
                tickers_data = json.loads(row["affected_tickers_json"] or "[]")
                for t in tickers_data:
                    if t.get("ticker", "") == ticker:
                        result.append({
                            "issue_id": row["id"],
                            "title": row["title"],
                            "category": row["category"],
                            "sentiment": row["sentiment"],
                            # Zero or missing confidence carries no weight.
                            "confidence": row["confidence"] or 0.0,
                            "direction": t.get("direction", "neutral"),
                            "accuracy_score": row["accuracy_score"],
                            "detection_date": row["detection_date"],
                        })
                        break
            except (json.JSONDecodeError, TypeError, AttributeError):
                continue

        return result

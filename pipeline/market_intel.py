"""Market intelligence scanner: LLM + web search for market issue detection."""

import hashlib
import json
import logging
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from pandas import RangeIndex

from llm.client import DEEPSEEK_FLASH, create_llm_client
from llm.prompts import MARKET_INTEL_PROMPT, MARKET_INTEL_US_PROMPT
from llm.selection_experiment import attach_production_scan, capture_packet, utc_now
from llm.selection_experiment_replay import parse_issues
from market_data.fdr_fetcher import FDRFetcher
from market_data.krx_fetcher import KRXFetcher
from pipeline.web_search import WebSearcher
from web.db.connection import get_db

KST = timezone(timedelta(hours=9))
logger = logging.getLogger("money_mani.pipeline.market_intel")

SCAN_TYPE_CONFIG = {
    "pre_market": {
        "label": "장전 브리핑",
        "market": "KRX",
        "queries": [
            "한국 주식시장 오늘 이슈",
            "코스피 코스닥 뉴스",
            "주식 시장 전망 오늘",
            "한국 증시 호재 악재",
        ],
    },
    "midday": {
        "label": "장중 업데이트",
        "market": "KRX",
        "queries": [
            "오늘 주식시장 이슈",
            "코스피 장중 뉴스",
            "주식 급등 급락 종목",
            "증시 속보 오늘",
        ],
    },
    "post_market": {
        "label": "장후 분석",
        "market": "KRX",
        "queries": [
            "오늘 주식시장 마감 분석",
            "코스피 코스닥 마감",
            "기업 공시 실적 발표",
            "외국인 기관 매매 동향",
        ],
    },
    "us_pre_market": {
        "label": "US Pre-Market",
        "market": "US",
        "queries": [
            "US stock market news today",
            "Wall Street pre-market movers",
            "NASDAQ S&P500 futures",
            "US earnings reports today",
        ],
    },
    "us_midday": {
        "label": "US Midday",
        "market": "US",
        "queries": [
            "US stock market midday movers",
            "NASDAQ rally today",
            "S&P500 intraday news",
            "US stock breaking news",
        ],
    },
    "us_post_market": {
        "label": "US After-Hours",
        "market": "US",
        "queries": [
            "US stock market closing summary",
            "Wall Street after hours movers",
            "US earnings after hours",
            "NASDAQ S&P500 closing analysis",
        ],
    },
}


def _krx_listing_codes(listings) -> tuple[set[str], dict[str, set[str]]]:
    """Index the six-digit KRX codes supported by the price tracker, never row positions."""
    codes = set()
    names = defaultdict(set)
    if listings is None or listings.empty:
        return codes, names
    code_fields = ("Code", "Symbol", "종목코드")
    code_col = next((field for field in code_fields if field in listings.columns), None)
    name_col = next((field for field in ("Name", "종목명") if field in listings.columns), None)
    if code_col is None and isinstance(listings.index, RangeIndex):
        return codes, names
    explicit_codes = code_col is not None or listings.index.name in code_fields
    values = listings[code_col] if code_col else listings.index
    labels = listings[name_col] if name_col else [""] * len(listings)
    for value, label in zip(values, labels):
        # A legacy unnamed index is usable only for already formatted code strings.
        if not explicit_codes and (not isinstance(value, str) or len(value) != 6):
            continue
        match = re.fullmatch(r"([0-9]{1,6})(?:\.0)?", str(value).strip())
        if not match:
            continue
        code = match[1].zfill(6)
        if code == "000000":
            continue
        codes.add(code)
        if isinstance(label, str) and label.strip():
            names[label.strip()].add(code)
    return codes, names


class MarketIntelScanner:
    """Scan web for market issues using LLM analysis."""

    def __init__(self):
        self.llm = create_llm_client()
        self.searcher = WebSearcher()
        self.fdr = FDRFetcher()
        self.krx = KRXFetcher(delay=0.5)
        self._krx_listings = None

    def _get_krx_listings(self):
        """Get KRX listings (cached for session)."""
        if self._krx_listings is None:
            try:
                df = self.fdr.get_krx_listings()
                self._krx_listings = df
            except Exception as e:
                logger.error(f"Failed to fetch KRX listings: {e}")
        return self._krx_listings

    def scan(self, scan_type: str = "pre_market") -> dict:
        """Run a market intelligence scan.

        Args:
            scan_type: One of pre_market, midday, post_market.

        Returns:
            Dict with scan_id, issues_count, tickers_count, status.
        """
        now = datetime.now(KST)
        scan_time = now.strftime("%H:%M")
        config = SCAN_TYPE_CONFIG.get(scan_type, SCAN_TYPE_CONFIG["pre_market"])
        label = config["label"]
        market = config.get("market", "KRX")
        logger.info(f"=== Market Intel Scan: {scan_type} ({label}) [market={market}] ===")

        # Step 1: Web search
        search_results = self.searcher.multi_search(config["queries"], max_per_query=5)
        if not search_results:
            logger.warning("No search results returned")
            return self._save_scan(scan_time, scan_type, status="failed",
                                   error="No search results")

        # Step 2: Format search results for LLM
        search_text = self._format_search_results(search_results)

        # Step 3: LLM analysis (market-specific prompt)
        prompt_template = MARKET_INTEL_US_PROMPT if market == "US" else MARKET_INTEL_PROMPT
        prompt = prompt_template.format(
            current_time=now.strftime("%Y-%m-%d %H:%M"),
            scan_type_label=label,
            search_results=search_text,
        )
        messages = [{"role": "user", "content": prompt}]
        production_model = self.llm._resolve_model("lite")
        # Allow room for reasoning without reducing the visible JSON budget.
        max_tokens = 6144 if production_model == DEEPSEEK_FLASH else 4096
        packet_id = None
        try:
            packet_id = capture_packet(
                captured_at=utc_now(), market=market, scan_type=scan_type, articles=search_results,
                messages=messages, temperature=0.2, max_tokens=max_tokens,
                production_model=production_model, detection_date=now.date(),
            )
        except (sqlite3.Error, OSError, TypeError, ValueError):
            logger.warning("Frozen market-intel packet could not be saved", exc_info=True)
        try:
            raw_response = self.llm.chat(
                messages=messages,
                model="lite",
                temperature=0.2,
                max_tokens=max_tokens,
            )
        except Exception as e:
            logger.error(f"LLM call failed: {e}")
            return self._save_scan(scan_time, scan_type, status="failed",
                                   error=str(e), packet_id=packet_id)

        # Step 4: Parse JSON
        issues = self._parse_response(raw_response)
        if issues is None:
            return self._save_scan(scan_time, scan_type, raw_response=raw_response,
                                   status="failed", error="JSON parse error", packet_id=packet_id)

        # Step 5: Validate tickers (KRX only - US tickers don't need KRX validation)
        if market == "KRX":
            issues = self._validate_tickers(issues)

        # Step 6: Fetch detection prices (KRX only for now)
        if market == "KRX":
            issues = self._fetch_detection_prices(issues)

        # Step 7: Save to DB
        result = self._save_scan_with_issues(
            scan_time, scan_type, raw_response, issues, now.strftime("%Y-%m-%d"), packet_id=packet_id,
        )

        # Step 8: Discord alert
        try:
            self._send_discord_alert(issues, scan_time, scan_type, label)
            self._mark_discord_sent(result["scan_id"])
        except Exception as e:
            logger.error(f"Discord alert failed: {e}")

        logger.info(f"Scan complete: {result['issues_count']} issues, "
                     f"{result['tickers_count']} tickers")
        return result

    def _format_search_results(self, results: list[dict]) -> str:
        """Format search results into text for LLM prompt."""
        lines = []
        for i, r in enumerate(results, 1):
            title = r.get("title", "")
            snippet = r.get("snippet", "")
            source = r.get("source", "")
            date = r.get("date", "")
            meta = f" ({source}, {date})" if source else ""
            lines.append(f"{i}. [{title}]{meta}\n   {snippet}")
        return "\n\n".join(lines)

    def _parse_response(self, raw: str) -> list[dict] | None:
        """Check the replay fields and the values used by ticker validation and SQLite."""
        issues = parse_issues(raw)
        if issues is None:
            return None
        for issue in issues:
            if issue.get("sentiment") not in ("positive", "negative", "neutral", "mixed"):
                return None
            if any(not isinstance(issue.get(key, ""), str) for key in ("summary", "source_info")):
                return None
            if any(not isinstance(link.get("name", ""), str) for link in issue["affected_tickers"]):
                return None
        return issues

    def _validate_tickers(self, issues: list[dict]) -> list[dict]:
        """Validate and fix ticker codes against KRX listings."""
        code_set, name_to_codes = _krx_listing_codes(self._get_krx_listings())
        if not code_set:
            logger.warning("No KRX listing codes available, keeping only explicit six-digit symbols")

        for issue in issues:
            tickers = issue.get("affected_tickers", [])
            validated = []
            for t in tickers:
                ticker = str(t.get("ticker", "")).strip()
                name = t.get("name", "").strip()

                if not code_set:
                    if re.fullmatch(r"[0-9]{6}", ticker) and ticker != "000000":
                        validated.append({**t, "ticker": ticker})
                    continue
                if re.fullmatch(r"[0-9]{1,5}", ticker):
                    ticker = ticker.zfill(6)

                exact = name_to_codes.get(name)
                if exact and len(exact) == 1:
                    ticker = next(iter(exact))
                elif ticker not in code_set:
                    matches = {code for n, codes in name_to_codes.items() if name and name in n for code in codes}
                    if len(matches) != 1:
                        logger.warning("Ticker validation failed: %s (%s)", ticker, name)
                        continue
                    ticker = next(iter(matches))
                validated.append({**t, "ticker": ticker})

            issue["affected_tickers"] = validated
        return issues

    def _fetch_detection_prices(self, issues: list[dict]) -> list[dict]:
        """Fetch current prices for all tickers at detection time."""
        all_tickers = set()
        for issue in issues:
            for t in issue.get("affected_tickers", []):
                if t.get("ticker"):
                    all_tickers.add(t["ticker"])

        if not all_tickers:
            return issues

        prices = {}
        today = datetime.now(KST).strftime("%Y%m%d")
        week_ago = (datetime.now(KST) - timedelta(days=7)).strftime("%Y%m%d")
        for ticker in all_tickers:
            try:
                df = self.krx.get_ohlcv(ticker, week_ago, today)
                if not df.empty:
                    prices[ticker] = int(df["Close"].iloc[-1])
            except Exception as e:
                logger.warning(f"Price fetch failed for {ticker}: {e}")

        for issue in issues:
            issue_prices = {}
            for t in issue.get("affected_tickers", []):
                ticker = t.get("ticker", "")
                if ticker in prices:
                    issue_prices[ticker] = prices[ticker]
            issue["price_at_detection"] = issue_prices
        return issues

    def _save_scan(self, scan_time, scan_type, raw_response=None,
                   status="success", error=None, packet_id=None) -> dict:
        """Save scan record only (no issues)."""
        with get_db() as conn:
            cur = conn.execute(
                """INSERT INTO market_intel_scans
                   (scan_time, scan_type, model_used, raw_response,
                    issues_count, tickers_count, status, error_message)
                   VALUES (?, ?, ?, ?, 0, 0, ?, ?)""",
                (scan_time, scan_type, self.llm._resolve_model("lite"),
                 raw_response, status, error),
            )
            scan_id = cur.lastrowid
            self._attach_packet(conn, packet_id, scan_id)
        return {"scan_id": scan_id, "issues_count": 0, "tickers_count": 0,
                "status": status}

    def _save_scan_with_issues(self, scan_time, scan_type, raw_response,
                                issues, detection_date, packet_id=None) -> dict:
        """Save scan + issues to DB."""
        status = "success" if issues else "partial"

        inserted_count = 0
        inserted_tickers = 0

        with get_db() as conn:
            # Insert scan with placeholder counts; update after dedup pass
            cur = conn.execute(
                """INSERT INTO market_intel_scans
                   (scan_time, scan_type, model_used, raw_response,
                    issues_count, tickers_count, status)
                   VALUES (?, ?, ?, ?, 0, 0, ?)""",
                (scan_time, scan_type, self.llm._resolve_model("lite"),
                 raw_response, status),
            )
            scan_id = cur.lastrowid
            self._attach_packet(conn, packet_id, scan_id)

            for issue in issues:
                title = issue.get("title", "")
                category = issue.get("category", "")
                content_hash = self._compute_content_hash(title, category, detection_date)

                existing = conn.execute(
                    "SELECT id, confidence FROM market_intel_issues WHERE content_hash = ?",
                    (content_hash,),
                ).fetchone()

                if existing:
                    existing_id = existing["id"]
                    new_confidence = issue.get("confidence", 0.0)
                    if new_confidence > existing["confidence"]:
                        conn.execute(
                            """UPDATE market_intel_issues
                               SET confidence = ?,
                                   summary = ?,
                                   affected_tickers_json = ?,
                                   price_at_detection_json = ?
                               WHERE id = ?""",
                            (
                                new_confidence,
                                issue.get("summary", ""),
                                json.dumps(issue.get("affected_tickers", []),
                                           ensure_ascii=False),
                                json.dumps(issue.get("price_at_detection", {}),
                                           ensure_ascii=False),
                                existing_id,
                            ),
                        )
                        logger.info(f"Dedup: updated issue #{existing_id} with higher confidence "
                                    f"({existing['confidence']:.2f} -> {new_confidence:.2f}) [{title[:50]}]")
                    else:
                        logger.info(f"Dedup: skipped duplicate issue (hash={content_hash}) [{title[:50]}]")
                    continue

                conn.execute(
                    """INSERT INTO market_intel_issues
                       (scan_id, title, summary, category, sentiment, confidence,
                        source_info, affected_tickers_json, price_at_detection_json,
                        detection_date, content_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        scan_id,
                        title,
                        issue.get("summary", ""),
                        category,
                        issue.get("sentiment", ""),
                        issue.get("confidence", 0.0),
                        issue.get("source_info", ""),
                        json.dumps(issue.get("affected_tickers", []),
                                   ensure_ascii=False),
                        json.dumps(issue.get("price_at_detection", {}),
                                   ensure_ascii=False),
                        detection_date,
                        content_hash,
                    ),
                )
                inserted_count += 1
                inserted_tickers += len(issue.get("affected_tickers", []))

            # Update scan with actual new-issue counts
            conn.execute(
                "UPDATE market_intel_scans SET issues_count = ?, tickers_count = ? WHERE id = ?",
                (inserted_count, inserted_tickers, scan_id),
            )

        return {
            "scan_id": scan_id,
            "issues_count": inserted_count,
            "tickers_count": inserted_tickers,
            "status": status,
        }

    @staticmethod
    def _attach_packet(conn, packet_id, scan_id):
        try:
            attach_production_scan(conn, packet_id, scan_id)
        except sqlite3.Error:
            logger.warning("Frozen packet could not be linked to production scan %s", scan_id, exc_info=True)

    def _send_discord_alert(self, issues, scan_time, scan_type, label):
        """Send market intel alert to Discord."""
        from alerts.discord_webhook import DiscordNotifier
        from alerts.formatter import AlertFormatter

        embed = AlertFormatter.format_market_intel_alert(
            issues, scan_time, scan_type, label
        )
        notifier = DiscordNotifier()
        notifier.send(embed=embed)

    def _compute_content_hash(self, title: str, category: str, detection_date: str) -> str:
        """Compute hash for dedup: same title+category+date = duplicate."""
        normalized = f"{title.strip().lower()}|{category or ''}|{detection_date}"
        return hashlib.sha256(normalized.encode()).hexdigest()[:16]

    def _mark_discord_sent(self, scan_id):
        """Mark scan as discord-sent."""
        with get_db() as conn:
            conn.execute(
                "UPDATE market_intel_scans SET discord_sent = 1 WHERE id = ?",
                (scan_id,),
            )

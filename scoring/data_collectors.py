"""Data collectors for scoring pipeline."""

import logging
import math
from datetime import datetime, timedelta, timezone

from utils.cache import TTLCache

KST = timezone(timedelta(hours=9))

logger = logging.getLogger("money_mani.scoring.data_collectors")

# Module-level TTL caches
_fundamental_cache = TTLCache(ttl=4 * 3600, maxsize=256)
_fundamental_failure_cache = TTLCache(ttl=15 * 60, maxsize=256)
_flow_cache = TTLCache(ttl=4 * 3600, maxsize=256)
_macro_cache = TTLCache(ttl=2 * 3600, maxsize=4)

# Sector cache: refreshed once per day
_sector_cache: dict = {}
_sector_cache_date: str = ""
# Per-ticker yfinance sector cache (fallback when FDR/pykrx is blocked)
_sector_yf_cache: dict = {}

KRX_SECTOR_MAP = {
    "전기전자": "Technology",
    "금융업": "Financial Services",
    "보험": "Financial Services",
    "증권": "Financial Services",
    "은행": "Financial Services",
    "의약품": "Healthcare",
    "서비스업": "Consumer Cyclical",
    "유통업": "Consumer Cyclical",
    "섬유의복": "Consumer Cyclical",
    "운수장비": "Industrials",
    "기계": "Industrials",
    "운수창고업": "Industrials",
    "통신업": "Communication Services",
    "음식료품": "Consumer Defensive",
    "화학": "Basic Materials",
    "철강금속": "Basic Materials",
    "비금속광물": "Basic Materials",
    "종이목재": "Basic Materials",
    "건설업": "Real Estate",
    "전기가스업": "Utilities",
    "의료정밀": "Healthcare",
    "제약": "Healthcare",
}


def _get_sector_map() -> dict:
    """Return KRX sector map, refreshing once per calendar day."""
    global _sector_cache, _sector_cache_date
    today = datetime.now(KST).strftime("%Y-%m-%d")
    if _sector_cache_date == today and _sector_cache:
        return _sector_cache
    try:
        from market_data.fdr_fetcher import FDRFetcher
        from market_data.krx_fetcher import krx_listing_records

        df = krx_listing_records(FDRFetcher().get_krx_listings("KRX-DESC"))
        if "Sector" not in df.columns:
            logger.warning("Sector column not found in KRX listings")
            return {}
        sector_map: dict = {}
        for ticker_code, row in df.iterrows():
            sector_map[str(ticker_code)] = row.get("Sector", "Unknown")
        _sector_cache = sector_map
        _sector_cache_date = today
        logger.info(f"Loaded sector map with {len(sector_map)} tickers")
    except Exception as e:
        logger.warning(f"Failed to load sector map: {e}")
        _sector_cache = {}
        _sector_cache_date = today
    return _sector_cache


def _get_ticker_sector_eng(ticker: str) -> str | None:
    """Get English sector name for a KRX ticker.

    Uses sector map (FDR) first; falls back to yfinance info when map is unavailable.
    Returns None if sector cannot be determined.
    """
    sector_map = _get_sector_map()
    raw_sector = sector_map.get(ticker, "Unknown")
    eng_sector = KRX_SECTOR_MAP.get(raw_sector, None)
    if eng_sector:
        return eng_sector

    # Fallback: yfinance info['sector'] (English sector name, directly usable)
    if ticker in _sector_yf_cache:
        return _sector_yf_cache[ticker]
    try:
        import yfinance as yf
        from market_data.krx_fetcher import resolve_yahoo_symbols

        for symbol in resolve_yahoo_symbols(ticker, yf):
            info = yf.Ticker(symbol).get_info()
            yf_sector = info.get("sector") if isinstance(info, dict) else None
            if yf_sector:
                _sector_yf_cache[ticker] = yf_sector
                logger.debug("yfinance sector for %s (%s): %s", ticker, symbol, yf_sector)
                return yf_sector
        _sector_yf_cache[ticker] = None
        return None
    except Exception as e:
        logger.debug(f"yfinance sector lookup failed for {ticker}: {e}")
        _sector_yf_cache[ticker] = None
        return None


class FundamentalCollector:
    """Fundamental data collection and scoring (0~1)."""

    def __init__(self):
        pass

    @staticmethod
    def _neutral_result(
        status: str,
        reason: str,
        source: str = "none",
        attempts: list[dict] | None = None,
        metrics: tuple[str, ...] = ("per", "pbr", "roe", "div"),
    ) -> dict:
        """Build an explicit neutral result for missing/failed data."""
        return {
            "score": 0.5,
            "details": {
                "per_score": 0.5,
                "pbr_score": 0.5,
                "roe_score": 0.5,
                "div_score": 0.5,
                "source": source,
                "data_status": status,
                "reason": reason,
                "available_metrics": [],
                "missing_metrics": list(metrics),
                "attempts": attempts or [],
            },
        }

    @staticmethod
    def _optional_float(value) -> float | None:
        """Return a finite float, preserving zero as an observed value."""
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    def _load_benchmarks_config(self) -> dict:
        """Load sector_benchmarks section from config/scoring.yaml."""
        try:
            import yaml
            from pathlib import Path
            config_path = Path(__file__).parent.parent / "config" / "scoring.yaml"
            if config_path.exists():
                with open(config_path, encoding="utf-8") as f:
                    full_config = yaml.safe_load(f) or {}
                return full_config.get("sector_benchmarks", {})
        except Exception as e:
            logger.warning(f"Failed to load sector benchmarks config: {e}")
        return {}

    def _get_sector_benchmarks(self, sector: str) -> dict:
        """Get PER/ROE benchmarks for the given sector."""
        if not hasattr(self, '_benchmarks_config'):
            self._benchmarks_config = self._load_benchmarks_config()
        config = self._benchmarks_config
        if not config.get("enabled", False):
            return {"per": 30.0, "roe": 0.30, "pbr": 1.5}
        sectors = config.get("sectors", {})
        defaults = config.get("defaults", {"per": 20.0, "roe": 0.15, "pbr": 1.5})
        return sectors.get(sector, defaults)

    def _load_fundamental_scoring_config(self) -> dict:
        """Load KRX fundamental component weights and missing-value policy."""
        try:
            import yaml
            from pathlib import Path

            config_path = Path(__file__).parent.parent / "config" / "scoring.yaml"
            if config_path.exists():
                with open(config_path, encoding="utf-8") as f:
                    return (yaml.safe_load(f) or {}).get("fundamental_scoring", {})
        except Exception as e:
            logger.warning(f"Failed to load fundamental scoring config: {e}")
        return {}

    def _score_krx_values(self, values: dict, source: str) -> dict:
        """Score whichever KRX metrics are actually available.

        Missing individual metrics stay neutral and are exposed in metadata;
        an entirely empty payload is handled by ``_neutral_result`` instead.
        Dividend values are expected as percentage points (2.0 == 2%).
        """
        per = self._optional_float(values.get("per"))
        pbr = self._optional_float(values.get("pbr"))
        roe = self._optional_float(values.get("roe"))
        div = self._optional_float(values.get("div"))
        observed = {"per": per, "pbr": pbr, "roe": roe, "div": div}
        available = [name for name, value in observed.items() if value is not None]
        missing = [name for name, value in observed.items() if value is None]
        if not available:
            return self._neutral_result(
                "unavailable", "no_usable_metrics", source=source
            )

        supplied_sector = values.get("sector")
        eng_sector = (
            supplied_sector.strip()
            if isinstance(supplied_sector, str)
            and supplied_sector.strip()
            and supplied_sector != "Unknown"
            else None
        )
        if not eng_sector and not values.get("listing_bound"):
            eng_sector = _get_ticker_sector_eng(str(values.get("ticker", "")))
        raw_sector = eng_sector or "Unknown"
        benchmarks = self._get_sector_benchmarks(raw_sector)
        benchmark_per = float(benchmarks.get("per", 20.0))
        benchmark_pbr = float(benchmarks.get("pbr", 1.5))
        benchmark_roe = float(benchmarks.get("roe", 0.15))

        if not hasattr(self, "_fundamental_scoring_config"):
            self._fundamental_scoring_config = self._load_fundamental_scoring_config()
        scoring_cfg = self._fundamental_scoring_config
        missing_score = float(scoring_cfg.get("missing_metric_score", 0.5))
        weights = scoring_cfg.get("components", {})
        component_weights = {
            "per": float(weights.get("per", 0.35)),
            "pbr": float(weights.get("pbr", 0.25)),
            "roe": float(weights.get("roe", 0.25)),
            "div": float(weights.get("dividend", 0.15)),
        }

        per_score = (
            max(0.0, min(1.0, 1.5 - per / benchmark_per))
            if per is not None and per > 0 else
            (0.0 if per is not None else missing_score)
        )
        pbr_score = (
            max(0.0, min(1.0, 1.5 - pbr / benchmark_pbr))
            if pbr is not None and pbr > 0 else
            (0.0 if pbr is not None else missing_score)
        )
        roe_score = (
            min(1.0, max(0.0, roe / benchmark_roe))
            if roe is not None else missing_score
        )
        div_score = (
            min(1.0, max(0.0, div / 5.0))
            if div is not None else missing_score
        )
        component_scores = {
            "per": per_score,
            "pbr": pbr_score,
            "roe": roe_score,
            "div": div_score,
        }
        weight_total = sum(component_weights.values()) or 1.0
        fundamental_score = sum(
            component_scores[name] * weight
            for name, weight in component_weights.items()
        ) / weight_total

        return {
            "score": round(fundamental_score, 4),
            "details": {
                "per_score": round(per_score, 4),
                "pbr_score": round(pbr_score, 4),
                "roe_score": round(roe_score, 4),
                "div_score": round(div_score, 4),
                "per": per,
                "pbr": pbr,
                "roe": roe,
                "div": div,
                "sector": raw_sector,
                "sector_eng": eng_sector,
                "sector_benchmark_per": benchmark_per,
                "sector_benchmark_pbr": benchmark_pbr,
                "sector_benchmark_roe": benchmark_roe,
                "source": source,
                **values.get("provenance", {}),
                "dividend_unit": "percentage_points",
                "roe_unit": "ratio",
                "data_status": "available" if not missing else "partial",
                "available_metrics": available,
                "missing_metrics": missing,
            },
        }

    def score(self, ticker: str, market: str) -> dict:
        """Return fundamental score and details.

        Returns:
            {"score": 0.0~1.0, "details": {"per_score": ..., "pbr_score": ..., "div_score": ...}}
        """
        neutral = self._neutral_result("unavailable", "not_collected")

        cache_key = f"{market}:{ticker}"
        hit, cached = _fundamental_cache.get(cache_key)
        if hit:
            return cached
        hit, cached = _fundamental_failure_cache.get(cache_key)
        if hit:
            return cached

        try:
            if market == "KRX":
                result = self._score_krx(ticker, neutral)
            else:
                result = self._score_us(ticker, neutral)
            status = result.get("details", {}).get("data_status")
            cache = (
                _fundamental_failure_cache
                if status in {"error", "unavailable"}
                else _fundamental_cache
            )
            cache.set(cache_key, result)
            return result
        except Exception as e:
            logger.warning(f"FundamentalCollector.score failed for {ticker}: {e}")
            result = self._neutral_result(
                "error", f"collector_failed:{type(e).__name__}"
            )
            _fundamental_failure_cache.set(cache_key, result)
            return result

    def _score_krx(self, ticker: str, neutral: dict) -> dict:
        from market_data.krx_fetcher import KRXFetcher
        today = datetime.now(KST).strftime("%Y-%m-%d")
        start = (datetime.now(KST) - timedelta(days=5)).strftime("%Y-%m-%d")
        try:
            df = KRXFetcher().get_fundamentals(ticker, start, today)
        except Exception as e:
            logger.warning(f"KRX get_fundamentals failed for {ticker}: {e}")
            df = None
            primary_status = "error"
            primary_reason = f"krx_fetcher_failed:{type(e).__name__}"
        else:
            primary_status = (df.attrs.get("status") if df is not None else None) or "unavailable"
            primary_reason = (df.attrs.get("reason") if df is not None else None) or "no_krx_fundamental_data"

        if df is not None and not df.empty:
            row = df.iloc[-1]
            source = df.attrs.get("source", "pykrx")
            return self._score_krx_values({
                "ticker": ticker,
                "per": row.get("PER"),
                "pbr": row.get("PBR"),
                "roe": row.get("ROE"),
                "div": row.get("DIV"),
                "sector": row.get("sector"),
                "provenance": {
                    key: df.attrs[key] for key in ("symbol", "observed_at", "dividend_basis")
                    if key in df.attrs
                },
            }, source)

        attempts = [{
            "source": "krx_fetcher",
            "status": primary_status,
            "reason": primary_reason,
        }]

        # Fallback: DART-based fundamentals with sector-aware benchmarks.
        dart_status = "unavailable"
        dart_reason = "no_dart_fundamental_data"
        try:
            from scoring.dart_fundamental import DARTFundamentalFetcher

            dart_fetcher = DARTFundamentalFetcher()
            dart_data = dart_fetcher.get_financial_data(ticker)
            dart_status = dart_fetcher.last_status
            dart_reason = dart_fetcher.last_error or dart_reason
            if dart_data:
                dividend_yield = self._optional_float(dart_data.get("div_yield"))
                return self._score_krx_values({
                    "ticker": ticker,
                    "per": dart_data.get("per"),
                    "pbr": dart_data.get("pbr"),
                    "roe": dart_data.get("roe"),
                    "div": dividend_yield * 100 if dividend_yield is not None else None,
                    "provenance": {"primary_attempts": attempts},
                }, "dart")
        except Exception as e:
            dart_status = "error"
            dart_reason = f"dart_fetcher_failed:{type(e).__name__}"
            logger.warning("DART fundamental fallback failed for %s: %s", ticker, type(e).__name__)

        attempts.append({
            "source": "dart",
            "status": dart_status,
            "reason": dart_reason,
        })
        final_status = "error" if any(a["status"] == "error" for a in attempts) else "unavailable"
        return self._neutral_result(
            final_status,
            "all_fundamental_sources_failed" if final_status == "error" else "fundamental_data_unavailable",
            attempts=attempts,
        )

    def _score_us(self, ticker: str, neutral: dict) -> dict:
        from market_data.us_fetcher import USFetcher
        fields = {"per": "PER", "pbr": "PBR", "div": "DIV", "roe": "ROE", "profit_margin": "profit_margin"}
        try:
            data = USFetcher().get_fundamentals(ticker)
        except Exception as e:
            logger.warning("US get_fundamentals failed for %s: %s", ticker, e)
            return self._neutral_result("error", type(e).__name__, "yfinance", metrics=tuple(fields))

        provenance = {
            "source": data.get("source", "yfinance"),
            "symbol": data.get("symbol", ticker),
            "observed_at": data.get("observed_at"),
            "dividend_unit": "percentage_points",
            "roe_unit": "ratio",
        }
        values = {name: self._optional_float(data.get(field)) for name, field in fields.items()}
        return self._score_us_values(values, data, provenance)

    def score_observed(self, market, ticker, metrics, sector, provenance):
        """Score one listing-bound observation without a second provider query or cache lookup."""
        keys = ("per", "pbr", "div", "roe")
        if market == "US":
            keys += ("profit_margin",)
        values = {key: self._optional_float(metrics.get(key)) for key in keys}
        if market == "KRX":
            return self._score_krx_values({
                **values, "ticker": ticker, "sector": sector, "listing_bound": True, "provenance": provenance,
            }, provenance["source"])
        if market != "US":
            raise ValueError("unsupported market")
        return self._score_us_values(values, {"sector": sector}, provenance)

    def _score_us_values(self, values, data, provenance):
        available = [name for name, value in values.items() if value is not None]
        missing = [name for name, value in values.items() if value is None]
        scored_metrics = ("per", "roe", "div", "profit_margin")
        if data.get("status") == "error" or not any(metric in available for metric in scored_metrics):
            result = self._neutral_result(
                "error" if data.get("status") == "error" else "unavailable",
                data.get("reason") or "no_scored_metrics", "yfinance", metrics=tuple(values),
            )
            result["details"].update(
                **values, **provenance, available_metrics=available, missing_metrics=missing, profit_score=0.5,
            )
            return result

        sector = data.get("sector") or "Unknown"
        benchmarks = self._get_sector_benchmarks(sector)
        benchmark_per = benchmarks["per"]
        benchmark_roe = benchmarks["roe"]
        per, roe, div, margin = (values[name] for name in scored_metrics)
        scores = {
            "per_score": min(1.0, max(0.0, 1.5 - per / benchmark_per)) if per is not None and per > 0 else 0.5,
            "roe_score": 0.5 if roe is None else 0.3 if roe <= 0 else min(1.0, roe / benchmark_roe),
            "div_score": 0.5 if div is None else min(1.0, max(0.0, div / 5.0)),
            "profit_score": 0.5 if margin is None else 0.3 if margin <= 0 else min(1.0, margin / 0.20),
        }
        fundamental_score = (
            scores["per_score"] * 0.35 + scores["roe_score"] * 0.30
            + scores["div_score"] * 0.15 + scores["profit_score"] * 0.20
        )
        return {
            "score": round(fundamental_score, 4),
            "details": {
                **{key: round(value, 4) for key, value in scores.items()},
                **values,
                "sector": sector,
                "sector_benchmark_per": benchmark_per,
                "sector_benchmark_roe": benchmark_roe,
                **provenance,
                "data_status": "partial" if missing else "available",
                "available_metrics": available,
                "missing_metrics": missing,
                "scored_metrics": list(scored_metrics),
            },
        }


# Market cap tier normalization for flow amounts (KRW)
_AMOUNT_SCALE = {"large": 1e11, "mid": 1e10, "small": 1e9}


class FlowCollector:
    """Investor flow data collection and scoring (0~1) - KRX only."""

    def __init__(self):
        pass

    def _get_amount_scale(self, ticker: str) -> float | None:
        """Return the KRW market-cap tier scale for a known listing."""
        if not hasattr(self, "_listings"):
            from market_data.fdr_fetcher import FDRFetcher
            from market_data.krx_fetcher import krx_listing_records

            self._listings = krx_listing_records(FDRFetcher().get_krx_listings("KRX"))
        code = str(ticker).strip().zfill(6)
        if code not in self._listings.index:
            return None
        marcap = FundamentalCollector._optional_float(self._listings.loc[code].get("Marcap"))
        if marcap is None or marcap <= 0:
            return None
        if marcap > 10e12:
            return _AMOUNT_SCALE["large"]
        if marcap > 1e12:
            return _AMOUNT_SCALE["mid"]
        return _AMOUNT_SCALE["small"]

    def _load_flow_config(self) -> dict:
        """Load flow_scoring config section."""
        try:
            from utils.config_loader import load_config

            return load_config("scoring.yaml").get("flow_scoring", {})
        except Exception:
            return {}

    @staticmethod
    def _neutral(status: str, reason: str, **metadata) -> dict:
        return {
            "score": 0.5,
            "details": {
                "foreign_streak_score": 0.5, "inst_streak_score": 0.5,
                "data_status": status, "reason": reason, **metadata,
            },
        }

    @staticmethod
    def _buy_streak(series) -> int:
        count = 0
        for value in reversed(series.tolist()):
            if value <= 0:
                break
            count += 1
        return count

    def score(self, ticker: str, market: str) -> dict:
        """Score KRX investor flow in its observed units."""
        if market != "KRX":
            return self._neutral("not_applicable", "krx_only")

        cache_key = f"{market}:{ticker}"
        hit, cached = _flow_cache.get(cache_key)
        if hit:
            return cached

        if not hasattr(self, "_flow_config"):
            self._flow_config = self._load_flow_config()
        flow_cfg = self._flow_config
        try:
            import pandas as pd
            from market_data.krx_fetcher import KRXFetcher

            now = datetime.now(KST)
            today = now.strftime("%Y-%m-%d")
            start = (now - timedelta(days=flow_cfg.get("lookback_days", 14))).strftime("%Y-%m-%d")
            df = KRXFetcher().get_investor_flows(ticker, start, today)
            properties = df.attrs if df is not None else {}
            metadata = {
                "source": properties.get("source"),
                "unit": properties.get("unit"),
                "amount_basis": properties.get("amount_basis"),
            }
            if df is None or df.empty:
                return self._neutral(
                    properties.get("status", "unavailable"), "no_investor_flow_rows",
                    attempts=properties.get("attempts", []), **metadata,
                )

            foreign = next((name for name in ("외국인합계", "외국인") if name in df.columns), None)
            institution = next((name for name in ("기관합계", "기관") if name in df.columns), None)
            if foreign is None or institution is None:
                return self._neutral("unavailable", "missing_foreign_or_institutional_flow", **metadata)
            if metadata["unit"] not in {"shares", "KRW"}:
                return self._neutral("unavailable", "unknown_flow_unit", **metadata)

            recent = df[[foreign, institution]].sort_index().tail(10)
            recent = recent.loc[~recent.index.duplicated(keep=False)].apply(pd.to_numeric, errors="coerce")
            available = recent.notna().all(axis=1) & ~recent.isin([math.inf, -math.inf]).any(axis=1)
            if recent.empty or not available.all():
                return self._neutral("unavailable", "invalid_investor_flow_rows", **metadata)

            foreign_streak = self._buy_streak(recent[foreign])
            inst_streak = self._buy_streak(recent[institution])
            foreign_streak_score, inst_streak_score = foreign_streak / 10.0, inst_streak / 10.0
            streak_score = (foreign_streak_score + inst_streak_score) / 2
            details = {
                **metadata, "data_status": "available", "mode": "streak_only",
                "foreign_streak_score": round(foreign_streak_score, 4),
                "inst_streak_score": round(inst_streak_score, 4),
                "foreign_consecutive_buy_days": foreign_streak,
                "inst_consecutive_buy_days": inst_streak,
                "foreign_streak": foreign_streak,
                "inst_streak": inst_streak,
                "total_days": len(recent),
                "last_session": str(recent.index[-1])[:10],
            }
            if not flow_cfg.get("enabled", False):
                result = {"score": round(streak_score, 4), "details": details}
                _flow_cache.set(cache_key, result)
                return result

            is_krw = metadata["unit"] == "KRW"
            foreign_net, institution_net = map(float, recent.sum())
            amount_score = 0.5
            scale = None
            if is_krw:
                try:
                    scale = self._get_amount_scale(ticker)
                except Exception as error:
                    logger.warning("Flow market cap unavailable for %s: %s", ticker, error)
                if scale is not None:
                    # This form of the logistic remains finite for extreme net values.
                    amount_score = (
                        0.5 + 0.25 * (math.tanh(foreign_net / (2 * scale)) + math.tanh(institution_net / (2 * scale)))
                    )

            positive = recent > 0
            foreign_positive, inst_positive = map(int, positive.sum())
            dual_buy = int(positive.all(axis=1).sum())
            ratio_score = (foreign_positive + inst_positive) / (2 * len(recent))
            synergy_score = dual_buy / len(recent)
            components = flow_cfg.get("components", {})
            flow_score = (
                streak_score * components.get("streak", 0.20)
                + amount_score * components.get("amount", 0.35)
                + ratio_score * components.get("ratio", 0.25)
                + synergy_score * components.get("synergy", 0.20)
            )
            details.update(
                mode="enhanced", data_status="available" if scale is not None else "partial",
                amount_status="available" if scale is not None else "unavailable",
                amount_reason=None if scale is not None else "missing_market_cap" if is_krw else "share_quantity_only",
                amount_scale_krw=scale,
                streak_score=round(streak_score, 4), amount_score=round(amount_score, 4),
                ratio_score=round(ratio_score, 4), synergy_score=round(synergy_score, 4),
                foreign_net_amount=foreign_net if is_krw else None,
                inst_net_amount=institution_net if is_krw else None,
                foreign_net_shares=foreign_net if not is_krw else None,
                inst_net_shares=institution_net if not is_krw else None,
                foreign_positive_days=foreign_positive, inst_positive_days=inst_positive, synergy_days=dual_buy,
            )
            result = {"score": round(flow_score, 4), "details": details}
            _flow_cache.set(cache_key, result)
            return result
        except Exception as e:
            logger.warning("FlowCollector scoring failed for %s: %s", ticker, e)
            return self._neutral("error", type(e).__name__)


class MacroCollector:
    """Macro environment score based on VIX."""

    def __init__(self):
        self._config = self._load_config()

    def _load_config(self) -> dict:
        """Load macro section from config/scoring.yaml."""
        try:
            import yaml
            from pathlib import Path
            config_path = Path(__file__).parent.parent / "config" / "scoring.yaml"
            if config_path.exists():
                with open(config_path, encoding="utf-8") as f:
                    return (yaml.safe_load(f) or {}).get("macro", {})
        except Exception:
            pass
        return {}

    def _get_vix_result(self) -> dict:
        """Fetch VIX and compute VIX-based score. Extracted from score()."""
        try:
            from market_data.us_fetcher import USFetcher

            vix = FundamentalCollector._optional_float(USFetcher().get_vix(raise_errors=True))
        except Exception as exc:
            return {"score": 0.5, "details": {"source": "yfinance", "data_status": "error", "reason": type(exc).__name__}}

        if vix is None or vix <= 0:
            return {"score": 0.5, "details": {"source": "yfinance", "data_status": "unavailable", "reason": "vix_unavailable"}}

        return self.score_vix(vix, "yfinance")

    def score_vix(self, vix: float, source: str) -> dict:
        """Apply the same regime mapping to a dated, verified closing value."""
        # Piecewise-linear interpolation (preferred) or step function fallback
        anchors = self._config.get("vix_anchors")
        if anchors:
            vix_score = self._piecewise_linear(vix, anchors)
            if vix < 20:
                regime = "calm"
            elif vix > 30:
                regime = "fear"
            else:
                regime = "normal"
        else:
            thresholds = self._config.get("vix_thresholds", {"low": 20, "high": 30})
            scores_cfg = self._config.get("scores", {"low": 0.7, "medium": 0.5, "high": 0.2})
            if vix < thresholds["low"]:
                vix_score, regime = scores_cfg["low"], "calm"
            elif vix > thresholds["high"]:
                vix_score, regime = scores_cfg["high"], "fear"
            else:
                vix_score, regime = scores_cfg["medium"], "normal"

        return {
            "score": round(vix_score, 4),
            "details": {
                "source": source, "data_status": "available", "vix": round(vix, 2), "regime": regime,
                "observed_at": datetime.now(timezone.utc).isoformat(),
            },
        }

    def score(self, market: str = "KRX") -> dict:
        """Return VIX and the reason community sentiment has no score weight."""
        if not self._config.get("enabled", False):
            return {"score": 0.5, "details": {"data_status": "not_applicable", "reason": "macro_disabled"}}

        today = datetime.now(KST).strftime("%Y-%m-%d")
        cache_key = f"{market}:{today}"
        hit, cached = _macro_cache.get(cache_key)
        if hit:
            return cached

        vix = self._get_vix_result()
        community_reason = "disabled"
        if market == "KRX" and self._config.get("community_sentiment", {}).get("enabled", False):
            # Crawl timestamps do not establish when the collected posts were published.
            community_reason = "publication_timestamps_unverified"
        result = {
            "score": vix["score"],
            "details": {
                **vix["details"], "vix_score": vix["score"], "market": market,
                "community_score": None, "community": None, "community_status": community_reason,
            },
        }
        if vix["details"].get("data_status") == "available":
            _macro_cache.set(cache_key, result)
        return result

    def _piecewise_linear(self, vix: float, anchors: list[list]) -> float:
        """Piecewise-linear interpolation: VIX → score."""
        if vix <= anchors[0][0]:
            return anchors[0][1]
        if vix >= anchors[-1][0]:
            return anchors[-1][1]
        for i in range(len(anchors) - 1):
            x0, y0 = anchors[i]
            x1, y1 = anchors[i + 1]
            if x0 <= vix <= x1:
                ratio = (vix - x0) / (x1 - x0)
                return y0 + ratio * (y1 - y0)
        return 0.5

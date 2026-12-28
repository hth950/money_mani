"""Freeze dated inputs independently of news and research outcomes."""
from __future__ import annotations

import csv
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import zlib

import pandas as pd

from llm.client import openrouter_model
from market_data import swing_indicators, swing_ranks, swing_security, swing_universe, swing_us_turnover, swing_valuation
from market_data.calendar import completed_sessions, session_times
from market_data.swing_master import US_ISSUER_STARTS, get
from market_data.swing_prices import KRX_CLOSE_BASIS, US_CLOSE_BASIS
from market_data.selection_shadow_sources import ShadowSources
from pipeline import swing_exposure, swing_news
from pipeline.swing_controls import paused
from scoring.data_collectors import FundamentalCollector, MacroCollector
from scoring.entry_risk_scorer import load_entry_risk_config
from scoring.swing_comparator import LegacyComparator, legacy_catalog
from scoring.swing_ranking import ADDITIONAL_WEIGHT, CONSENSUS_THRESHOLD, PICKS
from utils.config_loader import load_config
from web.db.connection import get_db
from web.services import swing_store as store
from web.services.swing_labels import COST_PCT, HORIZONS, VERSION

log = logging.getLogger(__name__)
RULES = "relative20-v1"
COLUMNS = ("Open", "High", "Low", "Close", "Volume")


def utc_now():
    return datetime.now(timezone.utc)


def watchlist(market):
    key = {"KRX": "targets", "US": "us_targets"}[market]
    cfg = load_config()["pipeline"][key]
    return list(dict.fromkeys(str(t).strip().upper() for t in cfg["custom_tickers"]))


def prompt_digest(market):
    """Bind the market, ticker format and model instructions (without the changing articles)."""
    return hashlib.sha256(store.dumps(swing_news._messages(market, [])).encode()).hexdigest()


def policy(market):
    """Bind the decision rules, issuer prompt and model to a prospective cohort."""
    catalog = None
    try:
        catalog = legacy_catalog(market)
        comparator = LegacyComparator(market, catalog=catalog)
    except Exception:
        log.exception("Comparator E unavailable")
        comparator = None
    version, spec = _policy_spec(market, catalog)
    return version, spec, comparator


def configured_version(market):
    """Read local rule identities without loading a portfolio, scoring or calling any supplier."""
    return _policy_spec(market, legacy_catalog(market))[0]


def _policy_spec(market, catalog):
    cfg = load_config()["llm"]
    spec = {
        "rules": RULES, "picks": PICKS, "adjustment": ADDITIONAL_WEIGHT,
        "consensus_threshold": CONSENSUS_THRESHOLD, "market": market,
        "comparator": catalog[-1] if catalog else None,
        "portfolio_risk": swing_exposure.VERSION, "risk": load_entry_risk_config(),
        "indicator_history": swing_indicators.VERSION,
        "price_coverage": "weekly_and_daily_v1",
        "security_type": swing_security.VERSION if market == "US" else "kis_master",
        "provider": cfg.get("provider", "openrouter"),
        "model": openrouter_model(cfg, "lite"),
        "news": swing_news.VERSION, "valuation": swing_valuation.VERSION,
        "prompt": prompt_digest(market),
        "watchlist": watchlist(market), "label": VERSION, "horizons": list(HORIZONS),
        "cost_pct": COST_PCT[market],
        "macro": {k: value for k, value in load_config("scoring.yaml").get("macro", {}).items()
                  if k in {"enabled", "vix_anchors", "vix_thresholds", "scores"}},
    }
    spec["news_max_tokens"] = swing_news.completion_limit(spec["model"])
    if market == "KRX":
        spec["turnover"] = "dated_krx_or_verified_kis_reported_krw_v2"
        spec["regular_close"] = KRX_CLOSE_BASIS
        spec["krx_multiples"] = swing_valuation.KRX_MULTIPLES
    if market == "US":
        spec["price_coverage"] = "two_venues_weekly_min90_v2"
        spec["regular_close"] = US_CLOSE_BASIS
        spec["issuer_starts"] = hashlib.sha256(store.dumps(US_ISSUER_STARTS).encode()).hexdigest()
        spec["turnover"] = {
            "source": "dated_usd_stable_or_regular_naver_v1",
            "half_day_common_sample": swing_ranks.HALF_DAY_SAMPLE_SIZE,
            "half_day_volume_gap": swing_ranks.HALF_DAY_VOLUME_GAP,
            "half_day_close_usd": swing_ranks.HALF_DAY_CLOSE_GAP,
        }
    version = RULES + "-" + hashlib.sha256(store.dumps(spec).encode()).hexdigest()[:16]
    return version, spec


def clocks(market, session):
    times = session_times(market, session)
    if not times:
        raise ValueError("No such trading session")
    return times[0] - timedelta(minutes=15), times[0], times[1]


def plain(obj):
    """No Python deserialization, non-finite JSON, or implicit timezone inference."""
    if isinstance(obj, dict):
        return {str(k): plain(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [plain(v) for v in obj]
    if isinstance(obj, datetime):
        return store.iso(obj)
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if hasattr(obj, "item"):
        return plain(obj.item())
    return obj


def encode_bars(frame):
    bars = frame.tail(265)
    payload = {"days": bars.index.strftime("%Y-%m-%d").tolist(),
               "data": plain(bars[list(COLUMNS)].to_numpy(dtype=float).tolist()),
               "actions": swing_indicators.action_evidence(bars)}
    if (frame.attrs.get("source") == "kis_daily_raw" and frame.attrs.get("reported_close") is not None
            and frame.attrs.get("last_close_source") == "naver_krx_regular" and not frame.attrs.get("last_close_error")):
        payload["krx_closes"] = plain({key: frame.attrs.get(key) for key in (
            "evidence_id", "krx_close_basis", "last_close_session", "reported_close", "later_close")})
    return payload


def decode_bars(payload):
    return pd.DataFrame(payload["data"], index=pd.DatetimeIndex(payload["days"]),
                        columns=COLUMNS, dtype=float)


def save_preparation(market, session, version, payload, observed_at, cutoff, *, revision=None):
    if observed_at > cutoff:
        return False
    if revision:
        if market != "US" or revision["observed_at"] > store.iso(observed_at):
            raise ValueError("late_confirmation")
        payload.update(weekly_observed_at=store.iso(observed_at), observed_at=store.iso(observed_at))
    data = zlib.compress(store.dumps(plain(payload)).encode())
    with get_db() as db:
        store.ensure_schema(db)
        if revision:
            db.execute("BEGIN IMMEDIATE")
            swing_us_turnover.persist(db, session, revision, observed_at)
        inserted = db.execute("""INSERT OR IGNORE INTO swing_preparations
            (market,session_date,version,observed_at,state,payload) VALUES (?,?,?,?,?,?)""",
                   (market, session, version, store.iso(observed_at), payload["status"], data))
        if revision and not inserted.rowcount:
            raise ValueError("duplicate_confirmation")
    return True


def read_preparation(db, market, session, version, cutoff):
    row = db.execute("""SELECT payload,observed_at FROM swing_preparations
        WHERE market=? AND session_date=? AND version=? AND observed_at<=?
        ORDER BY observed_at DESC LIMIT 1""",
                     (market, session, version, store.iso(cutoff))).fetchone()
    if not row:
        return {}
    payload = json.loads(zlib.decompress(row[0]))
    return {**payload, "received_at": row[1]}


def observe(fn, source, clock):
    """An unavailable optional series is never a zero reading."""
    started = clock()
    try:
        value = fn()
        if hasattr(value, "details"):
            value = asdict(value)
        elif "score" in value:
            details = value.get("details", {})
            status = details.get("data_status", "missing")
            value = {**value, "status": status}
            if status not in ("available", "partial"):
                value["score"] = None
        result = plain(value)
        store.dumps(result)
    except Exception as exc:
        log.warning("Input %s failed (%s)", source, type(exc).__name__)
        result = {"status": "error", "reason": type(exc).__name__}
    return {**result, "provider": source, "requested_at": store.iso(started),
            "observed_at": store.iso(clock())}


def disclosure(sources, market, ticker, clock, *, issuer_id=None):
    name = "dart" if market == "KRX" else "sec"
    result = observe(lambda: getattr(sources, name)(ticker, clock()), name, clock)
    if market == "US" and result.get("status") in ("available", "partial"):
        cik = str(result.get("details", {}).get("cik") or "")
        if not cik.isdigit() or not issuer_id or cik.lstrip("0") != str(issuer_id).lstrip("0"):
            result.update(status="invalid", details={"reason": "sec_issuer_mismatch"})
    return result


def dated_vix(clock):
    """Use only the last completed US exchange day, including on KRX mornings."""
    collector = MacroCollector()
    if not collector._config.get("enabled", False):
        return {"status": "not_applicable", "reason": "macro_disabled"}
    day = completed_sessions("US", clock(), 1)[0]
    key = datetime.fromisoformat(day).strftime("%m/%d/%Y")
    response = get("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv")
    rows = [row for row in csv.DictReader(response.text.splitlines()) if row.get("DATE") == key]
    if len(rows) != 1:
        return {"status": "missing", "reason": "vix_session_missing", "session": day}
    opening, high, low, closing = (float(rows[0][k]) for k in ("OPEN", "HIGH", "LOW", "CLOSE"))
    if (not all(math.isfinite(p) and p > 0 for p in (opening, high, low, closing))
            or not low <= min(opening, closing) <= max(opening, closing) <= high):
        return {"status": "invalid", "reason": "vix_invalid_ohlc", "session": day}
    result = collector.score_vix(closing, "cboe_daily")
    result["details"].update(session=day, unit="index_points", time_precision="exchange_session",
                             community_status="excluded")
    return result


def _enrich(data, rows, sources, save, deadline, clock):
    market = data["market"]
    dates = completed_sessions(market, clock(), 5)
    if market == "KRX":
        # Reuse the price client's bearer token to avoid competing token requests.
        from market_data.swing_prices import _kis
        sources.kis = _kis()
        for member in rows:
            if clock() >= deadline:
                break
            ticker = member["ticker"]
            member["flow_input"] = observe(lambda: sources.kis_flow(ticker, dates), "kis", clock)
            if member["flow_input"]["status"] != "available" and clock() < deadline:
                # Quantity-derived estimates remain diagnostics, never arm C.
                member["flow_estimate"] = observe(lambda: sources.naver_flow(ticker, dates), "naver", clock)
        save()
    for member in rows:
        if clock() >= deadline or paused("filings"):
            break
        member["filings"] = disclosure(sources, market, member["ticker"], clock,
                                        issuer_id=member.get("issuer_id"))
        from pipeline.swing_disclosures import record
        record(market, member["ticker"], member["instrument_id"], member["filings"])
    save()
    if clock() >= deadline:
        return
    data["macro"] = observe(lambda: dated_vix(clock), "cboe_daily", clock)
    fundamentals = FundamentalCollector()
    for i, member in enumerate(rows):
        if clock() >= deadline:
            break
        ticker = member["ticker"]
        member["fundamental"] = observe(
            lambda: swing_valuation.snapshot(fundamentals, market, member, data["prices"][ticker], clock),
            "fundamentals", clock)
        if (i + 1) % 10 == 0:
            save()
    save()
    if clock() < deadline:
        try:
            swing_exposure.supplement(data, clock, deadline)
            if data.get("holding_sectors"):
                save()
        except Exception:
            log.exception("Holding sector supplement unavailable for %s", market)
    # The independent annual comparison is diagnostic only. Collect it last to
    # preserve the full cross section of time-sensitive observations.
    for i, member in enumerate(rows):
        if clock() >= deadline or paused("filings"):
            break
        fund = member.get("fundamental", {})
        ticker = member["ticker"]
        filings = member.get("filings", {})
        if filings.get("status") in ("available", "partial") and clock() < deadline:
            metric = "roe" if market == "KRX" else "profit_margin"
            incumbent = {"metric": metric, "value": fund.get("details", {}).get(metric)}
            provider = filings["provider"]
            member["as_filed"] = observe(
                lambda: sources.compare_financial(
                    provider, ticker, clock(), incumbent,
                    annual_reference=lambda filing: swing_valuation.annual_reference(market, fund, filing, clock),
                ), provider, clock)
        if (i + 1) % 10 == 0:
            save()
    save()
    # New experiments have their own version. Keep ordinary price, news,
    # portfolio and annual checkpoints intact even on optional source failures.
    _study(data, rows, sources, save, deadline, clock)


def _study(data, rows, sources, save, deadline, clock):
    if not _needs_price_recheck(data) and clock() < deadline and not paused("supplement"):
        try:
            from pipeline import swing_study
            swing_study.collect(data, rows, sources, save, deadline, clock)
        except Exception as exc:
            log.warning("Supplemental study incomplete for %s (%s)", data["market"], type(exc).__name__)


def _us_rank_interrupted(data):
    """Revisit transport failures before the first weekly selection, never a rejection."""
    if data.get("status") != "partial" or (data.get("weekly_screen") or {}).get("complete"):
        return False
    sources = data.get("ranking_sources") or {}
    failures = {reason for source in sources.values() if not source.get("source")
                for reason in source.get("rejected", {}).values()}
    return ("provider_http_rejected" not in failures
            and bool(failures & {"provider_5xx", "provider_connection_failed"}))


def _needs_price_recheck(data):
    if data["market"] == "US":
        return not data.get("weekly_confirmation") and _us_rank_interrupted(data)
    batch = data.get("krx_quote_batch") or {}
    return batch.get("provisional") and batch.get("interrupted") and not batch.get("rejected")


def prepare(market, session, *, clock=utc_now, confirm=False):
    cutoff, _, _ = clocks(market, session)
    if not cutoff - timedelta(minutes=45) <= clock() < cutoff:
        return {"status": "missing", "reason": "outside_preparation_window"}
    version, spec, _ = policy(market)
    revision = None
    if confirm:
        if market != "US":
            raise ValueError("unsupported_confirmation")
        with get_db() as db:
            prior = read_preparation(db, market, session, version, clock())
        revision = swing_us_turnover.build(session, prior, clock=clock, deadline=cutoff-timedelta(seconds=60))
        master = prior["master"]
        data = swing_universe.prepare(market, session, spec["watchlist"], now=clock(),
                                      allow_filings=False, revision=revision)
    else:
        master = swing_universe.refresh_master(market)
        data = swing_universe.prepare(market, session, spec["watchlist"], now=clock(),
                                      allow_filings=not paused("filings"))
    bars = data.pop("bars", {})
    data.update(market=market, session_date=session, policy=spec, master=master)
    rows = [m for m in data["members"] if m["eligible"]]
    data["prices"] = {}
    for member in rows:
        ticker = member["ticker"]
        try:
            data["prices"][ticker] = encode_bars(bars[ticker])
        except (KeyError, ValueError, TypeError, AttributeError):
            member.update(eligible=False, reason="price_history_missing")
    rows = [m for m in rows if m["eligible"]]
    enrich = rows
    delta = {}
    if revision:
        if (data["status"] != "available" or not data["weekly_turnover"]["confirmed"]
                or prior.get("master_observed_at") != data.get("master_observed_at")
                or any(m.get("reason") == "price_history_missing" for m in data["members"])):
            raise ValueError("incomplete_confirmation")
        current = {r["ticker"] for r in rows if r["in_weekly_universe"]}
        if current != {r["ticker"] for r in revision["members"]}:
            raise ValueError("incomplete_confirmation")
        initial = set(revision["initial"])
        delta = {"confirmed": len(revision["audit"]["amounts"]), "added": sorted(current - initial),
                 "removed": sorted(initial - current), "original_at": revision["original_at"]}
        data["weekly_confirmation"] = delta
        previous = {m["instrument_id"]: m for m in prior["members"] if m["eligible"]}
        enrich = []
        for member in rows:
            old = previous.get(member["instrument_id"])
            if old and old["ticker"] == member["ticker"] and old["quote_evidence_id"] == member["quote_evidence_id"]:
                member.update({k: old[k] for k in ("fundamental", "filings", "as_filed", "study") if k in old})
            else:
                enrich.append(member)
        data.update({k: prior[k] for k in ("macro", "holding_sectors", "study") if k in prior})

    def save():
        return save_preparation(market, session, version, data, clock(), cutoff)

    # Publish complete prices before slower, optional data. Save checkpoints so
    # timeouts cannot remove valid evidence already collected for this date.
    received = (save_preparation(market, session, version, data, clock(), cutoff, revision=revision)
                if revision else save())
    if not received:
        return {"status": "missing", "reason": "prices_arrived_after_cutoff"}
    if enrich or revision:
        sources = ShadowSources()
        try:
            if enrich:
                _enrich(data, enrich, sources, save, cutoff - timedelta(seconds=30), clock)
            else:
                # The confirmation may follow an interrupted optional batch
                # even when all weekly listings retained their identity.
                _study(data, rows, sources, save, cutoff - timedelta(seconds=30), clock)
        except Exception:
            log.exception("Supplemental inputs incomplete for %s", market)
        finally:
            sources.close()
    if _needs_price_recheck(data) and clock() + timedelta(minutes=15) < cutoff:
        delta["recheck_prices"] = True
    return {"status": data["status"], "reason": data.get("reason"), "version": version,
            "eligible": len(rows), "members": len(data["members"]), **delta}

"""Single-input counterfactuals against B. This module has no order or decision output."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

from market_data.calendar import KST, completed_sessions
from scoring.swing_ranking import ADDITIONAL_WEIGHT, PICKS, _standardize

VERSION = "observed-sources-v1"
SHARED = ("curve", "tsmc", "exports")
KIS_FLOWS = ("lending", "credit", "short_volume", "program")
PER_MEMBER = {
    "KRX": (*KIS_FLOWS, "dart", "eps", "estimates", "opinions"),
    "US": ("finra", "sec", "eps"),
}
# Individual tests, never combined into a live signal. The signed values
# express a hypothesis only. Missing observations cannot improve a rank.
SIGNS = {"KRX": {"lending": -1, "credit": -1, "short_volume": -1, "program": 1, "eps": 1},
         "US": {"finra": -1, "eps": 1}}


def axes(market):
    return (*SIGNS[market], "curve", "dart" if market == "KRX" else "sec")


def same_listing(block, member, session):
    return (isinstance(block, dict) and block.get("version") == VERSION
            and block.get("session") == session and block.get("instrument") == member["instrument_id"]
            and block.get("symbol") == member["ticker"] and block.get("board") == member.get("board")
            and block.get("issuer") == member.get("issuer_id") and bool(member.get("quote_evidence_id"))
            and block.get("quote") == member["quote_evidence_id"] and isinstance(block.get("records"), dict))


def _finite(x):
    return type(x) in (int, float) and math.isfinite(x)


def _record(raw, key, received, cutoff, last, us_last):
    if not raw:
        return {"status": "missing", "reason": "not_observed"}
    try:
        if not isinstance(raw, dict) or raw.get("status") not in {
                "available", "partial", "error", "missing", "invalid"}:
            raise ValueError
        if raw == {"status": "missing", "reason": "missing_credentials"}:
            return raw
        requested = datetime.fromisoformat(raw["requested_at"])
        observed = datetime.fromisoformat(raw["observed_at"])
        if not cutoff - timedelta(minutes=45) <= requested <= observed <= received <= cutoff:
            raise ValueError
        if raw["status"] not in ("available", "partial"):
            return raw

        details, day = raw.get("details", {}), raw.get("as_of")
        if not isinstance(details, dict):
            raise ValueError
        full = raw["status"] == "available"
        if key in ("curve", "finra", "opinions", *KIS_FLOWS):
            latest = us_last if key in ("curve", "finra") else last
            if date.fromisoformat(day).isoformat() != day or day > latest:
                raise ValueError
            if full and key in ("curve", *KIS_FLOWS) and day != latest:
                raise ValueError
        elif key in ("exports", "tsmc"):
            zone = KST if key == "exports" else ZoneInfo("Asia/Taipei")
            if not date.fromisoformat(day) < date.fromisoformat(details["issued_on"]) <= observed.astimezone(zone).date():
                raise ValueError
        elif key in ("dart", "sec"):
            events = details["events"]
            if (not isinstance(events, list) or details["event_count"] != len(events)
                    or len({event["id"] for event in events}) != len(events)):
                raise ValueError
            for event in events:
                if key == "sec":
                    if not requested - timedelta(days=7) <= datetime.fromisoformat(event["accepted_at"]) <= observed:
                        raise ValueError
                else:
                    days = (observed.astimezone(KST).date() - date.fromisoformat(event["receipt_date"])).days
                    if not 0 <= days < 7:
                        raise ValueError
                    if "contract" in event:
                        event["contract"] = _record(event["contract"], "contract", received, cutoff, last, us_last)
        if full and key in ("curve", "tsmc", "exports", "finra", "eps", *KIS_FLOWS):
            if not _finite(raw["value"]):
                raise ValueError
    except (KeyError, OverflowError, TypeError, ValueError):
        return {"status": "invalid", "reason": "unverified_observation"}
    return raw


def _event_flag(market, member, record):
    """An event window is a risk test. An ownership report alone gives no direction."""
    if record.get("status") != "available":
        return None
    events = record["details"]["events"]
    if market == "KRX":
        if any(e["stock_code"] != member["ticker"] for e in events):
            return None
        return any(e["classification"] in {
            "new_supply_contract", "supply_contract_termination", "correction", "withdrawal",
            "subsequently_corrected", "preliminary_results",
        } for e in events)
    issuer = str(member["issuer_id"]).lstrip("0")
    if not issuer or issuer != str(record["details"]["cik"]).lstrip("0"):
        return None
    flag = False
    for event in events:
        if event["classification"] == "results_item_2_02":
            flag = True
        if event["form"] == "4/A":
            return None  # No positive or negative inference from an amended record.
        if event["form"] != "4":
            continue
        if (event.get("detail_status") != "verified"
                or str(event.get("issuer_cik")).lstrip("0") != issuer):
            return None
        if event.get("plan_10b5_1") is not True:
            flag |= any(t["classification"] in ("non_derivative_sale", "non_derivative_purchase")
                        for t in event["transactions"])
    return flag


def _exposure(key, record, bars, sessions, member):
    if record.get("status") != "available":
        return None
    if key in ("dart", "sec"):
        return _event_flag("KRX" if key == "dart" else "US", member, record)
    if key == "finra":
        listed = member.get("listed_on")
        details = record["details"]
        if ((listed and listed > record["as_of"]) or record["value"] <= 0
                or details["symbol"] != ("BRKB" if member["ticker"] == "BRK-B" else member["ticker"])
                or details["exchange_code"] != {"NYSE": "A", "NASDAQ": "R"}.get(member["board"])
                or details.get("comparison_status") != "prior_position_matches"
                or details.get("stock_split_flag") or details.get("revision_flag")):
            return None
    if key == "eps":
        details = record["details"]
        suffix = {"KOSPI": ".KS", "KOSDAQ": ".KQ"}.get(member["board"], "")
        if (details["symbol"] != member["ticker"] + suffix or details["period"] != "+1q"
                or details["currency"] != ("KRW" if suffix else "USD")
                or details["methodology"] not in ("normalized", "gaap")):
            return None
    if key not in KIS_FLOWS:
        return record["value"]
    if (record["details"].get("units") != "shares" or bars["days"][-20:] != sessions
            or type(record["value"]) is not int):
        return None
    volume = [row[4] for row in bars["data"][-20:]]
    if len(volume) != 20 or not all(_finite(v) and v > 0 for v in volume):
        return None
    # Five-session sums relative to five-session volume. A change in outstanding
    # shares is expressed in days of typical traded volume, not in currency.
    if key in ("short_volume", "program"):
        denominator = sum(volume[-5:])
        if abs(record["value"]) > denominator or (key == "short_volume" and record["value"] < 0):
            return None
    else:
        denominator = sum(volume) / 20
    return record["value"] / denominator


def _trial(key, pool, ordered, observations, series):
    qualified = [m["instrument_id"] for m in ordered]
    values = {k: v for k, v in observations.items() if v is not None}
    result = {"covered": len(values), "expected": len(pool), "state": "missing"}
    if not pool or len(values) < .9 * len(pool):
        return {**result, "reason": "coverage_below_threshold"}
    if not all(k in values for k in qualified):
        return {**result, "reason": "ranked_evidence_missing"}
    if key == "curve":
        order = [] if series["value"] > 1 else qualified
    elif key in ("dart", "sec"):
        order = [k for k in qualified if not values[k]]
    else:
        prices = _standardize({k: m["ret20"] - m["index_ret20"] for k, m in pool.items()})
        adjustments = _standardize(values)
        scores = {k: prices[k] + ADDITIONAL_WEIGHT * adjustments[k] for k in qualified}
        if not all(_finite(v) for v in scores.values()):
            return result
        order = sorted(qualified, key=lambda k: (-scores[k], -pool[k]["liquidity"], k))
    return {**result, "state": "ready", "order": order,
            "changed": set(order[:PICKS]) != set(qualified[:PICKS])}


def freeze(data, members, ranks, cutoff, *, filings=True):
    """Validate the last eligible checkpoint and freeze experimental orders by stable listing ID."""
    header = data.get("study", {})
    market, session = data["market"], data["session_date"]
    if (header.get("version") != VERSION or header.get("session") != session
            or header.get("market") != market):
        raise ValueError("unverified_study_version")
    received = datetime.fromisoformat(data["received_at"])
    if not cutoff - timedelta(minutes=45) <= received <= cutoff:
        raise ValueError("invalid_study_checkpoint")
    dates = completed_sessions(market, cutoff, 20)
    us_last = completed_sessions("US", cutoff, 1)[0]

    def checked(records, key):
        return _record(records.get(key), key, received, cutoff, dates[-1], us_last)

    shared = {k: checked(header.get("shared", {}), k) for k in SHARED}
    pool = {m["instrument_id"]: m for m in members if m["eligible"]}
    coverage = {k: Counter() for k in PER_MEMBER[market]}
    obs = {k: {} for k in axes(market)}
    for m in members:
        block = m.pop("study", {})
        if not m["eligible"]:
            continue
        identity = m["instrument_id"]
        records = block["records"] if same_listing(block, m, session) else {}
        row = {}
        for key in PER_MEMBER[market]:
            raw = checked(records, key) if filings or key not in ("sec", "dart") else {
                "status": "missing", "reason": "disabled"}
            if key in obs:
                try:
                    exposure = _exposure(key, raw, data["prices"][m["ticker"]], dates, m)
                except (KeyError, IndexError, TypeError, ValueError, OverflowError):
                    raw = {"status": "invalid", "reason": "invalid_exposure"}
                    exposure = None
                if exposure is not None:
                    obs[key][identity] = exposure * SIGNS[market][key] if key in SIGNS[market] else exposure
                    raw = {**raw, "exposure": exposure}
            coverage[key][raw["status"]] += 1
            row[key] = raw
        m["study"] = row
    if market == "US" and obs["finra"]:
        # A newly added listing may expose a later public cycle than the
        # initial batch. Never rank positions drawn from different cycles.
        settlements = {k: pool[k]["study"]["finra"]["as_of"] for k in obs["finra"]}
        latest = max(settlements.values())
        for identity, day in settlements.items():
            if day != latest:
                del obs["finra"][identity]
                pool[identity]["study"]["finra"].pop("exposure")
    curve = shared["curve"]
    if curve["status"] == "available" and curve["value"] > 0:
        obs["curve"] = dict.fromkeys(pool, curve["value"])
    by_ticker = {m["ticker"]: m for m in pool.values()}
    ordered = [by_ticker[r.ticker] for r in sorted(ranks, key=lambda r: r.rank) if r.arm == "B"]
    trials = {k: _trial(k, pool, ordered, values, curve) for k, values in obs.items()}
    return {**header, "shared": shared, "coverage": coverage, "trials": trials,
            "eligible": len(pool), "checkpoint_at": data["received_at"]}

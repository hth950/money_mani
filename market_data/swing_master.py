"""Observed listing history for the swing research universe."""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests

from utils.config_loader import get_env
from web.db import connection
from web.db.connection import get_db

UTC = timezone.utc
BOARDS = {"KRX": ("KOSPI", "KOSDAQ"), "US": ("NASDAQ", "NYSE")}
KIS_FILES = "https://new.real.download.dws.co.kr/common/master/"
NASDAQ_FILES = "https://www.nasdaqtrader.com/dynamic/SymDir/"
KR_TICKER = re.compile(r"[0-9A-Z]{6}")
US_TICKER = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*")

# The first directory snapshot can already contain a successor issuer.
# These observations can only shorten the usable history. They do not
# grant common-stock status, merge issuers or replace a dated directory.
US_ISSUER_STARTS = {
    "NYSE:BEP:2154631": {
        "first_session": "2026-12-24",
        "verified_at": "2026-12-25T02:02:00.000000+00:00",
        "source": "https://bep.brookfield.com/business-overview/faqs",
    },
    "NYSE:GOLD:1591588": {
        "first_session": "2025-12-02",
        "verified_at": "2026-12-25T02:02:00.000000+00:00",
        "source": "https://ir.gold.com/news-events/press-releases/detail/212/"
                  "gold-com-to-begin-trading-on-the-new-york-stock-exchange-under-ticker-symbol-gold",
    },
}


def _issuer_history(record, cutoff):
    key = ":".join(str(record.get(k) or "") for k in ("board", "ticker", "issuer_id"))
    proof = US_ISSUER_STARTS.get(key)
    if not proof or cutoff < proof["verified_at"]:
        return record
    return {**record, "history_proof": dict(proof),
            "history_from": max(record.get("history_from") or "", proof["first_session"])}


def utc_now():
    return datetime.now(UTC)


def stamp(value):
    if value.tzinfo is None:
        raise ValueError("timezone required")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def symbol(market, value):
    ticker = str(value).strip().upper()
    if market == "KRX":
        ticker = re.sub(r"[.](KS|KQ)$", "", ticker)
        return ticker if KR_TICKER.fullmatch(ticker) else ""
    if market == "US":
        ticker = re.sub(r"^([A-Z]+) ([A-Z])$", r"\1-\2", ticker)
        ticker = ticker.replace(".", "-").replace("/", "-")
        return ticker if US_TICKER.fullmatch(ticker) else ""
    return ""


_host_lock = threading.Lock()
_next_request = {}


def get(url, **params):
    host = urlparse(url).hostname
    # Space public requests even when two scheduler jobs overlap.
    with _host_lock:
        delay = max(0.0, _next_request.get(host, 0.0) - time.monotonic())
        _next_request[host] = time.monotonic() + delay + 0.12
    if delay:
        time.sleep(delay)
    response = requests.get(url, timeout=10, **params)
    response.raise_for_status()
    return response


def _master_zip(name):
    response = get(KIS_FILES + name + ".zip")
    modified = response.headers.get("Last-Modified")
    if modified and utc_now() - parsedate_to_datetime(modified) > timedelta(days=10):
        raise ValueError("stale KIS master")
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        (filename,) = archive.namelist()
        if filename.casefold() != name.casefold():
            raise ValueError("unexpected KIS master filename")
        return archive.read(filename).splitlines()


def krx_listings(board, lines):
    # Byte offsets in KIS stocks_info/{kospi,kosdaq}_code_mst specifications.
    # The CP949 name occupies 40 bytes even for mixed Hangul and Latin names.
    is_kospi = board == "KOSPI"
    fields = (29, 60, 105, 158) if is_kospi else (24, 55, 100, 153)
    spac, halt, listed, preferred = fields
    records = []
    for raw in lines:
        detail = raw[61:]
        if len(detail) != (227 if is_kospi else 221):
            raise ValueError("invalid KIS master width")
        ticker = symbol("KRX", raw[:9].decode("ascii"))
        isin = raw[9:21].decode("ascii").strip()
        if not ticker or not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
            continue
        name = raw[21:61].decode("cp949").strip()
        group = detail[:2].decode()
        kind = {
            "ST": "common",
            "FS": "common",
            "EF": "etf",
            "EN": "etn",
            "DR": "depositary_receipt",
            "RT": "reit",
        }.get(group, "other")
        if detail[spac : spac + 1] == b"Y":
            kind = "spac"
        elif kind == "common" and detail[preferred : preferred + 1] != b"0":
            kind = "preferred"
        records.append(
            dict(
                ticker=ticker,
                name=name,
                board=board,
                kind=kind,
                aliases=[name],
                issuer_id=isin,
                instrument_id="KRX:" + isin,
                halted=detail[halt : halt + 1] != b"N",
                source="kis_master",
                listed_on=detail[listed : listed + 8].decode(),
            )
        )
    return records


_NON_COMMON = re.compile(
    r"\b(warrants?|rights?|units?|notes?|bonds?|debentures?|fund|trust certificates?|"
    r"beneficial interest|closed.end|ETN|ETF|preferred|preference|depositary|depository|"
    r"ADS|ADR|SPAC|acquisition|blank.check)\b",
    re.I,
)
_COMMON = re.compile(
    r"\b(common (stock|shares?)|ordinary shares?|capital stock|class [a-z] (stock|shares?))\b", re.I
)
_ISSUER_END = re.compile(
    r"\s+(?:class [a-z](?:[- ]\d+)?\b|common (?:stock|shares?)\b|ordinary shares?\b|capital stock\b)", re.I
)


def us_listings(board, table, sec, kis):
    headers = table.splitlines()
    if not headers or not headers[-1].startswith("File Creation Time:"):
        raise ValueError("incomplete NasdaqTrader file")
    created = headers[-1].partition(":")[2].partition("|")[0].strip()
    source_time = datetime.strptime(created, "%m%d%Y%H:%M").replace(tzinfo=ZoneInfo("America/New_York"))
    if abs(utc_now() - source_time) > timedelta(days=10):
        raise ValueError("stale NasdaqTrader file")
    directory = list(csv.DictReader(headers[:-1], delimiter="|"))
    # Unseparated SPAC units with attached warrants/rights identify the issuer
    # even when its corporate name does not include the word “acquisition”.
    unit_issuers = set()
    for record in directory:
        full = record["Security Name"]
        if re.search(r"\bunits?\b.*\b(warrants?|rights?)\b", full, re.I):
            unit_issuers.add(
                re.split(r" - |\s+units?\b", full, maxsplit=1, flags=re.I)[0].strip(" ,").casefold()
            )
    rows = []
    for row in directory:
        if row["Test Issue"] != "N" or (
            board != "NASDAQ" and row["Exchange"] != {"NYSE": "N", "NYSE_ARCA": "P"}[board]
        ):
            continue
        # ARCA ETFs can already be held. Keep them out of the common stock universe.
        if board == "NYSE_ARCA" and row.get("ETF") != "Y":
            continue
        ticker = symbol("US", row.get("Symbol") or row["ACT Symbol"])
        if not ticker:
            continue
        name = row["Security Name"].strip()
        issuer = _ISSUER_END.split(name.split(" - ")[0], maxsplit=1)[0].strip(" ,")
        metadata = kis.get(ticker, {})
        filing = sec.get(ticker, {})
        labels = sorted(
            {n for n in (issuer, filing.get("name"), metadata.get("en"), metadata.get("ko")) if n}
        )
        kind = "common" if _COMMON.search(name) else "unclassified"
        if row.get("ETF") != "N" or row.get("NextShares") == "Y" or metadata.get("type") == "3":
            kind = "etf"
        elif metadata.get("dr") == "Y" or re.search(r"\b(depositary|depository|ADS|ADR)\b", name, re.I):
            kind = "depositary_receipt"
        elif issuer.casefold() in unit_issuers:
            kind = "spac"
        elif _NON_COMMON.search(name):
            kind = "other"
        rows.append(
            dict(
                ticker=ticker,
                board=board,
                name=issuer,
                aliases=labels,
                kind=kind,
                issuer_id=filing.get("cik"),
                halted=False,
                source="nasdaqtrader",
                listed_on=None,
            )
        )
    return rows


def _us_halts():
    root = ET.fromstring(get("https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts").content)
    published = parsedate_to_datetime(root.findtext("./channel/pubDate"))
    if abs(utc_now() - published) > timedelta(days=5):
        raise ValueError("stale trade halt feed")
    halted = set()
    for r in root.findall("./channel/item"):
        fields = {el.tag.split("}")[-1]: el.text for el in r}
        ticker = symbol("US", fields["IssueSymbol"])
        resumed = fields.get("ResumptionTradeTime")
        if resumed and fields.get("ResumptionDate"):
            wall = fields["ResumptionDate"] + " " + resumed.split(".")[0]
            resumption = datetime.strptime(wall, "%m/%d/%Y %H:%M:%S").replace(
                tzinfo=ZoneInfo("America/New_York")
            )
            if resumption <= utc_now():
                continue
        halted.add(ticker)
    return halted


def _fetch_listings(market):
    if market == "KRX":
        return {b: krx_listings(b, _master_zip(b.lower() + "_code.mst")) for b in BOARDS[market]}, []
    sec, warnings = {}, []
    agent = get_env("SEC_USER_AGENT")
    try:
        if "@" not in agent:
            raise ValueError("missing SEC contact")
        payload = get(
            "https://www.sec.gov/files/company_tickers.json", headers={"User-Agent": agent}
        ).json()
        sec = {
            symbol("US", v["ticker"]): {"cik": str(v["cik_str"]), "name": v["title"]}
            for v in payload.values()
        }
    except (requests.RequestException, ValueError, KeyError):
        warnings.append("sec_issuer_mapping_unavailable")
    try:
        halted = _us_halts()
    except (requests.RequestException, ET.ParseError, ValueError, TypeError, KeyError):
        halted = set()
        warnings.append("nasdaq_current_halts_unavailable")
    records = {}
    for board, code, directory in (("NASDAQ", "nas", "nasdaqlisted"), ("NYSE", "nys", "otherlisted")):
        kis = {}
        try:
            for raw in _master_zip(code + "mst.cod"):
                c = raw.decode("cp949").split("\t")
                if len(c) >= 18 and c[0] == "US":
                    kis[symbol("US", c[4])] = {"ko": c[6], "en": c[7], "type": c[8], "dr": c[17]}
        except (requests.RequestException, ValueError, zipfile.BadZipFile):
            warnings.append(board.lower() + "_kis_metadata_unavailable")
        table = get(NASDAQ_FILES + directory + ".txt").text
        records[board] = us_listings(board, table, sec, kis)
        if board == "NYSE":
            records["NYSE_ARCA"] = us_listings("NYSE_ARCA", table, sec, {})
    for listings in records.values():
        for r in listings:
            r["halted"] = r["ticker"] in halted
    return records, warnings


def ensure_master_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS swing_listing_history (
        market TEXT NOT NULL, ticker TEXT NOT NULL, valid_from TEXT NOT NULL, valid_to TEXT,
        instrument_id TEXT NOT NULL, details TEXT NOT NULL,
        PRIMARY KEY (market, ticker, valid_from))""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS swing_listing_current
        ON swing_listing_history(market,ticker) WHERE valid_to IS NULL""")
    db.execute("""CREATE TABLE IF NOT EXISTS swing_listing_refresh (
        market TEXT NOT NULL, observed_at TEXT NOT NULL, counts TEXT NOT NULL, warnings TEXT NOT NULL,
        PRIMARY KEY(market,observed_at))""")


def _save_master(db, market, boards, warnings, observed):
    """One transaction replaces both complete directories and expires withdrawn symbols."""
    current = {
        row[0]: (row[1], json.loads(row[2]))
        for row in db.execute(
            "SELECT ticker,instrument_id,details FROM swing_listing_history WHERE market=? AND valid_to IS NULL",
            (market,),
        )
    }
    stamp_last = db.execute(
        "SELECT MAX(observed_at) FROM swing_listing_refresh WHERE market=?", (market,)
    ).fetchone()[0]
    if stamp_last and observed <= stamp_last:
        return
    seen = {
        r[0]
        for r in db.execute("SELECT DISTINCT ticker FROM swing_listing_history WHERE market=?", (market,))
    }
    new = {}
    directories = (*BOARDS[market], "NYSE_ARCA") if market == "US" and "NYSE_ARCA" in boards else BOARDS[market]
    for board in directories:
        for row in boards[board]:
            ticker = row["ticker"]
            if ticker in new:
                raise ValueError("ambiguous symbol directory")
            old_id, old = current.get(ticker, (None, {}))
            record = row.copy()
            if market == "US":
                same_issuer = old.get("issuer_id") and old["issuer_id"] == row["issuer_id"]
                same_name = old.get("name", "").casefold() == row["name"].casefold()
                conflicting = old.get("issuer_id") and row.get("issuer_id") and not same_issuer
                if old_id and not conflicting and (same_issuer or same_name):
                    record["instrument_id"] = old_id
                    if old.get("history_from"):
                        record["history_from"] = old["history_from"]
                    record["issuer_id"] = record["issuer_id"] or old.get("issuer_id")
                else:
                    # A fresh observed listing interval can never inherit a retired ticker's ID.
                    record["instrument_id"] = "US:" + uuid4().hex
            if old_id == record["instrument_id"]:
                record["aliases"] = sorted(set(old.get("aliases", [])) | set(record["aliases"]))
            if old_id != record["instrument_id"] and ticker in seen:
                # Bars before an observed reuse cannot safely be assigned to the new issue.
                from web.services.decision_label_service import exchange_schedule

                schedule = exchange_schedule(market)
                pos = schedule["open"].searchsorted(datetime.fromisoformat(observed))
                record["history_from"] = schedule.index[pos].date().isoformat()
            elif old.get("history_from"):
                record["history_from"] = old["history_from"]
            new[ticker] = _issuer_history(record, observed) if market == "US" else record
    expire, insert = [], []
    for ticker in current.keys() | new.keys():
        if ticker in current and current[ticker][1] == new.get(ticker):
            continue
        if ticker in current:
            expire.append((observed, market, ticker))
        if ticker in new:
            r = new[ticker]
            insert.append((market, ticker, observed, r["instrument_id"], json.dumps(r, ensure_ascii=False)))
    db.executemany(
        "UPDATE swing_listing_history SET valid_to=? WHERE market=? AND ticker=? AND valid_to IS NULL",
        expire,
    )
    db.executemany(
        "INSERT INTO swing_listing_history(market,ticker,valid_from,instrument_id,details) VALUES(?,?,?,?,?)",
        insert,
    )
    db.execute(
        "INSERT INTO swing_listing_refresh VALUES(?,?,?,?)",
        (market, observed, json.dumps({k: len(v) for k, v in boards.items()}), json.dumps(warnings)),
    )


def refresh_master(market: str) -> dict:
    if market not in BOARDS:
        raise ValueError("unsupported market")
    try:
        boards, warnings = _fetch_listings(market)
        if any(len(boards.get(b, [])) < 500 for b in BOARDS[market]):
            raise ValueError("incomplete listing directory")
        observed = stamp(utc_now())
        with get_db() as db:
            ensure_master_schema(db)
            db.execute("BEGIN IMMEDIATE")
            _save_master(db, market, boards, warnings, observed)
        return {
            "status": "partial" if warnings else "available",
            "observed_at": observed,
            "counts": {b: len(items) for b, items in boards.items()},
            "warnings": warnings,
        }
    except (requests.RequestException, ValueError, KeyError, zipfile.BadZipFile) as exc:
        return {
            "status": "missing",
            "counts": {},
            "reason": "listing_fetch_" + type(exc).__name__,
            "observed_at": stamp(utc_now()),
        }


def ranking_directory(market, board, opening, now):
    """Use only a directory observed for the ranked session, even after a weekend."""
    from market_data.calendar import EASTERN, KST

    zone, source = {"KRX": (KST, "kis_master"), "US": (EASTERN, "nasdaqtrader")}[market]
    day_end = opening.astimezone(zone).replace(hour=23, minute=59, second=59, microsecond=999999)
    try:
        db = sqlite3.connect(connection.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            ts = db.execute("""SELECT MAX(observed_at) FROM swing_listing_refresh WHERE market=?
                               AND observed_at BETWEEN ? AND ?""",
                            (market, stamp(opening - timedelta(hours=2)), stamp(min(now, day_end)))).fetchone()[0]
            if not ts:
                raise ValueError(f"{market} master unavailable")
            rows = db.execute("""SELECT ticker,details FROM swing_listing_history WHERE market=?
                                 AND valid_from<=? AND (valid_to IS NULL OR valid_to>?)""", (market, ts, ts))
            master = {}
            for ticker, raw in rows:
                item = json.loads(raw)
                if not isinstance(item, dict):
                    raise ValueError(f"ambiguous {market} listing")
                if item.get("board") != board:
                    continue
                if ticker in master or item.get("ticker") != ticker or item.get("source") != source:
                    raise ValueError(f"ambiguous {market} listing")
                master[ticker] = item
            return master, ts
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise ValueError(f"{market} master unavailable") from exc


def resolve_instrument(db, market: str, ticker: str, as_of: datetime) -> dict | None:
    cutoff = stamp(as_of)
    row = db.execute(
        """SELECT details FROM swing_listing_history WHERE market=? AND ticker=?
        AND valid_from<=? AND (valid_to IS NULL OR valid_to>?) ORDER BY valid_from DESC LIMIT 1""",
        (market, symbol(market, ticker), cutoff, cutoff),
    ).fetchone()
    if not row:
        return None
    record = json.loads(row[0])
    suffix = str(ticker).upper().rpartition(".")[2]
    if (
        market == "KRX"
        and suffix in ("KS", "KQ")
        and record["board"] != {"KS": "KOSPI", "KQ": "KOSDAQ"}[suffix]
    ):
        return None
    return _issuer_history(record, cutoff) if market == "US" else record


def continuous_listing(db, market, ticker, instrument_id, board, start, through):
    """Require an unbroken issuer and board from observation to price retrieval.

    The price vendors resolve a ticker today. A delisting, a gap, or a reused
    symbol can invalidate even a query for an older range of continuous bars.
    Non-identity updates in the directory are allowed at an exact boundary.
    """
    first, last = stamp(start), stamp(through)
    if not instrument_id or not board or first > last:
        return False
    cursor = first
    rows = db.execute("""SELECT valid_from,valid_to,instrument_id,details
        FROM swing_listing_history WHERE market=? AND ticker=? AND valid_from<=?
        AND (valid_to IS NULL OR valid_to>?) ORDER BY valid_from""",
        (market, ticker, last, first))
    for since, until, identity, raw in rows:
        record = json.loads(raw)
        if since > cursor or identity != instrument_id or record.get("board") != board:
            return False
        if market == "US":
            floor = _issuer_history(record, last).get("history_from")
            if floor and start.astimezone(ZoneInfo("America/New_York")).date().isoformat() < floor:
                return False
        if until is None or until > last:
            return True
        cursor = until
    return False

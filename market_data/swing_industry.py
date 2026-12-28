"""Publication-dated industry context, observed prospectively and never scored."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from io import BytesIO
import json
import math
import re
import zipfile
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from lxml import etree

from market_data.calendar import KST

TWSE = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
KCS = "https://www.customs.go.kr/kcs/na/ntt/"
BOARD = {"mi": "2891", "bbsId": "1362"}
PERIOD = re.compile(r"(\d{4})년(\d{1,2})월1일[~∼](\d{1,2})월(10|20)일수출입현황\[잠정치\]")


def _download(http, url, params=None):
    with http.get(url, params=params, timeout=(3, 7), allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise ValueError("source_unavailable")
        content = bytearray()
        for chunk in response.iter_content(65536):
            content.extend(chunk)
            if len(content) > 2_000_000:
                raise ValueError("source_oversized")
    return bytes(content)


def _body(http, url, params=None):
    return _download(http, url, params).decode("utf-8-sig")


def _number(text):
    if not isinstance(text, str) or not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", text):
        raise ValueError("amount_format")
    value = int(text.replace(",", ""))
    if not 0 < value < 10**14:
        raise ValueError("amount_range")
    return value


def _roc(text, length):
    """TWSE uses the Republic of China calendar for both dates and fiscal months."""
    if not isinstance(text, str) or len(text) != length or not text.isascii() or not text.isdigit():
        raise ValueError("twse_date")
    return date(1911 + int(text[:3]), int(text[3:5]), int(text[5:]) if length == 7 else 1)


def tsmc(now: datetime, *, http) -> dict:
    if now.utcoffset() is None:
        raise ValueError("timezone_required")
    today = now.astimezone(ZoneInfo("Asia/Taipei")).date()
    rows = json.loads(_body(http, TWSE))
    if not isinstance(rows, list):
        raise ValueError("twse_schema")
    candidates = [row for row in rows if isinstance(row, dict) and row.get("公司代號") == "2330"]
    if len(candidates) != 1 or candidates[0].get("公司名稱") != "台積電":
        raise ValueError("twse_identity")
    row = candidates[0]
    published = _roc(row["出表日期"], 7)
    period = _roc(row["資料年月"], 5)
    end = (period + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    if not end < published <= today:
        raise ValueError("twse_dates")
    if (today-end).days > 50:
        return {"status": "missing", "reason": "twse_stale"}
    current = _number(row["營業收入-當月營收"])
    prior = _number(row["營業收入-去年當月營收"])
    yoy = 100 * (current / prior - 1)
    if not math.isclose(yoy, float(row["營業收入-去年同月增減(%)"]), abs_tol=.01):
        raise ValueError("twse_amount_mismatch")
    return {"status": "available", "as_of": str(end), "value": yoy,
            "details": {"issued_on": str(published), "symbol": "2330", "units": "yoy_pct",
                        "revenue_thousand_twd": current, "prior_thousand_twd": prior}}


def _compact(tag):
    return re.sub(r"\s+", "", tag.get_text())


def _latest(html, today):
    releases = {}
    for a in BeautifulSoup(html, "html.parser").select("table.bbsList a.nttInfoBtn"):
        title = re.sub(r"\s+", "", a.get("title", ""))
        match = PERIOD.fullmatch(title)
        if not match:
            continue
        year, month, check, last = map(int, match.groups())
        if month != check or a.get("data-bbs") != BOARD["bbsId"] or a.get("data-mi") != BOARD["mi"]:
            raise ValueError("kcs_board")
        end = date(year, month, last)
        doc, ref = a.get("data-id", ""), a.get("data-url", "")
        if not re.fullmatch(r"[0-9]{1,12}", doc) or not re.fullmatch(r"[0-9a-f]{32}", ref):
            raise ValueError("kcs_document")
        if end in releases and releases[end][0] != doc:
            raise ValueError("kcs_ambiguous_period")
        releases[end] = (doc, ref, title)
    if not releases or (today-max(releases)).days > 26:
        return None
    end = max(releases)
    if end >= today:
        raise ValueError("kcs_future")
    return end, releases[end]


def _exports(body, end):
    """Bind the two current-period columns explicitly. Never mix in YTD or last month."""
    rows = [[_compact(cell) for cell in row.select("td, th")]
            for table in body.select("table") for row in table.select("tr")]
    year = str(end.year) + "년"
    header = ["구분", str(end.year - 1) + "년", year]
    if rows.count(header) != 1:
        raise ValueError("kcs_year_columns")
    i = rows.index(header)
    cols, amounts = rows[i+1:i+3]
    label = f"당월({end.month}.1.-{end.day}.)"
    if (len(cols) != 5 or cols[0] != label or cols[3] != label or len(amounts) != 6
            or not amounts[0].startswith("수출(") or "단위:백만달러" not in _compact(body)):
        raise ValueError("kcs_month_columns")
    return _number(amounts[4]), _number(amounts[1])


def _product_tables(raw, end, title, current, prior):
    """Validate the HWPX appendix against both published totals and the period title."""
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        sections = [item for item in archive.infolist()
                    if re.fullmatch(r"Contents/section[0-9]+\.xml", item.filename)]
        if len(sections) != 1 or not 0 < sections[0].file_size <= 1_000_000:
            raise ValueError("kcs_sections")
        with archive.open(sections[0]) as f:
            content = f.read(1_000_001)
        if len(content) != sections[0].file_size:
            raise ValueError("kcs_content")
    root = etree.fromstring(content, parser=etree.XMLParser(
        resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False))
    if root.getroottree().docinfo.doctype or root.tag != "{http://www.hancom.co.kr/hwpml/2011/section}sec":
        raise ValueError("kcs_section_format")

    def text(node):
        return re.sub(r"\s+", "", "".join("".join(t.itertext()) for t in node.iter("{*}t"))).replace("∼", "~")

    heading = f"수출({end.month}.1.~{end.day}.)"
    pair = [heading, heading.replace("수출", "수입")]
    unit = "(단위:백만달러,전년동기대비%)"
    if text(root).count(unit + "".join(pair)) != 2:
        raise ValueError("kcs_units")
    tables = []
    for table in root.iter("{*}tbl"):
        rows = [[text(cell) for cell in row.findall("./{*}tc")] for row in table.findall("./{*}tr")]
        if rows:
            tables.append(rows)
    if sum(t[0] == [title.replace("∼", "~")] for t in tables) != 1:
        raise ValueError("kcs_date_mismatch")
    totals = [t for t in tables if t[0] == ["구분", f"{end.year-1}년", f"{end.year}년"]]
    month = f"당월({end.month}.1.-{end.day}.)"
    if (len(totals) != 1 or len(totals[0]) < 3 or len(totals[0][1]) != 5
            or totals[0][1][0] != month or totals[0][1][3] != month):
        raise ValueError("kcs_total_period")
    row = totals[0][2]
    if (len(row) != 6 or not row[0].startswith("수출(")
            or _number(row[1]) != prior or _number(row[4]) != current):
        raise ValueError("kcs_total_mismatch")

    result = {}
    for label, category in (("주요품목", "products"), ("주요국가", "destinations")):
        target = [t for t in tables if t[:2] == [pair, [label, "금액", "증감률"] * 2]]
        if len(target) != 1 or len(target[0]) != 12:
            raise ValueError("kcs_columns")
        seen = set()
        items = []
        for line in target[0][2:]:
            if len(line) != 6:
                raise ValueError("kcs_shape")
            name, amount, rate = line[:3]  # The three right-hand columns are imports.
            if (name in seen or not re.fullmatch(r"[가-힣A-Za-z0-9·()]{1,30}", name)
                    or not re.fullmatch(r"[△-]?[0-9]{1,5}(?:\.[0-9]{1,2})?", rate)):
                raise ValueError("kcs_item")
            seen.add(name)
            yoy = float(rate.replace("△", "-"))
            if yoy < -100:
                raise ValueError("kcs_rate")
            items.append({"name": name, "million_usd": _number(amount), "yoy_pct": yoy})
        if sum(item["million_usd"] for item in items) > current:
            raise ValueError("kcs_amounts")
        result[category] = items
    return result


def _appendix(article, http, can_fetch, end, title, current, prior):
    paths = [a["href"] for a in article.select("a[href]") if ".hwpx" in a.get("title", "").lower()]
    if len(paths) != 1 or not re.fullmatch(r"/common/nttFileDownload\.do\?fileKey=[0-9a-f]{32}", paths[0]):
        return {"status": "missing", "reason": "no_unique_hwpx"}
    if not can_fetch():
        return {"status": "missing", "reason": "deadline"}
    try:
        raw = _download(http, "https://www.customs.go.kr" + paths[0])
        return {"status": "available", **_product_tables(raw, end, title, current, prior)}
    except Exception:
        # A changed or missing appendix cannot erase independently verified totals.
        return {"status": "invalid", "reason": "kcs_appendix_unverified"}


def customs(now: datetime, *, http, can_fetch) -> dict:
    if now.utcoffset() is None:
        raise ValueError("timezone_required")
    today = now.astimezone(KST).date()
    page = _body(http, KCS + "selectNttList.do", {**BOARD, "searchType": "sj", "searchValue": "수출입 현황"})
    release = _latest(page, today)
    if not release or not can_fetch():
        return {"status": "missing", "reason": "kcs_no_recent_release" if not release else "deadline"}
    end, (doc, ref, title) = release
    html = _body(http, KCS + "selectNttInfo.do", {**BOARD, "nttSn": doc, "nttSnUrl": ref})
    article = BeautifulSoup(html, "html.parser").select_one("table.bbsView")
    if article is None or not _compact(article).startswith(title):
        raise ValueError("kcs_mismatched_document")
    issued = [th.find_next_sibling("td") for th in article.select("th") if _compact(th) == "등록일"]
    if len(issued) != 1 or issued[0] is None:
        raise ValueError("kcs_no_issue_date")
    published = datetime.strptime(_compact(issued[0]), "%Y.%m.%d").date()
    if not end < published <= today:
        raise ValueError("kcs_issue_date")
    body = article.select_one("td.conts")
    if body is None:
        raise ValueError("kcs_empty")
    text = _compact(body).replace("’", "'")
    work = re.findall(r"조업일수\[\('(\d\d)\)(\d{1,2}(?:\.5|\.0)?)일,\('(\d\d)\)(\d{1,2}(?:\.5|\.0)?)일\]", text)
    if len(work) != 1 or (int(work[0][0]), int(work[0][2])) != ((end.year-1) % 100, end.year % 100):
        raise ValueError("kcs_working_days")
    before, days = float(work[0][1]), float(work[0][3])
    if not (0 < before <= end.day and 0 < days <= end.day):
        raise ValueError("kcs_days_range")
    current, prior = _exports(body, end)
    details = {"issued_on": str(published), "document_id": doc, "preliminary": True,
               "units": "exports_per_workday_yoy_pct", "exports_million_usd": current,
               "prior_million_usd": prior, "working_days": days, "prior_working_days": before}
    # The agency sometimes reports rounded chip exports in the summary. No implied
    # semiconductor growth rate if the equivalent prior-year figure isn't supplied.
    chip = re.findall(r"반도체\(([0-9,]+)억달러\)수출", text)
    if len(chip) == 1 and (chip_amount := _number(chip[0]) * 100) <= current:
        details["chips_approx_million_usd"] = chip_amount
    details["appendix"] = _appendix(article, http, can_fetch, end, title, current, prior)
    return {"status": "available", "as_of": str(end),
            "value": 100 * ((current / days) / (prior / before) - 1), "details": details}

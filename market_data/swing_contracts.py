"""Structured DART supply contract changes. No inference from free text or related links."""
from __future__ import annotations

from datetime import date
from io import BytesIO
import re
import unicodedata
import zipfile

from lxml import etree

from market_data.swing_filing_events import DART_ERRORS, _read_body, _CollectionIssue

DOCUMENT = "https://opendart.fss.or.kr/api/document.xml"
MAX_DOCUMENTS = 20
MAX_BYTES = 1_048_576
CONTRACT = re.compile(r"(\[기재정정\])?단일판매공급계약체결(?:\(자율공시\))?")


def _compact(text):
    return re.sub(r"[\s·ㆍᆞ・]", "", unicodedata.normalize("NFKC", text))


def relevant(event):
    if event.get("classification") not in ("new_supply_contract", "correction"):
        return False
    match = CONTRACT.fullmatch(_compact(event["title"]))
    return bool(match and bool(match[1]) == (event["classification"] == "correction"))


def _document(data, receipt):
    # Exchange notices are HTML in a file named after the DART receipt.
    # Never extract an archive or follow an embedded link.
    with zipfile.ZipFile(BytesIO(data)) as archive:
        entries = [item for item in archive.infolist() if item.filename == receipt + ".xml"]
        if len(entries) != 1 or not 0 < entries[0].file_size <= MAX_BYTES:
            raise ValueError
        with archive.open(entries[0]) as f:
            content = f.read(MAX_BYTES + 1)
        if len(content) != entries[0].file_size:
            raise ValueError
    html = content.decode("utf-8-sig")
    doc = etree.HTML(html, parser=etree.HTMLParser(no_network=True, huge_tree=False))
    if doc is None:
        raise ValueError
    tables = []
    for table in doc.xpath("//table[not(.//table)]"):
        rows = []
        for row in table.xpath("./tr|./tbody/tr|./thead/tr"):
            cells = [_compact("".join(x.itertext())) for x in row.xpath("./td|./th")]
            if cells:
                rows.append(cells)
        tables.append(rows)
    return tables


def _unique(rows, label, *, size=2):
    return _single([r[1:] for r in rows if r[0] == label and len(r) == size])


def _single(values):
    if len(values) != 1:
        raise ValueError
    return values[0]


def _date(value):
    if value == "-":
        return None
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError
    return value


def _amount(text):
    if text == "-":
        return None
    if not re.fullmatch(r"(?:\d{1,18}|\d{1,3}(?:,\d{3}){1,5})", text, re.ASCII):
        raise ValueError
    result = int(text.replace(",", ""))
    if result <= 0:
        raise ValueError
    return result


def _terms(tables, correction):
    final = _single([rows for rows in tables if any(
        r[:2] == ["2.계약내역", "계약금액(원)"] for r in rows)])
    current = _amount(_unique(final, "2.계약내역", size=3)[1])
    due = _date(_unique(final, "종료일")[0])
    ratio = _unique(final, "매출액대비(%)")[0]
    if ratio != "-" and not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,5})?", ratio):
        raise ValueError
    result = {"amount_krw": current, "end_date": due,
              "reported_sales_pct": float(ratio) if ratio != "-" else None}
    header = ["정정항목", "정정전", "정정후"]
    amendments = [rows for rows in tables if header in rows]
    if not correction:
        if amendments:
            raise ValueError
        return result

    rows = _single(amendments)
    if (rows.count(header) != 1 or not CONTRACT.fullmatch(_unique(rows, "1.정정관련공시서류")[0])):
        raise ValueError
    result["related_filing_date"] = _date(_unique(rows, "2.정정관련공시서류제출일")[0])
    for row in rows[rows.index(header) + 1:]:
        name = row[0]
        if re.fullmatch(r"(?:2\.계약내역-?)?계약금액\(원\)", name):
            key, parse, final_value = "amount_change", _amount, current
        elif re.fullmatch(r"(?:5\.계약기간-?)?종료일", name):
            key, parse, final_value = "end_change", _date, due
        else:
            continue  # A disclosure deferral is not a contract extension.
        if key in result or len(row) != 3:
            raise ValueError
        old, new = map(parse, row[1:])
        if new != final_value:
            raise ValueError
        change = result[key] = {"before": old, "after": new}
        if None in (old, new):
            continue
        if key == "amount_change":
            change.update(delta_krw=new - old, delta_pct=(new - old) / old * 100)
        else:
            change["delta_days"] = (date.fromisoformat(new) - date.fromisoformat(old)).days
    return result


def contract(event, *, http, key, can_fetch):
    receipt = event["id"]
    if not key or not re.fullmatch(r"[0-9]{14}", receipt) or not relevant(event):
        return {"status": "missing", "reason": "contract_reference_unavailable"}
    try:
        data = _read_body(http, DOCUMENT, MAX_BYTES, can_fetch,
                          params={"crtfc_key": key, "rcept_no": receipt})
        if not data.startswith(b"PK"):
            code = re.search(rb"<status>([0-9]{3})</status>", data[:1024])
            if code and code[1].decode() in DART_ERRORS:
                return {"status": "error", "reason": DART_ERRORS[code[1].decode()]}
            raise ValueError
        terms = _terms(_document(data, receipt), event["classification"] == "correction")
        if terms.get("related_filing_date") and terms["related_filing_date"].replace("-", "") > event["receipt_date"]:
            raise ValueError
        return {"status": "available", "details": terms}
    except _CollectionIssue as exc:
        return {"status": "error", "reason": str(exc)}
    except (ValueError, TypeError, RuntimeError, KeyError, OSError, zipfile.BadZipFile, etree.LxmlError):
        return {"status": "invalid", "reason": "unverified_contract_document"}

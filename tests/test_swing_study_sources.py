"""Synthetic vendor fixtures only. Never call a production service from these tests."""
from datetime import datetime
from io import BytesIO
import json
from unittest.mock import Mock
from zipfile import ZipFile

import pandas as pd
import pytest

from market_data import swing_contracts as contracts, swing_estimates as estimates, swing_industry as industry

NOW = datetime.fromisoformat("2026-12-28T08:20:00+09:00")


def test_forward_eps_is_one_vendor_snapshot_and_relative_to_abs_prior():
    member, ticker = estimate_fixture()
    factory = Mock(return_value=ticker)
    x = estimates.earnings_revision(member, ticker_factory=factory)
    assert x["status"] == "available"
    assert x["value"] == pytest.approx(.25)
    assert x["details"]["change_30d"] == pytest.approx(.5)
    assert x["details"]["analysts"] == 4
    factory.assert_called_once_with("MOCK")
    ticker.get_eps_trend.assert_called_once_with()
    ticker.get_earnings_estimate.assert_called_once_with()
    ticker.get_eps_trend.return_value.loc["+1q", "7daysAgo"] = 0
    result = estimates.earnings_revision(member, ticker_factory=factory)
    assert result["status"] == "partial" and "value" not in result


def estimate_fixture():
    member = dict(ticker="MOCK", board="NYSE", instrument_id="ny-1", as_of_session="2026-12-24")
    quote = dict(symbol="MOCK", status="available", financial_currency="USD")
    member["fundamental"] = {"details": dict(instrument_id="ny-1", board="NYSE",
        reference_session="2026-12-24", quote_checks={"yfinance": quote})}
    ticker = Mock()
    shared = dict(methodology="gaap", currency="USD")
    ticker.get_eps_trend.return_value = pd.DataFrame([
        {**shared, "current": -1.5, "7daysAgo": -2., "30daysAgo": -3.}], index=["+1q"])
    ticker.get_earnings_estimate.return_value = pd.DataFrame([
        dict(**shared, avg=-1.5, numberOfAnalysts=4.)], index=["+1q"])
    return member, ticker


@pytest.mark.parametrize("key,value", [
    ("methodology", "normalized"), ("currency", "KRW"), ("avg", -1.7), ("avg", float("nan")),
    ("numberOfAnalysts", 0), ("numberOfAnalysts", 1.1),
])
def test_do_not_join_unverified_earnings_series(key, value):
    member, ticker = estimate_fixture()
    ticker.get_earnings_estimate.return_value.loc["+1q", key] = value
    x = estimates.earnings_revision(member, ticker_factory=lambda _: ticker)
    assert "value" not in x and x["status"] != "available"


def test_krw_eps_requires_matching_board_issuer_and_price_session():
    member, ticker = estimate_fixture()
    member.update(ticker="005930", board="KOSPI")
    fund = member["fundamental"]["details"]
    fund.update(board="KOSPI")
    fund["quote_checks"]["yfinance"].update(symbol="005930.KS", financial_currency="KRW")
    for df in (ticker.get_eps_trend.return_value, ticker.get_earnings_estimate.return_value):
        df.loc["+1q", "currency"] = "KRW"
    factory = Mock(return_value=ticker)
    assert estimates.earnings_revision(member, ticker_factory=factory)["details"]["currency"] == "KRW"
    for change in ({"board": "KOSDAQ"}, {"instrument_id": "new"}, {"as_of_session": "2026-12-22"}):
        assert estimates.earnings_revision({**member, **change}, ticker_factory=factory)["status"] == "missing"
    factory.assert_called_once_with("005930.KS")


def test_changes_use_same_broker_only():
    reports = [{"date": day, "broker": b, "target_krw": v} for day, b, v in (
        ("2026-12-23", "a", 110), ("2026-12-22", "a", 100), ("2026-12-19", "a", 300),
        ("2026-12-21", "c", 5000), ("2026-12-22", "b", 100), ("2026-12-23", "b", 105))]
    item = estimates.target_changes({"details": {"reports": reports}})["details"]
    assert item["broker_pairs"] == 2 and item["median_revision"] == pytest.approx(.075)


def test_no_machine_timezone_inferred_for_economic_releases():
    with pytest.raises(ValueError):
        industry.tsmc(NOW.replace(tzinfo=None), http=None)
    with pytest.raises(ValueError):
        industry.customs(NOW.replace(tzinfo=None), http=None, can_fetch=lambda: True)


def test_twse_publication_and_yoy_crosscheck(monkeypatch):
    row = {"公司代號": "2330", "公司名稱": "台積電", "出表日期": "1151218", "資料年月": "11511",
           "營業收入-當月營收": "1,245", "營業收入-去年當月營收": "1000", "營業收入-去年同月增減(%)": "24.50"}
    rows = [row]
    monkeypatch.setattr(industry, "_body", lambda *_: json.dumps(rows))
    result = industry.tsmc(NOW, http=None)
    assert result["value"] == pytest.approx(24.5) and result["as_of"] == "2026-11-30"
    assert result["details"]["issued_on"] == "2026-12-18"
    assert industry.tsmc(NOW.replace(year=2027), http=None)["status"] == "missing"
    for change in ({"資料年月": "11512"}, {"出表日期": "1151229"}, {"營業收入-當月營收": "1,234"}):
        rows[0] = {**row, **change}
        with pytest.raises(ValueError):
            industry.tsmc(NOW, http=None)
    rows[:] = [row, row]
    with pytest.raises(ValueError, match="identity"):
        industry.tsmc(NOW, http=None)


TITLE = "2026년 12월 1일~12월 20일 수출입현황 [잠정치]"
BOARD = (f'<table class="bbsList"><tr><td><a class="nttInfoBtn" title="{TITLE}" data-bbs="1362" '
         f'data-mi="2891" data-id="123" data-url="{"a" * 32}"></a></td></tr></table>')


def tr(*cells):
    return "<tr>" + "".join("<td>" + s + "</td>" for s in cells) + "</tr>"


CUSTOMS = (f'<table class="bbsView">{tr(TITLE)}<tr><th>등록일</th><td>2026.12.21</td></tr>'
           '<tr><td class="conts">조업일수 [(’25) 14일, (’26) 15일] 단위: 백만 달러 반도체(3억 달러) 수출'
           '<table>' + tr("구분", "2025년", "2026년")
           + tr("당월(12.1.-20.)", "월간", "누적", "당월(12.1.-20.)", "누적")
           + tr("수출(증감률)", "1,400", "7000", "100000", "1,800", "59000")
           + "</table></td></tr></table>")


def test_customs_only_compares_same_period_per_workday(monkeypatch):
    mock = Mock(side_effect=[BOARD, CUSTOMS])
    monkeypatch.setattr(industry, "_body", mock)
    rec = industry.customs(NOW, http=None, can_fetch=lambda: True)
    assert rec["as_of"] == "2026-12-20" and rec["value"] == pytest.approx(20)
    assert rec["details"]["chips_approx_million_usd"] == 300
    assert "chips_yoy" not in rec["details"]
    assert mock.call_count == 2
    for old, new in (("2025년", "2024년"), ("백만 달러", "원"), ("2026.12.21", "2026.12.29"),
                     ("15일", "0일"), ("12.1.-20.", "12.1.-10.")):
        mock.side_effect = [BOARD, CUSTOMS.replace(old, new)]
        with pytest.raises(ValueError):
            industry.customs(NOW, http=None, can_fetch=lambda: True)
    mock.side_effect = [BOARD]
    assert industry.customs(NOW, http=None, can_fetch=lambda: False)["reason"] == "deadline"


RID = "20261222800001"
EVENT = {"id": RID, "title": "[기재정정]단일판매ㆍ공급계약체결",
         "classification": "correction", "receipt_date": "20261222"}
PRE = (tr("1. 정정관련 공시서류", "단일판매ㆍ공급계약 체결")
       + tr("2. 정정관련 공시서류제출일", "2025-01-10") + tr("정정항목", "정정전", "정정후"))
POST = (tr("2. 계약내역", "계약금액(원)", "1,100") + tr("매출액대비(%)", "10.5")
        + tr("종료일", "2027-02-01"))
DIFF = (tr("2. 계약내역 - 계약금액(원)", "1,000", "1,100")
        + tr("5.계약기간-종료일", "2027-01-01", "2027-02-01"))


def archive(diff=DIFF, final=POST, *, file=RID + ".xml", pre=PRE):
    raw = BytesIO()
    with ZipFile(raw, "w") as z:
        z.writestr(file, f"<html><body><table>{pre}{diff}</table><table>{final}</table></body></html>")
    return raw.getvalue()


def contract(monkeypatch, data, event=EVENT):
    monkeypatch.setattr(contracts, "_read_body", lambda *a, **kw: data)
    return contracts.contract(event, key="no-real-key", http=None, can_fetch=lambda: True)


def test_explicit_correction_pair_must_match_the_final_contract(monkeypatch):
    rec = contract(monkeypatch, archive())
    assert rec["status"] == "available"
    assert rec["details"]["amount_change"]["delta_pct"] == 10
    assert rec["details"]["end_change"]["delta_days"] == 31
    assert rec["details"]["related_filing_date"] == "2025-01-10"
    for data in (archive(file="other.xml"), archive(diff=DIFF * 2), archive(final=POST * 2),
                 archive(final=POST.replace("1,100", "1,200")), archive(pre=PRE.replace("2025", "2030")),
                 b"<status>999</status>", b"bad zip"):
        assert contract(monkeypatch, data)["status"] == "invalid"
    assert contract(monkeypatch, b"<status>020</status>") == {"status": "error", "reason": "dart_rate_limited"}


def test_disclosure_extension_and_redacted_date_are_not_a_delivery_change(monkeypatch):
    diff = tr("8.공시유보 관련내용-유보기한", "2025-06-01", "2026-06-01")
    assert "end_change" not in contract(monkeypatch, archive(diff=diff))["details"]
    rec = contract(monkeypatch, archive(diff=tr("종료일", "2027-01-01", "-"),
                                        final=POST.replace("2027-02-01", "-")))
    assert rec["details"]["end_change"] == {"before": "2027-01-01", "after": None}
    event = {**EVENT, "classification": "new_supply_contract", "title": "단일판매ㆍ공급계약체결"}
    assert contract(monkeypatch, archive(pre="", diff=""), event)["details"]["amount_krw"] == 1100
    assert not contracts.relevant({**EVENT, "title": "[기재정정]임원 소유 보고서"})


def appendix(*, year="2025", item="승용차", prior="1,400", unit="백만달러", repeat=False):
    def table(rows):
        tags = ["<tr>" + "".join(f"<tc><t>{c}</t></tc>" for c in row) + "</tr>" for row in rows]
        return "<tbl>" + "".join(tags) + "</tbl>"

    def group(label, names):
        start = f"<t>(단위:{unit},전년동기대비%)</t>"
        cells = [[name, "155", "△1.5", "다른품목", "652", "42.5"] for name in names]
        return start + table([["수출(12.1.~20.)", "수입(12.1.~20.)"], [label, "금액", "증감률"]*2, *cells])

    totals = table([["구분", year+"년", "2026년"],
                    ["당월(12.1.-20.)", "연간누계", "전월", "당월(12.1.-20.)", "연간누계"],
                    ["수출(증감률)", prior, "1234", "8888", "1,800", "9876"]])
    names = [item] + [f"품목{i}" for i in range(1,10)]
    if repeat:
        names[-1] = item
    xml = ('<sec xmlns="http://www.hancom.co.kr/hwpml/2011/section">' + table([[TITLE.replace(" ", "")]])
           + totals + group("주요품목", names) + group("주요국가", [f"국가{i}" for i in range(10)]) + "</sec>")
    raw = BytesIO()
    with ZipFile(raw, "w") as z:
        z.writestr("Contents/section0.xml", xml)
    return raw.getvalue()


def test_hwpx_trade_table_is_bound_to_period_published_totals_and_export_side(monkeypatch):
    path = "/common/nttFileDownload.do?fileKey=" + "a" * 32
    body = CUSTOMS.replace("</table></td>", f'</table><a title="통계.hwpx 다운로드" href="{path}"></a></td>')
    monkeypatch.setattr(industry, "_body", Mock(side_effect=[BOARD, body]*8))
    mock = Mock(return_value=appendix())
    monkeypatch.setattr(industry, "_download", mock)
    result = industry.customs(NOW, http=None, can_fetch=lambda: True)
    groups = result["details"]["appendix"]
    assert groups["products"][0] == {"name": "승용차", "million_usd": 155, "yoy_pct": -1.5}
    assert len(groups["destinations"]) == 10
    mock.assert_called_once_with(None, "https://www.customs.go.kr"+path)
    for data in (appendix(prior="1,430"), appendix(unit="억달러"), appendix(year="2024"),
                 appendix(repeat=True), b"bad_zip", appendix(item="미검증!")):
        mock.return_value = data
        item = industry.customs(NOW, http=None, can_fetch=lambda: True)
        assert item["value"] == pytest.approx(20)
        assert item["details"]["appendix"]["status"] == "invalid"
    fake = Mock()
    monkeypatch.setattr(industry, "_download", fake)
    monkeypatch.setattr(industry, "_body", Mock(side_effect=[BOARD, body.replace(path,"https://example.org/")]))
    assert industry.customs(NOW, http=None, can_fetch=lambda: True)["details"]["appendix"]["status"] == "missing"
    fake.assert_not_called()

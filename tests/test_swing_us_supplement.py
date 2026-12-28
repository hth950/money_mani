"""Offline checks for dated U.S. short interest and volatility observations."""

import json
from datetime import date, datetime, timezone

import pytest
import requests

from market_data import swing_us_supplement as us

NOW = datetime(2026, 12, 28, 14, tzinfo=timezone.utc)
SESSIONS = ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]


class Response:
    def __init__(self, body=b"", *, status=200, headers=None):
        self.body = body
        self.status_code = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def iter_content(self, chunk_size):
        for start in range(0, len(self.body), chunk_size):
            yield self.body[start:start + chunk_size]


class HTTP:
    def __init__(self, *, post=None, gets=None):
        self.post_reply = post
        self.get_replies = gets or {}
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("post", url, kwargs))
        return self.post_reply

    def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        reply = self.get_replies[url]
        if isinstance(reply, requests.RequestException):
            raise reply
        return reply


def finra_row(symbol="AAPL", settlement="2026-12-15", **fields):
    return dict(
        symbolCode=symbol, settlementDate=settlement, accountingYearMonthNumber=int(settlement.replace("-", "")),
        issueName="Apple Inc. Common Stock", marketClassCode="NNM", issuerServicesGroupExchangeCode="R",
        daysToCoverQuantity=4.10, currentShortPositionQuantity=150, previousShortPositionQuantity=164,
        averageDailyVolumeQuantity=36, changePreviousNumber=-14, changePercent=-8.54,
        stockSplitFlag=None, revisionFlag=None,
    ) | fields


def finra_payload(rows, total=None):
    return Response(json.dumps(rows).encode(), headers={
        "record-total": str(len(rows) if total is None else total), "record-offset": "0",
    })


def read_finra(rows, tickers=("AAPL",), now=NOW):
    http = HTTP(post=finra_payload(rows))
    return us.finra(list(tickers), now, http=http, can_fetch=lambda: True)


def cboe_file(index, sessions=SESSIONS, value=None):
    values = {"VIX": 20.0, "VIX9D": 12.0, "VIX3M": 24.0, "VVIX": 100.0}
    value = values[index] if value is None else value
    header = "DATE,VVIX" if index == "VVIX" else "DATE,OPEN,HIGH,LOW,CLOSE"
    lines = [header]
    for session in sessions:
        day = date.fromisoformat(session).strftime("%m/%d/%Y")
        prices = [value] if index == "VVIX" else [value] * 4
        lines.append(",".join(str(item) for item in (day, *prices)))
    return Response(("\n".join(lines) + "\n").encode())


def cboe_http(**overrides):
    return HTTP(gets={
        us.CBOE_URL.format(index=index): overrides.get(index) or cboe_file(index)
        for index in us.CBOE_INDICES
    })


def test_finra_uses_exact_batched_symbols_and_source_quantities():
    apple_prior = finra_row(settlement="2026-11-30", currentShortPositionQuantity=164, changePreviousNumber=0)
    berkshire = finra_row("BRKB", issueName="BERKSHIRE HATHAWAY Class B",
                         marketClassCode="NYSE", issuerServicesGroupExchangeCode="A")
    direct = finra_row("FOO-X")
    http = HTTP(post=finra_payload([finra_row(), direct, berkshire, apple_prior]))
    records = us.finra(["AAPL", "BRK-B", "FOO-X", "NVDA"], NOW, http=http, can_fetch=lambda: True)

    assert len(http.calls) == 1
    method, url, args = http.calls[0]
    assert (method, url) == ("post", us.FINRA_URL)
    assert args["json"]["domainFilters"] == [{"fieldName": "symbolCode", "values": ["AAPL", "BRKB", "FOO-X", "NVDA"]}]
    assert args["json"]["compareFilters"][-1]["fieldValue"] == "2026-12-28"
    assert args["allow_redirects"] is False and args["stream"] is True
    assert args["timeout"] == us.REQUEST_TIMEOUT

    apple = records["AAPL"]
    assert (apple["status"], apple["as_of"], apple["value"]) == ("available", "2026-12-15", 4.1)
    assert apple["details"]["comparison_status"] == "prior_position_matches"
    assert apple["details"]["settlement_age_days"] == 13
    assert apple["details"]["current_short_position"] == 150
    assert apple["details"]["change_shares"] == -14
    assert records["BRK-B"]["details"]["symbol"] == "BRKB"
    assert records["BRK-B"]["status"] == "available"
    assert records["FOO-X"]["status"] == "available"
    assert records["NVDA"]["status"] == "missing"
    assert records["NVDA"]["reason"] == "symbol_not_reported"
    assert "value" not in records["NVDA"]


@pytest.mark.parametrize("issue", ["Berkshire Hathaway Class A", "Berkshire Hathaway Class B Preferred", "Another Class B"])
def test_brkb_requires_class_b_issuer_identity(issue):
    row = finra_row("BRKB", issueName=issue, marketClassCode="NYSE", issuerServicesGroupExchangeCode="A")
    result = read_finra([row, finra_row()], tickers=("BRK-B", "AAPL"))
    assert result["BRK-B"]["reason"] == "brkb_identity_mismatch"
    assert result["AAPL"]["status"] == "available"


def test_split_revision_and_zero_positions_are_preserved():
    previous = finra_row(settlement="2026-11-30")
    split = finra_row(
        currentShortPositionQuantity=0, previousShortPositionQuantity=0, averageDailyVolumeQuantity=0,
        changePreviousNumber=0, changePercent=0, daysToCoverQuantity=0,
        stockSplitFlag="S", revisionFlag="R",
    )
    result = read_finra([split, previous])["AAPL"]
    assert result["status"] == "partial" and result["reason"] == "days_to_cover_unavailable"
    assert "value" not in result
    assert result["details"]["current_short_position"] == 0
    assert result["details"]["change_shares"] == 0
    assert result["details"]["change_percent"] == 0
    assert result["details"]["days_to_cover"] == 0
    assert result["details"]["stock_split_flag"] == "S"
    assert result["details"]["revision_flag"] == "R"
    assert result["details"]["prior_observed_short_position"] == 150
    assert result["details"]["comparison_status"] == "stock_split_in_cycle"


def test_finra_preserves_cycle_before_premarket_publication_and_flags_lagging_symbols():
    preopen = datetime(2026, 12, 24, 14, tzinfo=timezone.utc)
    older = finra_row(settlement="2026-11-30")
    prior = read_finra([older], now=preopen)["AAPL"]
    assert prior["status"] == "available" and prior["as_of"] == "2026-11-30"

    after = read_finra([older, finra_row("NVDA")], tickers=("AAPL", "NVDA"))
    assert after["AAPL"]["reason"] == "stale_settlement" and "value" not in after["AAPL"]
    assert after["NVDA"]["status"] == "available"
    assert prior["status"] == "available"

    stale = read_finra([finra_row(settlement="2026-11-13")])["AAPL"]
    assert stale["reason"] == "stale_settlement" and "value" not in stale


@pytest.mark.parametrize(("rows", "reason"), [
    ([finra_row("UNRELATED")], "unexpected_symbol"),
    ([finra_row(settlement="2026-12-28")], "unexpected_settlement_date"),
    ([finra_row(settlement="2027-01-15")], "unexpected_settlement_date"),
    ([finra_row(), finra_row()], "duplicate_settlement"),
    ([finra_row(daysToCoverQuantity=True)], "invalid_finra_quantity"),
    ([finra_row(currentShortPositionQuantity=151)], "inconsistent_short_position_change"),
])
def test_finra_fails_closed_on_wrong_domain_or_invalid_rows(rows, reason):
    result = read_finra(rows)["AAPL"]
    assert result["status"] == "invalid"
    assert result["reason"] == reason
    assert "value" not in result


def test_finra_distinguishes_truncated_bad_empty_and_malformed_responses():
    truncated = HTTP(post=finra_payload([finra_row()], total=2))
    no_data = HTTP(post=Response(status=204))
    malformed = HTTP(post=Response(headers={"record-total": "0"}))
    for client, status, reason in (
        (truncated, "partial", "truncated_finra_response"),
        (no_data, "missing", "symbol_not_reported"),
        (malformed, "invalid", "invalid_json"),
    ):
        result = us.finra(["AAPL"], NOW, http=client, can_fetch=lambda: True)["AAPL"]
        assert (result["status"], result["reason"]) == (status, reason)
        assert "value" not in result


def test_finra_rechecks_budget_before_second_batch(monkeypatch):
    monkeypatch.setattr(us, "FINRA_BATCH_SIZE", 1)
    http = HTTP(post=finra_payload([finra_row()]))
    budget = iter([True, False])
    result = us.finra(["AAPL", "NVDA"], NOW, http=http, can_fetch=lambda: next(budget))
    assert len(http.calls) == 1
    assert result["AAPL"]["status"] == "available"
    assert result["NVDA"]["reason"] == "collection_window_closed"


def test_cboe_matches_single_session_and_exact_window_with_vvix_schema():
    http = cboe_http(VIX9D=cboe_file("VIX9D", [*SESSIONS, "2026-12-28"]))
    result = us.cboe(SESSIONS, http=http, can_fetch=lambda: True)

    assert (result["status"], result["as_of"], result["value"]) == ("available", "2026-12-24", .5)
    details = result["details"]
    assert details["vix_vix3m"] == pytest.approx(20 / 24)
    assert details["vvix"] == 100
    assert details["window_means"] == pytest.approx({"vix9d_vix3m": .5, "vix_vix3m": 20 / 24, "vvix": 100})
    assert details["aligned_session_count"] == 5
    assert details["sources"]["VIX9D"]["latest_session"] == "2026-12-24"
    assert len(http.calls) == 4
    assert all(method == "get" and "https://cdn-api.cboe.com/" in url and not kwargs["allow_redirects"]
               for method, url, kwargs in http.calls)


def test_cboe_missing_latest_close_never_uses_stale_or_future_close():
    vix3m = cboe_file("VIX3M", [*SESSIONS[:-1], "2026-12-28"])
    result = us.cboe(SESSIONS, http=cboe_http(VIX3M=vix3m), can_fetch=lambda: True)
    assert result["status"] == "partial" and "value" not in result
    assert result["as_of"] == "2026-12-24"
    vix3m = result["details"]["sources"]["VIX3M"]
    assert vix3m["latest_session"] == "2026-12-23"
    assert vix3m["missing_sessions"] == ["2026-12-24"]


def test_cboe_distinguishes_current_closes_from_incomplete_context():
    result = us.cboe(SESSIONS, http=cboe_http(VVIX=cboe_file("VVIX", SESSIONS[1:])), can_fetch=lambda: True)
    assert result["status"] == "partial" and result["value"] == .5
    assert result["reason"] == "incomplete_context"
    assert "window_means" not in result["details"]
    assert result["details"]["aligned_session_count"] == 4


@pytest.mark.parametrize(("resp", "status", "reason"), [
    (cboe_file("VVIX", [*SESSIONS, SESSIONS[-1]]), "invalid", "duplicate_cboe_session"),
    (cboe_file("VVIX", value=float("nan")), "invalid", "invalid_cboe_close"),
    (cboe_file("VVIX", value=0), "invalid", "invalid_cboe_close"),
    (Response(b"DATE,CLOSE\n12/24/2026,100\n"), "invalid", "invalid_cboe_header"),
    (Response(status=307, headers={"Location": "https://example.invalid"}), "error", "http_307"),
    (requests.Timeout(), "error", "Timeout"),
])
def test_cboe_rejects_invalid_latest_series_and_redirects(resp, status, reason):
    result = us.cboe(SESSIONS, http=cboe_http(VVIX=resp), can_fetch=lambda: True)
    assert result["status"] == status and "value" not in result
    assert result["details"]["sources"]["VVIX"]["reason"] == reason


def test_cboe_validates_calendar_input_and_budget_before_each_source():
    http = cboe_http()
    invalid = us.cboe([*SESSIONS, SESSIONS[-1]], http=http, can_fetch=lambda: True)
    assert invalid["reason"] == "invalid_completed_sessions" and not http.calls
    budget = iter([True, True, False, False])
    result = us.cboe(SESSIONS, http=http, can_fetch=lambda: next(budget))
    assert len(http.calls) == 2
    assert result["details"]["sources"]["VIX3M"]["reason"] == "collection_window_closed"
    assert result["status"] == "partial" and "value" not in result

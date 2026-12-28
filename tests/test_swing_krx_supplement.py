"""KIS supplemental observations require dated, usable read-only evidence."""
from datetime import date, timedelta
import json
from unittest.mock import Mock

import pytest

from market_data.swing_krx_supplement import KINDS, fetch

TICKER = "005930"
SESSION = "2026-12-28"
HOLIDAY = date(2026, 12, 25)
DAYS = sorted(
    day.isoformat() for days_ago in range(1, 60)
    if (day := date.fromisoformat(SESSION) - timedelta(days=days_ago)).weekday() < 5 and day != HOLIDAY
)[-30:]
BASE = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": TICKER}
PREFIX = "/uapi/domestic-stock/v1/quotations/"


def compact(day):
    return day.replace("-", "")


@pytest.mark.parametrize("kind,endpoint,tr_id,params,output", [
    ("lending", "daily-loan-trans", "HHPST074500C0", {
        "MRKT_DIV_CLS_CODE": "3", "MKSC_SHRN_ISCD": TICKER,
        "START_DATE": compact(DAYS[0]), "END_DATE": "20261224", "CTS": "",
    }, "output1"),
    ("credit", "daily-credit-balance", "FHPST04760000", {
        **BASE, "FID_COND_SCR_DIV_CODE": "20476", "FID_INPUT_DATE_1": "20261228",
    }, "output"),
    ("short_volume", "daily-short-sale", "FHPST04830000", {
        **BASE, "FID_INPUT_DATE_1": compact(DAYS[0]), "FID_INPUT_DATE_2": "20261228",
    }, "output2"),
    ("program", "program-trade-by-stock-daily", "FHPPG04650201", {
        **BASE, "FID_INPUT_DATE_1": "20261228",
    }, "output"),
    ("estimates", "estimate-perform", "HHKST668300C0", {"SHT_CD": TICKER}, "output1"),
    ("opinions", "invest-opinion", "FHKST663300C0", {
        **BASE, "FID_COND_SCR_DIV_CODE": "16633", "FID_INPUT_DATE_1": compact(DAYS[0]),
        "FID_INPUT_DATE_2": "20261227",
    }, "output"),
])
def test_fetch_makes_one_read_with_the_official_request(kind, endpoint, tr_id, params, output):
    quote = Mock(return_value={"rt_cd": "0", output: []})
    result = fetch(kind, TICKER, DAYS, SESSION, quote=quote)
    quote.assert_called_once_with(PREFIX + endpoint, tr_id, params)
    assert result["status"] == "missing"
    assert result["as_of"] is None
    assert result["details"]["n"] == 0
    assert "value" not in result


def observe(kind, payload):
    quote = Mock(return_value=payload)
    result = fetch(kind, TICKER, DAYS, SESSION, quote=quote)
    assert quote.call_count == 1
    json.dumps(result, allow_nan=False)
    return result


def test_lending_five_session_difference_checks_six_consecutive_balances():
    values = ("1,001", 1005, 1003, 999, 995, "1,000")
    rows = [dict(bsop_date=compact(day), rmnd_stcn=value) for day, value in zip(DAYS[-6:], values)]
    rows = [dict(bsop_date=compact(SESSION), rmnd_stcn="intraday"), *reversed(rows)]
    result = observe("lending", {"output1": rows})
    assert (result["status"], result["as_of"], result["value"]) == ("available", DAYS[-1], -1)
    assert result["details"]["n"] == 6
    assert result["details"]["ignored_session_rows"] == 1
    assert result["details"]["start_shares"] == 1001
    assert result["details"]["end_shares"] == 1000

    rows.pop(2)
    result = observe("lending", {"output1": rows})
    assert result["status"] == "partial"
    assert result["details"]["missing_sessions"] == [DAYS[-2]]
    assert "value" not in result


@pytest.mark.parametrize("kind,output,field,values,expected", [
    ("short_volume", "output2", "ssts_cntg_qty", (0, "2", 0, 5, 1), 8),
    ("program", "output", "whol_smtn_ntby_qty", (5, "-5", 0, "-5", "+5"), 0),
])
def test_sum_uses_five_completed_sessions_and_can_return_zero(kind, output, field, values, expected):
    rows = [{"stck_bsop_date": compact(day), field: value} for day, value in zip(DAYS[-5:], values)]
    rows = [*rows[2:], *rows[:2], {"stck_bsop_date": compact(SESSION), field: 1000}]
    result = observe(kind, {output: rows})
    assert (result["status"], result["value"], result["as_of"]) == ("available", expected, DAYS[-1])
    assert result["details"]["n"] == 5
    assert result["details"]["units"] == "shares"


@pytest.mark.parametrize("replacement,reason,status", [
    ({"stck_bsop_date": "20261229"}, "invalid_observation_date", "invalid"),
    ({"stck_bsop_date": "202612"}, "invalid_observation_date", "invalid"),
    ({"stck_bsop_date": "20261225"}, "unrecognized_krx_session", "invalid"),
    ({"stck_bsop_date": compact(DAYS[-3])}, "duplicate_observation_date", "invalid"),
    ({"ssts_cntg_qty": -1}, "invalid_share_count", "invalid"),
    ({"ssts_cntg_qty": True}, "invalid_share_count", "invalid"),
    ({"ssts_cntg_qty": "NaN"}, "invalid_share_count", "invalid"),
    ({"ssts_cntg_qty": "Infinity"}, "invalid_share_count", "invalid"),
    ({"ssts_cntg_qty": "1,2"}, "invalid_share_count", "invalid"),
    ({"ssts_cntg_qty": "1.5"}, "invalid_share_count", "invalid"),
    ({"ssts_cntg_qty": ""}, "incomplete_window", "partial"),
])
def test_malformed_and_missing_daily_history_never_supplies_a_value(replacement, reason, status):
    rows = [dict(stck_bsop_date=compact(day), ssts_cntg_qty="1") for day in DAYS[-5:]]
    rows[-1].update(replacement)
    result = observe("short_volume", {"output2": rows})
    assert (result["status"], result["reason"]) == (status, reason)
    assert "value" not in result


def test_stale_history_cannot_slide_the_window_back():
    rows = [dict(stck_bsop_date=compact(day), whol_smtn_ntby_qty="0") for day in DAYS[-6:-1]]
    result = observe("program", {"output": rows})
    assert result["status"] == "partial"
    assert result["as_of"] == DAYS[-2]
    assert result["details"]["missing_sessions"] == [DAYS[-1]]
    assert "value" not in result


def credit_rows():
    return [
        {"deal_date": compact(deal), "stlm_date": compact(settlement), "whol_loan_rmnd_stcn": 100 + index}
        for index, (deal, settlement) in enumerate(zip(DAYS[-8:-2], DAYS[-6:]))
    ]


def test_credit_anchors_at_latest_proven_settlement_across_krx_holiday():
    rows = credit_rows()
    rows.extend([
        {"deal_date": "20261223", "stlm_date": "20261228", "whol_loan_rmnd_stcn": 999},
        {"deal_date": "20261224", "stlm_date": "00000000", "whol_loan_rmnd_stcn": 999},
        {"deal_date": "20261228", "stlm_date": "20261230", "whol_loan_rmnd_stcn": 999},
    ])
    result = observe("credit", {"output": list(reversed(rows))})
    assert (result["status"], result["as_of"], result["value"]) == ("available", "2026-12-24", 5)
    assert result["details"]["deal_date"] == "2026-12-22"
    assert result["details"]["settlement_date"] == "2026-12-24"
    assert result["details"]["n"] == 6


@pytest.mark.parametrize("defect,expected_status", [
    ({"stlm_date": ""}, "partial"),
    ({"stlm_date": "00000000"}, "partial"),
    ({"stlm_date": "20261225"}, "invalid"),
    ({"stlm_date": "20261228"}, "invalid"),
    ({"stlm_date": "20261223"}, "invalid"),
    ({"deal_date": "20261229"}, "invalid"),
    ({"deal_date": "202612"}, "invalid"),
    ({"deal_date": "20261225"}, "invalid"),
    ({"whol_loan_rmnd_stcn": -25}, "invalid"),
])
def test_credit_refuses_missing_or_impossible_deal_or_settlement(defect, expected_status):
    rows = credit_rows()
    rows[-1].update(defect)
    result = observe("credit", {"output": rows})
    assert result["status"] == expected_status
    assert "value" not in result


def test_credit_ignores_unsettled_data_and_never_uses_it_for_missing_anchor():
    rows = credit_rows()[:-1] + [
        {"deal_date": "20261223", "stlm_date": "20261228", "whol_loan_rmnd_stcn": 999},
        {"deal_date": "20261224", "stlm_date": "20261229", "whol_loan_rmnd_stcn": 999},
    ]
    result = observe("credit", {"output": rows})
    assert result["status"] == "partial"
    assert result["as_of"] == DAYS[-2]
    assert "value" not in result
    rows[-1]["stlm_date"] = "20261224"
    result = observe("credit", {"output": rows})
    assert result["status"] == "invalid"
    assert result["reason"] == "credit_settlement_mismatch"


def estimates():
    return {
        "output1": {"sht_cd": "A005930", "estdate": "20261201"},
        "output4": [{"dt": day} for day in ("2023.12", "2024.12", "2025.12", "2026.12E", "2027.12E")],
        "output2": [
            {"data1": "123456", "data2": "-1000", "data3": 42, "data4": "1,100", "data5": 0},
            {"data3": "skip historical", "data4": "-2.5", "data5": "2.25"},
        ],
        "output3": [{"data4": "-1", "data5": "2", "untrusted_extra_field": "ignore"}],
    }


def test_estimates_keep_labelled_raw_projections_without_a_session_or_score():
    result = observe("estimates", estimates())
    assert (result["status"], result["as_of"]) == ("available", None)
    assert "value" not in result
    assert "estdate" not in result["details"]
    assert result["details"]["periods"] == ["2023.12", "2024.12", "2025.12", "2026.12E", "2027.12E"]
    assert result["details"]["projections"] == [
        {"period": "2026.12E", "output2": {"0": 1100, "1": -2.5}, "output3": {"0": -1}},
        {"period": "2027.12E", "output2": {"0": 0, "1": 2.25}, "output3": {"0": 2}},
    ]


@pytest.mark.parametrize("defect,status", [
    ("wrong_code", "invalid"),
    ("bare_code", "invalid"),
    ("duplicate_period", "invalid"),
    ("partial_period", "invalid"),
    ("empty_table", "partial"),
    ("missing_period", "partial"),
    ("nonnumeric_cell", "partial"),
    ("no_numeric", "missing"),
])
def test_estimates_report_identity_and_coverage_defects(defect, status):
    payload = estimates()
    if defect in ("wrong_code", "bare_code"):
        payload["output1"]["sht_cd"] = "A999999" if defect == "wrong_code" else TICKER
    elif defect in ("duplicate_period", "partial_period"):
        payload["output4"][-1]["dt"] = "2026.12E" if defect == "duplicate_period" else "2027.1E"
    elif defect == "empty_table":
        payload["output3"] = []
    elif defect == "missing_period":
        payload["output4"][3]["dt"] = ""
    elif defect == "nonnumeric_cell":
        payload["output2"][0]["data4"] = False
    else:
        payload["output2"] = payload["output3"] = []
    result = observe("estimates", payload)
    assert result["status"] == status
    assert "value" not in result
    if defect == "missing_period":
        assert [p["period"] for p in result["details"]["projections"]] == ["2027.12E"]


def test_untagged_placeholder_estimate_is_missing_but_unverified_data_is_invalid():
    payload = {
        "output1": {"sht_cd": "", "item_kor_nm": ""},
        "output2": [{"data1": "0.00", "data2": "0", "data3": "", "data4": 0, "data5": None}],
        "output3": [{"data1": "0.00"}],
        "output4": [{"dt": ""}, {"dt": "0.00"}],
    }
    result = observe("estimates", payload)
    assert (result["status"], result["reason"]) == ("missing", "no_estimate_data")
    assert "value" not in result
    payload["output2"][0]["data1"] = "0.01"
    assert observe("estimates", payload)["status"] == "invalid"
    payload["output2"][0]["data1"] = "0.00"
    payload["output1"]["sht_cd"] = "A999999"
    assert observe("estimates", payload)["status"] == "invalid"


def opinion(day, broker="NH투자증권", target="98,000", **other):
    return {"stck_bsop_date": compact(day), "mbcr_name": broker, "hts_goal_prc": target, **other}


def test_opinions_keep_safe_prior_reports_and_exclude_ambiguous_same_day():
    rows = [
        opinion(SESSION, target="200000"),
        opinion(DAYS[-1], "NH투자증권", "100000", provider_text="irrelevant"),
        opinion(DAYS[-2], "NH투자증권", "90,000"),
        opinion(DAYS[-2], "NH투자증권", 90000),
        opinion(DAYS[-1], "KB증권", "0"),
        opinion(DAYS[-1], "<script>"),
        opinion(DAYS[-1], "자유\n형식"),
        opinion("2026-12-29", "KB증권"),
    ]
    result = observe("opinions", {"output": rows})
    assert result["status"] == "partial"
    assert result["as_of"] == DAYS[-1]
    assert "value" not in result
    assert result["details"]["reports"] == [
        {"date": DAYS[-2], "broker": "NH투자증권", "target_krw": 90000},
        {"date": DAYS[-1], "broker": "NH투자증권", "target_krw": 100000},
    ]
    assert result["details"]["duplicates"] == 1
    assert result["details"]["ignored_rows"] == 1
    assert result["details"]["invalid_rows"] == 4


def test_conflicting_opinions_for_one_broker_on_one_date_are_ambiguous():
    rows = [opinion(DAYS[-1]), opinion(DAYS[-1], target=99_000)]
    result = observe("opinions", {"output": rows})
    assert result["status"] == "invalid"
    assert result["details"]["conflicts"] == 1
    assert result["details"]["reports"] == []


def test_service_failure_and_transport_error_share_no_exception_or_provider_payload():
    assert KINDS == ("lending", "credit", "short_volume", "program", "estimates", "opinions")
    secret = "test-should-not-retain-untrusted-text"
    quote = Mock(side_effect=RuntimeError(secret))
    transport = fetch("lending", TICKER, DAYS, SESSION, quote=quote)
    assert quote.call_count == 1
    service = observe("lending", {"rt_cd": "1", "msg_cd": secret, "msg1": secret})
    assert (transport["status"], service["status"]) == ("error", "error")
    assert secret not in repr((transport, service))


@pytest.mark.parametrize("kind,ticker,days,session", [
    ("unknown", TICKER, DAYS, SESSION),
    ("credit", TICKER + ".KS", DAYS, SESSION),
    ("credit", TICKER, DAYS[:-1], SESSION),
    ("credit", TICKER, DAYS[:-1] + [DAYS[-2]], SESSION),
    ("credit", TICKER, DAYS[:-2] + [DAYS[-1], DAYS[-2]], SESSION),
    ("credit", TICKER, DAYS, DAYS[-1]),
    ("credit", TICKER, DAYS, "20261228"),
])
def test_invalid_requests_are_rejected_before_any_read(kind, ticker, days, session):
    quote = Mock()
    assert fetch(kind, ticker, days, session, quote=quote)["status"] == "invalid"
    quote.assert_not_called()

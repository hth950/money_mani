"""The only broker calls are the two real-account position reads and OAuth."""

import logging
from types import SimpleNamespace

import pytest
import requests

from market_data import kis_balance as kis

DOMESTIC = {
    "pdno": "005930",
    "prdt_name": "삼성전자",
    "prpr": "50000",
    "hldg_qty": "3",
    "pchs_avg_pric": "55000.00",
    "ord_psbl_qty": "0",
}
FOREIGN = {
    "pdno": "CSCO",
    "prdt_name": "Cisco Systems",
    "ovrs_now_pric1": "100.50",
    "ccld_qty_smtl1": "0.025",
    "cblc_qty13": "0",
    "ord_psbl_qty1": "0",
    "avg_unpr3": "100",
    "buy_crcy_cd": "USD",
    "ovrs_excg_cd": "NASD",
}


def page(rows=(), **more):
    return {
        "rt_cd": "0",
        "output1": list(rows),
        "output2": [{"tot_evlu_amt": "100", "pchs_amt_smtl_amt": "0", "evlu_amt_smtl_amt": "0"}],
        "output3": {"tot_asst_amt": "100", "pchs_amt_smtl": "0", "evlu_amt_smtl": "0"},
        **more,
    }


@pytest.fixture
def broker(monkeypatch):
    env = dict(
        KIS_API_KEY="public_test_key", KIS_API_SECRET="private_test_key", KIS_ACCOUNT_NUMBER="12345678"
    )
    monkeypatch.setattr(kis, "get_env", env.get)
    calls = []

    def get(url, **args):
        calls.append((url, args))
        foreign = "overseas" in url
        return SimpleNamespace(
            status_code=200,
            headers={"tr_cont": "" if foreign else "D"},
            json=lambda: page([FOREIGN if foreign else DOMESTIC]),
        )

    client = SimpleNamespace(
        _app_key=env["KIS_API_KEY"],
        _app_secret=env["KIS_API_SECRET"],
        _get_token=lambda: "test-token",
        _session=SimpleNamespace(get=get),
    )
    monkeypatch.setattr(kis.swing_prices, "_kis", lambda: client)
    monkeypatch.setattr(kis.swing_prices, "_next_kis", 0)
    return env, calls, client


def test_only_exact_read_endpoints_and_execution_date_quantities(broker):
    env, calls, _ = broker
    kr, us = (kis.fetch(m)[0] for m in kis.MARKETS)
    assert kr["quantity"] == 3 and kr["ticker"] == "005930" and kr["avg_price"] == 55000
    assert us["quantity"] == 0.025 and us["pnl_pct"] == 0.5
    assert [(url, data["headers"]["tr_id"]) for url, data in calls] == [
        (kis.KIS_BASE + "/uapi/domestic-stock/v1/trading/inquire-balance", "TTTC8434R"),
        (kis.KIS_BASE + "/uapi/overseas-stock/v1/trading/inquire-present-balance", "CTRP6504R"),
    ]
    for _, request in calls:
        assert not request["allow_redirects"] and request["params"]["ACNT_PRDT_CD"] == "01"
    assert calls[0][1]["params"]["INQR_DVSN"] == "02"
    assert calls[1][1]["params"]["NATN_CD"] == "840" and calls[1][1]["params"]["TR_MKET_CD"] == "00"
    assert all(v not in str([kr, us]) for v in env.values())


def test_scope_never_includes_account_and_changes_with_product(broker):
    env, _, _ = broker
    first = kis.account_scope()
    assert first and env["KIS_ACCOUNT_NUMBER"] not in first
    env["KIS_ACCOUNT_NUMBER"] = "12345678-01"
    assert kis.account_scope() == first
    env["KIS_ACCOUNT_NUMBER"] = "1234567802"
    assert kis.account_scope() != first
    env["KIS_ACCOUNT_NUMBER"] = "123-invalid"
    assert kis.account_scope() is None
    with pytest.raises(kis.BalanceError, match="account"):
        kis.fetch("KRX")


def test_account_request_failure_cannot_enter_logs_or_empty_the_account(broker, caplog):
    env, _, client = broker

    def fail(*a, **kw):
        raise requests.Timeout(str(env))

    client._session.get = fail
    with pytest.raises(kis.BalanceError, match="connection") as caught:
        kis.fetch("KRX")
    assert all(v not in str(caught.value) + caplog.text for v in env.values())


def test_continuations_are_all_or_nothing():
    def query(market, cursor):
        if not cursor:
            return page([DOMESTIC], ctx_area_fk100="abc ", ctx_area_nk100="key"), "F"
        assert cursor == ("abc ", "key")
        return page([dict(DOMESTIC, pdno="111111")]), "E"

    assert [v["ticker"] for v in kis.fetch("KRX", request=query)] == ["005930", "111111"]
    with pytest.raises(kis.BalanceError, match="rejected"):
        kis.fetch("KRX", request=lambda m, c: (page(rt_cd="1"), "D") if c else query(m, c))


@pytest.mark.parametrize(
    "market,payload,flag",
    [
        ("KRX", {"rt_cd": "0"}, "D"),
        ("US", page(output3={}), ""),
        ("KRX", page(output2=[]), "D"),
        ("US", page([dict(FOREIGN, buy_crcy_cd="JPY")]), "D"),
        ("US", page([dict(FOREIGN, ccld_qty_smtl1=None)]), ""),
        ("US", page([dict(FOREIGN, ccld_qty_smtl1="-1")]), ""),
        ("US", page([dict(FOREIGN, ccld_qty_smtl1="NaN")]), ""),
        ("KRX", page([dict(DOMESTIC, hldg_qty="Infinity")]), "D"),
        ("KRX", page([dict(DOMESTIC, pdno="<bad>")]), "D"),
        ("KRX", page([DOMESTIC, DOMESTIC]), "D"),
        ("KRX", page([DOMESTIC]), "M"),
        ("KRX", page(ctx_area_fk100="same", ctx_area_nk100="same"), "M"),
        ("US", page(), "M"),
        ("US", page(), "Z"),
        ("KRX", page(), None),
        ("KRX", page(rt_cd="1"), "D"),
    ],
)
def test_failed_or_incomplete_response_is_never_an_empty_balance(market, payload, flag):
    with pytest.raises(kis.BalanceError):
        kis.fetch(market, request=lambda *_: (payload, flag))


def test_confirmed_empty_and_zero_quantity_are_valid():
    assert kis.fetch("US", request=lambda *_: (page(), "")) == []
    assert kis.fetch("KRX", request=lambda *_: (page([dict(DOMESTIC, hldg_qty="0")]), "D")) == []
    assert kis.fetch("US", request=lambda *_: (page([dict(FOREIGN, ccld_qty_smtl1="0")]), "")) == []


def test_missing_valuation_does_not_hide_the_held_symbol():
    row = kis._position("US", dict(FOREIGN, avg_unpr3="", frcr_pchs_amt="2.5", ovrs_now_pric1="0"))
    assert row["avg_price"] == 100
    assert row["current_price"] is None and row["pnl_pct"] is None


@pytest.mark.parametrize(
    "market,changes",
    [
        ("US", dict(output3={"tot_asst_amt": "0"})),
        ("US", dict(output3={"evlu_amt_smtl": "40", "pchs_amt_smtl": "0"})),
        ("US", dict(output3={"evlu_amt_smtl": "0", "pchs_amt_smtl": ""})),
        ("KRX", dict(output2=[{"evlu_amt_smtl_amt": "0", "pchs_amt_smtl_amt": "50"}])),
        ("KRX", dict(output2=[{"evlu_amt_smtl_amt": "0"}])),
    ],
)
def test_reported_stock_cost_and_value_are_required_to_prove_empty(market, changes):
    with pytest.raises(kis.BalanceError):
        kis.fetch(market, request=lambda *_: (page(**changes), "D"))


def test_multiple_distinct_lots_at_the_same_quote_and_repeated_rows():
    a = dict(FOREIGN, prdt_type_cd="01", ccld_qty_smtl1="1", avg_unpr3="97")
    b = dict(FOREIGN, prdt_type_cd="02", ccld_qty_smtl1="0.5", avg_unpr3="106")
    (row,) = kis.fetch("US", request=lambda *_: (page([a, b]), ""))
    assert (row["quantity"], row["avg_price"], row["pnl_pct"]) == (1.5, 100, 0.5)
    for changed in (a, dict(b, ovrs_now_pric1="103"), dict(b, crcy_cd="EUR"), dict(b, ovrs_excg_cd="NYSE")):
        with pytest.raises(kis.BalanceError):
            kis.fetch("US", request=lambda *_: (page([a, changed]), ""))


def test_failed_authentication_does_not_log_or_retry_sensitive_requests(broker, caplog):
    env, calls, client = broker
    transport = logging.getLogger("urllib3.connectionpool")
    count = []

    def deny():
        count.append(1)
        transport.warning("rejected %s", env)
        raise requests.HTTPError(str(env), response=SimpleNamespace(status_code=403))

    client._get_token = deny
    with pytest.raises(kis.BalanceError, match="rejected"):
        kis.fetch("US")
    transport.warning("normal request")
    assert not calls and len(count) == 1
    assert "normal request" in caplog.text and env["KIS_ACCOUNT_NUMBER"] not in caplog.text


def test_transient_balance_get_is_retried_once(broker, monkeypatch):
    _, _, client = broker
    original = client._session.get
    attempts = []

    def retry(*args, **kw):
        attempts.append(1)
        if len(attempts) == 1:
            raise requests.ConnectionError()
        return original(*args, **kw)

    monkeypatch.setattr(kis.time, "sleep", lambda *_: None)
    client._session.get = retry
    assert kis.fetch("US")[0]["ticker"] == "CSCO"
    assert len(attempts) == 2

"""Supplement integration tests with a private SQLite store and deterministic providers."""
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from market_data.calendar import completed_sessions
from pipeline import swing_study as collect, swing_inputs as inputs, swing_session as session
from scoring import swing_study as study
from scoring.swing_ranking import rank
from tests.test_swing_board import app_for_test, board_db
from tests.test_swing_session import DAY, E, prices, book
from web.db import connection
from web.services import swing_store as store, swing_board


def sample(market="US", changes=None):
    cutoff = inputs.clocks(market, DAY)[0]
    now = cutoff - timedelta(minutes=25)
    changes = changes or {"A": .05, "B": .04, "C": .031, "D": .03}
    data = prices(market, DAY, changes, cutoff)
    data.update(weekly_turnover={"confirmed": True, "method": "reported_krw_v1", "unconfirmed": 0},
                weekly_screen={"complete": True, "resolved": 120, "expected": 120},
                weekly_observed_at=store.iso(now), received_at=store.iso(now))
    data["prices"] = {t: inputs.encode_bars(b) for t, b in data.pop("bars").items()}
    for i, m in enumerate(data["members"]):
        m.update(quote_evidence_id="price-" + m["ticker"], issuer_id=str(i+1),
                 liquidity_method="reported_traded_amount", in_weekly_universe=True,
                 filings={"status": "available"})
    return data, now, cutoff


def stamp(record, now):
    return collect._stamp({"status": "available", **record}, now, now)


def curve(now, value=.85):
    return {"status": "available", "as_of": completed_sessions("US", now, 1)[0],
            "value": value, "details": {}}


def eps(m):
    kr = m["board"] == "KOSPI"
    return {"status": "available", "value": float(m["ticker"] in ("D", "000004")),
            "details": {"period": "+1q", "symbol": m["ticker"] + (".KS" if kr else ""),
                        "methodology": "gaap", "currency": "KRW" if kr else "USD", "analysts": 3}}


def finra(tickers, now, **kw):
    return {t: {"status": "available", "value": 1.5, "as_of": "2026-12-15", "details": {
            "exchange_code": "R", "comparison_status": "prior_position_matches", "symbol": t}}
            for t in tickers}


def supply(data, now):
    data["study"] = {"version": study.VERSION, "market": data["market"], "session": DAY,
                     "shared": {"curve": stamp(curve(now), now)}}
    for m in data["members"]:
        m["study"] = collect._evidence(m, DAY)
        records = m["study"]["records"]
        records["eps"] = stamp(eps(m), now)
        if data["market"] == "US":
            records["finra"] = stamp(finra([m["ticker"]], now)[m["ticker"]], now)
            records["sec"] = stamp({"details": {"cik": m["issuer_id"], "events": [], "event_count": 0}}, now)
        else:
            last = m["as_of_session"]
            for name in study.KIS_FLOWS:
                records[name] = stamp({"as_of": last, "details": {"units": "shares"}, "value": 1500}, now)
            records["dart"] = stamp({"details": {"events": [], "event_count": 0}}, now)
    return data


def freeze(data, cutoff, **kwargs):
    rows = data["members"]
    return study.freeze(data, rows, rank(data["market"], rows), cutoff, **kwargs)


def test_hypotheses_do_not_modify_actual_ranks_and_negative_program_is_valid():
    data, now, cutoff = sample("KRX", {"A": .05, "B": .049, "C": .031, "D": .03})
    supply(data, now)
    rows = data["members"]
    rows[0]["study"]["records"]["program"]["value"] = -10000
    rows[1]["study"]["records"]["dart"]["details"].update(
        event_count=1, events=[{"id": "event", "classification": "correction", "stock_code": "B",
                               "receipt_date": "20261223"}])
    actual = rank("KRX", rows)
    out = freeze(data, cutoff)
    assert rank("KRX", rows) == actual
    assert rows[0]["study"]["program"]["exposure"] == pytest.approx(-.002)
    assert rows[0]["study"]["credit"]["exposure"] == pytest.approx(.0015)
    assert out["trials"]["program"]["order"][0] == "KRX-B"
    assert out["trials"]["dart"]["order"] == ["KRX-A", "KRX-C", "KRX-D"]
    assert all(t["state"] == "ready" for t in out["trials"].values())


@pytest.mark.parametrize("field", ["quote", "instrument", "session", "version", "symbol", "no_quote"])
def test_other_identity_does_not_survive_us_confirmation(field):
    data, now, cutoff = sample()
    supply(data, now)
    m = data["members"][0]
    if field == "no_quote":
        m["quote_evidence_id"] = m["study"]["quote"] = None
    else:
        m["study"][field] = "foreign"
    out = freeze(data, cutoff)
    assert out["coverage"]["finra"] == {"available": 3, "missing": 1}
    assert out["trials"]["eps"]["state"] == "missing" and "order" not in out["trials"]["eps"]
    assert out["trials"]["curve"]["state"] == "ready"


@pytest.mark.parametrize("which", ["future", "late", "naive", "reversed", "old", "empty", "inf", "stale"])
def test_bad_timestamp_shape_and_future_contract_cannot_enter_study(which):
    data, now, cutoff = sample("KRX")
    supply(data, now)
    records = data["members"][0]["study"]["records"]
    rec = records["credit"]
    if which == "future":
        rec["as_of"] = DAY
    if which == "late":
        rec["observed_at"] = store.iso(now + timedelta(microseconds=1))
    if which == "naive":
        rec["requested_at"] = now.replace(tzinfo=None).isoformat()
    if which == "reversed":
        rec["requested_at"] = store.iso(now + timedelta(seconds=1))
    if which == "old":
        rec["requested_at"] = store.iso(cutoff - timedelta(minutes=46))
    if which == "empty":
        records["credit"] = ["wrong shape"]
    if which == "inf":
        rec["value"] = float("inf")
    if which == "stale":
        rec["as_of"] = "2026-12-21"
    event = dict(id="123", receipt_date="20261223", classification="correction", stock_code="A",
                 contract=stamp({"details": {"amount_krw": 200}}, now + timedelta(minutes=5)))
    records["dart"]["details"].update(events=[event], event_count=1)
    result = freeze(data, cutoff)
    assert result["coverage"]["credit"]["invalid"] == 1
    assert result["trials"]["credit"]["state"] == "missing"
    assert result["trials"]["program"]["state"] == "ready"
    assert event["contract"]["status"] == "invalid" and "details" not in event["contract"]


def test_missing_outside_price_pool_is_allowed_only_at_ninety_percent():
    changes = {str(i): .12 if i == 0 else -.1 for i in range(10)}
    for drops, expect in [([0], "missing"), ([9], "ready"), ([8, 9], "missing")]:
        data, now, cutoff = sample("US", changes)
        supply(data, now)
        for index in drops:
            data["members"][index]["study"]["records"]["finra"]["details"]["revision_flag"] = "R"
        assert freeze(data, cutoff)["trials"]["finra"]["state"] == expect


@pytest.mark.parametrize("plan,amended,mismatch,pick", [
    (True, False, False, "US-A"), (False, False, False, "US-B"),
    (False, True, False, None), (False, False, True, None),
])
def test_form4_observations_require_issuer_and_unambiguous_filing(plan, amended, mismatch, pick):
    data, now, cutoff = sample()
    supply(data, now)
    event = {"classification": "form4", "id": "filing", "form": "4/A" if amended else "4",
             "accepted_at": store.iso(now), "plan_10b5_1": plan, "issuer_cik": 8 if mismatch else 1,
             "detail_status": "verified", "transactions": [{"classification": "non_derivative_sale"}]}
    data["members"][0]["study"]["records"]["sec"]["details"].update(event_count=1, events=[event])
    trial = freeze(data, cutoff)["trials"]["sec"]
    assert (trial["order"][0] if trial["state"] == "ready" else None) == pick


def fake_sources(data, now, monkeypatch):
    sec = {m["ticker"]: (int(m["issuer_id"]), {}) for m in data["members"]}
    sources = SimpleNamespace(http=None, kis=object(), sec_submissions=sec, request_count=0)
    monkeypatch.setattr(collect, "get_env", lambda _: "private@example.org")
    monkeypatch.setattr(collect.us, "cboe", Mock(return_value=curve(now)))
    monkeypatch.setattr(collect.us, "finra", Mock(side_effect=finra))
    monkeypatch.setattr(collect.swing_estimates, "earnings_revision", Mock(side_effect=eps))
    monkeypatch.setattr(collect.swing_industry, "tsmc", Mock(return_value={"status": "missing"}))
    monkeypatch.setattr(collect.swing_industry, "customs", Mock(return_value={"status": "missing"}))
    monkeypatch.setattr(collect.swing_filing_events, "sec_events", Mock(side_effect=lambda cik, *a, **k: {
        "status": "available", "details": {"cik": cik, "events": [], "event_count": 0}}))
    return sources


def test_group_by_cik_same_session_market_reuse_and_redaction(book, monkeypatch, caplog):
    data, now, cutoff = sample()
    rows = data["members"]
    rows[0]["issuer_id"] = rows[1]["issuer_id"]
    source = fake_sources(data, now, monkeypatch)
    collect.swing_industry.tsmc.side_effect = RuntimeError("secret_key=do-not-store")
    save = Mock()
    collect.collect(data, rows, source, save, cutoff, lambda: now)
    assert len(collect.swing_filing_events.sec_events.call_args_list) == 3
    assert collect.swing_estimates.earnings_revision.call_count == 4
    assert "do-not-store" not in caplog.text + json.dumps(data["study"])
    assert data["study"]["shared"]["tsmc"]["status"] == "error"
    collect.collect(data, rows[-1:], source, save, cutoff, lambda: now)
    assert collect.us.cboe.call_count == 1
    assert collect.swing_estimates.earnings_revision.call_count == 4
    assert freeze(data, cutoff)["trials"]["eps"]["changed"]


def test_krx_collection_counts_each_logical_call_once_and_preserves_prior_rows(book, monkeypatch):
    data, now, cutoff = sample("KRX")
    rows = data["members"]
    sources = fake_sources(data, now, monkeypatch)
    events = {m["ticker"]: {"status": "available", "details": {"events": [], "event_count": 0}} for m in rows}
    events["A"]["details"].update(event_count=1, events=[{
        "id": "20261223800001", "title": "[기재정정]단일판매ㆍ공급계약체결",
        "classification": "correction", "stock_code": "A", "receipt_date": "20261223"}])
    monkeypatch.setattr(collect.swing_filing_events, "dart_events", Mock(return_value=events))
    monkeypatch.setattr(collect.swing_contracts, "contract", Mock(return_value={"status": "available", "details": {}}))
    monkeypatch.setattr(collect.krx, "fetch", Mock(return_value={"status": "missing"}))
    collect.collect(data, rows, sources, Mock(), cutoff, lambda: now)
    assert collect.krx.fetch.call_count == 6 * len(rows)
    assert collect.swing_filing_events.dart_events.call_count == 1
    assert collect.swing_contracts.contract.call_count == 1
    assert collect.us.finra.call_count == 0
    assert freeze(data, cutoff)["trials"]["dart"]["order"][0] == "KRX-B"


def test_operator_pause_and_deadlines_block_secondary_data(book, monkeypatch):
    data, now, cutoff = sample()
    source = fake_sources(data, now, monkeypatch)
    rows = data["members"]
    save = Mock()
    pause = connection.DB_PATH.parent / ".pause-swing-supplement"
    pause.touch()
    collect.collect(data, rows, source, save, cutoff, lambda: now)
    pause.unlink()
    collect.collect(data, rows, source, save, now, lambda: now)
    collect.collect(data, rows, source, save, cutoff, lambda: cutoff - timedelta(minutes=15))
    assert "study" not in data and not save.called
    (connection.DB_PATH.parent / ".pause-swing-filings").touch()
    collect.collect(data, rows, source, save, cutoff, lambda: now)
    assert not collect.swing_filing_events.sec_events.called and collect.us.finra.called
    assert freeze(data, cutoff, filings=False)["trials"]["sec"]["state"] == "missing"


def test_response_after_deadline_is_discarded_and_no_further_requests(book, monkeypatch):
    data, now, cutoff = sample()
    source = fake_sources(data, now, monkeypatch)
    clock = Mock(return_value=now)

    def late(*args, **kwargs):
        clock.return_value = now + timedelta(seconds=2)
        return curve(now)

    collect.us.cboe.side_effect = late
    collect.collect(data, data["members"], source, Mock(), now + timedelta(seconds=1), clock)
    assert "curve" not in data["study"]["shared"]
    assert not collect.us.finra.called and not collect.swing_estimates.earnings_revision.called


@pytest.mark.parametrize("market", ["US", "KRX"])
def test_immutable_session_end_to_end_preserves_decisions_and_owner_boundary(board_db, monkeypatch, market):
    data, now, cutoff = sample(market, {**{"A": .05, "B": .04, "C": .031, "D": .03},
                                         **{f"T{i:02}": -.015 for i in range(26)}})
    supply(data, now)
    data["study"]["shared"]["curve"]["value"] = 1.1
    del data["received_at"]
    comparator = E()
    monkeypatch.setattr(inputs, "policy", lambda m: ("trial", {"model": "demo"}, comparator))
    monkeypatch.setattr(session.swing_news, "window", lambda *a: {"status": "missing", "by_ticker": {}})
    expected = rank(market, data["members"])
    inputs.save_preparation(market, DAY, "trial", data, now, cutoff)
    assert session.freeze(market, DAY, clock=lambda: cutoff)["status"] == "complete"
    assert session.freeze(market, DAY, clock=lambda: cutoff + timedelta(hours=1))["replay"]
    with connection.get_db() as db:
        details = json.loads(db.execute("SELECT details_json FROM swing_runs").fetchone()[0])
        assert details["study"]["trials"]["curve"]["order"] == []
        assert details["price_evidence"]["weekly_complete"]
        actual = db.execute("""SELECT m.ticker, k.arm, k.rank, k.selected FROM swing_ranks k
            JOIN swing_members m ON m.id=k.member_id WHERE k.arm!='E' ORDER BY k.arm,k.rank""").fetchall()
        assert [tuple(r) for r in actual] == sorted([(x.ticker, x.arm, x.rank, x.selected)
            for x in expected if x.arm != "E"], key=lambda x: (x[1], x[2]))
        assert db.execute("SELECT count(*) FROM swing_ranks WHERE arm='E'").fetchone()[0] == 30
        assert db.execute("SELECT count(*) FROM swing_labels").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM paper_trades").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM swing_runs").fetchone()[0] == 1
    assert swing_board.validation(market, now=now)["study"]["latest"] is None
    result = swing_board.validation(market, now=cutoff)["study"]
    assert result["window"]["observations"] == 1 and result["applied"] is False
    assert result["experiments"]["curve"]["horizons"]["5"]["planned_days"] == 0
    guest = TestClient(app_for_test("viewer"))
    assert guest.get("/api/swing/validation?market=" + market).status_code == 403
    assert guest.get("/validation?venue=" + market).status_code == 403
    assert study.VERSION not in guest.get("/api/swing").text
    owner = TestClient(app_for_test("owner"))
    html = owner.get("/validation?venue=" + market + "&period=20")
    assert html.status_code == 200 and "추가 데이터 검증" in html.text
    assert "비용 2배 B 대비" in html.text and "EPS 7일" in html.text
    assert owner.get("/api/swing/validation?market=" + market).json()["study"]["applied"] is False


@pytest.mark.parametrize("new_ticker", [False, True])
def test_confirmation_refreshes_only_unattempted_records_even_after_news(book, monkeypatch, new_ticker):
    from copy import deepcopy

    data, now, cutoff = sample()
    earlier = now - timedelta(minutes=12)
    original = supply(data, earlier)
    original.update(master={"status": "available"})
    original["study"]["shared"].update(tsmc=stamp({"status": "missing"}, earlier),
                                        exports=stamp({"status": "missing"}, earlier))
    old = original["members"]
    del old[0]["study"]["records"]["eps"]
    del old[1]["study"]["records"]["sec"]
    current = prices("US", DAY, {"A": .05, "B": .04, "C": .031, "X" if new_ticker else "D": .03}, cutoff)
    for i, row in enumerate(current["members"]):
        row.update(quote_evidence_id="price-" + row["ticker"], issuer_id=str(i+1), in_weekly_universe=True,
                   filings={"status": "available"})
    current.update(weekly_turnover={"confirmed": True})
    revision = {"initial": [m["ticker"] for m in old], "members": current["members"],
                "audit": {"amounts": {}}, "original_at": store.iso(earlier)}
    late = cutoff - timedelta(minutes=8)
    sources = fake_sources(current, late, monkeypatch)
    sources.sec_submissions.pop("B")

    def reload(ticker, _):
        sources.sec_submissions[ticker] = 2, {}
        return SimpleNamespace(status="available")
    sources.sec = Mock(side_effect=reload)
    sources.close = Mock()
    monkeypatch.setattr(inputs, "ShadowSources", lambda: sources)
    monkeypatch.setattr(inputs, "policy", lambda _: ("test", {"watchlist": []}, E()))
    monkeypatch.setattr(inputs, "read_preparation", lambda *a: deepcopy(original))
    monkeypatch.setattr(inputs.swing_us_turnover, "build", lambda *a, **kw: revision)
    monkeypatch.setattr(inputs.swing_universe, "prepare", lambda *a, **kw: current)
    saves = []

    def capture(mkt, day, version, data, stamp, cutoff, **kw):
        saves.append(dict(deepcopy(data), received_at=store.iso(stamp)))
        return True
    monkeypatch.setattr(inputs, "save_preparation", capture)
    monkeypatch.setattr(inputs, "_enrich", inputs._study)
    result = inputs.prepare("US", DAY, clock=lambda: late, confirm=True)
    assert result["status"] == "available"
    assert "eps" not in saves[0]["members"][0]["study"]["records"]
    assert collect.swing_estimates.earnings_revision.call_count == 1 + int(new_ticker)
    assert collect.us.finra.call_count == int(new_ticker)
    if new_ticker:
        assert collect.us.finra.call_args.args[0] == ["X"]
    sources.sec.assert_called_once_with("B", late)
    assert not collect.us.cboe.called
    assert saves[-1]["members"][2]["study"]["records"] == old[2]["study"]["records"]
    assert all(r["state"] == "ready" for r in freeze(saves[-1], cutoff)["trials"].values())


def test_finra_supplement_rejects_mixed_public_cycles():
    data, now, cutoff = sample()
    supply(data, now)
    data["members"][0]["study"]["records"]["finra"]["as_of"] = "2026-11-30"
    trial = freeze(data, cutoff)["trials"]["finra"]
    assert trial["covered"] == 3 and trial["state"] == "missing"


def test_short_and_program_share_ratios_reject_inconsistent_volume():
    data, now, cutoff = sample("KRX")
    supply(data, now)
    records = data["members"][0]["study"]["records"]
    records["short_volume"]["value"] = 5_000_001
    records["program"]["value"] = -5_000_001
    records["credit"]["value"] = -5_000_001
    trials = freeze(data, cutoff)["trials"]
    assert trials["short_volume"]["state"] == trials["program"]["state"] == "missing"
    assert trials["credit"]["state"] == "ready"


@pytest.mark.parametrize("market", ["KRX", "US"])
def test_supplement_skips_a_pending_price_recheck(market, monkeypatch):
    data, now, cutoff = sample(market)
    data.update(status="partial", weekly_screen={"complete": False},
                krx_quote_batch={"provisional": True, "interrupted": True, "rejected": False},
                ranking_sources={"NYSE": {"rejected": {"kis": "provider_5xx"}}})
    mock = Mock()
    monkeypatch.setattr(collect, "collect", mock)
    inputs._study(data, data["members"], None, Mock(), cutoff, lambda: now)
    mock.assert_not_called()


def test_dart_limit_stops_document_loop_without_removing_the_list(monkeypatch):
    data, now, _ = sample("KRX")
    records = supply(data, now)["members"][0]["study"]["records"]
    events = [dict(title="[기재정정]단일판매ㆍ공급계약체결", classification="correction",
                   id=f"2026122300000{i}") for i in range(3)]
    records["dart"]["details"].update(events=events, event_count=3)
    mock = Mock(return_value={"status": "error", "reason": "dart_rate_limited"})
    monkeypatch.setattr(collect.swing_contracts, "contract", mock)
    monkeypatch.setattr(collect, "get_env", lambda _: "test-only")
    collect._contracts(data["members"], None, collect.Counter(), lambda: True, lambda: now)
    mock.assert_called_once()
    assert len(events) == 3 and events[0]["contract"]["reason"] == "dart_rate_limited"
    assert "contract" not in events[1]


@pytest.mark.parametrize("partial", [True, False])
def test_regular_checkpoint_and_interruption_preserve_completed_kis_observations(book, monkeypatch, partial):
    data, now, cutoff = sample("KRX", {f"{i:06}": .1 for i in range(32)})
    src = fake_sources(data, now, monkeypatch)
    monkeypatch.setattr(collect.swing_filing_events, "dart_events", lambda *a, **kw: {})
    clock = Mock(return_value=now)
    counter = 0
    saved = []

    def fetch(*args, **kw):
        nonlocal counter
        counter += 1
        if partial and counter == 20:
            clock.return_value = cutoff
        return {"status": "missing"}

    monkeypatch.setattr(collect.krx, "fetch", fetch)
    collect.collect(data, data["members"], src,
                    lambda: saved.append(data["study"]["attempts"]["lending"]),
                    cutoff, clock)
    assert 16 in saved
    assert max(saved) == (19 if partial else 32)
    assert counter == (20 if partial else 192)

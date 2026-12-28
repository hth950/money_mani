"""Frozen recommendations only. Exact sessions, opening range, verified labels and paired days."""

from datetime import datetime, timedelta
import json
from pathlib import Path
from struct import pack, unpack

from fastapi.templating import Jinja2Templates
import pytest

from market_data.swing_master import ensure_master_schema
from tests.test_swing_performance import add_run
from web.db import connection
from web.services import decision_label_service as calendar
from web.services import swing_labels as labels
from web.services import swing_metrics as metrics
from web.services import swing_performance
from web.services import swing_recommendation_results as results
from web.services import swing_store as store

POLICY = "swing-guidance-v1"
SCHEDULE = calendar.exchange_schedule("US").loc["2025-02-03":]
DATES = SCHEDULE.index.strftime("%Y-%m-%d").tolist()
PROOF = {"weekly_complete": True, "weekly_selected": 30, "coverage_pct": 100}


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "recommendations.sqlite"
    monkeypatch.setattr(connection, "DB_PATH", path)
    with connection.get_db() as db:
        ensure_master_schema(db)
        store.ensure_schema(db)
        swing_performance.ensure_schema(db)
    return path


def item(tier="BUY", **changes):
    return {"tier": tier, "reference": 100, "low": 98, "high": 102, "stop": 90, "target": 120,
            "horizon": 10, "reasons": ["20일 상대 강도"], **changes}


def blank(tier):
    return {"tier": tier, **dict.fromkeys(("reference", "low", "high", "stop", "target", "horizon")), "reasons": ["근거 부족"]}


def frozen(items, **changes):
    return {"version": POLICY, "status": "ready", "items": items, **changes}


def run(db, i, recommendations=None, tickers="ABC", *, version="one", state="complete", proof=PROOF,
        action="OBSERVE", direction="LONG", eligible=1, close=100, ranks=None, cutoff=15, decided=14):
    """Freeze up to three B picks. Return member ids by ticker."""
    details = {"price_evidence": proof}
    if recommendations is not None:
        details["recommendations"] = recommendations
    opening = SCHEDULE["open"].iloc[i]
    rid = add_run(db, "US", DATES[i], store.iso(opening - timedelta(minutes=cutoff)),
                  store.iso(opening - timedelta(minutes=decided)),
                  version=version, state=state, details=details)
    ids = {}
    ranks = ranks or [(n, int(n <= 3)) for n in range(1, len(tickers) + 1)]
    for (rank, selected), ticker in zip(ranks, tickers):
        ids[ticker] = db.execute("""INSERT INTO swing_members
            (run_id,ticker,instrument_id,name,board,benchmark,eligible,close) VALUES(?,?,?,?,'NASDAQ','^GSPC',?,?)""",
            (rid, ticker, "id:" + ticker, "Name " + ticker, eligible, close)).lastrowid
        db.execute("INSERT INTO swing_ranks VALUES(?,?,'B',1,?,?)", (rid, ids[ticker], rank, selected))
        db.execute("""INSERT INTO swing_decisions(member_id,direction,action,reason,risk_json)
            VALUES(?,?,?,'','{}')""", (ids[ticker], direction, action))
    return ids


def label(db, mid, i, horizon=5, *, gross=4.04, opening=100., index=1., **changes):
    end = i + horizon - 1
    row = {"member_id": mid, "horizon": horizon, "label_version": labels.VERSION,
           "entry_date": DATES[i], "exit_date": DATES[end], "entry_at": SCHEDULE["open"].iloc[i].isoformat(),
           "exit_at": SCHEDULE["close"].iloc[end].isoformat(), "benchmark": "^GSPC", "entry_price": opening,
           "exit_price": opening * (1 + gross / 100), "benchmark_entry": 100., "benchmark_exit": 100. + index,
           "net_pct": gross - .04, "double_cost_net_pct": gross - .08, "index_pct": index,
           "observed_at": (SCHEDULE["close"].iloc[end] + timedelta(minutes=45)).isoformat(), **changes}
    db.execute(f"INSERT INTO swing_labels({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def mark(db, ticker, i, opening=100., closing=100., *, minutes=60, name=None):
    db.execute("INSERT INTO swing_account_marks VALUES('US',?,?,?,?,?,?,'fixture')",
               (DATES[i], "id:" + ticker, name or ticker, opening, closing,
                store.iso(SCHEDULE["close"].iloc[i] + timedelta(minutes=minutes))))


def at(i, minutes=90):
    return (SCHEDULE["close"].iloc[i] + timedelta(minutes=minutes)).to_pydatetime()


def read(db, when, version="one", policy=POLICY):
    db.execute("PRAGMA query_only=ON")
    try:
        value = results.report(db, "US", version, as_of=when, policy_version=policy)
    finally:
        db.execute("PRAGMA query_only=OFF")
    json.dumps(value, allow_nan=False)
    return value


def cell(report, tier="BUY", horizon=5):
    group = next(t for t in report["tiers"] if t["key"] == tier)
    return next(h for h in group["horizons"] if h["horizon"] == horizon)


def test_grades_are_isolated_and_horizons_never_mix(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item(), "B": item("CONDITIONAL"), "C": blank("INTEREST")}))
        for ticker, gross in zip("ABC", (4.04, -1.96, 30.04)):
            label(db, ids[ticker], 0, gross=gross)
        label(db, ids["A"], 0, 10, gross=-5.96)
        got = read(db, at(9))
    buy, conditional = cell(got), cell(got, "CONDITIONAL")
    assert (buy["valid"], buy["avg_net_pct"], buy["win_rate_pct"]) == (1, pytest.approx(4), 100)
    assert buy["avg_index_spread_pct"] == pytest.approx(3)
    assert (conditional["valid"], conditional["avg_net_pct"], conditional["win_rate_pct"]) == (1, pytest.approx(-2), 0)
    assert cell(got, horizon=10)["avg_net_pct"] == pytest.approx(-6)
    assert cell(got, "CONDITIONAL", 10)["missing"] == 1
    assert cell(got, horizon=20)["waiting"] == 1 and cell(got, horizon=20)["avg_net_pct"] is None
    assert [t["count"] for t in got["tiers"]] == [1, 1] and got["applied"] is False
    assert [r["ticker"] for r in got["recent"]] == ["A", "B"]


@pytest.mark.parametrize("opening,filled", [
    (98., True), (102., True), (97.99, False), (102.01, False), (102.00000001, False), (97.99999999, False), (100., True)])
def test_entry_range_is_inclusive_and_unfilled_leaves_denominators(database, opening, filled):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0, opening=opening)
        got = read(db, at(4))
    stats = cell(got)
    assert (stats["valid"], stats["unfilled"], stats["total"]) == (int(filled), int(not filled), 1)
    assert (stats["avg_net_pct"] is None) == (stats["win_rate_pct"] is None) == (not filled)
    assert got["tiers"][0]["triggered"] == int(filled) and got["recent"][0]["opening"] == opening


def float32(value):
    return unpack("!f", pack("!f", value))[0]


@pytest.mark.parametrize("source", ["label", "mark"])
@pytest.mark.parametrize("opening,shown,filled", [
    (float32(1086.04), 1086.04, True),                # encoded just above the upper bound
    (float32(1050.07), 1050.07, True),                # encoded just below the lower bound
    (float32(1086.05), 1086.05, False), (float32(1050.06), 1050.06, False),
    (1086.0401, 1086.0401, False), (1050.0699, 1050.0699, False), (1086.0399, 1086.0399, True)])
def test_us_float32_cents_compare_exactly_but_subcents_survive(database, source, opening, shown, filled):
    levels = dict(reference=1070, low=1050.07, high=1086.04, stop=1000, target=1200)
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item(**levels)}), "A", close=1070)
        if source == "label":
            label(db, ids["A"], 0, opening=opening)
        else:
            mark(db, "A", 0, opening, opening)
        got = read(db, at(4))
    row = got["recent"][0]
    assert (row["entry"], row["opening"]) == ("filled" if filled else "unfilled", shown)
    if source == "label" and filled:
        assert row["outcomes"]["5"]["net_pct"] == 4.04 - .04
        assert row["outcomes"]["5"]["exit_price"] == opening * (1 + 4.04 / 100)


def test_float32_cases_really_straddle_the_bounds():
    assert float32(1086.04) > 1086.04 and float32(1050.07) < 1050.07


def test_noisy_label_and_clean_mark_agree_at_the_bound(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item(reference=1070, low=1050, high=1086.04, stop=1000, target=1200)}),
                  "A", close=1070)
        label(db, ids["A"], 0, opening=float32(1086.04))
        mark(db, "A", 0, 1086.04, 1090.)
        got = read(db, at(4))
    assert got["recent"][0]["entry"] == "filled" and cell(got)["valid"] == 1


@pytest.mark.parametrize("market,entry,shown", [
    ("US", "filled", 1086.04), ("KRX", "unfilled", float32(1086.04))])
def test_krx_open_is_never_adjusted(market, entry, shown):
    found = {5: {"entry_price": float32(1086.04)}}
    got = results._outcomes(market, {"instrument_id": "x", "ticker": "A"}, {"low": 1050, "high": 1086.04},
                            {}, found, {}, DATES[0], at(0))
    assert got == (entry, shown, {})


@pytest.mark.parametrize("sessions,tracked", [(19, 0), (20, 1)])
@pytest.mark.parametrize("payload,tickers", [(frozen({"A": item()}), "A"), (frozen({}), "")])
def test_day_without_a_full_twenty_session_calendar_is_rejected(
        database, monkeypatch, sessions, tracked, payload, tickers):
    monkeypatch.setattr(calendar, "exchange_schedule", lambda market: SCHEDULE.iloc[:sessions])
    with connection.get_db() as db:
        run(db, 0, payload, tickers)
        got = read(db, at(0))
    assert (got["sessions"]["tracked"], got["sessions"]["rejected"]) == (tracked, 1 - tracked)
    assert len(got["recent"]) == tracked * len(tickers)


def test_verified_mark_settles_opening_early_without_showing_a_return(database):
    with connection.get_db() as db:
        run(db, 0, frozen({"A": item(), "B": item()}), "AB")
        mark(db, "A", 0, 100, 140)
        mark(db, "B", 0, 110, 140)
        before, after = read(db, at(0, 59)), read(db, at(0, 60))
    assert before["tiers"][0]["unverified"] == 2 and before["recent"][0]["opening"] is None
    assert (after["tiers"][0]["triggered"], after["tiers"][0]["unfilled"]) == (1, 1)
    stats = cell(after)
    assert (stats["waiting"], stats["unfilled"], stats["valid"], stats["avg_net_pct"]) == (1, 1, 0, None)
    assert "net_pct" not in after["recent"][0]["outcomes"]["5"]


def test_mark_and_label_on_opposite_sides_of_range_stay_unresolved(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0, opening=102.)
        mark(db, "A", 0, 102.5, 103)
        got = read(db, at(4))
    assert got["recent"][0]["entry"] == "conflict" and got["recent"][0]["opening"] is None
    assert cell(got)["missing"] == 1 and got["tiers"][0]["unverified"] == 1


@pytest.mark.parametrize("change", [
    {"label_version": "next_open_v1"}, {"benchmark": "^KS11"}, {"entry_date": DATES[1]}, {"exit_date": DATES[5]},
    {"entry_at": SCHEDULE["open"].iloc[1].isoformat()}, {"exit_at": "2025-02-07T20:00:00Z"},
    {"observed_at": "2025-02-07 22:00:00"}, {"observed_at": "bad"},
    {"observed_at": (SCHEDULE["close"].iloc[4] - timedelta(seconds=1)).isoformat()},
    {"observed_at": (SCHEDULE["close"].iloc[4] + timedelta(minutes=91)).isoformat()},
    {"net_pct": 9.}, {"index_pct": -9.}, {"exit_price": 0.}, {"entry_price": float("inf")},
])
def test_unverified_label_is_missing_not_a_result(database, change):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0, **change)
        stats = cell(read(db, at(4)))
    assert (stats["valid"], stats["missing"], stats["avg_net_pct"]) == (0, 1, None)


def test_result_appears_only_once_label_was_observed(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0)
        states = [read(db, at(4, m))["recent"][0]["outcomes"]["5"]["status"] for m in (-1, 0, 44, 45)]
    assert states == ["waiting", "missing", "missing", "valid"]


@pytest.mark.parametrize("payload,options", [
    (None, {}), (frozen({"A": item()}, version="swing-guidance-v2"), {}), ("ready", {}),
    (frozen({"A": item()}), {"state": "unavailable"}),
])
def test_absent_or_foreign_record_is_untracked_and_never_inferred(database, payload, options):
    with connection.get_db() as db:
        ids = run(db, 0, payload, "A", **options)
        label(db, ids["A"], 0)
        got = read(db, at(4))
    assert got["sessions"]["recorded"] == got["sessions"]["untracked"] == 1
    assert not any(got["sessions"][k] for k in ("tracked", "no_pick", "incomplete", "rejected", "picked"))
    assert got["recent"] == [] and cell(got)["total"] == 0


@pytest.mark.parametrize("payload,options", [
    (frozen({"A": item()}, status="unavailable"), {}), (frozen({}, status="unavailable"), {}),
    (frozen([item()]), {}), ({"version": POLICY, "status": "ready"}, {}),
    *[(frozen({"A": item()}), {"proof": p}) for p in (
        None, {**PROOF, "weekly_complete": False}, {**PROOF, "weekly_complete": 1},
        {**PROOF, "weekly_selected": 29}, {**PROOF, "weekly_selected": "30"},
        {**PROOF, "coverage_pct": 89.99}, {**PROOF, "coverage_pct": 100.01},
        {**PROOF, "coverage_pct": "95"}, {**PROOF, "coverage_pct": True}, {"weekly_complete": True})],
    *[(frozen({"A": item()}), c) for c in (
        {"cutoff": 16}, {"cutoff": 14.99}, {"decided": 15.01}, {"decided": 0}, {"decided": -1})],
])
def test_unusable_evidence_or_clock_rejects_the_day(database, payload, options):
    with connection.get_db() as db:
        ids = run(db, 0, payload, "A", **options)
        label(db, ids["A"], 0)
        got = read(db, at(4))
    assert got["sessions"]["rejected"] == got["sessions"]["untracked"] == 1
    assert got["sessions"]["tracked"] == got["sessions"]["no_pick"] == 0
    assert got["recent"] == [] and cell(got)["total"] == 0


@pytest.mark.parametrize("options", [
    {"proof": {**PROOF, "coverage_pct": 90}}, {"decided": 15}, {"decided": .001}])
def test_evidence_and_clock_limits_are_inclusive_where_specified(database, options):
    with connection.get_db() as db:
        run(db, 0, frozen({"A": item()}), "A", **options)
        assert read(db, at(0))["sessions"]["picked"] == 1


def test_other_observation_versions_and_future_runs_do_not_leak(database):
    with connection.get_db() as db:
        run(db, 0, frozen({"A": item()}), "A")
        run(db, 0, frozen({"B": item()}), "B", version="two")
        run(db, 3, frozen({"A": item()}), "A")
        got = read(db, at(1))
        assert [r["ticker"] for r in got["recent"]] == ["A"] and got["sessions"]["recorded"] == 1
        assert [r["ticker"] for r in read(db, at(1), "two")["recent"]] == ["B"]
        assert read(db, at(1), "none")["sessions"]["recorded"] == 0
        assert read(db, at(1), policy="other")["sessions"]["untracked"] == 1
        later = read(db, at(3))
        assert later["sessions"]["missing_runs"] == 2 and later["sessions"]["tracked"] == 2


@pytest.mark.parametrize("bad", [
    {"low": 103}, {"stop": 98}, {"target": 102}, {"low": None}, {"high": "102"}, {"reference": True},
    {"reference": 100.01}, {"target": 10**400}, {"horizon": 5}, {"horizon": 20}, {"horizon": True}, {"horizon": 10.},
    {"reasons": "text"}, {"reasons": []}, {"reasons": [1]}, {"tier": "STRONG_BUY"}, {"tier": ["BUY"]}])
def test_malformed_item_rejects_the_whole_packet_without_repair(database, bad):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item(**bad), "B": item()}), "AB")
        label(db, ids["A"], 0, gross=50)
        label(db, ids["B"], 0)
        got = read(db, at(4))
    assert got["sessions"]["rejected"] == 1 and got["recent"] == [] and cell(got)["total"] == 0


@pytest.mark.parametrize("options", [
    {"action": "WATCH"}, {"direction": "FLAT"}, {"eligible": 0}, {"close": 99}, {"close": None},
    {"tickers": "Z"}, {"tickers": "AZ"}, {"tickers": ""}])
def test_recommendation_needs_its_own_eligible_observed_b_member(database, options):
    with connection.get_db() as db:
        run(db, 0, frozen({"A": item()}), **{"tickers": "A", **options})
        got = read(db, at(0))
    assert got["sessions"]["rejected"] == 1 and got["recent"] == []


@pytest.mark.parametrize("ranks,valid", [
    ([(1, 1), (2, 1), (3, 1), (4, 0)], True), ([(1, 1), (2, 1), (4, 1), (5, 0)], False),
    ([(2, 1), (3, 1), (4, 1), (5, 0)], False), ([(1, 1), (2, 1), (3, 0), (4, 1)], False),
    ([(1, 1), (2, 1), (3, 1), (4, 1)], False)])
def test_b_ranks_must_be_consecutive_with_exactly_the_top_three_selected(database, ranks, valid):
    items = {t: item() for (_, chosen), t in zip(ranks, "ABCD") if chosen}
    with connection.get_db() as db:
        run(db, 0, frozen(items), "ABCD", ranks=ranks)
        got = read(db, at(0))
    assert (got["sessions"]["picked"], got["sessions"]["rejected"]) == (int(valid), int(not valid))
    assert len(got["recent"]) == 3 * valid


def test_reference_matches_stored_close_exactly(database):
    levels = dict(reference=1234.567, low=1200, high=1240, stop=1150, target=1380)
    with connection.get_db() as db:
        run(db, 0, frozen({"A": item(**levels)}), "A", close=1234.567)
        got = read(db, at(0))["recent"][0]
    assert {k: got[k] for k in levels} == levels


def test_no_pick_is_distinct_from_incomplete_coverage(database):
    with connection.get_db() as db:
        run(db, 0, frozen({}), "")                             # ready with zero B selections
        run(db, 1, frozen({"A": blank("INTEREST")}), "A")
        run(db, 2, frozen({"A": blank("UNAVAILABLE")}), "A")
        run(db, 3, frozen({}), "A")                            # B has a selection the packet omits
        run(db, 4, frozen({"A": item(), "B": blank("UNAVAILABLE")}), "AB")
        run(db, 5, frozen({}), "", proof=None)
        days = read(db, at(5))["sessions"]
    assert {k: days[k] for k in ("tracked", "no_pick", "incomplete", "picked", "partial", "rejected")} == {
        "tracked": 4, "no_pick": 2, "incomplete": 1, "picked": 1, "partial": 1, "rejected": 2}


def test_b_comparison_uses_only_fully_resolved_identical_days(database):
    with connection.get_db() as db:
        # Day 0: one filled, one unfilled BUY. B still owns all three names.
        ids = run(db, 0, frozen({"A": item(), "B": item(), "C": blank("INTEREST")}))
        label(db, ids["A"], 0, gross=6.04)
        label(db, ids["B"], 0, gross=9.04, opening=110.)
        label(db, ids["C"], 0, gross=-2.96)
        # Day 1: B is missing a member. Day 2: a sibling BUY is missing. Day 3: price evidence unusable.
        for i, proof in ((1, PROOF), (2, PROOF), (3, {**PROOF, "coverage_pct": 0})):
            ids = run(db, i, frozen({"A": item(), "B": item() if i == 2 else blank("INTEREST"),
                                     "C": blank("INTEREST")}), proof=proof)
            for ticker in ("AB" if i == 1 else "AC" if i == 2 else "ABC"):
                label(db, ids[ticker], i, gross=20.04)
        # Day 4: every BUY unfilled, so it has no return to pair.
        ids = run(db, 4, frozen({"A": item(), "B": blank("INTEREST"), "C": blank("INTEREST")}))
        for ticker in "ABC":
            label(db, ids[ticker], 4, opening=120.)
        stats = cell(read(db, at(8)))
    assert (stats["valid"], stats["unfilled"], stats["missing"], stats["total"]) == (3, 2, 1, 6)
    assert stats["avg_net_pct"] == pytest.approx((6 + 20 * 2) / 3)
    assert stats["paired"]["days"] == 1
    assert stats["paired"]["tier_pct"] == pytest.approx(6)
    assert stats["paired"]["base_pct"] == pytest.approx(4)
    assert stats["paired"]["delta_pct"] == pytest.approx(2)


def test_paired_delta_weights_days_not_recommendations(database):
    with connection.get_db() as db:
        for i, picks, gross in ((0, "A", (10.04, .04, .04)), (1, "ABC", (1.04, 1.04, 1.04))):
            ids = run(db, i, frozen({t: item() if t in picks else blank("INTEREST") for t in "ABC"}))
            for ticker, value in zip("ABC", gross):
                label(db, ids[ticker], i, gross=value)
        stats = cell(read(db, at(5)))
    assert stats["avg_net_pct"] == pytest.approx(13 / 4)
    assert stats["paired"]["days"] == 2
    assert stats["paired"]["delta_pct"] == pytest.approx(((10 - 10 / 3) + 0) / 2)


@pytest.mark.parametrize("fault", [None, "gap", "future", "early", "ticker", "entry", "exit", "jump"])
def test_adverse_excursion_needs_full_aligned_close_path(database, fault):
    closes = [101., 93., 97., 99., 104.04]
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0)
        for i, close in enumerate(closes):
            if fault == "gap" and i == 2:
                continue
            opening = 100.5 if fault == "entry" and i == 0 else 40. if fault == "jump" and i == 2 else 100.
            minutes = {"future": 5000, "early": -1}.get(fault, 60) if i == 2 else 60
            mark(db, "A", i, opening, 104.5 if fault == "exit" and i == 4 else close, minutes=minutes,
                 name="OLD" if fault == "ticker" and i == 2 else None)
        stats = cell(read(db, at(4)))
    assert stats["valid"] == 1
    assert stats["adverse"]["count"] == int(fault is None)
    expected = pytest.approx(-7) if fault is None else None
    assert stats["adverse"]["avg_pct"] == expected and stats["adverse"]["worst_pct"] == expected


def test_adverse_is_zero_when_no_close_fell_below_entry(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0)
        for i in range(5):
            mark(db, "A", i, 100., 104.04)
        assert cell(read(db, at(4)))["adverse"]["avg_pct"] == 0


def test_breakeven_noise_is_not_a_win(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0, gross=.04 + 1e-13)
        assert cell(read(db, at(4)))["win_rate_pct"] == 0


def test_invalid_details_json_and_arguments(database):
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_runs(market,session_date,version,cutoff_at,decided_at,state,details_json)
            VALUES('US',?,'one',?,?,'complete','{bad')""",
            (DATES[0], store.iso(SCHEDULE["open"].iloc[0] - timedelta(minutes=15)),
             store.iso(SCHEDULE["open"].iloc[0] - timedelta(minutes=14))))
        assert read(db, at(0))["sessions"]["untracked"] == 1
        for market, when, policy in (("EU", at(0), POLICY), ("US", datetime(2025, 2, 3), POLICY), ("US", at(0), "")):
            with pytest.raises(ValueError):
                results.report(db, market, "one", as_of=when, policy_version=policy)


def observed(report, key, horizon=5):
    group = next(g for g in report["observations"] if g["key"] == key)
    return group, next(h for h in group["horizons"] if h["horizon"] == horizon)


def test_unrecommended_names_are_observed_apart_from_actual_picks(database):
    with connection.get_db() as db:
        # Day 0 has a pick. Days 1 and 2 have none. Day 2's label never arrives.
        ids = run(db, 0, frozen({"A": item(), "B": blank("INTEREST"), "C": blank("HOLD_OFF")}))
        for ticker, gross in zip("ABC", (4.04, 2.04, -5.96)):
            label(db, ids[ticker], 0, gross=gross, opening=150. if ticker == "B" else 100.)
        ids = run(db, 1, frozen({"A": blank("INTEREST"), "B": blank("UNAVAILABLE")}), "AB")
        label(db, ids["A"], 1, gross=-3.96)
        label(db, ids["B"], 1, gross=50)
        run(db, 2, frozen({"A": blank("INTEREST")}), "A")
        run(db, 6, frozen({"A": blank("INTEREST")}), "A")
        run(db, 7, frozen({"A": blank("INTEREST")}, status="unavailable"), "A")
        got = read(db, at(7))
    group, interest = observed(got, "INTEREST")
    assert (group["count"], group["days"], group["title"]) == (4, 4, "관심")
    assert [interest[k] for k in ("total", "valid", "missing", "waiting", "wins")] == [4, 2, 1, 1, 1]
    assert interest["avg_net_pct"] == pytest.approx(-1) and interest["win_rate_pct"] == 50
    _, held = observed(got, "HOLD_OFF")
    assert (held["valid"], held["avg_net_pct"], held["win_rate_pct"]) == (1, pytest.approx(-6), 0)
    assert observed(got, "INTEREST", 20)[1]["waiting"] == 4
    assert [g["key"] for g in got["observations"]] == ["INTEREST", "HOLD_OFF"]
    # Actual picks and grades are untouched by any of the above.
    assert [t["key"] for t in got["tiers"]] == ["BUY", "CONDITIONAL"]
    assert [r["ticker"] for r in got["recent"]] == ["A"] and cell(got)["total"] == 1
    assert cell(got)["avg_net_pct"] == pytest.approx(4)


def test_only_no_pick_days_still_report_observations(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": blank("HOLD_OFF")}), "A")
        label(db, ids["A"], 0)
        early, got = read(db, at(4, 44)), read(db, at(4))
    assert observed(early, "HOLD_OFF")[1]["missing"] == 1
    assert observed(got, "HOLD_OFF")[1]["valid"] == 1 and got["sessions"]["no_pick"] == 1
    assert got["recent"] == [] and all(t["count"] == 0 for t in got["tiers"])
    html = render(got)
    assert "추천이 아닌 관찰 기록" in html and "계좌 손익이 아니며" in html and "진입 조건 없이" in html
    assert "진입 보류</b> · 1건" in html and "<b>관심</b>" not in html and html.count("옆으로 밀어") == 1


def test_observation_rejects_an_unverified_label(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": blank("INTEREST")}), "A")
        label(db, ids["A"], 0, net_pct=9.)
        stats = observed(read(db, at(4)), "INTEREST")[1]
    assert (stats["valid"], stats["missing"], stats["avg_net_pct"]) == (0, 1, None)


def pairs_at(positions):
    return {DATES[i]: (1 + (i % 7) / 10, .5) for i in positions}


@pytest.mark.parametrize("horizon,positions,ready,windows", [
    (5, range(29), False, 6), (5, range(30), True, 6),
    (10, range(29), False, 3), (10, range(30), True, 3),
    (20, range(39), False, 2), (20, range(40), False, 2), (20, range(41), True, 3),
    (20, range(0, 78, 2), False, 4), (20, range(0, 80, 2), True, 4),
    (5, range(0), False, 0)])
def test_interval_needs_enough_days_and_separate_holding_periods(horizon, positions, ready, windows):
    got = results._interval(pairs_at(positions), horizon, DATES[:max(positions, default=-1) + 1])
    assert (got["status"] == "ready", got["windows"], got["days"]) == (ready, windows, len(positions))
    assert (got["ci_low_pct"] is not None) == (got["ci_high_pct"] is not None) == ready
    assert got["required_days"] == max(30, 2 * horizon)


def test_clustered_pairs_in_a_long_window_give_no_interval():
    got = results._interval(pairs_at(range(30)), 5, DATES[:250])
    assert (got["status"], got["days"], got["windows"], got["sessions"]) == ("insufficient", 30, 6, 250)
    assert got["ci_low_pct"] is got["mean_pct"] is None


def test_interval_reuses_shared_bootstrap_with_gaps_in_place():
    pairs = pairs_at([*range(12), *range(20, 45)])
    got = results._interval(pairs, 5, DATES[:50])
    deltas = [pairs[d][0] - pairs[d][1] if d in pairs else None for d in DATES[:50]]
    expected = metrics._comparison(deltas, 5)
    assert {k: got[k] for k in expected} == expected
    assert got["ci_low_pct"] < got["mean_pct"] < got["ci_high_pct"]
    assert (got["sessions"], got["from"], got["to"]) == (50, DATES[0], DATES[49])


def test_report_builds_a_capped_matured_session_grid(database, monkeypatch):
    with connection.get_db() as db:
        for i in range(42):
            if i in (5, 6):          # no run at all
                continue
            if i == 8:               # a recorded no-pick day also stays a gap
                run(db, i, frozen({}), "")
                continue
            ids = run(db, i, frozen({"A": item(), "B": blank("INTEREST")}), "AB")
            if i == 9:               # matured but missing
                continue
            for ticker, gross in (("A", 2.04 + i % 5), ("B", 1.04)):
                if i + 4 < 44:
                    label(db, ids[ticker], i, gross=gross)
        got = read(db, at(43))
        monkeypatch.setattr(results, "INTERVAL_SESSIONS", 32)
        capped = read(db, at(43))
    paired = cell(got)["paired"]
    interval = paired["interval"]
    # The latest matured entry is session 39. Sessions 40 and 41 are still waiting.
    assert (paired["days"], paired["first"], paired["last"]) == (36, DATES[0], DATES[39])
    assert (interval["sessions"], interval["from"], interval["to"]) == (40, DATES[0], DATES[39])
    assert interval["status"] == "ready" and interval["mean_pct"] == pytest.approx(paired["delta_pct"])
    assert cell(got)["waiting"] == 2 and cell(got)["missing"] == 1
    assert cell(got, horizon=10)["paired"]["interval"]["status"] == "insufficient"
    assert cell(got, "CONDITIONAL")["paired"]["interval"]["days"] == 0
    short = cell(capped)["paired"]
    assert short["days"] == 36 and short["interval"]["days"] == 30
    assert (short["interval"]["sessions"], short["interval"]["from"]) == (32, DATES[8])
    html = render(got)
    assert "95% 신뢰구간" in html and f"비교일 {DATES[0]} ~ {DATES[39]} 중 36일" in html
    assert "40거래일 중 36일" in html and "자동 변경하지 않습니다" in html


def test_insufficient_interval_is_stated(database):
    with connection.get_db() as db:
        assert cell(read(db, at(0)))["paired"]["interval"]["from"] is None
        ids = run(db, 0, frozen({"A": item()}), "A")
        label(db, ids["A"], 0)
        html = render(read(db, at(4)))
        value = read(db, at(4))
    value["tiers"][0]["horizons"][0]["paired"]["interval"].update(days=30, windows=6, sessions=250)
    assert "250거래일 중 일부 기간에 몰려" in render(value) and "몰려" not in html
    assert "신뢰구간 표본 부족" in html and "비교일 1 / 30일" in html and "1 / 3개" in html
    assert "95% 구간" not in html and "95% 신뢰구간" not in html


def render(value):
    env = Jinja2Templates(directory=str(Path(__file__).parents[1] / "web" / "templates")).env
    return env.get_template("validation/_recommendation_results.html").render(swing={"recommendations": value})


def test_partial_shows_frozen_levels_outcomes_and_escapes(database):
    with connection.get_db() as db:
        ids = run(db, 0, frozen({"A": item(reasons=["<script>x</script>"]),
                                 "B": item("CONDITIONAL"), "C": blank("INTEREST")}))
        label(db, ids["A"], 0)
        label(db, ids["B"], 0, opening=110.)
        label(db, ids["C"], 0)
        for i in range(5):
            mark(db, "A", i, 100., 95. if i == 2 else 104.04)
        value = read(db, at(4))
    html = render(value)
    assert "매수 추천" in html and "조건부 추천" in html and "매수 잠금" in html
    assert "$100.00" in html and "$98.00 ~ $102.00" in html and "+4.00%" in html
    assert "범위 밖이라 미체결" in html and "종가 기준 최대 하락 -5.00%" in html
    assert html.count("표를 옆으로 밀어 나머지 항목") == 1
    assert "10일(제시 기간)" in html and "같은 날 1일" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "None" not in html and "style=" not in html


def test_partial_empty_error_and_won_formats(database):
    with connection.get_db() as db:
        empty = read(db, at(0))
    assert "아직 추적한 추천 기록이 없습니다" in render(empty) and "옆으로 밀어" not in render(empty)
    assert "계산하지 못했습니다" in render({"error": True, "applied": False})
    with connection.get_db() as db:
        run(db, 0, frozen({"A": item()}), "A")
        value = {**read(db, at(0)), "market": "KRX"}
    value["recent"][0].update(reference=1234.5, low=1200, high=1240)
    value["sessions"]["rejected"] = 2
    html = render(value)
    assert "확인 부족 2일" in html and "확인하지 못한 2회" in html
    assert "1,234.50원" in html and "1,200원 ~ 1,240원" in html and "시가 확인 전" in html

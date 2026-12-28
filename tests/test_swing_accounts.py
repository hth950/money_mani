"""Account arithmetic against small hand-verifiable exchange tapes."""
from dataclasses import replace

import pytest

from scoring.swing_accounts import Asset, Bar, BASE, POLICIES, Policy, Session, matched_horizons, replay

A, B, C, D = (Asset("id:" + t, t, "^I") for t in "ABCD")
ROLL = Policy("roll", "분산", "base", 2)
SLOTS = Policy("slots", "집중", "base", 2, True)


def day(n, order=(A, B, C), *, price=100., index=100., overrides=None):
    marks = {a.instrument: Bar(price, price) for a in (A, B, C, D)}
    marks["^I"] = Bar(index, index)
    marks.update(overrides or {})
    return Session(f"2026-05-{n:02d}", {"base": order}, marks)


def test_policies_are_separate_and_match_design():
    assert POLICIES["US"][0] == POLICIES["KRX"][0] == BASE
    assert [(p.signal, p.horizon, p.concentrated) for p in POLICIES["KRX"]] == [
        ("base", 10, False), ("trendmix", 5, True), ("lowvol", 20, False)]
    assert [(p.signal, p.horizon, p.concentrated) for p in POLICIES["US"]] == [
        ("base", 10, False), ("base", 20, False), ("base", 20, True)]


def test_equal_cash_budget_covers_costs_and_paired_index():
    tape = [day(1, (A,), overrides={A.instrument: Bar(100., 120.), "^I": Bar(100., 105.)}),
            day(2, (), price=110., index=107.)]
    result = replay(ROLL, tape, 1)
    # 50% cash budget, cost inclusive. Both account and index pay on entry.
    assert result["net_pct"] == pytest.approx(50 * (110 / 101 - 1))
    assert result["index_pct"] == pytest.approx(50 * (107 / 101 - 1))
    assert result["vs_index_pct"] == pytest.approx(150 / 101)
    assert result["fees_pct"] == pytest.approx(50 / 101)
    assert result["drawdown_pct"] == pytest.approx(100 * (1 - (101 + 110) / (101 + 120)))
    assert result["recent"][0]["return_pct"] == pytest.approx(100 * (110 / 101 - 1))
    assert result["closed"] == result["buys"] == 1
    assert result["win_rate_pct"] == 100
    assert result["cash_pct"] == pytest.approx(100)
    assert result["realized_pct"] == pytest.approx(result["net_pct"])
    assert result["exposure_pct"] == pytest.approx(50 * (120 / 221 + 110 / 211))
    assert replay(ROLL, tape, 2)["net_pct"] < result["net_pct"]


def test_slots_never_spend_close_proceeds_at_open_or_replace_maturing_lot():
    tape = [day(1), day(2, (D, A, B, C), price=120., index=90.), day(3, (D,), price=120.)]
    at_close = replay(SLOTS, tape[:2], 0)
    assert at_close["closed"] == at_close["buys"] == 3
    assert at_close["blocked"] == 1
    assert at_close["net_pct"] == pytest.approx(20)
    assert at_close["index_pct"] == pytest.approx(-10)
    assert at_close["cash_pct"] == pytest.approx(100)
    assert not at_close["holdings"]
    tomorrow = replay(SLOTS, tape, 0)
    assert tomorrow["buys"] == 4
    assert tomorrow["holdings"][0]["ticker"] == "D"
    assert tomorrow["holdings"][0]["weight_pct"] == pytest.approx(100/3)
    assert tomorrow["cash_pct"] == pytest.approx(200/3)


def test_next_unheld_rank_is_used_only_if_there_is_a_free_slot():
    result = replay(SLOTS, [day(1, (A, B)), day(2, (B, A, C, D))], 0)
    assert result["closed"] == 2
    assert [h["ticker"] for h in result["holdings"]] == ["C"]
    assert result["repeated"] == 0
    assert result["buys"] == 3


def test_rolling_repeats_with_no_borrowing_and_independent_capital():
    tape = [day(1, (A,)), day(2, (A,), price=125.), day(3, (A,), price=150.)]
    roll = replay(ROLL, tape, 0)
    slots = replay(SLOTS, tape, 0)
    assert roll["entries"] == 3 and roll["repeated"] == 2
    assert roll["net_pct"] == pytest.approx(22.5)
    assert roll["realized_pct"] == pytest.approx(22.5)
    # Day 3 starts with .625, spends half of previous NAV (1.125), then collects .6.
    assert roll["cash_pct"] == pytest.approx(100 * (.625 - 1.125/2 + .6) / 1.225)
    assert slots["entries"] == 2 and slots["repeated"] == 0
    assert slots["net_pct"] == pytest.approx(25/3)
    assert replay(ROLL, tape, 0) == roll


def test_first_day_loss_is_counted_from_initial_equity_and_open_lots_not_closed():
    tape = [day(1, overrides={a.instrument: Bar(100, 80) for a in (A, B, C)})]
    result = replay(SLOTS, tape, 0)
    assert result["net_pct"] == pytest.approx(-20)
    assert result["drawdown_pct"] == pytest.approx(20)
    assert result["win_rate_pct"] is None
    assert result["closed"] == 0 and len(result["holdings"]) == 3
    assert result["realized_pct"] == 0
    assert result["holdings"][0]["remaining"] == 1


def test_index_follows_distinct_boards_and_same_remaining_cash_fraction():
    other = Asset("id:D", "D", "^J")
    tape = [day(1, (A, other), overrides={"^J": Bar(100, 130), "^I": Bar(100, 80)}),
            day(2, (A, other, B), overrides={"^J": Bar(100, 120), "^I": Bar(100, 90)})]
    r = replay(SLOTS, tape, 0)
    assert r["index_pct"] == pytest.approx(100 * ((.9 + 1.2 + .9) / 3 - 1))
    assert r["buys"] == 3 and r["entries"] == 2


@pytest.mark.parametrize("missing,reason", [(A.instrument, "price"), ("^I", "benchmark")])
def test_missing_required_mark_stops_before_any_partial_fill_or_exit(missing, reason):
    start = day(1, (A,))
    later = day(2, (B, C, D))
    del later.prices[missing]
    got = replay(SLOTS, [start, later, day(3)], 1)
    original = replay(SLOTS, [start], 1)
    assert got["pending"]["reason"] == reason
    assert got["pending"]["day"] == later.day
    assert got["sessions"] == 1
    assert got == {**original, "pending": got["pending"], "overdue": 1, "unpriced_days": 2}
    incomplete = replay(SLOTS, [replace(later, orders={"base": (B, A)})], 1)
    assert incomplete["net_pct"] is None and incomplete["buys"] == 0


def test_unknown_input_is_distinct_from_cash_signal_and_does_not_cancel_exits():
    unknown = replay(ROLL, [day(1, None)], 0)
    cash = replay(ROLL, [day(1, ())], 0)
    assert unknown["missing"] == 1 and unknown["net_pct"] is None
    assert cash["empty"] == 1 and cash["net_pct"] == 0
    result = replay(ROLL, [day(1), day(2, None, price=110)], 0)
    assert result["missing"] == 1 and result["closed"] == 3
    assert result["net_pct"] == pytest.approx(5)


def test_delay_cannot_enter_before_first_signal_and_ignores_current_ranking():
    tape = [day(1, (A,)), day(2, (B,), overrides={A.instrument: Bar(100, 150)}), day(3, (), price=130)]
    lag = replay(ROLL, tape, 0, delay=True)
    assert lag["entries"] == 2
    assert lag["path"][0]["net_pct"] == 0 and lag["missing"] == 0
    assert lag["recent"][0]["ticker"] == "A" and lag["recent"][0]["entry"] == tape[1].day
    assert lag["holdings"][0]["ticker"] == "B"
    assert replay(ROLL, tape[:1], 0, delay=True)["net_pct"] is None


def test_no_filling_with_fourth_if_first_looks_untradable():
    first = day(1, (A, B, C, D), overrides={A.instrument: Bar(100, 100, halted=True)})
    result = replay(SLOTS, [first], 0)
    assert result["unfilled"] == 1
    assert [h["ticker"] for h in result["holdings"]] == ["B", "C"]
    assert result["cash_pct"] == pytest.approx(100/3)


def test_verified_split_and_deferral_adjust_old_units_only():
    first = day(1, (A,))
    held = day(2, (A,), overrides={A.instrument: Bar(50, 50, split=2, halted=True)})
    last = day(3, (), price=55)
    result = replay(ROLL, [first, held, last], 0)
    assert result["deferred"] == 1 and result["unfilled"] == 1
    assert result["recent"][0]["exit"] == last.day
    assert result["net_pct"] == pytest.approx(5)
    split_day = day(2, (A,), overrides={A.instrument: Bar(50, 50, split=2)})
    assert replay(ROLL, [first, split_day, last], 0)["net_pct"] == pytest.approx(5)
    # The same unverified gap cannot silently erase half the position.
    pending = replay(ROLL, [first, day(2, (), price=50)], 0)["pending"]
    assert pending["reason"] == "discontinuity"


@pytest.mark.parametrize("bad", [0, -10, float("nan"), float("inf"), None, True])
def test_invalid_marks_never_become_zero_profit(bad):
    result = replay(ROLL, [day(1, overrides={A.instrument: Bar(bad, 90)})], 0)
    assert result["net_pct"] is None and result["pending"]["ticker"] == A.ticker


def test_bad_rank_or_clock_or_cost_fails_closed():
    with pytest.raises(ValueError):
        replay(SLOTS, [day(1, (A, A))], 0)
    with pytest.raises(ValueError):
        replay(SLOTS, [day(1), day(1)], 0)
    with pytest.raises(ValueError):
        replay(ROLL, [day(1)], -1)
    with pytest.raises(ValueError):
        replay(ROLL._replace(horizon=0), [day(1)], 0)


def test_exactly_matched_horizons_exclude_incomplete_dates_together():
    tape = [day(i, (A,) if i <= 2 else (), price=99.+i) for i in range(1, 21)]
    result = matched_horizons(tape, 1)
    assert result["trades"] == result["days"] == result["immature"] == 1
    assert [r["mean_pct"] for r in result["rows"]] == pytest.approx(
        [100*(close/101-1) for close in (104, 109, 119)])
    assert result["rows"][2]["vs_10_pct"] == pytest.approx(1000/101)
    assert result["rows"][2]["better_days"] == 1
    del tape[16].prices[A.instrument]
    missing = matched_horizons(tape, 1)
    assert missing["days"] == 0 and missing["pending"] == 1
    assert all(r["mean_pct"] is None for r in missing["rows"])


def test_matched_returns_give_one_vote_per_day_regardless_of_selection_size():
    tape = [day(1, (A,)), day(2, (A, B, C), price=110)]
    tape += [day(i, (), price=110) for i in range(3, 22)]
    result = matched_horizons(tape, 0)
    assert result["days"] == 2 and result["trades"] == 4
    assert [r["mean_pct"] for r in result["rows"]] == pytest.approx([5, 5, 5])
    assert [r["vs_10_pct"] for r in result["rows"]] == pytest.approx([0, 0, 0])


def test_maturing_unpriced_lots_are_distinct_from_later_unprocessed_days():
    tape = [day(1), day(2, ()), day(3, ())]
    tape[1].prices[B.instrument] = Bar(140, 110, ticker="changed")
    result = replay(SLOTS, tape, 0)
    assert result["pending"]["ticker"] == "B"
    assert result["overdue"] == 3 and result["unpriced_days"] == 2
    assert result["closed"] == 0 and result["through"] == tape[0].day

"""Rank orders for the research accounts: signal, no signal and missing evidence stay distinct."""

from copy import deepcopy
import math
from statistics import fmean, pstdev

import pytest

from market_data.swing_prices import BENCH
from scoring import swing_account_rules as rules
from scoring.swing_ranking import rank

KS, KQ = "^KS11", "^KQ11"
NONE = {"base": None, "trendmix": None, "lowvol": None, "common": None}


def path(ret20, ret5=0., wobble=0., last=100.):
    """21 closes with exact endpoints. Wobble moves alternate closes before the last five sessions."""
    start, middle = last / (1 + ret20), last / (1 + ret5)
    early = [start + (middle - start) * i / 15 for i in range(16)]
    late = [middle + (last - middle) * i / 5 for i in range(1, 6)]
    early[1:15] = [p * (1 + wobble * (-1) ** i) for i, p in enumerate(early[1:15])]
    return [*early, *late[:-1], last]


def index(ret20, up=True):
    """60 index closes with the requested 20-session return and trend state."""
    tail = path(ret20)
    return [tail[0] * (.8 if up else 1.5)] * 39 + tail


def change(prices, n=20):
    return prices[-1] / prices[-1 - n] - 1


def member(ticker, prices, board="KOSPI", bench=None, liquidity=10, iid=None):
    return dict(ticker=ticker, instrument_id=iid or "ID:" + ticker, board=board, benchmark=BENCH[board],
                close=prices[-1], liquidity=liquidity, ret20=change(prices), index_ret20=change(bench))


def krx(up=True):
    """E trails its KOSDAQ benchmark but beats KOSPI. F falls. Both remain in the scored pool."""
    closes = {KS: index(.02, up), KQ: index(.10, up),
              "A": path(.30, .20, .05), "B": path(.12, -.02, .002), "C": path(.10, .01, .01),
              "D": path(.25, .02, .03), "E": path(.08, .0, .001), "F": path(-.05, -.01, .004)}
    boards = dict.fromkeys("ABCF", "KOSPI") | dict.fromkeys("DE", "KOSDAQ")
    return [member(t, closes[t], boards[t], closes[BENCH[boards[t]]]) for t in "ABCDEF"], closes


def expected_mix(members, closes, common=False):
    def z(values):
        avg, sd = fmean(values), pstdev(values)
        return [(v - avg) / sd if sd else 0 for v in values]

    excess = [m["ret20"] - change(closes[KS if common else m["benchmark"]]) for m in members]
    tails = [closes[m["ticker"]][-21:] for m in members]
    vol = z([pstdev([b / a - 1 for a, b in zip(t, t[1:])]) for t in tails])
    ret5 = z([change(t, 5) for t in tails])
    score = {m["ticker"]: x - .5 * v - .5 * r for m, x, v, r in zip(members, z(excess), vol, ret5)}
    picked = [m["ticker"] for m, x in zip(members, excess) if x > 0 and m["ret20"] > 0]
    return tuple(sorted(picked, key=score.get, reverse=True))


def test_each_krx_rule_matches_its_formula():
    members, closes = krx()
    out = rules.rank_session("KRX", members, closes)
    assert list(out) == ["base", "trendmix", "lowvol", "common"]
    assert out["base"] == ("A", "D", "B", "C")
    assert out["base"] == tuple(r.ticker for r in rank("KRX", [{**m, "eligible": True} for m in members])
                                if r.arm == "B")
    assert out["trendmix"] == expected_mix(members, closes)
    assert out["common"] == expected_mix(members, closes, common=True)
    assert out["trendmix"] != out["base"]
    assert "E" in out["common"] and "E" not in out["trendmix"]
    vol = {t: pstdev([b / a - 1 for a, b in zip(closes[t], closes[t][1:])]) for t in "ABCDEF"}
    assert out["lowvol"] == tuple(sorted(vol, key=vol.get))


def test_unqualified_members_still_set_the_standard_scores():
    # Alone, B's larger excess return decides. F's deep loss compresses that axis,
    # so A's calmer path wins although F itself can never be selected.
    ks = index(.0)
    closes = {KS: ks, "A": path(.10, 0, .001), "B": path(.13, 0, .012), "F": path(-.50, 0, .001)}
    pool = [member(t, closes[t], bench=ks) for t in "ABF"]
    pair = rules.rank_session("KRX", pool[:2], closes)["trendmix"]
    full = rules.rank_session("KRX", pool, closes)["trendmix"]
    assert pair == expected_mix(pool[:2], closes) == ("B", "A")
    assert full == expected_mix(pool, closes) == ("A", "B")


def test_trend_off_is_no_signal_and_does_not_need_member_prices():
    members, closes = krx(up=False)
    out = rules.rank_session("KRX", members, closes)
    assert out["trendmix"] == out["common"] == ()
    assert len(out["base"]) == 4 and len(out["lowvol"]) == 6
    del closes["A"], closes[KQ]
    out = rules.rank_session("KRX", members, closes)
    assert out["trendmix"] == out["common"] == () and out["lowvol"] is None


def test_trend_average_covers_exactly_sixty_closes_and_equality_is_off():
    members, closes = krx()
    flat = [m | {"index_ret20": 0.} for m in members if m["board"] == "KOSPI"]
    for level in (100., 2345.67, .1):
        closes[KS] = [level] * 60
        assert rules.rank_session("KRX", flat, closes)["trendmix"] == ()
    # A 61st close would reverse the answer if it entered the average.
    closes[KS] = [1e9] + [99.] + [100.] * 59
    assert rules.rank_session("KRX", flat, closes)["trendmix"]
    closes[KS] = [1.] + [101.] + [100.] * 59
    assert rules.rank_session("KRX", flat, closes)["trendmix"] == ()


def test_only_the_required_lookback_is_read():
    members, closes = krx()
    before = rules.rank_session("KRX", members, closes)
    longer = {t: [math.nan, -1, None, *p] for t, p in closes.items()}
    assert rules.rank_session("KRX", members, longer) == before
    assert rules.rank_session("KRX", members, {t: tuple(p) for t, p in closes.items()}) == before


def test_short_kospi_history_blocks_only_trend_rules():
    members, closes = krx()
    whole = rules.rank_session("KRX", members, closes)
    for bad in (closes[KS][1:], closes[KS][:-1] + [math.nan], [0, *closes[KS][1:]], None, 5):
        out = rules.rank_session("KRX", members, closes | {KS: bad})
        assert out == whole | {"trendmix": None, "common": None}
    del closes[KS]
    assert rules.rank_session("KRX", members, closes) == whole | {"trendmix": None, "common": None}


def test_kosdaq_history_blocks_only_the_board_benchmark_rule():
    members, closes = krx()
    whole = rules.rank_session("KRX", members, closes)
    shifted = closes[KQ][:-1] + [closes[KQ][-1] * 1.01]
    for bad in (closes[KQ][-20:], shifted):
        assert rules.rank_session("KRX", members, closes | {KQ: bad}) == whole | {"trendmix": None}
    kospi_only = [m for m in members if m["board"] == "KOSPI"]
    del closes[KQ]
    out = rules.rank_session("KRX", kospi_only, closes)
    assert out["trendmix"] == out["common"] == expected_mix(kospi_only, closes)


def test_stored_index_return_must_agree_with_kospi_closes():
    members, closes = krx(up=False)
    members[0]["index_ret20"] += .001
    out = rules.rank_session("KRX", members, closes)
    assert out["trendmix"] is None and out["common"] is None
    assert out["base"] and out["lowvol"]


@pytest.mark.parametrize("damage", [
    lambda m, c: c.pop("F"),
    lambda m, c: c.update(F=c["F"][1:]),
    lambda m, c: c.update(F=c["F"][1:] + [c["F"][-1]]),
    lambda m, c: c.update(F=[*c["F"][:9], 0, *c["F"][10:]]),
    lambda m, c: c.update(F=[*c["F"][:9], math.inf, *c["F"][10:]]),
    lambda m, c: c.update(F=[*c["F"][:9], "100", *c["F"][10:]]),
    lambda m, c: m[5].update(close=m[5]["close"] * 1.001),
    lambda m, c: m[5].update(close=None),
    lambda m, c: m[5].update(ret20=m[5]["ret20"] + 1e-6),
])
def test_one_unverified_member_never_leaves_a_silent_subset(damage):
    members, closes = krx()
    base = rules.rank_session("KRX", members, closes)["base"]
    damage(members, closes)
    assert rules.rank_session("KRX", members, closes) == NONE | {"base": base}


def test_storage_rounding_is_tolerated():
    members, closes = krx()
    before = rules.rank_session("KRX", members, closes)
    stored = [m | {k: round(m[k], 11) for k in ("close", "ret20", "index_ret20")} for m in members]
    assert rules.rank_session("KRX", stored, closes) == before


@pytest.mark.parametrize("value", [None, math.nan, math.inf, -1, True, "0.1"])
def test_unusable_stored_returns_block_only_dependent_rules(value):
    members, closes = krx()
    whole = rules.rank_session("KRX", members, closes)
    members[4]["index_ret20"] = value
    assert rules.rank_session("KRX", members, closes) == whole | {"base": None, "trendmix": None}
    members[4]["ret20"] = value
    assert rules.rank_session("KRX", members, closes) == NONE


@pytest.mark.parametrize("change_row", [
    {"ticker": "A"}, {"instrument_id": "ID:A"}, {"ticker": ""}, {"instrument_id": None},
    {"board": "KOSDAQ"}, {"board": "NASDAQ", "benchmark": "^GSPC"}, {"board": None, "benchmark": None},
    {"liquidity": 0}, {"liquidity": math.nan}, {"liquidity": None}, {"eligible": 0},
])
@pytest.mark.parametrize("up", [True, False])
def test_bad_identity_or_tie_break_fails_every_rule(change_row, up):
    members, closes = krx(up)
    members[1].update(change_row)
    assert rules.rank_session("KRX", members, closes) == NONE


def test_empty_or_malformed_input():
    members, closes = krx()
    for bad in ([], None, "A", [None], [{}]):
        assert rules.rank_session("KRX", bad, closes) == NONE
        assert rules.rank_session("US", bad, closes) == {"base": None}
    base = rules.rank_session("KRX", members, closes)["base"]
    for bad in (None, {}, []):
        assert rules.rank_session("KRX", members, bad) == NONE | {"base": base}
    with pytest.raises(ValueError, match="unknown market"):
        rules.rank_session("KOSPI", members, closes)


def test_strict_qualification_gives_no_signal_while_lowvol_still_ranks():
    ks = index(.10)
    closes = {KS: ks, "A": path(.10), "B": path(.05, 0, .01), "C": path(-.10, 0, .02)}
    out = rules.rank_session("KRX", [member(t, closes[t], bench=ks) for t in "ABC"], closes)
    assert out["base"] == out["trendmix"] == out["common"] == ()
    assert set(out["lowvol"]) == set("ABC")
    # Beating a falling index is not enough without a positive return.
    ks = [50.] * 39 + path(-.20)
    closes = {KS: ks, "A": path(0.), "B": path(-.10)}
    assert closes[KS][-1] > fmean(closes[KS])
    out = rules.rank_session("KRX", [member(t, closes[t], bench=ks) for t in "AB"], closes)
    assert out["base"] == out["trendmix"] == out["common"] == ()


def test_ties_use_liquidity_then_instrument_id():
    ks, same = index(.02), path(.10, .01, .01)
    closes = {KS: ks} | dict.fromkeys("WXYZ", same)
    members = [member("W", same, bench=ks, liquidity=5, iid="1"),
               member("X", same, bench=ks, liquidity=7, iid="3"),
               member("Y", same, bench=ks, liquidity=7, iid="2"),
               member("Z", same, bench=ks, liquidity=9, iid="4")]
    for pool in (members, members[::-1]):
        out = rules.rank_session("KRX", pool, closes)
        assert set(out.values()) == {("Z", "Y", "X", "W")}


def test_offsetting_scores_tie_despite_float_noise():
    # With two members every standard score is +1 or -1, so 1 - .5 - .5 ties exactly.
    ks = index(.0)
    for i in range(120, 150):  # Several of these leave a residue near 1e-16.
        closes = {KS: ks, "A": path(.13 + i / 997, .02 + i / 991, .03 + i / 9973),
                  "B": path(.10 + i / 1009, .01, .001 + i / 99991)}
        for a, b, expected in ((5, 9, ("B", "A")), (9, 5, ("A", "B"))):
            pool = [member("A", closes["A"], bench=ks, liquidity=a),
                    member("B", closes["B"], bench=ks, liquidity=b)]
            out = rules.rank_session("KRX", pool, closes)
            assert out["trendmix"] == out["common"] == expected


def test_us_uses_only_the_stored_price_rule():
    us = [dict(ticker=t, instrument_id=t, board=b, benchmark="^GSPC", close=10., liquidity=q,
               ret20=r, index_ret20=.01)
          for t, b, q, r in (("Z", "NYSE", 16, .08), ("C", "NASDAQ", 12, .08), ("B", "NYSE", 12, .08),
                             ("A", "NYSE", 15, .079), ("D", "NYSE", 999, .01), ("E", "NYSE", 999, -.1))]
    for closes in ({}, None):
        assert rules.rank_session("US", us, closes) == {"base": ("Z", "B", "C", "A")}
    us[5]["ret20"] = None
    assert rules.rank_session("US", us, {}) == {"base": None}


def test_order_independent_and_inputs_unchanged():
    members, closes = krx()
    before = deepcopy((members, closes))
    out = rules.rank_session("KRX", members, closes)
    assert rules.rank_session("KRX", members[::-1], closes) == out
    assert (members, closes) == before


def test_benchmarks_match_the_price_collector():
    assert {b: s for boards in rules.BENCHMARKS.values() for b, s in boards.items()} == BENCH

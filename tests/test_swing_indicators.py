"""Regression cases for corporate actions outside the 21-bar price window."""
from datetime import datetime

import pandas as pd
import pytest

from market_data import swing_indicators as basis
from market_data.calendar import completed_sessions
from pipeline import swing_holdings, swing_inputs, swing_session
from scoring.entry_risk_scorer import EntryRiskScorer
from tests.test_swing_session import DAY, E, prices

NOW = datetime.fromisoformat("2026-12-24T14:15:00+00:00")


def history(count=140):
    sessions = completed_sessions("US", NOW, count)
    bars = pd.DataFrame({"Open": 99., "High": 102., "Low": 98., "Close": 100.,
                         "Volume": 1600., "Amount": 160000., "Stock Splits": 0.},
                        index=pd.to_datetime(sessions))
    bars.attrs.update(price_basis="as_traded", source="test")
    return bars, sessions


def split(raw, location, ratio):
    day = raw.index[location]
    old = raw.index < day
    raw.loc[old, ["Open", "High", "Low", "Close"]] *= ratio
    raw.loc[old, "Volume"] /= ratio
    raw.loc[day, "Stock Splits"] = ratio


@pytest.mark.parametrize("actions", [[(-23, 8.)], [(-122, 4.)], [(-22, .1)], [(-90, 4.), (-40, .25)]])
def test_only_bars_before_each_split_are_converted(actions):
    raw, sessions = history()
    expected = raw[basis.FIELDS].copy()
    for pos, multiple in actions:
        split(raw, pos, multiple)
    saved = raw.copy()
    payload = swing_inputs.encode_bars(raw)
    frame = swing_inputs.decode_bars(payload)
    normalized, evidence = basis.for_indicators(frame, payload["actions"], sessions)
    pd.testing.assert_frame_equal(normalized, expected)
    pd.testing.assert_frame_equal(raw, saved)
    pd.testing.assert_frame_equal(frame, saved[basis.FIELDS])
    assert evidence["trimmed"] == 0 and evidence["from"] == sessions[0]
    assert evidence["splits"] == [{"date": sessions[i], "factor": multiple} for i, multiple in actions]
    assert normalized.Close.iloc[-1] == raw.Close.iloc[-1]


def test_split_inside_price_window_must_still_quarantine_candidate():
    raw, sessions = history()
    split(raw, -21, 4.)
    assert swing_inputs.swing_universe._quality(raw, sessions) == "recent_split"
    with pytest.raises(ValueError, match="unverified_recent"):
        basis.for_indicators(raw, basis.action_evidence(raw), sessions)


@pytest.mark.parametrize("issue", ["missing_factor", "already_adjusted", "wrong_ratio", "missing_flag",
                                   "unmarked_jump", "mismatch", "invalid_number", "missing_date"])
def test_only_the_sound_suffix_reaches_the_indicator(issue):
    raw, sessions = history()
    day = raw.index[-40]
    if issue == "missing_factor":
        raw["Corporate Action"] = raw.index == day
    elif issue == "already_adjusted":
        raw.attrs["price_basis"] = "adjusted"
        raw.loc[day, "Stock Splits"] = 8
    elif issue == "wrong_ratio":
        raw.loc[day, "Stock Splits"] = 4
    elif issue == "missing_flag":
        raw.loc[day, "Stock Splits"] = float("nan")
    elif issue == "unmarked_jump":
        split(raw, -40, 8)
        raw.loc[day, "Stock Splits"] = 0
    elif issue == "mismatch":
        raw["Provider Mismatch"] = raw.index == day
    elif issue == "invalid_number":
        raw.loc[day, "Stock Splits"] = -1
    else:
        raw = raw.drop(day)
    data, meta = basis.for_indicators(raw, basis.action_evidence(raw), sessions)
    assert len(data) == (39 if issue in ("mismatch", "missing_flag", "missing_date") else 40)
    assert meta["reason"] and not meta["splits"] and data.Close.eq(100.).all()
    pd.testing.assert_frame_equal(data.tail(21), raw[basis.FIELDS].tail(21))


def test_discarded_pre_split_bars_are_not_reported_as_converted():
    raw, dates = history()
    split(raw, -32, 8.)
    raw.loc[raw.index[-33], "Provider Mismatch"] = True
    data, meta = basis.for_indicators(raw, basis.action_evidence(raw), dates)
    assert meta["reason"] == "provider_mismatch" and meta["splits"] == []
    assert meta["from"] == dates[-32] and len(data) == 32


def test_old_split_does_not_create_false_technical_signals():
    def assess(with_split):
        inputs = prices("US", DAY, {"SNDK": .15}, NOW)
        original = inputs.pop("bars")["SNDK"]
        original["Stock Splits"] = 0.
        original.attrs["price_basis"] = "as_traded"
        if with_split:
            split(original, -23, 8.)
        inputs["prices"] = {"SNDK": swing_inputs.encode_bars(original)}
        class CheckBars(E):
            def evaluate(self, market, ticker, frame, **kw):
                assert frame.Close.iloc[-24] < 120
                assert frame.Volume.iloc[-24] == 1_000_000
                return super().evaluate(market, ticker, frame, **kw)
        members, ranks = swing_session.assess(inputs, {}, "US", NOW, CheckBars(), [], EntryRiskScorer())
        return members[0], ranks
    control, before = assess(False)
    result, after = assess(True)
    assert control["action"] == result["action"] == "OBSERVE"
    assert control["risk"] == result["risk"] and control["comparison"] == result["comparison"]
    assert control["close_history"] == result["close_history"] and before == after
    assert result["indicator_history"]["splits"][0]["factor"] == 8


def test_holding_entry_price_is_never_rebased():
    raw, dates = history()
    split(raw, -40, 8.)
    def value(entry):
        return swing_holdings._bars("US", DAY, {"entry_date": dates[entry], "ticker": "SNDK"},
                                    {"board": "NASDAQ"}, NOW, lambda *a, **kw: raw, None)
    frame, quote = value(-25)
    assert frame.Close.eq(100.).all() and quote["price"] == 100.
    assert quote["indicator_history"]["splits"] == [{"date": dates[-40], "factor": 8.}]
    with pytest.raises(ValueError, match="unverified_holding_period"):
        value(-60)


def test_new_basis_is_part_of_the_prospective_policy(monkeypatch):
    original, spec, _ = swing_inputs.policy("US")
    assert spec["indicator_history"] == basis.VERSION
    monkeypatch.setattr(basis, "VERSION", "hypothetical_change")
    assert original != swing_inputs.policy("US")[0]

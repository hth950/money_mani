from dataclasses import replace
from datetime import datetime, timezone
import json

import numpy as np
import pandas as pd
import pytest

from backtester.engine import BacktestEngine, WARMUP_BARS
from scoring.swing_comparator import LegacyComparator, StrategyRetestEvidence
from strategy.models import Strategy
from strategy.registry import StrategyRegistry
from utils.config_loader import load_config

AS_OF = datetime(2026, 12, 24, 19, tzinfo=timezone.utc)


def _bars():
    index = pd.bdate_range(end="2026-12-28", periods=320)
    close = np.linspace(95, 110, 320) + 3 * np.sin(np.arange(320) / 6)
    return pd.DataFrame(
        {"Open": close - 0.2, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 10_000},
        index=index,
    )


def _strategy(name, *, category="breakout", status="validated_v2", side="entry", value=10):
    return Strategy(
        name=name, description="", source="test", category=category, status=status,
        rules={side: [{"condition": "threshold", "indicator": "Close", "direction": "above", "value": value}]},
        indicators=[], parameters={},
    )


def _comparator(strategies, *, market="US", evidence=None, buy_threshold=2, sell_threshold=2):
    config = load_config("scoring.yaml")
    config["consensus"] = {"buy_threshold": buy_threshold, "sell_threshold": sell_threshold, "min_categories": 2}
    config["ensemble"]["use_diversity_scorer"] = False
    return LegacyComparator(market, strategies=strategies, config=config,
                            evidence=StrategyRetestEvidence() if evidence is None else evidence)


def test_buy_consensus_uses_grouped_votes_and_exposes_unthresholded_score(monkeypatch):
    strategies = [_strategy("A"), _strategy("A copy", category="momentum"), _strategy("B", value=20)]
    comparator = _comparator(strategies)
    seen = []

    def score(_ticker, bars):
        seen.append(bars.index[-1])
        return {"score": 0.4, "details": {}}

    monkeypatch.setattr(comparator.technical, "score", score)
    result = comparator.evaluate("US", "ABC", _bars(), as_of=AS_OF, flow=None, news=0)
    assert seen == [pd.Timestamp("2026-12-24")]  # NYSE early close at 18:00 UTC.
    assert result["buy_votes"] == 2 and result["buy_consensus"]
    assert result["score"] == pytest.approx(0.45)
    assert not result["sell_consensus"]
    details = result["details"]
    assert not details["passes_historical_threshold"]
    assert len(details["raw_votes"]["BUY"]) == 3
    assert details["grouped_votes"]["BUY"][0]["members"] == ["A", "A copy"]
    assert details["axis_availability"]["flow"]["status"] == "not_applicable"
    assert details["axis_availability"]["intel"] == {
        "source": "frozen_news_direction", "status": "available", "value": 0.0, "score": 0.5,
    }
    assert details["axis_availability"]["macro"]["status"] == "unavailable"


def test_exact_duplicate_bollinger_rules_leave_two_raw_sell_votes():
    registry = StrategyRegistry()
    names = ["볼린저 밴드 수축 돌파", "볼린저 스퀴즈 (KC 안쪽)"]
    comparator = _comparator([registry.load(name) for name in names])

    # End before the latest price has recovered above the middle Bollinger band.
    bars = _bars()
    bars.loc["2026-12-24", ["Open", "High", "Low", "Close"]] = [70, 71, 69, 70]
    result = comparator.evaluate("US", "ABC", bars, as_of=AS_OF, flow=None, news=None)
    assert [item["name"] for item in result["details"]["raw_votes"]["SELL"]] == names
    assert result["sell_votes"] == 1 and not result["sell_consensus"]
    assert result["score"] is None


def test_missing_or_failing_strategy_cannot_trigger_entry():
    good = _strategy("A")
    bad = replace(good, name="incomplete", indicators=[{"type": "sma"}])
    result = _comparator([good, bad], buy_threshold=1).evaluate(
        "US", "ABC", _bars(), as_of=AS_OF, flow=None, news=None,
    )
    assert result["buy_consensus"] and result["score"] is None
    assert result["details"]["strategy_errors"] == {"incomplete": "KeyError"}
    invalid = _comparator([good], buy_threshold=1).evaluate(
        "US", "ABC", pd.DataFrame(), as_of=AS_OF, flow=None, news=None,
    )
    assert invalid["score"] is None and not invalid["buy_consensus"]


def _evidence():
    execution = BacktestEngine.for_market("US").execution_policy("US", WARMUP_BARS, _strategy("New"))
    bt = {
        "id": 7, "strategy_name": "New", "ticker": "ABC", "market": "US",
        "period": "2025-01-02~2026-10-02", "is_valid": 1, "num_trades": 10,
        "validation_policy_json": json.dumps({"execution": execution}),
        "created_at": "2026-12-01 10:00:00",
    }
    windows = [
        {
            "train_start": "2025-01-02", "train_end": "2025-12-31",
            "test_start": start, "test_end": end, "valid": True,
            "train_trades": 10, "test_trades": 2, "train_return": 1.0, "train_sharpe": 1.0,
            "test_return": 0.1, "test_sharpe": 0.5,
        }
        for start, end in (
            ("2026-01-02", "2026-02-02"), ("2026-02-03", "2026-03-03"), ("2026-03-04", "2026-04-03"),
        )
    ]
    wf = {
        "id": 2, "strategy_name": "New", "ticker": "ABC", "market": "US",
        "created_at": "2026-12-02T00:00:00Z", "total_windows": 3,
        "valid_windows": 3, "is_overfit": 0, "min_windows": 3,
        "windows_json": json.dumps({"execution": execution, "windows": windows}),
    }
    return bt, wf, windows, execution


def test_retest_evidence_is_strictly_symbol_and_point_in_time_and_never_votes():
    backtest, walk, _, _ = _evidence()
    later = {**backtest, "id": 9, "created_at": "2027-01-01T00:00:00Z", "is_valid": 0}
    comparator = _comparator(
        [_strategy("New", status="testing")], evidence=StrategyRetestEvidence([backtest, later], [walk]),
        buy_threshold=1,
    )
    result = comparator.evaluate("US", "ABC", _bars(), as_of=AS_OF, flow=None, news=None)
    evidence = result["details"]["evidence"]["retest"]["New"]
    assert evidence["ready_for_review"] and evidence["backtest"]["id"] == 7
    assert result["score"] is None and result["buy_votes"] == 0
    other = comparator.evaluate("US", "XYZ", _bars(), as_of=AS_OF, flow=None, news=None)
    assert not other["details"]["evidence"]["retest"]["New"]["ready_for_review"]


@pytest.mark.parametrize("test_start,test_end", [("2026-02-01", "2026-03-03"), ("2026-02-03", "2026-12-10")])
def test_retest_rejects_overlapping_or_unpublished_windows(test_start, test_end):
    bt, wf, windows, execution = _evidence()
    windows[1].update(test_start=test_start, test_end=test_end)
    wf["windows_json"] = json.dumps({"execution": execution, "windows": windows})
    evidence = StrategyRetestEvidence([bt], [wf])
    result = evidence.report("US", "ABC", "New", as_of=pd.Timestamp(AS_OF), last_completed=AS_OF.date())
    assert result["backtest"]["ready"]
    assert not result["walk_forward"]["ready"]
    assert not result["ready_for_review"]


def test_reads_persisted_retest_evidence_from_a_read_only_database(monkeypatch, tmp_path):
    from web.db import connection

    path = tmp_path / "evidence.db"
    monkeypatch.setattr(connection, "DB_PATH", path)
    connection.init_db()
    backtest, walk, _, _ = _evidence()
    with connection.get_db() as db:
        for table, row in (("backtest_results", backtest), ("walk_forward_results", walk)):
            columns = ", ".join(row)
            placeholders = ", ".join("?" for _ in row)
            db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(row.values()))

    evidence = StrategyRetestEvidence.from_database("US", ["New"], min_windows=3, path=path)
    result = evidence.report("US", "ABC", "New", as_of=pd.Timestamp(AS_OF), last_completed=AS_OF.date())
    assert result["source"] == "persisted_as_of"
    assert result["ready_for_review"]


@pytest.mark.parametrize("metric,value", [
    ("test_sharpe", -1.0), ("test_sharpe", 0), ("test_return", -.07), ("test_return", 0),
])
def test_legacy_approval_and_no_overfit_flag_cannot_mask_losing_forward_legs(metric, value):
    bt, wf, windows, execution = _evidence()
    for w in windows:
        w.update(train_sharpe=-1, **{metric: value})
    wf["windows_json"] = json.dumps({"execution": execution, "windows": windows})
    evidence = StrategyRetestEvidence([bt], [wf])
    c = _comparator([_strategy("New")], evidence=evidence)
    result = c.evaluate("US", "ABC", _bars(), as_of=AS_OF, flow=None, news=None)
    check = result["details"]["evidence"]["retest"]["New"]
    assert check["backtest"]["ready"] and check["walk_forward"]["window_checks_passed"]
    assert not check["ready_for_review"] and not check["walk_forward"]["ready"]
    assert result["buy_votes"] == 1  # reference E still measures the predeclared rules


def test_incompatible_execution_costs_cannot_qualify_a_rule():
    bt, wf, windows, execution = _evidence()
    bt["validation_policy_json"] = json.dumps({"execution": {**execution, "commission": .002}})
    wf["windows_json"] = json.dumps({"execution": {**execution, "commission": .001}, "windows": windows})
    result = StrategyRetestEvidence([bt], [wf]).report(
        "US", "ABC", "New", as_of=pd.Timestamp(AS_OF), last_completed=AS_OF.date())
    assert result["walk_forward"]["ready"] and result["backtest"]["ready"]
    assert not result["matching_execution"] and not result["ready_for_review"]


@pytest.mark.parametrize("change", [
    {"model": "long_only_next_open_v1"}, {"commission": None}, {"commission": float("nan")},
    {"slippage": -0.01}, {"initial_capital": 0}, {"equity_basis": "first_mark"},
    {"exit_policy": "with_stops"}, {"terminal_position": "forced_sale"},
])
def test_even_matching_stale_or_incomplete_execution_cannot_qualify(change):
    bt, wf, windows, execution = _evidence()
    execution.update(change)
    bt["validation_policy_json"] = json.dumps({"execution": execution})
    wf["windows_json"] = json.dumps({"execution": execution, "windows": windows})
    result = StrategyRetestEvidence([bt], [wf]).report(
        "US", "ABC", "New", as_of=pd.Timestamp(AS_OF), last_completed=AS_OF.date())
    assert not result["backtest"]["ready"] and not result["walk_forward"]["ready"]
    assert not result["ready_for_review"]


def test_latest_evidence_sorts_offsets_and_filters_future_rows():
    bt, _, _, _ = _evidence()
    rows = [{**bt, "id": 10, "created_at": "2026-12-02T11:00:00+09:00"},
            {**bt, "id": 11, "created_at": "2026-12-02T03:00:00+00:00"},
            {**bt, "id": 12, "created_at": "2026-12-02T03:00:00Z"},
            {**bt, "id": 13, "created_at": "2027-01-02T03:00:00Z"}]
    latest, _ = StrategyRetestEvidence(rows).latest_by_strategy(pd.Timestamp("2026-12-02T04:00Z"))
    assert latest["New"]["US", "ABC"]["id"] == 12


def test_review_requires_current_rules_even_if_the_name_and_both_historical_reports_match():
    bt, wf, _, _ = _evidence()
    evidence = StrategyRetestEvidence([bt], [wf])
    results = []
    for rule in (_strategy("New", value=11), replace(_strategy("New"), parameters={"position_size": .2})):
        comparator = _comparator([rule], evidence=evidence)
        data = comparator.evaluate("US", "ABC", _bars(), as_of=AS_OF, flow=None, news=None)
        check = data["details"]["evidence"]["retest"]["New"]
        assert check["matching_execution"] and not check["matching_strategy"]
        assert not check["ready_for_review"]
        results.append(comparator.policy_digest)
    assert results[0] != results[1]


def test_legacy_missing_annual_lookback_is_not_counted_as_a_quiet_vote():
    rule = replace(_strategy("annual"), indicators=[
        {"type": "roc", "period": 252, "column": "close", "output_name": "ROC_252"}],
        rules={"entry": [{"condition": "threshold", "indicator": "ROC_252", "direction": "above", "value": 0}]})
    model = _comparator([rule, _strategy("ready")], buy_threshold=1)
    partial = model.evaluate("US", "ABC", _bars().tail(135), as_of=AS_OF, flow=None, news=None)
    assert partial["details"]["strategy_errors"] == {"annual": "indicator_input_missing"}
    assert partial["score"] is None and partial["buy_votes"] == 1
    full = model.evaluate("US", "ABC", _bars(), as_of=AS_OF, flow=None, news=None)
    assert full["details"]["strategy_errors"] == {} and full["score"] is not None

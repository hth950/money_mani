"""Tests for append-only validation evidence and readiness reconciliation."""

import json
from types import SimpleNamespace

import pytest

from backtester.engine import BacktestEngine, WARMUP_BARS
from strategy.models import Strategy
from web.db import connection, migrate
from web.services.backtest_evidence_service import BacktestEvidenceService
from web.services.backtest_service import BacktestService


class _Registry:
    def __init__(self, strategies):
        self.strategies = {strategy.name: strategy for strategy in strategies}

    def list_strategies(self):
        return list(self.strategies)

    def load(self, name):
        return self.strategies[name]


def _strategy(name, status="validated_v2", strategy_type="indicator"):
    return Strategy(
        name=name,
        description="",
        source="test",
        category="factor" if strategy_type == "factor" else "trend",
        status=status,
        rules={},
        indicators=[],
        parameters={},
        market="KRX",
        strategy_type=strategy_type,
    )


def _policy(market="KRX", *, windows=None):
    policy = {"execution": BacktestEngine.for_market(market).execution_policy(market, WARMUP_BARS, _strategy("ready"))}
    if windows is not None:
        policy["windows"] = windows
    return json.dumps(policy)


def _windows(valid):
    return [
        {"valid": idx < valid, "train_trades": 1, "test_trades": int(idx < valid),
         "train_start": "2023-01-03", "train_end": "2023-12-28",
         "test_start": f"2024-{idx + 1:02}-05", "test_end": f"2024-{idx + 1:02}-25",
         "train_return": .03, "train_sharpe": .9, "test_return": .015, "test_sharpe": .8}
        for idx in range(4)
    ]


@pytest.fixture
def evidence_db(tmp_path, monkeypatch):
    db_path = tmp_path / "evidence.db"
    monkeypatch.setattr(connection, "DB_PATH", db_path)
    connection.init_db()
    migrate.run_schema_migrations()
    return db_path


def test_schema_contains_canonical_walk_forward_and_decision_tables(evidence_db):
    # This also guards against semicolons inside schema comments breaking the
    # deliberately simple schema.sql statement splitter.
    migrate.run_schema_migrations()
    with connection.get_db() as db:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        wf_columns = {
            row[1] for row in db.execute("PRAGMA table_info(walk_forward_results)")
        }
        bt_columns = {
            row[1] for row in db.execute("PRAGMA table_info(backtest_results)")
        }
    assert {"walk_forward_results", "decision_events", "decision_outcomes"} <= tables
    assert {"train_days", "min_windows", "overfit_threshold"} <= wf_columns
    assert {
        "avg_holding_days",
        "annual_trade_rate",
        "validation_policy_json",
    } <= bt_columns


def test_evidence_report_uses_latest_rows_without_promoting_status(evidence_db):
    ready = _strategy("ready")
    below = _strategy("below")
    factor = _strategy("factor-draft", status="draft", strategy_type="factor")
    registry = _Registry([ready, below, factor])

    with connection.get_db() as db:
        for strategy in (ready, below, factor):
            db.execute(
                "INSERT INTO strategies(name, status, rules_json, indicators_json, parameters_json) "
                "VALUES (?, ?, '{}', '[]', '{}')",
                (strategy.name, strategy.status),
            )

        # A stale invalid row for K0 is superseded by the later valid row.  The
        # latest five tickers therefore have a 20% recorded pass rate.
        for created_at, ticker, valid in [
            ("2026-01-01", "K0", 0),
            ("2026-01-02", "K0", 1),
            ("2026-01-02", "K1", 0),
            ("2026-01-02", "K2", 0),
            ("2026-01-02", "K3", 0),
            ("2026-01-02", "K4", 0),
        ]:
            db.execute(
                """INSERT INTO backtest_results
                   (strategy_name, ticker, market, is_valid, created_at, period,
                    num_trades, avg_holding_days, annual_trade_rate, validation_policy_json)
                   VALUES ('ready', ?, 'KRX', ?, ?, '2023-01-03~2024-05-31', 9, 8.0, 4.0, ?)""",
                (ticker, valid, created_at, _policy()),
            )
        for idx in range(5):
            db.execute(
                "INSERT INTO backtest_results(strategy_name, ticker, market, is_valid) "
                "VALUES ('below', ?, 'KRX', 0)",
                (f"B{idx}",),
            )
        db.execute(
            """INSERT INTO walk_forward_results
               (strategy_name, ticker, market, total_windows, valid_windows,
                is_overfit, min_windows, windows_json)
               VALUES ('ready', 'K0', 'KRX', 4, 3, 0, 3, ?)""",
            (_policy(windows=_windows(3)),),
        )

    service = BacktestEvidenceService(
        registry,
        min_tested_tickers=5,
        min_ticker_pass_rate=0.20,
    )
    report = service.build_report()
    by_name = {row["name"]: row for row in report["strategies"]}

    assert by_name["ready"]["evidence_state"] == "ready"
    assert by_name["ready"]["backtest"]["history_rows"] == 6
    assert by_name["ready"]["backtest"]["latest_results"] == 5
    assert by_name["ready"]["backtest"]["pass_rate"] == 0.2
    assert by_name["below"]["evidence_state"] == "backtest_below_threshold"
    assert by_name["factor-draft"]["evidence_state"] == "not_claimed"
    assert report["summary"]["validation_claims"] == 2
    assert report["summary"]["evidence_ready"] == 1
    assert report["summary"]["attention_required"] == 1
    assert report["summary"]["factor_drafts_without_backtests"] == 1

    # Reporting is read-only: no YAML/DB status is promoted or rewritten.
    with connection.get_db() as db:
        statuses = dict(db.execute("SELECT name, status FROM strategies").fetchall())
    assert statuses == {
        "ready": "validated_v2",
        "below": "validated_v2",
        "factor-draft": "draft",
    }


def test_walk_forward_overfit_is_not_ready(evidence_db):
    strategy = _strategy("overfit")
    with connection.get_db() as db:
        db.execute(
            "INSERT INTO strategies(name, status) VALUES ('overfit', 'validated_v2')"
        )
        for idx in range(5):
            db.execute(
                """INSERT INTO backtest_results
                   (strategy_name, ticker, market, is_valid, avg_holding_days,
                    annual_trade_rate, validation_policy_json, num_trades, period)
                   VALUES ('overfit', ?, 'KRX', 1, 8.0, 4.0, ?, 10, '2023-01-03~2024-05-31')""",
                (f"K{idx}", _policy()),
            )
        db.execute(
            """INSERT INTO walk_forward_results
               (strategy_name, ticker, market, total_windows, valid_windows,
                is_overfit, overfit_reason, min_windows, windows_json)
               VALUES ('overfit', 'K0', 'KRX', 4, 4, 1, 'degradation', 3, ?)""",
            (_policy(windows=_windows(4)),),
        )

    row = BacktestEvidenceService(
        _Registry([strategy]), min_ticker_pass_rate=0.20
    ).build_report()["strategies"][0]
    assert row["evidence_state"] == "walk_forward_overfit"
    assert not row["evidence_ready"]


def test_legacy_is_valid_rows_cannot_become_policy_ready(evidence_db):
    strategy = _strategy("legacy")
    with connection.get_db() as db:
        db.execute(
            "INSERT INTO strategies(name, status) VALUES ('legacy', 'validated_v2')"
        )
        for idx in range(5):
            # Legacy rows have a recorded is_valid bit but no threshold policy,
            # holding-period, or annual-trade metadata to audit that claim.
            db.execute(
                "INSERT INTO backtest_results(strategy_name, ticker, market, is_valid, num_trades) "
                "VALUES ('legacy', ?, 'KRX', 1, 10)",
                (f"K{idx}",),
            )
        db.execute(
            """INSERT INTO walk_forward_results
               (strategy_name, ticker, market, total_windows, valid_windows,
                is_overfit, min_windows)
               VALUES ('legacy', 'K0', 'KRX', 4, 4, 0, 3)"""
        )

    row = BacktestEvidenceService(
        _Registry([strategy]), min_ticker_pass_rate=0.20
    ).build_report()["strategies"][0]
    assert row["evidence_state"] == "legacy_backtest_evidence"
    assert not row["backtest"]["supported"]
    assert not row["evidence_ready"]


def test_yaml_alias_migration_compares_canonical_strategy_name(evidence_db, monkeypatch):
    canonical = _strategy("canonical", status="draft")

    class AliasRegistry:
        def list_strategies(self):
            return ["alias-filename", "second-alias"]

        def load(self, _name):
            return canonical

    with connection.get_db() as db:
        db.execute("INSERT INTO strategies(name, status) VALUES ('canonical', 'draft')")

    monkeypatch.setattr(migrate, "StrategyRegistry", AliasRegistry)
    migrate.migrate_yaml_strategies()
    migrate.migrate_yaml_strategies()

    with connection.get_db() as db:
        assert db.execute(
            "SELECT COUNT(*) FROM strategies WHERE name='canonical'"
        ).fetchone()[0] == 1


def test_new_backtests_store_the_policy_needed_for_audit(evidence_db):
    with connection.get_db() as db:
        strategy_id = db.execute(
            "INSERT INTO strategies(name, status) VALUES ('new-result', 'testing')"
        ).lastrowid

    result = SimpleNamespace(
        strategy_name="new-result",
        ticker="AAA",
        period="2020-01-01~2026-01-01",
        total_return=0.2,
        sharpe_ratio=0.5,
        max_drawdown=-0.2,
        win_rate=0.45,
        num_trades=30,
        is_valid=True,
        trades=[],
        avg_holding_days=8.5,
        annual_trade_rate=5.0,
    )
    BacktestService()._store_result(strategy_id, result, "KRX")

    with connection.get_db() as db:
        row = db.execute(
            """SELECT avg_holding_days, annual_trade_rate,
                      validation_policy_json
               FROM backtest_results WHERE strategy_name='new-result'"""
        ).fetchone()
    assert row[0:2] == (8.5, 5.0)
    assert "min_ticker_pass_rate" in json.loads(row[2])


def test_latest_evidence_cannot_pass_using_other_markets_or_no_trade_windows(evidence_db):
    strategy = _strategy("both")
    strategy.market = "ALL"
    with connection.get_db() as db:
        db.execute("INSERT INTO strategies(name, status) VALUES ('both', 'validated_v2')")
        db.execute(
            """INSERT INTO backtest_results (strategy_name, ticker, market, is_valid, num_trades,
                   avg_holding_days, annual_trade_rate, validation_policy_json)
               VALUES ('both', 'K0', 'KRX', 1, 20, 8, 4, ?)""", (_policy(),),
        )
        db.executemany(
            """INSERT INTO walk_forward_results (strategy_name, ticker, market, total_windows,
                   valid_windows, is_overfit, min_windows, windows_json)
               VALUES ('both', 'K0', ?, 4, 3, 0, 3, ?)""",
            [("KRX", _policy(windows=_windows(0))), ("US", _policy("US", windows=_windows(3)))],
        )
    service = BacktestEvidenceService(_Registry([strategy]), min_tested_tickers=1)
    result = service.build_report()["strategies"][0]
    assert result["evidence_ready"] is False
    assert result["evidence_by_market"]["KRX"]["walk_forward"]["usable_latest_results"] == 0
    assert result["evidence_by_market"]["US"]["walk_forward"]["usable_latest_results"] == 1
    assert service.build_report(market="US")["strategies"][0]["backtest"]["latest_results"] == 0


@pytest.mark.parametrize("invalid", ["other_ticker", "negative", "overlap", "mismatched_fee", "unpublished"])
def test_evidence_report_enforces_shared_symbol_and_window_gate(evidence_db, invalid):
    strategy = _strategy("incomplete")
    windows = _windows(3)
    if invalid == "negative":
        windows[1]["test_return"] = -.25
    elif invalid == "overlap":
        windows[1]["test_start"] = windows[0]["test_end"]
    elif invalid == "unpublished":
        windows[2]["test_end"] = "2099-01-02"
    policy = json.loads(_policy(windows=windows))
    if invalid == "mismatched_fee":
        policy["execution"]["commission"] += .001
    with connection.get_db() as db:
        db.execute("INSERT INTO strategies(name, status) VALUES ('incomplete', 'validated_v2')")
        db.execute(
            """INSERT INTO backtest_results (strategy_name, ticker, market, is_valid, num_trades,
                   period, avg_holding_days, annual_trade_rate, validation_policy_json)
               VALUES ('incomplete', 'K0', 'KRX', 1, 20, '2023-01-03~2024-05-31', 8, 4, ?)""",
            (_policy(),),
        )
        db.execute(
            """INSERT INTO walk_forward_results (strategy_name, ticker, market, total_windows,
                   valid_windows, is_overfit, min_windows, windows_json)
               VALUES ('incomplete', ?, 'KRX', 4, 3, 0, 3, ?)""",
            ("K1" if invalid == "other_ticker" else "K0", json.dumps(policy)),
        )
    row = BacktestEvidenceService(_Registry([strategy]), min_tested_tickers=1).build_report()["strategies"][0]
    assert row["backtest"]["supported"]
    assert row["walk_forward"]["passing_latest_results"] == 0
    assert row["evidence_state"] == "insufficient_walk_forward"


def test_cli_walk_forward_result_is_readable_without_losing_dates_or_rounding_to_zero(evidence_db, monkeypatch):
    import sys
    from backtester.walk_forward import WalkForwardResult, WindowResult
    from scripts import walk_forward_validate as cli

    strategy = _strategy("cli")
    engine = BacktestEngine.for_market("KRX")
    execution = engine.execution_policy("KRX", WARMUP_BARS, strategy)
    windows = [WindowResult(window_idx=i, **data) for i, data in enumerate(_windows(3))]
    for window in windows[:3]:
        window.train_sharpe = .0004
        window.test_sharpe = .00025
    windows[3].test_sharpe = float("nan")
    result = WalkForwardResult(
        strategy.name, "K0", windows=windows, total_windows=4, valid_windows=3, execution_policy=execution,
    )
    with connection.get_db() as db:
        db.execute("INSERT INTO strategies(name, status) VALUES ('cli', 'validated_v2')")
        db.execute(
            """INSERT INTO backtest_results (strategy_name, ticker, market, is_valid, num_trades,
                   period, avg_holding_days, annual_trade_rate, validation_policy_json)
               VALUES ('cli', 'K0', 'KRX', 1, 20, '2023-01-03~2024-05-31', 8, 4, ?)""",
            (json.dumps({"execution": execution}),),
        )
    monkeypatch.setattr(cli.StrategyRegistry, "get_validated", lambda self: [strategy])
    monkeypatch.setattr(cli, "KRXFetcher", lambda **_: SimpleNamespace(get_ohlcv=lambda *a: None))
    monkeypatch.setattr(cli.WalkForwardValidator, "validate", lambda *args, **kw: result)
    monkeypatch.setattr(sys, "argv", ["walk_forward_validate.py", "--tickers", "K0"])
    cli.main()
    with connection.get_db() as db:
        raw = db.execute("SELECT windows_json FROM walk_forward_results WHERE ticker='K0'").fetchone()[0]
        data = json.loads(raw)
        assert data["windows"][1]["test_end"] == "2024-02-25"
        assert data["windows"][0]["test_sharpe"] == .00025
        assert data["windows"][3]["test_sharpe"] is None and "NaN" not in raw
    report = BacktestEvidenceService(_Registry([strategy]), min_tested_tickers=1)
    assert report.build_report()["strategies"][0]["evidence_ready"]
    strategy.parameters["position_size"] = .5
    changed = report.build_report()["strategies"][0]
    assert not changed["evidence_ready"] and changed["evidence_state"] == "legacy_backtest_evidence"

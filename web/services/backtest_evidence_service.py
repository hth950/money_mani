"""Read-only reconciliation of strategy claims and stored validation evidence.

This service deliberately never promotes a strategy or rewrites historical
results.  It reports whether the current YAML/DB status claim is supported by
the latest persisted backtest and walk-forward rows.
"""

from __future__ import annotations

from collections import Counter

import pandas as pd

from backtester.engine import strategy_signature
from scoring.retest_evidence import StrategyRetestEvidence, last_completed_session
from strategy.registry import StrategyRegistry
from utils.config_loader import load_config
from web.db.connection import get_db


VALIDATED_STATUSES = frozenset({"validated", "validated_v2"})


class BacktestEvidenceService:
    """Build a deterministic, non-mutating validation-readiness report."""

    def __init__(
        self,
        registry: StrategyRegistry | None = None,
        *,
        min_tested_tickers: int = 5,
        min_walk_forward_tickers: int = 1,
        min_walk_forward_windows: int = 3,
        min_ticker_pass_rate: float | None = None,
    ):
        self.registry = registry or StrategyRegistry()
        self.min_tested_tickers = max(int(min_tested_tickers), 1)
        self.min_walk_forward_tickers = max(int(min_walk_forward_tickers), 1)
        self.min_walk_forward_windows = max(int(min_walk_forward_windows), 3)
        if min_ticker_pass_rate is None:
            try:
                thresholds = load_config().get("backtest", {}).get(
                    "validation_thresholds", {}
                )
                min_ticker_pass_rate = float(
                    thresholds.get("min_ticker_pass_rate", 0.20)
                )
            except Exception:
                min_ticker_pass_rate = 0.20
        self.min_ticker_pass_rate = min(max(float(min_ticker_pass_rate), 0.0), 1.0)

    def _load_strategies(self) -> tuple[list, list[dict]]:
        strategies = []
        errors = []
        seen = set()
        for registry_name in self.registry.list_strategies():
            try:
                strategy = self.registry.load(registry_name)
            except Exception as exc:
                errors.append({"registry_name": registry_name, "error": str(exc)})
                continue
            if strategy.name in seen:
                continue
            seen.add(strategy.name)
            strategies.append(strategy)
        return strategies, errors

    def _assess_market(self, strategy, db_status, market, bt_rows, wf_rows, bt_history, wf_history, *,
                       evidence, as_of):
        # Keep the cross-symbol coverage requirement, but require the same
        # ticker to have both kinds of evidence under the same fill policy.
        cutoff = last_completed_session(market, as_of) if bt_rows or wf_rows else None
        signature = strategy_signature(strategy)
        by_symbol = {
            ticker: evidence.report(
                market, ticker, strategy.name, as_of=as_of, last_completed=cutoff, current_signature=signature,
            )
            for ticker in {row["ticker"] for row in (*bt_rows, *wf_rows)}
        }
        tested_count = len(bt_rows)
        valid_count = sum(
            row["is_valid"] == 1 and (row["num_trades"] or 0) > 0 for row in bt_rows
        )
        audited_bt = [
            row for row in bt_rows
            if row["avg_holding_days"] is not None
            and row["annual_trade_rate"] is not None
            and by_symbol[row["ticker"]]["backtest"]["auditable"]
        ]
        pass_rate = valid_count / tested_count if tested_count else 0.0
        policy_auditable = len(audited_bt) == tested_count and tested_count > 0
        backtest_supported = (
            tested_count >= self.min_tested_tickers
            and pass_rate >= self.min_ticker_pass_rate
            and valid_count > 0
            and policy_auditable
        )
        checks = [by_symbol[row["ticker"]] for row in wf_rows]
        usable_wf = [check for check in checks if check["walk_forward"]["usable"]]
        overfit_wf = [check for check in usable_wf if check["walk_forward"]["overfit"] == 1]
        passing_wf = [check for check in usable_wf if check["ready_for_review"]]
        walk_forward_supported = len(passing_wf) >= self.min_walk_forward_tickers and not overfit_wf

        reason = ""
        if strategy.status not in VALIDATED_STATUSES:
            state = "not_claimed"
            reason = f"YAML status {strategy.status!r} does not claim validation"
        elif db_status != strategy.status:
            state = "status_mismatch"
            reason = f"YAML status {strategy.status!r} differs from DB status {db_status!r}"
        elif not bt_rows:
            state = "missing_backtest"
            reason = f"no persisted {market} backtest result exists"
        elif tested_count < self.min_tested_tickers:
            state = "insufficient_backtest_coverage"
            reason = f"{market} backtests cover {tested_count} tickers, minimum {self.min_tested_tickers}"
        elif pass_rate < self.min_ticker_pass_rate or not valid_count:
            state = "backtest_below_threshold"
            reason = f"{market} pass rate is {pass_rate:.1%}, minimum {self.min_ticker_pass_rate:.1%} with a passing ticker"
        elif not policy_auditable:
            state = "legacy_backtest_evidence"
            reason = f"current {market} execution policy exists for {len(audited_bt)}/{tested_count} latest backtests"
        elif not wf_rows:
            state = "missing_walk_forward"
            reason = f"no persisted {market} walk-forward result exists"
        elif overfit_wf:
            state = "walk_forward_overfit"
            reason = f"{len(overfit_wf)} usable {market} walk-forward result(s) flag overfit"
        elif len(passing_wf) < self.min_walk_forward_tickers:
            state = "insufficient_walk_forward"
            reason = (f"matched positive {market} walk-forward coverage is {len(passing_wf)}, "
                      f"minimum {self.min_walk_forward_tickers}")
        else:
            state = "ready"

        return {
            "evidence_state": state,
            "evidence_ready": state == "ready",
            "reasons": [reason] if reason else [],
            "backtest": {
                "history_rows": bt_history,
                "latest_results": tested_count,
                "valid_latest_results": valid_count,
                "invalid_latest_results": tested_count - valid_count,
                "pass_rate": round(pass_rate, 6),
                "policy_auditable_latest_results": len(audited_bt),
                "supported": backtest_supported,
                "latest_at": max((row["created_at"] or "" for row in bt_rows), default=None),
            },
            "walk_forward": {
                "history_rows": wf_history,
                "latest_results": len(wf_rows),
                "usable_latest_results": len(usable_wf),
                "passing_latest_results": len(passing_wf),
                "overfit_latest_results": len(overfit_wf),
                "supported": walk_forward_supported,
                "latest_at": max((row["created_at"] or "" for row in wf_rows), default=None),
            },
        }

    def build_report(self, *, include_unclaimed: bool = True, market: str | None = None) -> dict:
        """Return YAML/DB/backtest/walk-forward evidence without changing state."""
        if market is not None and market not in {"KRX", "US"}:
            raise ValueError("market must be KRX or US")
        strategies, load_errors = self._load_strategies()

        with get_db() as db:
            db_statuses = {
                row["name"]: row["status"]
                for row in db.execute("SELECT name, status FROM strategies").fetchall()
            }
            backtest_rows = [
                dict(row)
                for row in db.execute(
                    """SELECT id, strategy_name, ticker, UPPER(market) AS market, period, is_valid, num_trades,
                              avg_holding_days, annual_trade_rate,
                              validation_policy_json, created_at
                       FROM backtest_results
                       ORDER BY created_at, id"""
                ).fetchall()
            ]
            walk_forward_rows = [
                dict(row)
                for row in db.execute(
                    """SELECT id, strategy_name, ticker, UPPER(market) AS market, total_windows, windows_json,
                              valid_windows, is_overfit, overfit_reason,
                              min_windows, created_at
                       FROM walk_forward_results
                       ORDER BY created_at, id"""
                ).fetchall()
            ]

        bt_history = Counter((row["strategy_name"], row["market"]) for row in backtest_rows)
        wf_history = Counter((row["strategy_name"], row["market"]) for row in walk_forward_rows)
        as_of = pd.Timestamp.now(tz="UTC")
        evidence = StrategyRetestEvidence(
            backtest_rows, walk_forward_rows, min_windows=self.min_walk_forward_windows,
        )
        latest_backtests, latest_walk_forward = evidence.latest_by_strategy(as_of)

        report_rows = []
        for strategy in strategies:
            claims_validation = strategy.status in VALIDATED_STATUSES
            if not include_unclaimed and not claims_validation:
                continue

            strategy_market = strategy.market.upper()
            allowed_markets = (strategy_market,) if strategy_market in {"KRX", "US"} else ("KRX", "US")
            markets = [venue for venue in allowed_markets if market is None or venue == market]
            if not markets:
                continue

            db_status = db_statuses.get(strategy.name)
            by_market = {}
            for venue in markets:
                bt_rows = [row for key, row in latest_backtests.get(strategy.name, {}).items()
                           if key[0] == venue]
                wf_rows = [row for key, row in latest_walk_forward.get(strategy.name, {}).items()
                           if key[0] == venue]
                by_market[venue] = self._assess_market(
                    strategy, db_status, venue, bt_rows, wf_rows,
                    bt_history[(strategy.name, venue)], wf_history[(strategy.name, venue)], evidence=evidence, as_of=as_of,
                )
            evidence_market = max(markets, key=lambda venue: (
                by_market[venue]["evidence_ready"],
                by_market[venue]["backtest"]["supported"],
                by_market[venue]["backtest"]["latest_results"],
                by_market[venue]["walk_forward"]["usable_latest_results"],
            ))
            report_rows.append({
                "name": strategy.name,
                "market": strategy.market,
                "category": strategy.category,
                "strategy_type": strategy.strategy_type,
                "yaml_status": strategy.status,
                "db_status": db_status,
                "status_match": db_status == strategy.status,
                "claims_validation": claims_validation,
                "evidence_market": evidence_market,
                "evidence_by_market": by_market,
                **by_market[evidence_market],
            })

        state_counts = Counter(row["evidence_state"] for row in report_rows)
        validation_rows = [row for row in report_rows if row["claims_validation"]]
        yaml_names = {strategy.name for strategy in strategies}

        return {
            "generated_at": as_of.isoformat(),
            "policy": {
                "min_tested_tickers": self.min_tested_tickers,
                "min_ticker_pass_rate": self.min_ticker_pass_rate,
                "min_walk_forward_tickers": self.min_walk_forward_tickers,
                "default_min_walk_forward_windows": self.min_walk_forward_windows,
                "latest_result_per_market_ticker": True,
            },
            "summary": {
                "yaml_strategies": len(strategies),
                "reported_strategies": len(report_rows),
                "validation_claims": len(validation_rows),
                "evidence_ready": sum(row["evidence_ready"] for row in validation_rows),
                "attention_required": sum(
                    not row["evidence_ready"] for row in validation_rows
                ),
                "status_mismatches": sum(not row["status_match"] for row in report_rows),
                "factor_drafts_without_backtests": sum(
                    row["strategy_type"] == "factor"
                    and row["yaml_status"] == "draft"
                    and row["backtest"]["latest_results"] == 0
                    for row in report_rows
                ),
                "states": dict(sorted(state_counts.items())),
                "orphaned_backtest_strategy_names": sorted(
                    set(latest_backtests) - yaml_names
                ),
                "orphaned_walk_forward_strategy_names": sorted(
                    set(latest_walk_forward) - yaml_names
                ),
                "strategy_load_errors": load_errors,
            },
            "limitations": [
                "readiness is evidence reporting only and never changes a strategy status",
                "legacy backtest rows without validation_policy_json are counted as recorded but not policy-auditable",
                "passing walk-forward results require a matching valid backtest on the same symbol and policy",
                "held-out windows must be disjoint with positive mean return and mean Sharpe",
            ],
            "strategies": sorted(report_rows, key=lambda row: row["name"]),
        }

"""Only a complete, pre-decision, reproducible turnover check may revise a US screen."""
from datetime import datetime, timedelta, timezone
import json

import pandas as pd
import pytest

from market_data import swing_universe as universe, swing_us_turnover as us
from pipeline import swing_inputs as inputs
from web.db import connection
from web.services import swing_store as store

DAY = "2026-12-24"
WEEK = "2026-12-21"
NOW = datetime(2026, 12, 24, 13, 45, tzinfo=timezone.utc)
START = NOW - timedelta(minutes=14)
SESSIONS = us.completed_sessions("US", NOW, 21)


def bars():
    frame = pd.DataFrame({"Open": 98., "High": 102., "Low": 97., "Close": 100.,
                          "Volume": 500000., "Amount": 50e6}, index=pd.DatetimeIndex(SESSIONS))
    frame.attrs.update(evidence_id=3, observed_at=store.iso(START))
    return frame


@pytest.mark.parametrize("fault", ["truncated", "duplicate", "out_of_order", "nan", "volume",
                                    "currency", "low", "high", "divergent"])
def test_dates_units_and_paired_ohlc_are_checked(fault):
    frame = bars()
    other = bars()
    if fault == "truncated":
        other = other.iloc[:-1]
    elif fault == "duplicate":
        other.index = list(other.index[:-1]) + [other.index[-2]]
        other.index = pd.DatetimeIndex(other.index)
    elif fault == "out_of_order":
        other = other.iloc[::-1]
    else:
        col, x = {"nan": ("Amount", float("nan")), "volume": ("Volume", 0),
                  "currency": ("Amount", 50000), "low": ("Low", 99),
                  "high": ("High", 99), "divergent": ("Close", 98.)}[fault]
        other.loc[other.index[4], col] = x
    with pytest.raises(ValueError):
        us.confirm_frame(frame, other, SESSIONS)


def test_amount_confirmation_cannot_cross_tickers_or_evidence_versions():
    frame = bars().drop(columns="Amount")
    proof = dict(us.confirm_frame(frame, bars(), SESSIONS), instrument_id="US:1",
                 quote_evidence_id=3, observed_at=store.iso(NOW))
    with pytest.raises(ValueError, match="identity"):
        us.attach(frame, {"instrument_id": "US:2"}, proof)
    with pytest.raises(ValueError, match="identity"):
        us.attach(frame, {"instrument_id": "US:1"}, dict(proof, quote_evidence_id=4))
    assert "Amount" not in frame
    us.attach(frame, {"instrument_id": "US:1"}, proof)
    assert frame["Amount"].eq(50e6).all() and frame.attrs["observed_at"] == store.iso(NOW)


@pytest.mark.parametrize("col,wrong", [("Open", 98.006), ("Close", 99.99), ("Volume", 474999.)])
def test_turnover_recovery_checks_prior_half_day_even_when_within_one_percent(col, wrong):
    frame, raw = bars().drop(columns="Amount"), bars()
    raw.loc["2026-11-27", col] = wrong
    with pytest.raises(ValueError, match="confirmation_price_disagreement"):
        us.confirm_frame(frame, raw, SESSIONS)
    raw.loc["2026-11-27", col] = frame.loc["2026-11-27", col]
    raw.loc["2026-11-30", col] = wrong
    assert us.confirm_frame(frame, raw, SESSIONS)["source"] == us.SOURCE


def test_half_day_price_comparison_keeps_real_sub_cent_precision():
    frame, raw = bars().drop(columns="Amount"), bars()
    frame.loc["2026-11-27", "Open"] = 99.05000305175781  # binary32 for 99.05
    raw.loc["2026-11-27", "Open"] = 99.045
    assert us.confirm_frame(frame, raw, SESSIONS)["source"] == us.SOURCE
    frame.loc["2026-11-27", "Open"] = 99.0501
    with pytest.raises(ValueError, match="confirmation_price_disagreement"):
        us.confirm_frame(frame, raw, SESSIONS)


def test_sensitivity_allows_only_strictly_separated_membership():
    frame = bars()
    frame.loc[frame.index[-10:], "Amount"] = 55e6
    band = us.sensitivity(frame)
    assert band == {"lower": 49_250_000, "upper": 52_500_000, "outside": 10}
    records = [{"ticker": str(t), "turnover_range": band} for t in range(30)]
    rest = {"ticker": "extra", "turnover_range": {"lower": 48e6, "upper": 49e6, "outside": 0}}
    assert us.boundary([*records, rest], records)["confirmed"]
    rest["turnover_range"]["upper"] = band["lower"]
    assert not us.boundary([*records, rest], records)["confirmed"]
    rest["turnover_range"]["upper"] = 50e6
    assert not us.boundary([*records, rest], records)["confirmed"]
    assert not us.boundary(records + [{"ticker": "unchecked"}], records)["confirmed"]


@pytest.fixture
def original(monkeypatch, tmp_path):
    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "week.sqlite")
    with connection.get_db() as db:
        store.ensure_schema(db)
        universe.ensure_schema(db)
        evidence = json.dumps({"candidates": [{"liquidity_method": us.PROXY}]})
        db.execute("""INSERT INTO swing_weekly_universe VALUES
            ('US',?,'2026-12-23',?,'available','[]','[]',?)""", (WEEK, store.iso(START), evidence))
    return dict(original_at=store.iso(START), observed_at=store.iso(NOW))


def test_atomic_preparation_rejects_duplicate_timestamp_or_late_write(original):
    payload = {"status": "available"}
    end = NOW + timedelta(minutes=30)
    assert inputs.save_preparation("US", DAY, "v", payload, NOW, end)
    with pytest.raises(ValueError, match="duplicate"):
        inputs.save_preparation("US", DAY, "v", payload, NOW, end, revision=original)
    assert not inputs.save_preparation("US", DAY, "v", payload, end+timedelta(seconds=1), end, revision=original)
    with connection.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM swing_weekly_confirmations").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM swing_preparations").fetchone()[0] == 1
        assert us.pending(db, DAY, NOW)
        assert not us.pending(db, DAY, end)


def test_week_already_used_cannot_be_reopened(original):
    with connection.get_db() as db:
        db.execute("""INSERT INTO swing_runs (market,session_date,version,cutoff_at,decided_at,state,reason,details_json)
                      VALUES ('US','2026-12-23','v',?,?,'complete','','{}')""", (store.iso(START), store.iso(START)))
        assert not us.pending(db, DAY, NOW)
        with pytest.raises(ValueError, match="source_changed"):
            us.persist(db, DAY, original, NOW)


def test_confirmed_pages_resume_only_with_same_time_and_identity(original, monkeypatch):
    calls = []
    def page(ticker, sessions, board):
        calls.append(ticker)
        if ticker == "RETRY" and len(calls) == 2:
            raise RuntimeError("provider unavailable")
        return bars()

    monkeypatch.setattr(us, "_page", page)
    old = bars().drop(columns="Amount")
    def proof(t, identity="US:1", now=NOW, evidence=3):
        return us._proof((DAY, original["original_at"], t),
                         {"instrument_id": identity, "quote_evidence_id": evidence}, old,
                         SESSIONS, "NASDAQ", lambda: now, NOW+timedelta(minutes=28))
    first = proof("STABLE")
    with pytest.raises(RuntimeError):
        proof("RETRY")
    with connection.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM swing_us_amount_checks").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM swing_weekly_confirmations").fetchone()[0] == 0
    assert proof("STABLE", now=NOW+timedelta(minutes=6)) == first
    assert proof("RETRY")["ticker"] == "RETRY"
    assert calls == ["STABLE", "RETRY", "RETRY"]
    with pytest.raises(ValueError):
        proof("STABLE", identity="US:2")
    with pytest.raises(ValueError):
        proof("STABLE", evidence=4)
    with pytest.raises(ValueError):
        proof("STABLE", now=START)
    with pytest.raises(ValueError):
        proof("STABLE", now=NOW+timedelta(minutes=28))


def test_bulk_confirmation_spreads_quote_requests(monkeypatch):
    waits=[]
    monkeypatch.setattr(us, "_kis_history", lambda *args: bars())
    monkeypatch.setattr(us.time, "sleep", waits.append)
    us._page("ABC", SESSIONS, "NYSE")
    assert len(waits)==1 and 0 < waits[0] <= 1.05

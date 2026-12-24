from contextlib import contextmanager
from types import SimpleNamespace

import pandas as pd
import pytest

from market_data import krx_fetcher, us_fetcher
from market_data.fdr_fetcher import FDRFetcher
from scoring import data_collectors, risk_manager
from scoring.multi_layer_scorer import MultiLayerScorer


@pytest.mark.parametrize(("observed", "div_score"), [(2.47, 0.494), (0, 0.0), (None, 0.5)])
def test_us_dividend_points_and_missingness(monkeypatch, observed, div_score):
    monkeypatch.setattr(us_fetcher.yf, "Ticker", lambda _: SimpleNamespace(
        info={"trailingPE": 20, "dividendYield": observed},
    ))
    raw = us_fetcher.USFetcher().get_fundamentals("ABC")
    assert raw["DIV"] == observed
    scorer = data_collectors.FundamentalCollector()
    result = scorer._score_us("ABC", {})
    assert result["details"]["div_score"] == pytest.approx(div_score)
    assert result["details"]["dividend_unit"] == "percentage_points"
    assert ("div" in result["details"]["missing_metrics"]) == (observed is None)


def test_missing_us_fundamentals_remain_neutral(monkeypatch):
    monkeypatch.setattr(us_fetcher.yf, "Ticker", lambda _: SimpleNamespace(info={}))
    result = data_collectors.FundamentalCollector()._score_us("ABC", {})
    assert result["score"] == 0.5
    assert result["details"]["data_status"] == "unavailable"


@pytest.fixture
def listing(monkeypatch):
    def get_listings(_self, venue):
        metadata = {"Sector": ["IT", "Technology"]} if venue == "KRX-DESC" else {"Marcap": [5e12, 20e12]}
        return pd.DataFrame({"Code": ["035720", "005930"], **metadata})

    monkeypatch.setattr(FDRFetcher, "get_krx_listings", get_listings)


def test_fdr_range_index_is_not_a_ticker(listing):
    assert data_collectors.FlowCollector()._get_amount_scale("005930") == 1e11
    assert data_collectors.FlowCollector()._get_amount_scale("000001") is None
    manager = risk_manager.PortfolioRiskManager()
    assert manager._get_sector("005930", "KRX") == "Technology"
    assert manager._get_sector("000001", "KRX") == "Unknown"


@pytest.mark.parametrize("unit", ["shares", "KRW", None])
def test_flow_keeps_sign_and_amount_in_provider_units(monkeypatch, listing, unit):
    frame = pd.DataFrame(
        {"외국인합계": [1e11, 1e11], "기관합계": [1e11, 1e11], "기타외국인": [-1e11, -1e11]},
        index=pd.date_range("2026-12-21", periods=2),
    )
    frame.attrs.update(source="fixture", unit=unit)
    monkeypatch.setattr(data_collectors, "_flow_cache", data_collectors.TTLCache(60))
    monkeypatch.setattr(krx_fetcher.KRXFetcher, "get_investor_flows", lambda *_: frame)
    details = data_collectors.FlowCollector().score("005930", "KRX")["details"]
    if unit == "shares":
        assert details["amount_score"] == 0.5
        assert details["foreign_net_amount"] is None
        assert details["foreign_net_shares"] == 2e11
        assert details["foreign_positive_days"] == 2
    elif unit == "KRW":
        assert details["amount_score"] > 0.8
        assert details["foreign_net_amount"] == 2e11
        assert details["foreign_net_shares"] is None
    else:
        assert details["data_status"] == "unavailable"


def test_undated_community_sentiment_carries_no_macro_weight(monkeypatch):
    from scoring.community_sentiment import CommunitySentimentCollector

    monkeypatch.setattr(CommunitySentimentCollector, "score", lambda *_: pytest.fail("sentiment called"))
    monkeypatch.setattr(us_fetcher.USFetcher, "get_vix", lambda _, **__: 15)
    monkeypatch.setattr(data_collectors, "_macro_cache", data_collectors.TTLCache(60))
    macro = data_collectors.MacroCollector().score("KRX")
    assert macro["score"] == 0.8
    assert macro["details"]["community_status"] == "publication_timestamps_unverified"


def test_risk_check_refuses_entry_when_portfolio_read_fails(monkeypatch):
    @contextmanager
    def unavailable_db():
        raise OSError("test database read failure")
        yield

    monkeypatch.setattr(risk_manager, "get_db", unavailable_db)
    manager = risk_manager.PortfolioRiskManager()
    assert manager.check_can_buy("005930", "KRX")[0] is False
    status = manager.get_risk_status()
    assert status["positions_count"] is None and status["daily_pnl"] is None


def test_multi_layer_downgrades_high_scores_with_collector_errors(monkeypatch):
    from scoring.technical_scorer import TechnicalScorer

    monkeypatch.setattr(TechnicalScorer, "score", lambda *_: {"score": 1.0, "details": {}})
    scorer = MultiLayerScorer()
    available = SimpleNamespace(score=lambda *_, **__: {"score": 1.0, "details": {}})
    failed = SimpleNamespace(score=lambda *_: {"score": 0.5, "details": {"data_status": "error"}})
    scorer._collectors = {"fundamental": available, "intel": failed, "flow": available, "macro": available}
    result = scorer.score("005930", "KRX", ohlcv_df=pd.DataFrame({"Close": [100]}))
    assert result["composite_score"] > 0.65
    assert result["decision"] == "WATCH"
    assert result["failed_axes"] == ["intel"]

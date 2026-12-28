"""OpenRouter wire contract and task-specific DeepSeek budgets, entirely offline."""

import json
from types import SimpleNamespace

import pandas as pd
import pytest

import llm.client as api
from llm.backtest_interpreter import BacktestInterpreter
from llm.strategy_refiner import StrategyRefiner
from llm.video_filter import VideoFilter
from scoring.community_sentiment import CommunitySentimentCollector
from utils.config_loader import load_config


def completion(content="OK", **overrides):
    return {
        "model": api.DEEPSEEK_FLASH,
        "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        "usage": {"prompt_tokens": 23, "completion_tokens": 12, "cost": 0.000002},
        **overrides,
    }


@pytest.fixture
def router(monkeypatch):
    config = {"api_key": "offline-secret"}
    monkeypatch.setattr(api, "load_config", lambda: {"llm": config})
    calls, responses = [], []

    def post(url, **kwargs):
        assert url == api.OpenRouterClient.BASE_URL
        calls.append(kwargs["json"])
        status, data = responses.pop(0) if responses else (200, completion())
        return SimpleNamespace(status_code=status, json=lambda: data)

    monkeypatch.setattr(api.requests, "post", post)
    monkeypatch.setattr(api.time, "sleep", lambda _: None)
    return SimpleNamespace(config=config, calls=calls, responses=responses)


def test_checked_in_openrouter_aliases_are_all_pinned():
    llm = load_config()["llm"]
    assert llm["provider"] == "openrouter"
    assert api.DEEPSEEK_FLASH == "deepseek/deepseek-v4.1-flash-1214"
    assert all(llm[f"{alias}_model"] == api.DEEPSEEK_FLASH for alias in ("default", "fast", "lite", "deep"))


@pytest.mark.parametrize("alias,effort", [
    (None, "high"), ("default", "high"), ("deep", "high"), ("lite", "low"),
    ("fast", "none"), ("sentiment", "none"), ("backtest", "low"),
])
def test_deepseek_wire_payload_and_privacy(router, alias, effort, caplog):
    router.config.update(default_model="", fast_model="  ", deep_model=None)
    client = api.create_llm_client()
    messages = [{"role": "user", "content": "private headline"}]
    with caplog.at_level("INFO", logger=api.logger.name):
        assert client.chat(messages, model=alias, temperature=0, max_tokens=300) == "OK"
    assert router.calls == [{
        "model": api.DEEPSEEK_FLASH, "messages": messages, "temperature": 0, "max_tokens": 300,
        "reasoning": {"effort": effort, "exclude": True},
        "provider": {"sort": "price", "require_parameters": True,
                     "max_price": {"prompt": .08, "completion": .30, "request": 0}},
    }]
    assert "completion_tokens=12" in caplog.text and "cost_usd=" in caplog.text
    assert "private headline" not in caplog.text and "offline-secret" not in caplog.text


def test_callers_leave_room_for_reasoning_but_keep_sentiment_short(router):
    router.responses.extend((200, completion(text)) for text in (
        "0.42|관망", "해석", "[]", json.dumps({"is_codeable": True}),
    ))
    assert CommunitySentimentCollector()._analyze_sentiment(["제목"]) == (.42, "관망")
    assert BacktestInterpreter().interpret({"total_trades": 8}) == "해석"
    refiner = StrategyRefiner()
    assert refiner.refine("example") == []
    assert refiner.validate({})["is_codeable"]
    assert [(c["reasoning"]["effort"], c["max_tokens"]) for c in router.calls] == [
        ("none", 80), ("low", 3072), ("high", 8192), ("high", 4096),
    ]


def test_explicit_other_models_do_not_get_deepseek_controls(router):
    router.config.update(lite_model="custom/small", fast_model="custom/quick")
    client = api.OpenRouterClient()
    for task, model in (("sentiment", "custom/small"), ("backtest", "custom/quick"), ("org/model", "org/model")):
        router.responses.append((200, completion(model=model)))
        client.chat([], model=task)
        assert router.calls[-1] == {"model": model, "messages": [], "temperature": .3, "max_tokens": 4096}
    assert client.completion_budget("backtest", 1024, 3072) == 1024


def test_summary_video_and_trend_workflows_use_expected_effort(router, monkeypatch):
    from pipeline.trend_scanner import TrendScanner
    from web.services import signal_service

    service = signal_service.SignalService()
    monkeypatch.setattr(service, "get_actions", lambda **kwargs: [])
    router.responses.extend((200, completion(text, model=api.DEEPSEEK_CANONICAL_SLUG)) for text in (
        '{"quality_score": 8}', '[{"sector": "IT"}]', '["IT"]',
    ))
    assert "없습니다" in service.get_signal_summary("AMD", "US")["summary"]
    assert not router.calls
    assert VideoFilter().filter_videos([{"title": "IT"}])[0]["quality_score"] == 8
    scanner = TrendScanner.__new__(TrendScanner)
    scanner.scraper = SimpleNamespace(search=lambda *args, **kwargs: [{"id": "a", "title": "IT"}])
    scanner.llm = api.OpenRouterClient()
    assert scanner.generate_queries(scanner.scan_trends()) == ["IT"]
    assert [(c["reasoning"]["effort"], c["max_tokens"]) for c in router.calls] == [
        ("none", 256), ("high", 4096), ("high", 4096),
    ]


def test_truncated_answers_skip_bad_video_and_strategy_without_retry(router):
    truncated = completion(choices=[{"finish_reason": "length", "message": {"content": "{"}}])
    router.responses.extend([(200, truncated), (200, completion('{"quality_score": 7}')),
                             (200, truncated), (200, truncated)])
    videos = VideoFilter().filter_videos([{"title": "first"}, {"title": "second"}])
    assert [v["title"] for v in videos] == ["second"]
    refiner = StrategyRefiner()
    assert refiner.refine("ignored") == []
    assert not refiner.validate({})["is_codeable"]
    assert len(router.calls) == 4


@pytest.mark.parametrize("scan_type,ticker", [("midday", "005930"), ("us_midday", "AMD")])
def test_news_model_through_scan_and_database(router, monkeypatch, tmp_path, scan_type, ticker):
    from pipeline.market_intel import MarketIntelScanner
    from web.db import connection

    monkeypatch.setattr(connection, "DB_PATH", tmp_path / "news.db")
    connection.init_db()
    issue = {"title": "실적", "category": "earnings", "confidence": 0.8, "sentiment": "positive",
             "affected_tickers": [{"ticker": ticker, "direction": "up", "name": "test"}]}
    router.responses.append((200, completion("```json\n" + json.dumps([issue]) + "\n```")))
    scanner = MarketIntelScanner.__new__(MarketIntelScanner)
    scanner.llm = api.create_llm_client()
    scanner.searcher = SimpleNamespace(multi_search=lambda *args, **kwargs: [{"title": "실적"}])
    monkeypatch.setattr(scanner, "_send_discord_alert", lambda *args: None)
    scanner._krx_listings = pd.DataFrame({"Code": ["005930"], "Name": ["test"]})
    looked_up = []

    def prices(symbol, start, end):
        looked_up.append(symbol)
        return pd.DataFrame({"Close": [12345]})

    scanner.krx = SimpleNamespace(get_ohlcv=prices)
    result = scanner.scan(scan_type)
    assert result["status"] == "success" and result["tickers_count"] == 1
    assert looked_up == ([ticker] if scan_type == "midday" else [])
    assert router.calls[0]["reasoning"]["effort"] == "low"
    with connection.get_db() as db:
        row = db.execute("""SELECT model_used, packet_json FROM market_intel_scans s
                            JOIN selection_intel_packets p ON p.production_scan_id = s.id""").fetchone()
        packet = json.loads(row["packet_json"])
        assert row["model_used"] == packet["production_model"] == router.calls[0]["model"] == api.DEEPSEEK_FLASH
        assert packet["max_tokens"] == router.calls[0]["max_tokens"] == 6144
        issue_row = db.execute("SELECT affected_tickers_json, price_at_detection_json FROM market_intel_issues").fetchone()
        assert json.loads(issue_row["affected_tickers_json"])[0]["ticker"] == ticker
        if scan_type == "midday":
            assert json.loads(issue_row["price_at_detection_json"]) == {ticker: 12345}


@pytest.mark.parametrize("data", [
    {"error": {"message": "private provider error"}}, completion(model="unexpected/alternative"),
    completion(choices=[]), completion("   "), completion(None),
    completion(choices=[{"finish_reason": "length", "message": {"content": "[{"}}]),
    completion(choices=[{"finish_reason": "stop", "message": {"reasoning": "no public text"}}]),
])
def test_bad_completions_never_reach_callers_or_trigger_paid_retries(router, data):
    router.responses.append((200, data))
    with pytest.raises(RuntimeError, match="OpenRouter") as exc:
        api.OpenRouterClient().chat([], model="lite")
    assert "private" not in str(exc.value) and len(router.calls) == 1


def test_unrelated_openrouter_calls_retain_transport_retry(router, monkeypatch):
    attempts = []

    def post(url, **kwargs):
        attempts.append(kwargs["json"])
        if len(attempts) == 1:
            raise api.requests.exceptions.ReadTimeout()
        return SimpleNamespace(status_code=200, json=lambda: completion())

    monkeypatch.setattr(api.requests, "post", post)
    assert api.OpenRouterClient().chat([], model="lite", max_tokens=6144) == "OK"
    assert len(attempts) == 2 and attempts[0] == attempts[1]


def test_retry_only_transient_http_failures_without_model_fallback(router):
    client = api.OpenRouterClient()
    router.responses.extend([(429, {}), (503, {}), (200, completion())])
    assert client.chat([], model="fast") == "OK"
    assert len(router.calls) == 3 and all(c == router.calls[0] for c in router.calls)
    router.responses.append((400, {"error": "private"}))
    with pytest.raises(RuntimeError, match="HTTP 400"):
        client.chat([], model="fast")
    assert len(router.calls) == 4

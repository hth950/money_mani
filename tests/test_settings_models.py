"""Offline regression: settings provider status shows configured models."""

from starlette.requests import Request

from llm.client import DEFAULT_OPENROUTER_MODEL
from web.routers import settings as st


def _cfg():
    return {"llm": {
        "provider": "openrouter", "api_key": "SECRET-KEY",
        "default_model": "d/one", "fast_model": "f/two",
        "deep_model": "p/three", "lite_model": "l/four",
        "openai_oauth": {"default_model": "o-d", "fast_model": "o-f",
                         "deep_model": "o-p", "lite_model": "o-l"},
    }}


def _req():
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                    "query_string": b"", "app": None, "state": {"user": None}})


def test_model_display_values(monkeypatch):
    monkeypatch.setattr(st, "load_config", _cfg)
    assert st._get_model_display("openrouter") == {
        "default": "d/one", "fast": "f/two", "deep": "p/three", "lite": "l/four"}
    assert st._get_model_display("openai_oauth")["deep"] == "o-p"


def test_template_renders_models_without_credentials(monkeypatch):
    monkeypatch.setattr(st, "load_config", _cfg)
    for provider in ("openrouter", "openai_oauth"):
        html = st.templates.get_template("settings/_provider_status.html").render(
            request=_req(), provider=provider,
            models=st._get_model_display(provider),
            token_status={"valid": True}, flow=st._active_flow)
        assert "gemini" not in html.lower()
        assert "SECRET-KEY" not in html
        for v in st._get_model_display(provider).values():
            assert v in html


def test_missing_or_empty_aliases_use_fallbacks(monkeypatch):
    monkeypatch.setattr(st, "load_config", lambda: {"llm": {
        "default_model": "", "fast_model": "  ", "api_key": "SECRET-KEY",
        "openai_oauth": {"lite_model": None}}})
    assert set(st._get_model_display("openrouter").values()) == {DEFAULT_OPENROUTER_MODEL}
    assert set(st._get_model_display("openai_oauth").values()) == {"gpt-5.4-mini"}


def test_missing_aliases_render_in_full_and_htmx_partial(monkeypatch):
    monkeypatch.setattr(st, "load_config", lambda: {"llm": {}})
    for provider, expected in (("openrouter", DEFAULT_OPENROUTER_MODEL),
                               ("openai_oauth", "gpt-5.4-mini")):
        ctx = dict(request=_req(), provider=provider,
                   models=st._get_model_display(provider),
                   token_status={"valid": False}, flow=st._active_flow)
        partial = st.templates.get_template("settings/_provider_status.html").render(**ctx)
        full = st.templates.get_template("settings/index.html").render(**ctx)
        for html in (partial, full):
            assert html.count(expected) >= 4
        assert ("OAuth (ChatGPT" in partial) == (provider == "openai_oauth")

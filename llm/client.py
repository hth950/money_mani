"""LLM client abstraction with OpenRouter implementation and provider factory."""

import logging
import time
from abc import ABC, abstractmethod

import requests
from utils.config_loader import load_config, get_env

logger = logging.getLogger("money_mani.llm.openrouter")

DEEPSEEK_FLASH = "deepseek/deepseek-v4.1-flash-1214"
DEEPSEEK_CANONICAL_SLUG = "deepseek/deepseek-v4.1-flash-20261214"
DEFAULT_OPENROUTER_MODEL = DEEPSEEK_FLASH

# Preserve each task's configured model alias for other providers.
TASK_ALIASES = {"sentiment": "lite", "backtest": "fast"}
DEEPSEEK_EFFORT = {"fast": "none", "sentiment": "none", "lite": "low", "backtest": "low"}


class InvalidCompletionError(RuntimeError):
    """The provider replied, but the answer cannot be used for this task."""


class CompletionLengthError(InvalidCompletionError):
    """The provider explicitly ended this completion for length, including reasoning."""


class UnconfirmedCompletionError(InvalidCompletionError):
    """No reply arrived, but the provider may have received and billed this request."""


def openrouter_model(config: dict, alias: str) -> str:
    """Read the same effective model in the client and the settings page."""
    return str(config.get(f"{alias}_model") or "").strip() or DEFAULT_OPENROUTER_MODEL


class BaseLLMClient(ABC):
    """Abstract base for LLM API clients."""

    MAX_RETRIES = 3
    # The provider's usage object for this instance's latest chat(), or None when it sent none.
    last_usage: dict | None = None

    def __init__(self):
        cfg = load_config()
        self._llm_cfg = cfg.get("llm", {})
        self._max_tokens = self._llm_cfg.get("max_tokens", 4096)
        self._temperature = self._llm_cfg.get("temperature", 0.3)

    def _resolve_model(self, model: str | None) -> str:
        model = TASK_ALIASES.get(model, model)
        if model is None or model == "default":
            return self._default_model
        if model == "fast":
            return self._fast_model
        if model == "deep":
            return self._deep_model
        if model == "lite":
            return self._lite_model
        return model

    def completion_budget(self, model: str, standard: int, deepseek: int) -> int:
        """Give the pinned reasoning model room to think, preserving other limits."""
        return deepseek if self._resolve_model(model) == DEEPSEEK_FLASH else standard

    @abstractmethod
    def chat(
        self,
        messages: list[dict],
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """Send chat messages and return assistant response text."""


class OpenRouterClient(BaseLLMClient):
    """HTTP client for OpenRouter API with exponential backoff retry."""

    BASE_URL = "https://openrouter.ai/api/v1/chat/completions"

    def __init__(self):
        super().__init__()
        api_key = self._llm_cfg.get("api_key") or get_env("OPENROUTER_KEY")
        if not api_key:
            raise ValueError("OPENROUTER_KEY not found in config or environment")
        self._api_key = api_key
        self._default_model = openrouter_model(self._llm_cfg, "default")
        self._fast_model = openrouter_model(self._llm_cfg, "fast")
        self._deep_model = openrouter_model(self._llm_cfg, "deep")
        self._lite_model = openrouter_model(self._llm_cfg, "lite")
        self._headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def chat(
        self,
        messages: list[dict],
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        *,
        retry_uncertain: bool = True,
    ) -> str:
        """Send chat messages and return assistant response text.

        Args:
            messages: List of {role, content} dicts.
            model: Model alias, task ("sentiment", "backtest") or full model ID.
            temperature: Sampling temperature. Defaults to config value.
            max_tokens: Max completion tokens including reasoning.
            retry_uncertain: Allow retry after an ambiguous transport failure.

        Returns:
            Assistant response as a string.

        Raises:
            RuntimeError: After all retries are exhausted.
        """
        payload = {
            "model": self._resolve_model(model),
            "messages": messages,
            "temperature": temperature if temperature is not None else self._temperature,
            "max_tokens": max_tokens if max_tokens is not None else self._max_tokens,
        }
        if payload["model"] == DEEPSEEK_FLASH:
            payload["reasoning"] = {"effort": DEEPSEEK_EFFORT.get(model, "high"), "exclude": True}
            payload["provider"] = {
                "sort": "price",
                "require_parameters": True,
                # USD per million tokens, with no per-request fee.
                "max_price": {"prompt": 0.08, "completion": 0.30, "request": 0},
            }

        self.last_usage = None
        last_error = None
        for attempt in range(self.MAX_RETRIES):
            try:
                resp = requests.post(
                    self.BASE_URL,
                    headers=self._headers,
                    json=payload,
                    timeout=(10, 120) if "reasoning" in payload else 60,
                )
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        raise InvalidCompletionError("OpenRouter returned invalid JSON") from None
                    # Unusable completions are billed too, so read usage before validating the answer.
                    usage = data.get("usage") if isinstance(data, dict) else None
                    self.last_usage = usage if isinstance(usage, dict) else None
                    return self._read_completion(data, payload)
                last_error = f"HTTP {resp.status_code}"
                if not retry_uncertain and 500 <= resp.status_code < 600:
                    raise UnconfirmedCompletionError("OpenRouter failed to confirm completion") from None
                if resp.status_code not in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"OpenRouter request failed: {last_error}")
            except requests.exceptions.RequestException as exc:
                # A connect timeout precedes sending the request. A read timeout or
                # dropped response can occur after the provider has already billed it.
                if not retry_uncertain and not isinstance(exc, requests.exceptions.ConnectTimeout):
                    raise UnconfirmedCompletionError("OpenRouter response could not be confirmed") from None
                last_error = type(exc).__name__
            if attempt < self.MAX_RETRIES - 1:
                time.sleep(2 ** attempt)

        raise RuntimeError(f"OpenRouter request failed after {self.MAX_RETRIES} attempts: {last_error}")

    @staticmethod
    def _read_completion(data: dict, payload: dict) -> str:
        """Never pass partial JSON or a reasoning-only answer to a scorer."""
        if not isinstance(data, dict) or data.get("error"):
            raise InvalidCompletionError("OpenRouter returned an error response")
        if payload["model"] == DEEPSEEK_FLASH and data.get("model") not in (DEEPSEEK_FLASH, DEEPSEEK_CANONICAL_SLUG):
            raise InvalidCompletionError("OpenRouter returned an unexpected model")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise InvalidCompletionError("OpenRouter returned no choices")
        choice = choices[0]
        if not choice.get("error") and choice.get("finish_reason") == "length":
            raise CompletionLengthError("OpenRouter returned an incomplete completion at its length limit")
        if choice.get("error") or choice.get("finish_reason") != "stop":
            raise InvalidCompletionError("OpenRouter returned an incomplete completion")
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise InvalidCompletionError("OpenRouter returned no visible text")
        usage = data.get("usage") or {}
        if isinstance(usage, dict):
            logger.info(
                "OpenRouter model=%s provider=%s effort=%s prompt_tokens=%s completion_tokens=%s cost_usd=%s",
                payload["model"], data.get("provider"), payload.get("reasoning", {}).get("effort"),
                usage.get("prompt_tokens"), usage.get("completion_tokens"), usage.get("cost"),
            )
        return content


def create_llm_client() -> BaseLLMClient:
    """Factory: create LLM client based on config provider setting.

    Returns OpenRouterClient or OpenAIOAuthClient depending on
    llm.provider in config/settings.yaml.
    """
    cfg = load_config()
    provider = cfg.get("llm", {}).get("provider", "openrouter")
    if provider == "openai":
        from llm.openai_client import OpenAIClient
        return OpenAIClient()
    if provider == "openai_oauth":
        from llm.openai_oauth_client import OpenAIOAuthClient
        return OpenAIOAuthClient()
    return OpenRouterClient()

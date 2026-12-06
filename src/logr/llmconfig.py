"""The LLM extractor's settings (``LOGR_LLM_*``, docs/PLAN.md §5), parsed and
checked in one place.

``load()`` returns None when extraction isn't set up (none of the provider,
base URL, model or key is set: the feature is simply off), an ``LLMConfig``
otherwise, and raises ``LLMConfigError`` (a ``ValueError``) for a bad or
incomplete value. ``logr serve``, ``logr daemon`` and the web app call it at
start, so a typo stops the server instead of failing the first extraction.

Providers are presets over one protocol (OpenAI-compatible Chat Completions):

- ``openrouter``: base URL ``https://openrouter.ai/api/v1``; every request asks
  OpenRouter to route only to endpoints that honour the JSON schema and don't
  keep the data (``provider.require_parameters``, ``data_collection: deny``);
  the cost comes back in the response (``usage.cost``), so prices are optional.
- ``nim``: NVIDIA's hosted NIM (``https://integrate.api.nvidia.com/v1``), or a
  self-hosted one with ``LOGR_LLM_BASE_URL``.
- ``custom``: any other OpenAI-compatible server (OpenAI, vLLM, Ollama...):
  ``LOGR_LLM_BASE_URL`` is required.

Without a cost in the response, the monthly budget is counted from the prices
(``LOGR_LLM_PRICE_IN_PER_M`` / ``_OUT_PER_M``, US dollars per million tokens),
so they are required for every provider but OpenRouter (0 for a model you host).

The API key is a secret: it is never logged, never in an error message, never
in ``repr`` or ``describe()``, and ``GET /api/site`` says only whether
extraction is available.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

PROVIDERS = ("openrouter", "nim", "custom")
JSON_MODES = ("auto", "json_schema", "guided_json", "json_object", "prompt")
VARIABLES = (
    "LOGR_LLM_PROVIDER", "LOGR_LLM_BASE_URL", "LOGR_LLM_API_KEY", "LOGR_LLM_MODEL", "LOGR_LLM_FALLBACK_MODEL",
    "LOGR_LLM_JSON_MODE", "LOGR_LLM_EXTRA_BODY", "LOGR_LLM_PRICE_IN_PER_M", "LOGR_LLM_PRICE_OUT_PER_M",
    "LOGR_LLM_BUDGET_USD", "LOGR_LLM_USER_DAILY", "LOGR_LLM_MAX_INPUT_TOKENS", "LOGR_LLM_MAX_OUTPUT_TOKENS",
)
# Any of these switches extraction on; the rest only tune it.
_SWITCHES = ("LOGR_LLM_PROVIDER", "LOGR_LLM_BASE_URL", "LOGR_LLM_MODEL", "LOGR_LLM_API_KEY")

BUDGET_USD = 10.0  # a month, over all users
USER_DAILY = 10  # extractions one user may start in a day
MAX_INPUT_TOKENS = 24_000
MAX_OUTPUT_TOKENS = 2_000  # raise it for reasoning models, whose reasoning counts as output
TIMEOUT = 60.0  # seconds for one request to the provider

# Request keys Logr sets itself: the model gets no tools, the output format comes
# from LOGR_LLM_JSON_MODE, one non-streamed answer.
_RESERVED = frozenset({"model", "messages", "stream", "n", "tools", "tool_choice", "functions", "function_call",
                       "parallel_tool_calls", "response_format", "guided_json"})
_EXTRA_BODY_CHARS = 4_000
_MODEL_CHARS = 200
_KEY_CHARS = 1_000


class LLMConfigError(ValueError):
    """A ``LOGR_LLM_*`` setting is wrong. The message names the variable and
    never contains the API key."""


@dataclass(frozen=True)
class _Preset:
    base_url: str | None
    extra_body: Mapping[str, Any]
    key_required: bool
    cost_from_response: bool


_PRESETS = {
    "openrouter": _Preset("https://openrouter.ai/api/v1",
                          {"provider": {"require_parameters": True, "data_collection": "deny"}}, True, True),
    "nim": _Preset("https://integrate.api.nvidia.com/v1", {}, False, False),
    "custom": _Preset(None, {}, False, False),
}
_HOSTED_NIM = "https://integrate.api.nvidia.com/v1"


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    base_url: str  # without a trailing slash; requests go to {base_url}/chat/completions
    model: str
    api_key: str | None = field(default=None, repr=False)
    fallback_model: str | None = None
    json_mode: str = "auto"
    extra_body: Mapping[str, Any] = field(default_factory=dict)  # the preset's, with LOGR_LLM_EXTRA_BODY merged in
    price_in_per_m: float | None = None  # US dollars per million input tokens
    price_out_per_m: float | None = None
    budget_usd: float = BUDGET_USD
    user_daily: int = USER_DAILY
    max_input_tokens: int = MAX_INPUT_TOKENS
    max_output_tokens: int = MAX_OUTPUT_TOKENS

    @property
    def cost_from_response(self) -> bool:
        """The provider reports each request's cost (OpenRouter's ``usage.cost``)."""
        return _PRESETS[self.provider].cost_from_response

    def cost(self, input_tokens: int, output_tokens: int) -> float | None:
        """What a request cost by the configured prices; None if they aren't set."""
        if self.price_in_per_m is None or self.price_out_per_m is None:
            return None
        return (input_tokens * self.price_in_per_m + output_tokens * self.price_out_per_m) / 1_000_000

    def public_host(self) -> str | None:
        """The provider's host name for the privacy page: None for a server on
        this machine or a private network, whose address is nobody's business."""
        host = (urlsplit(self.base_url).hostname or "").lower()
        return None if not host or _local(host) else host

    def describe(self) -> dict[str, Any]:
        """The settings for an admin page or a log line: never the key itself."""
        return {"provider": self.provider, "base_url": self.base_url, "model": self.model,
                "fallback_model": self.fallback_model, "json_mode": self.json_mode,
                "api_key": "set" if self.api_key else "not set", "budget_usd": self.budget_usd,
                "user_daily": self.user_daily, "max_input_tokens": self.max_input_tokens,
                "max_output_tokens": self.max_output_tokens}


def load(env: Mapping[str, str] | None = None) -> LLMConfig | None:
    """The extractor's settings from ``env`` (default: the environment); None
    when extraction isn't set up. Every value that is set is checked, also
    while extraction is off."""
    env = os.environ if env is None else env

    def get(name: str) -> str | None:
        return (env.get(name) or "").strip() or None

    budget = _number(get, "LOGR_LLM_BUDGET_USD", BUDGET_USD, high=1_000_000)
    daily = _whole(get, "LOGR_LLM_USER_DAILY", USER_DAILY, 1, 100_000)
    max_in = _whole(get, "LOGR_LLM_MAX_INPUT_TOKENS", MAX_INPUT_TOKENS, 1_000, 2_000_000)
    max_out = _whole(get, "LOGR_LLM_MAX_OUTPUT_TOKENS", MAX_OUTPUT_TOKENS, 100, 200_000)
    price_in = _number(get, "LOGR_LLM_PRICE_IN_PER_M", None, high=10_000)
    price_out = _number(get, "LOGR_LLM_PRICE_OUT_PER_M", None, high=10_000)
    json_mode = (get("LOGR_LLM_JSON_MODE") or "auto").lower()
    if json_mode not in JSON_MODES:
        raise LLMConfigError(f"LOGR_LLM_JSON_MODE must be one of {', '.join(JSON_MODES)}")
    extra = _extra_body(get("LOGR_LLM_EXTRA_BODY"))
    key = _api_key(get("LOGR_LLM_API_KEY"))
    fallback = _model(get("LOGR_LLM_FALLBACK_MODEL"), "LOGR_LLM_FALLBACK_MODEL")
    if not any(get(name) for name in _SWITCHES):
        return None

    provider = (get("LOGR_LLM_PROVIDER") or "custom").lower()
    if provider not in _PRESETS:
        raise LLMConfigError(f"LOGR_LLM_PROVIDER must be one of {', '.join(PROVIDERS)}")
    preset = _PRESETS[provider]
    raw_url = get("LOGR_LLM_BASE_URL") or preset.base_url
    if raw_url is None:
        raise LLMConfigError("LOGR_LLM_BASE_URL is required with LOGR_LLM_PROVIDER=custom (or none): the address "
                             "of an OpenAI-compatible API, e.g. https://api.openai.com/v1")
    base_url = _base_url(raw_url)
    model = _model(get("LOGR_LLM_MODEL"), "LOGR_LLM_MODEL")
    if model is None:
        raise LLMConfigError("LOGR_LLM_MODEL is required: the model to use, e.g. "
                             "meta-llama/llama-3.3-70b-instruct")
    if key is None and (preset.key_required or base_url == _HOSTED_NIM):
        raise LLMConfigError(f"LOGR_LLM_API_KEY is required for {provider}")
    if not preset.cost_from_response and (price_in is None or price_out is None):
        raise LLMConfigError("LOGR_LLM_PRICE_IN_PER_M and LOGR_LLM_PRICE_OUT_PER_M are required (US dollars per "
                             "million tokens; 0 for a model you host): without them the monthly budget can't "
                             "be counted")
    return LLMConfig(provider=provider, base_url=base_url, model=model, api_key=key, fallback_model=fallback,
                     json_mode=json_mode, extra_body=_merge(preset.extra_body, extra), price_in_per_m=price_in,
                     price_out_per_m=price_out, budget_usd=budget, user_daily=daily, max_input_tokens=max_in,
                     max_output_tokens=max_out)


def _number(get: Any, name: str, default: float | None, *, high: float) -> Any:
    raw = get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not 0 <= value <= high:
        raise LLMConfigError(f"{name} must be a number from 0 to {high:g}, not {raw!r}")
    return value


def _whole(get: Any, name: str, default: int, low: int, high: int) -> int:
    raw = get(name)
    if raw is None:
        return default
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise LLMConfigError(f"{name} must be a whole number from {low} to {high}, not {raw!r}")
    return int(raw)


def _api_key(raw: str | None) -> str | None:
    """One line of printable ASCII: it goes into an HTTP header. The error never
    repeats it."""
    if raw is None:
        return None
    if len(raw) > _KEY_CHARS or not all(33 <= ord(c) < 127 for c in raw):
        raise LLMConfigError("LOGR_LLM_API_KEY must be one word of printable ASCII characters (it isn't shown here)")
    return raw


def _model(raw: str | None, name: str) -> str | None:
    if raw is None:
        return None
    if len(raw) > _MODEL_CHARS or not all(33 <= ord(c) < 127 for c in raw):
        raise LLMConfigError(f"{name} must be a model id without spaces, at most {_MODEL_CHARS} characters")
    return raw


def _base_url(raw: str) -> str:
    """https, or http to this machine or a private network (a server you run:
    the key would otherwise cross the internet in the clear)."""
    url = raw.rstrip("/")
    bad = LLMConfigError("LOGR_LLM_BASE_URL must be an https:// address without a user name, query or fragment "
                         "(http:// only for a server on this machine or a private network)")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise bad from None
    if (not host or parts.username is not None or parts.password is not None or parts.query or parts.fragment
            or any(c.isspace() for c in url)):
        raise bad
    if parts.scheme == "https":
        return url
    if parts.scheme == "http" and _local(host):
        return url
    raise bad


def _local(host: str) -> bool:
    """This machine, a private address, or a name without dots (a container's)."""
    name = host.strip("[]")
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return name == "localhost" or name.endswith(".localhost") or "." not in name
    return ip.is_private or ip.is_loopback


def _extra_body(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    if len(raw) > _EXTRA_BODY_CHARS:
        raise LLMConfigError(f"LOGR_LLM_EXTRA_BODY is too long: at most {_EXTRA_BODY_CHARS} characters")
    try:
        value = json.loads(raw)
    except ValueError:
        raise LLMConfigError("LOGR_LLM_EXTRA_BODY must be a JSON object, e.g. {\"reasoning\": {\"effort\": \"low\"}}"
                             ) from None
    if not isinstance(value, dict):
        raise LLMConfigError("LOGR_LLM_EXTRA_BODY must be a JSON object, e.g. {\"reasoning\": {\"effort\": \"low\"}}")
    reserved = sorted(_RESERVED & set(value))
    if reserved:
        raise LLMConfigError(f"LOGR_LLM_EXTRA_BODY can't set {', '.join(reserved)}: Logr sets those itself "
                             "(the output format is LOGR_LLM_JSON_MODE; the model is given no tools)")
    return value


def _merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """``over`` on top of ``base``, objects merged key by key."""
    out = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base.items()}
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(out.get(k), Mapping) and isinstance(v, Mapping) else v
    return out

"""An OpenAI-compatible Chat Completions client for the extractor (docs/PLAN.md §5).

One protocol (``POST {base_url}/chat/completions``) over Logr's own httpx, so
OpenRouter, NVIDIA NIM, OpenAI, vLLM and Ollama all work without a new
dependency. ``Client.structured`` asks for one JSON answer and returns it
validated by a pydantic model:

- **Output format.** Structured output is asked for in the first format the
  endpoint accepts, from best to worst (``ladder``): ``json_schema`` (strict),
  ``guided_json`` (top level, as vLLM and current NIM take it), the same under
  ``nvext`` (older NIM), ``json_object`` with the schema in the prompt, and
  the prompt alone (the first JSON object of the reply is read). An endpoint
  that answers 400/404/422 naming the format ("unsupported") moves the request
  one step down; the format that worked is remembered per (base URL, model) in
  ``llm_formats`` and tried first next time. ``LOGR_LLM_JSON_MODE`` other than
  ``auto`` uses only that format.
- **Checking the answer.** Reasoning is removed first (a leading
  ``<think>…</think>`` block; the ``reasoning`` and ``reasoning_content``
  fields are never read), then the JSON (the whole answer, else its first object) is validated with
  pydantic: not every endpoint enforces the schema. One repair request sends
  the validation errors back; a second failure raises ``LLMError("invalid")``.
- **Requests.** Temperature 0, ``max_tokens`` from ``LOGR_LLM_MAX_OUTPUT_TOKENS``,
  60 seconds, no redirects, no tools. ``LOGR_LLM_EXTRA_BODY`` is merged in (its
  values win over the defaults; ``null`` removes one, e.g. ``max_tokens`` for
  a model that wants ``max_completion_tokens``). 429 and 5xx answers, and
  connections that fail before the request is sent, are retried with backoff
  as in ``logr.http``; a request that timed out is not (it may have been billed).
- **Secrets and privacy.** The base URL is the operator's own setting, trusted
  and possibly private (a self-hosted model), so it isn't checked by netguard.
  The API key goes only in the ``Authorization`` header: it is never logged,
  never part of an error, and scrubbed from any provider message Logr logs.
  Nothing about the user is sent: no user id, no ``user`` field, no email.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, Literal, TypeVar
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ValidationError

from logr.accounts import iso as _iso
from logr.http import RETRY_STATUSES, USER_AGENT
from logr.llmconfig import TIMEOUT, LLMConfig

log = logging.getLogger(__name__)

FORMATS = ("json_schema", "guided_json", "guided_json_nvext", "json_object", "prompt")
# What auto mode tries, best first. OpenRouter forwards unknown parameters
# silently, so guided_json there would "work" without constraining anything.
LADDERS = {
    "openrouter": ("json_schema", "json_object", "prompt"),
    "nim": ("json_schema", "guided_json", "guided_json_nvext", "json_object", "prompt"),
    "custom": ("json_schema", "guided_json", "json_object", "prompt"),
}
# The words an error about each format mentions ("unsupported" answers).
_FORMAT_WORDS = {
    "json_schema": ("response_format", "json_schema", "structured output", "structured_output", "strict"),
    "guided_json": ("guided_json", "guided json", "guided_decoding"),
    "guided_json_nvext": ("nvext", "guided_json", "guided json"),
    "json_object": ("response_format", "json_object", "json mode", "json_mode"),
    "prompt": (),
}
_UNSUPPORTED_STATUSES = frozenset({400, 404, 422})
_NO_ENDPOINT = "no endpoints found"  # OpenRouter's 404 when no endpoint takes the parameters

RETRIES = 2  # after the first try: three attempts at most
BACKOFF = 1.0  # seconds, doubled each retry; a Retry-After in seconds is used instead (30 at most)
MAX_REPLY_BYTES = 2 * 1024 * 1024
REPAIR_CHARS = 8_000  # of the invalid answer sent back with the repair request
ERROR_CHARS = 300  # of a provider's error message kept for the log
_PROBLEMS = 12  # validation errors listed in the repair request
CHARS_PER_TOKEN = 3  # a request's tokens are estimated as its characters / 3 (erring high) when the provider says none
UNKNOWN_COST_USD = 0.005  # what a request is charged when it reports no usage and no prices are set

M = TypeVar("M", bound=BaseModel)


class LLMError(Exception):
    """The request failed. ``kind`` is ``unreachable`` when the provider gave
    no answer at all (network, 5xx, 401, every format refused...) and
    ``invalid`` when it answered but never with something that validated.
    The message is for logs and the admin: it never holds the key or the
    text sent."""

    def __init__(self, kind: Literal["unreachable", "invalid"], detail: str) -> None:
        self.kind = kind
        super().__init__(detail)


@dataclass(frozen=True)
class Spent:
    """What one answered request took."""

    input_tokens: int
    output_tokens: int
    cost_usd: float


@dataclass(frozen=True)
class Result(Generic[M]):
    value: M
    json_mode: str  # the format of the answer used
    repaired: bool  # the first answer didn't validate; the repair's did


def ladder(config: LLMConfig) -> tuple[str, ...]:
    """The formats tried, in order (``LOGR_LLM_JSON_MODE``)."""
    if config.json_mode == "auto":
        return LADDERS[config.provider]
    if config.json_mode == "guided_json":
        return ("guided_json", "guided_json_nvext")
    return (config.json_mode,)


# --- llm_formats: the format that worked for each endpoint and model ---------------------------------------


def recorded_format(db: sqlite3.Connection, base_url: str, model: str) -> str | None:
    row = db.execute("SELECT json_mode FROM llm_formats WHERE base_url=? AND model=?", (base_url, model)).fetchone()
    return row[0] if row else None


def record_format(db: sqlite3.Connection, base_url: str, model: str, json_mode: str, now: datetime) -> None:
    with db:
        db.execute("INSERT INTO llm_formats (base_url, model, json_mode, recorded_at) VALUES (?,?,?,?)"
                   " ON CONFLICT(base_url, model) DO UPDATE SET json_mode=excluded.json_mode,"
                   " recorded_at=excluded.recorded_at", (base_url, model, json_mode, _iso(now)))


def formats(db: sqlite3.Connection) -> list[dict[str, str]]:
    return [{"base_url": r[0], "model": r[1], "json_mode": r[2], "recorded_at": r[3]} for r in db.execute(
        "SELECT base_url, model, json_mode, recorded_at FROM llm_formats ORDER BY base_url, model")]


# --- reading an answer ---------------------------------------------------------------------------------------

_OPEN = re.compile(r"\s*<(think|thinking|reasoning)>", re.IGNORECASE)
_CLOSE = re.compile(r"</(?:think|thinking|reasoning)>", re.IGNORECASE)


def strip_reasoning(content: str) -> str:
    """``content`` without the reasoning a model may write before its answer:
    a leading ``<think>…</think>`` block (unclosed: all of it is reasoning),
    or everything up to a ``</think>`` that comes before the first ``{``
    (some chat templates open the block in the prompt)."""
    m = _OPEN.match(content)
    if m:
        end = re.search(rf"</{m[1]}>", content[m.end():], re.IGNORECASE)
        return content[m.end() + end.end():].strip() if end else ""
    close = _CLOSE.search(content)
    brace = content.find("{")
    if close and (brace < 0 or close.start() < brace):
        return content[close.end():].strip()
    return content.strip()


def parse_json(content: str) -> Any:
    """The JSON value of an answer, reasoning removed: the whole text, else
    its first JSON object (inside a code fence or chatter). ``ValueError`` if
    none, or if it nests deeper than Python parses (a model's answer must never
    crash the request: ``RecursionError`` is not a ``ValueError``)."""
    text = strip_reasoning(content)
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError("the answer is nested too deeply") from None
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    at = text.find("{")
    while at >= 0:
        try:
            value, _ = decoder.raw_decode(text, at)
        except RecursionError:
            raise ValueError("the answer is nested too deeply") from None
        except ValueError:
            at = text.find("{", at + 1)
            continue
        if isinstance(value, dict):
            return value
        at = text.find("{", at + 1)
    raise ValueError("the answer holds no JSON object")


def problems(exc: ValueError) -> str:
    """Why an answer didn't validate, as lines for the model to fix."""
    if isinstance(exc, ValidationError):
        lines = []
        for e in exc.errors()[:_PROBLEMS]:
            where = ".".join(str(p) for p in e["loc"]) or "(the whole answer)"
            lines.append(f"- {where}: {e['msg']}")
        more = exc.error_count() - _PROBLEMS
        if more > 0:
            lines.append(f"- and {more} more")
        return "\n".join(lines)
    return f"- {exc}"


def _content(data: Any) -> str | None:
    """The text of the first choice (a string, or a list of text parts)."""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else None


def _number(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0 else None


# --- the client ----------------------------------------------------------------------------------------------


def _transport() -> httpx.BaseTransport | None:
    """The transport for new clients: None is httpx's own (tests replace this)."""
    return None


class Client:
    """Chat Completions requests to ``config.base_url``; formats remembered in ``db``."""

    def __init__(self, config: LLMConfig, db: sqlite3.Connection, *, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep, retries: int = RETRIES, backoff: float = BACKOFF,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.config = config
        self.db = db
        self.sleep = sleep
        self.retries = retries
        self.backoff = backoff
        self.clock = clock
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        self.http = httpx.Client(timeout=httpx.Timeout(TIMEOUT), headers=headers, follow_redirects=False,
                                 transport=transport if transport is not None else _transport())
        self.host = urlsplit(config.base_url).hostname or config.base_url

    def close(self) -> None:
        self.http.close()

    def structured(self, *, model: str, system: str, user: str, schema: Mapping[str, Any], validator: type[M],
                   now: datetime, before_request: Callable[[], None] = lambda: None,
                   on_spent: Callable[[str, Spent], None] = lambda mode, spent: None) -> Result[M]:
        """``validator``'s instance from ``model``'s answer to ``system`` and
        ``user``. ``before_request`` runs before every request (the budget
        check: what it raises stops the extraction there); ``on_spent`` gets
        each answered request's format and usage. Raises ``LLMError``."""
        rungs = ladder(self.config)
        if self.config.json_mode == "auto":
            known = recorded_format(self.db, self.config.base_url, model)
            if known in rungs:
                rungs = rungs[rungs.index(known):]
        answered = False
        for i, fmt in enumerate(rungs):
            messages = [{"role": "system", "content": self._system(system, fmt, schema)},
                        {"role": "user", "content": user}]
            before_request()
            status, data, detail = self._post(self._body(fmt, model, messages, schema))
            if status // 100 != 2 or (_content(data) is None and isinstance(data, dict) and "error" in data):
                if self._unsupported(fmt, status, detail) and i + 1 < len(rungs):
                    log.info("LLM %s (%s) refused the %s format; trying %s", self.host, model, fmt, rungs[i + 1])
                    continue
                raise self._failed(model, status, detail, answered)
            answered = True
            on_spent(fmt, self._spent(data, messages))
            if recorded_format(self.db, self.config.base_url, model) != fmt:
                record_format(self.db, self.config.base_url, model, fmt, now)
            reply = _content(data)
            try:
                return Result(self._validate(reply, validator), fmt, False)
            except ValueError as exc:
                first = exc
            # one repair: the answer and what is wrong with it go back to the model
            messages += [{"role": "assistant", "content": strip_reasoning(reply or "")[:REPAIR_CHARS]},
                         {"role": "user", "content": "That answer can't be used:\n" + problems(first) +
                          "\nAnswer again with only the corrected JSON object, following the same instructions."}]
            before_request()
            status, data, detail = self._post(self._body(fmt, model, messages, schema))
            if status // 100 != 2:
                raise self._failed(model, status, detail, answered)
            on_spent(fmt, self._spent(data, messages))
            try:
                return Result(self._validate(_content(data), validator), fmt, True)
            except ValueError as exc:
                log.warning("LLM %s (%s): the answer didn't validate, even after a repair: %s", self.host, model,
                            _first_line(problems(exc)))
                raise LLMError("invalid", f"{model}'s answer didn't validate, even after a repair") from None
        raise LLMError("unreachable", f"{self.host} accepted none of the output formats")  # pragma: no cover

    # -- pieces ---------------------------------------------------------------------------------------------
    @staticmethod
    def _system(system: str, fmt: str, schema: Mapping[str, Any]) -> str:
        if fmt in ("json_object", "prompt"):  # nothing constrains the output: the schema goes in the prompt
            return (f"{system}\n\nThe JSON object must follow this JSON schema:\n"
                    f"{json.dumps(schema, separators=(',', ':'), ensure_ascii=False)}")
        return system

    def _body(self, fmt: str, model: str, messages: list[dict[str, str]], schema: Mapping[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = _merge({"temperature": 0, "max_tokens": self.config.max_output_tokens},
                                      self.config.extra_body)
        if self.config.provider == "openrouter":
            body.setdefault("usage", {"include": True})  # the cost of each request, for the budget
        if fmt == "json_schema":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "extraction", "strict": True, "schema": schema}}
        elif fmt == "guided_json":
            body["guided_json"] = schema
        elif fmt == "guided_json_nvext":
            nvext = body.get("nvext")
            body["nvext"] = {**(nvext if isinstance(nvext, Mapping) else {}), "guided_json": schema}
        elif fmt == "json_object":
            body["response_format"] = {"type": "json_object"}
        body |= {"model": model, "messages": messages, "stream": False}
        return {k: v for k, v in body.items() if v is not None}

    def _post(self, body: dict[str, Any]) -> tuple[int, Any, str]:
        """(status, JSON body or None, the provider's error message, scrubbed)."""
        url = f"{self.config.base_url}/chat/completions"
        for attempt in range(self.retries + 1):
            try:
                status, headers, raw = self._send(url, body)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if attempt < self.retries:
                    self.sleep(self.backoff * 2 ** attempt)
                    continue
                return 0, None, f"couldn't connect ({type(exc).__name__})"
            except httpx.TimeoutException:
                return 0, None, f"no answer within {TIMEOUT:g} seconds"
            except (httpx.HTTPError, _TooLarge) as exc:
                return 0, None, self.scrub(str(exc) or type(exc).__name__)
            if status in RETRY_STATUSES and attempt < self.retries:
                retry_after = headers.get("Retry-After", "")
                self.sleep(min(float(retry_after) if retry_after.isdigit() else self.backoff * 2 ** attempt, 30))
                continue
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                data = None
            return status, data, self.scrub(_error_message(data, raw))
        raise AssertionError("unreachable")  # pragma: no cover

    def _send(self, url: str, body: dict[str, Any]) -> tuple[int, httpx.Headers, bytes]:
        with self.http.stream("POST", url, json=body) as resp:
            out = bytearray()
            for chunk in resp.iter_bytes():
                out += chunk
                if len(out) > MAX_REPLY_BYTES:
                    raise _TooLarge(f"the answer is over {MAX_REPLY_BYTES} bytes")
            return resp.status_code, resp.headers, bytes(out)

    def _unsupported(self, fmt: str, status: int, detail: str) -> bool:
        """The endpoint refused the output format, not the request."""
        text = detail.lower()
        return status in _UNSUPPORTED_STATUSES and (
            _NO_ENDPOINT in text or any(w in text for w in _FORMAT_WORDS[fmt]))

    def _failed(self, model: str, status: int, detail: str, answered: bool) -> LLMError:
        what = f"HTTP {status}" if status else "no answer"
        log.warning("LLM %s (%s) failed: %s: %s", self.host, model, what, detail)
        return LLMError("invalid" if answered else "unreachable", f"{self.host} ({model}): {what}: {detail}")

    def _spent(self, data: Any, messages: list[dict[str, str]]) -> Spent:
        """What an answered request took: the provider's usage, else (it gave
        none) an estimate of ``CHARS_PER_TOKEN`` characters a token over what
        was sent and answered, priced by the configured prices, else at
        ``UNKNOWN_COST_USD``, so the monthly budget always grows."""
        usage = data.get("usage") if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            tokens_in = -(-sum(len(m["content"]) for m in messages) // CHARS_PER_TOKEN)
            tokens_out = -(-len(_content(data) or "") // CHARS_PER_TOKEN)
            cost = self.config.cost(tokens_in, tokens_out)
            if cost is None:
                cost = UNKNOWN_COST_USD
            log.warning("LLM %s gave no usage: counted as an estimate (%d in, %d out tokens)", self.host,
                        tokens_in, tokens_out)
            return Spent(tokens_in, tokens_out, cost)
        tokens_in = int(_number(usage.get("prompt_tokens")) or 0)
        tokens_out = int(_number(usage.get("completion_tokens")) or 0)
        cost = _number(usage.get("cost"))
        if cost is None:
            cost = self.config.cost(tokens_in, tokens_out)
        if cost is None:
            log.warning("LLM %s gave no cost and no prices are set: counted as 0", self.host)
        return Spent(tokens_in, tokens_out, cost or 0.0)

    @staticmethod
    def _validate(content: str | None, validator: type[M]) -> M:
        if content is None or not content.strip():
            raise ValueError("the answer was empty")
        try:
            return validator.model_validate(parse_json(content))
        except RecursionError:
            raise ValueError("the answer is nested too deeply") from None

    def scrub(self, text: str) -> str:
        """``text`` without the API key (nor its first 8 characters, nor its
        URL-encoded form), then cut short: the key goes first, so the cut can't
        leave half of it."""
        text = " ".join(text.split())
        key = self.config.api_key
        if key:
            forms = {key, urllib.parse.quote(key, safe=""), key[:8] if len(key) >= 16 else key}
            for form in sorted(forms, key=len, reverse=True):
                text = text.replace(form, "[key]")
        return text[:ERROR_CHARS]


class _TooLarge(Exception):
    pass


def _error_message(data: Any, raw: bytes) -> str:
    """The provider's error message: ``error.message`` (OpenAI, OpenRouter),
    ``detail`` or ``message`` (vLLM, NIM), else the start of the body."""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            parts = [str(err.get("message") or "")]
            meta = err.get("metadata")
            if isinstance(meta, dict) and meta.get("raw"):
                parts.append(str(meta["raw"]))
            return " ".join(p for p in parts if p) or json.dumps(err)[:ERROR_CHARS * 4]
        if isinstance(err, str):
            return err
        for key in ("detail", "message"):
            if data.get(key):
                value = data[key]
                return value if isinstance(value, str) else json.dumps(value)[:ERROR_CHARS * 4]
        return ""
    return raw[:ERROR_CHARS * 4].decode("utf-8", "replace")  # cut again by Client.scrub, after the key is out


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


def _merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base.items()}
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(out.get(k), Mapping) and isinstance(v, Mapping) else v
    return out

"""Log output of the long-running commands (``logr serve``, ``logr daemon``).

Text by default. ``LOGR_LOG_FORMAT=json`` writes one JSON object per line
(``time``, ``level``, ``logger``, ``message``, plus ``method``, ``path``,
``status`` and ``duration_ms`` on access lines) for a log collector, which
can then filter on fields instead of parsing text.

Either way, credentials that travel in URLs are blanked, in the message, its
arguments and any exception text: the calendar-feed ``token=`` (polled by
calendar apps for months), the one-time OAuth ``code=``, invite codes, Telegram
bot tokens and Discord webhook tokens. Phase 10.2: personal access tokens
(``logr_pat_...``, wherever they appear) and the secret part of a forwarding
address (``ingest+<token>@``).
"""

from __future__ import annotations

import contextvars
import copy
import json
import logging
import os
import re
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import IO, Any

FORMATS = ("text", "json")
TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Query parameters that are credentials: the calendar-feed token, the one-time
# OAuth code, and invite codes.
SECRET_PARAMS = re.compile(r"((?:^|[?&])(?:token|code|invite)=)[^&#\s'\"]*")
# Telegram bot tokens in API URLs, Discord webhook tokens, and workspace invite tokens.
SECRET_PATHS = re.compile(r"(/bot)\d+:[A-Za-z0-9_-]+|(/api/webhooks/\d+/)[A-Za-z0-9_-]+"
                          r"|(/api/invites/)[^/?#\s]+")  # Phase 9.2: a workspace invite token


# Phase 10.2: an access token (logr.apitokens.PREFIX) anywhere, say in an
# Authorization header an error message quotes; a forwarding address's token.
SECRET_WORDS = re.compile(r"(logr_pat_)[A-Za-z0-9_-]+|(\+)[a-z0-9]{12,}(?=@)", re.I)


def redact(text: str) -> str:
    """``text`` with every credential in a URL replaced by ``[redacted]``."""
    text = SECRET_WORDS.sub(lambda m: f"{m.group(1) or m.group(2)}[redacted]", text)
    text = SECRET_PARAMS.sub(r"\1[redacted]", text)
    return SECRET_PATHS.sub(lambda m: f"{m.group(1) or m.group(2) or m.group(3)}[redacted]", text)


def log_format(env: Mapping[str, str] | None = None) -> str:
    """``$LOGR_LOG_FORMAT``: ``text`` (default) or ``json``; anything else is a
    ValueError, so a typo fails at start-up instead of silently logging text."""
    env = os.environ if env is None else env
    value = (env.get("LOGR_LOG_FORMAT") or "").strip().lower() or "text"
    if value not in FORMATS:
        raise ValueError(f"LOGR_LOG_FORMAT must be 'text' or 'json', not {value!r}")
    return value


def log_level(env: Mapping[str, str] | None = None) -> int:
    """``$LOGR_LOG_LEVEL`` (default INFO; an unknown name also means INFO)."""
    env = os.environ if env is None else env
    name = (env.get("LOGR_LOG_LEVEL") or "").strip().upper() or "INFO"
    return logging.getLevelNamesMapping().get(name, logging.INFO)


def _redact_arg(arg: object) -> object:
    """A %-argument with credentials blanked. Anything but text (an exception,
    a URL object) becomes its redacted text only when it held one, so numbers
    and the rest keep their type for ``%d`` and friends."""
    if isinstance(arg, str):
        return redact(arg)
    if arg is None or isinstance(arg, (int, float)):
        return arg
    text = str(arg)
    clean = redact(text)
    return clean if clean != text else arg


class RedactSecrets(logging.Filter):
    """Blanks credentials in a record's message, arguments and exception text,
    e.g. uvicorn's access-log lines (whose args are ``(client, method, path,
    http_version, status)``) or an httpx error whose message holds the URL.

    The exception is formatted here, once, and kept in ``exc_text``, which
    ``logging.Formatter`` then prints instead of formatting it again."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


# When the current request started (set by ``AccessTiming``), read when uvicorn
# logs the access line, which it does in the same task once the response starts.
_request_started: contextvars.ContextVar[float | None] = contextvars.ContextVar("logr_request_started",
                                                                               default=None)


class AccessTiming:
    """ASGI middleware that notes when each HTTP request started, so the JSON
    access line can carry ``duration_ms`` (time until the response headers)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            _request_started.set(time.perf_counter())
        await self.app(scope, receive, send)


class JsonFormatter(logging.Formatter):
    """One JSON object per record, on one line."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # uvicorn may pass ``use_colors`` to every formatter in its config
        super().__init__()

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            _client, method, path, _version, status = record.args
            out.update(method=method, path=redact(str(path)), status=status)
            started = _request_started.get()
            if started is not None:
                out["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
        if record.exc_info:
            out["exception"] = redact(self.formatException(record.exc_info))
        if record.stack_info:
            out["stack"] = redact(self.formatStack(record.stack_info))
        return json.dumps(out, ensure_ascii=False, default=str)


def server_log_config(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Uvicorn's logging config with credentials blanked, and JSON formatters
    when ``LOGR_LOG_FORMAT=json``."""
    import uvicorn.config

    cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    cfg.setdefault("filters", {})["redact_secrets"] = {"()": RedactSecrets}
    cfg["handlers"]["access"]["filters"] = ["redact_secrets"]
    cfg["handlers"]["default"]["filters"] = ["redact_secrets"]
    if log_format(env) == "json":
        for name in ("default", "access"):
            cfg["formatters"][name] = {"()": JsonFormatter}
    return cfg


def setup(env: Mapping[str, str] | None = None, stream: IO[str] | None = None) -> None:
    """Log ``logr.*`` to stderr at ``$LOGR_LOG_LEVEL``, as text or JSON lines.
    Does nothing if the ``logr`` logger already has a handler."""
    root = logging.getLogger("logr")
    if root.handlers:
        return
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter() if log_format(env) == "json" else logging.Formatter(TEXT_FORMAT))
    handler.addFilter(RedactSecrets())
    root.addHandler(handler)
    root.setLevel(log_level(env))

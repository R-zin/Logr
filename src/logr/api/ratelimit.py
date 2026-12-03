"""Rate limits, kept in memory: enough for the one instance Logr runs as.

Each limit allows ``limit`` requests per ``window`` seconds for one key (an IP
address, a session, or a user id), as a burst or spread out (GCRA: one
timestamp per key, however many requests). Over the limit: 429 with
Retry-After.

The client's address is ``request.client.host``. Behind a reverse proxy uvicorn
sets it from X-Forwarded-For, but only for connections from
``LOGR_TRUSTED_PROXIES`` (default: loopback, i.e. a proxy on the same machine;
``logr.api.app.run`` passes it on), so a client can't pick its own address.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from logr import auth


@dataclass(frozen=True)
class Limit:
    name: str
    limit: int
    window: float  # seconds


# Per client IP. Generous: a college or office network puts many people
# behind one address.
AUTH = Limit("auth", 30, 600)  # sign-in redirects and callbacks
READ = Limit("read", 1200, 60)
# Per session (or per IP when signed out).
WRITE = Limit("write", 120, 60)
# Per user, on actions that send messages or create things for others.
NOTIFY_TEST = Limit("notify-test", 5, 3600)
EMAIL_CONFIRM = Limit("email-confirm", 3, 3600)
INVITES = Limit("invites", 50, 3600)

_MAX_KEYS = 50_000


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._tat: dict[tuple[str, str], float] = {}  # (limit name, key) -> theoretical arrival time
        self._lock = threading.Lock()

    def hit(self, rule: Limit, key: str) -> float:
        """Count one request; 0 if allowed, else seconds until one would be."""
        now = self._clock()
        interval = rule.window / rule.limit
        with self._lock:
            tat = max(self._tat.get((rule.name, key), now), now) + interval
            if tat - now > rule.window:
                return tat - now - rule.window
            self._tat[(rule.name, key)] = tat
            if len(self._tat) > _MAX_KEYS:
                self._tat = {k: v for k, v in self._tat.items() if v > now}
        return 0.0

    def reset(self) -> None:
        with self._lock:
            self._tat.clear()


def client_ip(request_or_scope: Request | Scope) -> str:
    client = request_or_scope.client if isinstance(request_or_scope, Request) else request_or_scope.get("client")
    return client[0] if client else "unknown"


def _too_many(retry: float) -> tuple[dict[str, str], str]:
    secs = max(1, int(retry + 0.999))
    return {"Retry-After": str(secs)}, f"too many requests; try again in {secs} s"


def enforce(request: Request, rule: Limit, key: str) -> None:
    """For a route's own limit (keyed by user id, say): raise 429 when over."""
    retry = request.app.state.limiter.hit(rule, key)
    if retry:
        headers, detail = _too_many(retry)
        raise HTTPException(429, detail, headers=headers)


class RateLimitMiddleware:
    """The IP and session limits for every /api request."""

    def __init__(self, app: ASGIApp, limiter: RateLimiter) -> None:
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return
        ip = client_ip(scope)
        path, method = scope["path"], scope["method"]
        if path.startswith("/api/auth/") and method == "GET":
            rule, key = AUTH, ip
        elif method in ("GET", "HEAD"):
            rule, key = READ, ip
        else:
            rule, key = WRITE, _session_key(scope) or ip
        retry = self.limiter.hit(rule, key)
        if retry:
            headers, detail = _too_many(retry)
            await JSONResponse({"detail": detail}, status_code=429, headers=headers)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _session_key(scope: Scope) -> str | None:
    """A stand-in for the user that needs no database read: the session cookie's
    hash."""
    for name, value in scope.get("headers", []):
        if name == b"cookie":
            for part in value.decode("latin-1").split(";"):
                k, _, v = part.strip().partition("=")
                if k == auth.SESSION_COOKIE and v:
                    return "s:" + hashlib.sha256(v.encode()).hexdigest()[:32]
    return None

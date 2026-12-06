"""Rate limits, kept in memory: enough for the one instance Logr runs as.

Each limit allows ``limit`` requests per ``window`` seconds for one key (an
address, a session, or a user id), as a burst or spread out (GCRA: one
timestamp per key, however many requests, kept in integer nanoseconds so a
full burst isn't cut short by float rounding). Over the limit: 429 with
Retry-After. At most ``_MAX_KEYS`` keys are kept; past that the least recently
used go first, so memory and the cost of a request stay bounded.

The client's address is ``request.client.host``. Behind a reverse proxy uvicorn
sets it from X-Forwarded-For, but only for connections from
``LOGR_TRUSTED_PROXIES`` (default: loopback, i.e. a proxy on the same machine;
``logr.api.app.run`` passes it on), so a client can't pick its own address.
An IPv6 client is keyed by its /64, since one home connection or server has
2^64 addresses to pick from.

Writes count twice: per address (``WRITE_ADDRESS``, generous, for everyone
behind one campus or office address together) and per session (``WRITE``).
The session is the cookie Starlette signs the request in with, and only when
it names a session in the database: a made-up cookie counts as signed out,
i.e. against the address. Phase 10.2: a request with an access token
(``Authorization: Bearer``) counts per user instead, all of that user's tokens
together, when the token is stored; a made-up one counts against the address.
"""

from __future__ import annotations

import ipaddress
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from logr import accounts, apitokens, auth


@dataclass(frozen=True)
class Limit:
    name: str
    limit: int
    window: float  # seconds


# Per client IP. Generous: a college or office network puts many people
# behind one address.
AUTH = Limit("auth", 30, 600)  # sign-in redirects and callbacks
READ = Limit("read", 1200, 60)
# Per session (or per address when signed out).
WRITE = Limit("write", 120, 60)
# Per address, signed in or not: bounds a script that rotates sessions.
WRITE_ADDRESS = Limit("write-address", 600, 60)
# Per user, on actions that send messages or create things for others.
NOTIFY_TEST = Limit("notify-test", 5, 3600)
EMAIL_CONFIRM = Limit("email-confirm", 3, 3600)
INVITES = Limit("invites", 50, 3600)
# Phase 9.2: workspace invitations sent by email, per inviter
WORKSPACE_EMAIL = Limit("workspace-email", 10, 3600)
# Phase 9 review: and per recipient address, from every inviter together (many
# accounts can't take turns flooding one inbox)
WORKSPACE_EMAIL_TO = Limit("workspace-email-to", 3, 86400)

_MAX_KEYS = 50_000


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock  # seconds
        # (limit name, key) -> theoretical arrival time in ns; least recently used first
        self._tat: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._lock = threading.Lock()

    def hit(self, rule: Limit, key: str) -> float:
        """Count one request; 0 if allowed, else seconds until one would be."""
        now = round(self._clock() * 1e9)
        window = round(rule.window * 1e9)
        interval = window // rule.limit  # limit * interval <= window: a full burst fits
        k = (rule.name, key)
        with self._lock:
            prev = self._tat.get(k)
            if prev is not None:
                self._tat.move_to_end(k)  # a refused key is in use too: keep it
            tat = max(prev if prev is not None else now, now) + interval
            if tat - now > window:
                return (tat - now - window) / 1e9
            self._tat[k] = tat
            while len(self._tat) > _MAX_KEYS:
                self._tat.popitem(last=False)
        return 0.0

    def reset(self) -> None:
        with self._lock:
            self._tat.clear()


def client_ip(request_or_scope: Request | Scope) -> str:
    client = request_or_scope.client if isinstance(request_or_scope, Request) else request_or_scope.get("client")
    return client[0] if client else "unknown"


def address_key(host: str) -> str:
    """The key for a client address: IPv4 as is, IPv6 by its /64 network, an
    IPv4-mapped IPv6 address as the IPv4 address."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, 64), strict=False))
    return str(ip)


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
    """The address and session limits for every /api request. ``db_path``
    (oauth mode) is where sessions are looked up; without it (local mode)
    writes count per address only."""

    def __init__(self, app: ASGIApp, limiter: RateLimiter, db_path: str | None = None) -> None:
        self.app = app
        self.limiter = limiter
        self.db_path = db_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return
        address = address_key(client_ip(scope))
        path, method = scope["path"], scope["method"]
        if path.startswith("/api/auth/") and method == "GET":
            checks = [(AUTH, address)]
        elif method in ("GET", "HEAD"):
            checks = [(READ, address)]
        else:
            checks = [(WRITE_ADDRESS, address), (WRITE, await self._session_key(scope) or address)]
        for rule, key in checks:
            retry = self.limiter.hit(rule, key)
            if retry:
                headers, detail = _too_many(retry)
                await JSONResponse({"detail": detail}, status_code=429, headers=headers)(scope, receive, send)
                return
        await self.app(scope, receive, send)

    async def _session_key(self, scope: Scope) -> str | None:
        """The session this request signs in with (Starlette's reading of the
        Cookie header: the last ``logr_session`` wins), if it exists; for an
        access token, its user (``auth`` reads only the token then, too)."""
        conn = HTTPConnection(scope)
        bearer = auth.bearer_of(conn.headers.get("authorization"))
        if bearer is not None:
            if self.db_path is None:
                return None
            user_id = await run_in_threadpool(_token_owner, self.db_path, bearer)
            return f"u:{user_id}" if user_id else None
        token = conn.cookies.get(auth.SESSION_COOKIE)
        if not token or self.db_path is None:
            return None
        if not await run_in_threadpool(_session_exists, self.db_path, token):
            return None
        return "s:" + accounts.token_hash(token)[:32]


def _session_exists(db_path: str, token: str) -> bool:
    """One indexed read, writes only. Expiry isn't checked: a stale session
    still keys only its own requests, and sign-in itself is limited."""
    try:
        db = sqlite3.connect(db_path, timeout=5)
    except sqlite3.Error:
        return False
    try:
        return accounts.has_session(db, token)
    except sqlite3.Error:
        return False
    finally:
        db.close()


def _token_owner(db_path: str, token: str) -> str | None:
    """Phase 10.2: whose access token this is (one indexed read, writes only)."""
    try:
        db = sqlite3.connect(db_path, timeout=5)
    except sqlite3.Error:
        return None
    try:
        return apitokens.owner(db, token)
    except sqlite3.Error:
        return None
    finally:
        db.close()

"""Security headers on every response, and the dashboard's Content Security Policy.

Every response (API, calendar feed, dashboard pages and assets, errors, 413s,
429s and 500s) gets ``COMMON_HEADERS`` and, unless it set its own, ``API_CSP``:
JSON can't run scripts, so it may load nothing and may not be framed. Every
``/api`` response also gets ``Cache-Control: private, no-store`` unless the
route chose its own (the ETag'd reads and the calendar feed do): most answers
are someone's own data, and a shared cache must never hand them to another. ``Strict-Transport-Security``
is added only when the request arrived over HTTPS: behind a proxy uvicorn takes
the scheme from ``X-Forwarded-Proto``, but only from ``LOGR_TRUSTED_PROXIES``
(``logr.api.app.run``), so a client on plain http can't switch it on.

Dashboard pages (``DashboardFiles``) get ``dashboard_csp``: scripts from this
origin plus the inline scripts of that page only, allowed by their SHA-256. The
static Next.js export puts its hydration data in inline ``<script>`` tags that
differ per page; ``web/scripts/csp-manifest.mjs`` hashes them after every
``npm run build`` and writes ``web/out/csp.json``::

    {"version": 1, "pages": {"index.html": {"script": ["sha256-..."], "style": [],
                                            "style_attr": []}, ...}}

Without that file (an old build, or ``next build`` run by hand) pages get the
same policy with no inline scripts allowed, so the dashboard won't start, and
the log says once how to fix it: failing closed beats silently allowing inline
script. A hash that isn't a plain ``sha256-<base64>`` is ignored, so an edited
manifest can't add sources.

The service worker at ``/sw.js`` (Phase 9.5) gets ``SW_CSP`` instead: a worker
runs under its own script's policy, and it needs to fetch from this origin.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

MANIFEST = "csp.json"
MANIFEST_VERSION = 1
CSP = "Content-Security-Policy"
HSTS = "max-age=31536000; includeSubDomains"

# Browser features Logr never uses (it does copy links to the clipboard, so
# clipboard-write keeps its default). Only names Chromium knows: it warns in the
# console about an unknown one on every page.
DENIED_FEATURES = (
    "accelerometer", "autoplay", "camera", "display-capture", "encrypted-media", "fullscreen", "geolocation",
    "gyroscope", "hid", "idle-detection", "magnetometer", "microphone", "midi", "payment", "picture-in-picture",
    "publickey-credentials-get", "screen-wake-lock", "serial", "usb", "xr-spatial-tracking",
)
COMMON_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # Same-origin requests keep the full URL; other sites see only the origin,
    # so a token in a URL (calendar feed, email confirmation) never leaves it.
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": ", ".join(f"{f}=()" for f in DENIED_FEATURES),
    "Cross-Origin-Opener-Policy": "same-origin",
    "X-Frame-Options": "DENY",  # for browsers without CSP frame-ancestors
}
# JSON, the calendar feed, assets, redirects: nothing to load, nothing to run.
# base-uri and form-action don't fall back to default-src, so they're set too.
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
API_CACHE = "private, no-store"
# The service worker (web/sw/sw.js, served as /sw.js; Phase 9.5) runs under the
# policy of its own script's response, so API_CSP would stop it fetching at
# all. It may fetch from this origin and nothing else, and runs nothing more.
SW_PATH = "sw.js"
SW_CSP = "default-src 'none'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
# Profile pictures in the navigation: GitHub's and Google's avatar hosts.
AVATAR_HOSTS = ("https://avatars.githubusercontent.com", "https://lh3.googleusercontent.com")
# FastAPI's interactive docs page loads Swagger UI from this CDN.
DOCS_CDN = "https://cdn.jsdelivr.net"

_HASH = re.compile(r"sha256-[A-Za-z0-9+/]{43}=")
_INLINE_SCRIPT = re.compile(r"<script\b(?P<attrs>[^>]*)>(?P<body>.*?)</script\s*>", re.S | re.I)


@dataclass(frozen=True)
class PageHashes:
    """What one page runs inline: scripts, ``<style>`` elements, ``style=""`` attributes."""

    script: tuple[str, ...] = ()
    style: tuple[str, ...] = ()
    style_attr: tuple[str, ...] = ()


def _quoted(hashes: tuple[str, ...]) -> list[str]:
    return [f"'{h}'" for h in hashes]


def dashboard_csp(page: PageHashes) -> str:
    """The policy for one dashboard page."""
    style = ["'self'", *_quoted(page.style)]
    if page.style_attr:  # hashes match style attributes only with 'unsafe-hashes'
        style += ["'unsafe-hashes'", *_quoted(page.style_attr)]
    return "; ".join([
        "default-src 'self'",
        " ".join(["script-src", "'self'", *_quoted(page.script)]),
        " ".join(["style-src", *style]),
        " ".join(["img-src", "'self'", *AVATAR_HOSTS]),
        "connect-src 'self'",
        # Phase 9.5: the installable app's service worker and manifest, from here only
        "worker-src 'self'",
        "manifest-src 'self'",
        "object-src 'none'",
        "frame-ancestors 'none'",
        "base-uri 'self'",
        "form-action 'self'",
    ])


def sha256_source(text: str | bytes) -> str:
    raw = text.encode() if isinstance(text, str) else text
    return "sha256-" + base64.b64encode(hashlib.sha256(raw).digest()).decode()


def docs_csp(html: str) -> str:
    """The policy for FastAPI's /api/docs page: Swagger UI from its CDN, plus the
    page's own inline script (hashed here, since FastAPI writes that page)."""
    inline = [m["body"] for m in _INLINE_SCRIPT.finditer(html) if "src=" not in m["attrs"]]
    return "; ".join([
        "default-src 'none'",
        " ".join(["script-src", DOCS_CDN, *(f"'{sha256_source(s)}'" for s in inline)]),
        f"style-src {DOCS_CDN}",
        "img-src 'self' data: https://fastapi.tiangolo.com",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ])


# --- the manifest ------------------------------------------------------------------


def _hashes(entry: Any, key: str) -> tuple[str, ...]:
    values = entry.get(key) if isinstance(entry, dict) else None
    if not isinstance(values, list):
        return ()
    return tuple(v for v in values if isinstance(v, str) and _HASH.fullmatch(v))


def load_manifest(directory: str | Path) -> dict[str, PageHashes] | None:
    """Page path (``admin/index.html``) -> its hashes, or None if the build
    wrote no usable manifest."""
    path = Path(directory) / MANIFEST
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("ignoring %s: %s", path, exc)
        return None
    if not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION or not isinstance(data.get("pages"), dict):
        log.warning("ignoring %s: not a version %d CSP manifest", path, MANIFEST_VERSION)
        return None
    return {page: PageHashes(_hashes(e, "script"), _hashes(e, "style"), _hashes(e, "style_attr"))
            for page, e in data["pages"].items() if isinstance(page, str)}


@dataclass
class DashboardPolicy:
    """The CSP for each page of one built dashboard directory."""

    directory: str
    pages: dict[str, PageHashes] | None
    _warned: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, directory: str | Path) -> DashboardPolicy:
        return cls(os.path.realpath(directory), load_manifest(directory))

    def _warn_once(self, key: str, msg: str, *args: object) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(msg, *args)

    def for_file(self, full_path: str | os.PathLike[str]) -> str:
        rel = Path(os.path.relpath(os.path.realpath(full_path), self.directory)).as_posix()
        if self.pages is None:
            self._warn_once("", "%s has no usable %s, so dashboard pages may run no inline script and won't "
                            "start: rebuild the dashboard with `npm run build` in web/", self.directory, MANIFEST)
            return dashboard_csp(PageHashes())
        page = self.pages.get(rel)
        if page is None:
            self._warn_once(rel, "%s isn't in %s (stale build?), so it may run no inline script: rebuild the "
                            "dashboard with `npm run build` in web/", rel, MANIFEST)
            return dashboard_csp(PageHashes())
        return dashboard_csp(page)


class DashboardFiles(StaticFiles):
    """The built dashboard (``html=True``), each HTML page with its own CSP."""

    def __init__(self, *, directory: str | Path, policy: DashboardPolicy | None = None) -> None:
        super().__init__(directory=str(directory), html=True)
        self.policy = policy or DashboardPolicy.load(directory)

    def _with_policy(self, response: Response, full_path: str | os.PathLike[str]) -> Response:
        if str(full_path).endswith(".html"):
            response.headers[CSP] = self.policy.for_file(full_path)
        elif os.path.realpath(full_path) == os.path.join(self.policy.directory, SW_PATH):
            response.headers[CSP] = SW_CSP
            response.headers["Cache-Control"] = "no-cache"  # browsers see a new build's worker at once
        return response

    def file_response(self, full_path: Any, stat_result: os.stat_result, scope: Scope,
                      status_code: int = 200) -> Response:
        return self._with_policy(super().file_response(full_path, stat_result, scope, status_code), full_path)

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        # 404.html is served without going through file_response.
        if isinstance(response, FileResponse) and CSP.lower() not in response.headers:
            self._with_policy(response, response.path)
        return response


# --- the middleware ------------------------------------------------------------------


class SecurityHeaders:
    """Adds the headers to every HTTP response. ``install`` puts it outside
    everything, Starlette's error handler included, so rate-limit refusals and
    500s get them too."""

    def __init__(self, app: ASGIApp, docs_path: str | None = None) -> None:
        self.app = app
        self.docs_path = docs_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        https = scope.get("scheme") == "https"
        api = scope["path"] == "/api" or scope["path"].startswith("/api/")

        def add(message: Message, csp: str) -> None:
            headers = MutableHeaders(scope=message)
            for name, value in COMMON_HEADERS.items():
                headers.setdefault(name, value)
            if https:
                headers.setdefault("Strict-Transport-Security", HSTS)
            headers.setdefault(CSP, csp)
            if api:
                headers.setdefault("Cache-Control", API_CACHE)

        if scope["path"] == self.docs_path:
            await self._docs(scope, receive, send, add)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                add(message, API_CSP)
            await send(message)

        await self.app(scope, receive, send_with_headers)

    async def _docs(self, scope: Scope, receive: Receive, send: Send, add: Any) -> None:
        """The docs page is small: hold it back to hash its inline script."""
        start: Message | None = None
        body: list[bytes] = []

        async def hold(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body" or start is None:
                await send(message)
                return
            body.append(message.get("body", b""))
            if message.get("more_body"):
                return
            html = b"".join(body)
            is_html = MutableHeaders(scope=start).get("content-type", "").startswith("text/html")
            add(start, docs_csp(html.decode("utf-8", "replace")) if is_html else API_CSP)
            await send(start)
            await send({"type": "http.response.body", "body": html})

        await self.app(scope, receive, hold)


def install(app: Any) -> None:
    """Wrap a FastAPI app's whole middleware stack in ``SecurityHeaders``.
    ``add_middleware`` would put it inside Starlette's ServerErrorMiddleware,
    whose 500 for an unhandled exception would then go out without them."""
    build = app.build_middleware_stack
    docs_path = getattr(app, "docs_url", None)

    def build_with_headers() -> ASGIApp:
        return SecurityHeaders(build(), docs_path=docs_path)

    app.build_middleware_stack = build_with_headers

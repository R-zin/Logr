"""The FastAPI application: JSON API under /api, optional built dashboard at /."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.routing import Match, Mount
from starlette.types import Scope

from logr import auth as auth_mod
from logr import limits, llmconfig
from logr.auth import AuthConfig
from logr.catalog import ListingsCache
from logr.logging_config import AccessTiming
from logr.logging_config import RedactSecrets as RedactSecrets  # re-exported
from logr.logging_config import server_log_config as log_config
from logr.notify import NotifierConfig
from logr.store import enabled_sources

from . import account, admin, feeds, hackathons, health, llm_admin, searches, security, site, sync, tracking
from . import controls as controls_routes
from . import discovery as discovery_routes
from . import ingest as ingest_routes
from . import mailbox as mailbox_routes  # Phase 10.2 (c)
from . import manual as manual_routes
from . import portfolio as portfolio_routes
from . import stats as stats_routes
from . import suggestions as suggestion_routes
from . import tokens as token_routes  # Phase 10.2 (c)
from . import workspaces as workspace_routes
from .bodylimit import BodyLimit
from .deps import csrf
from .ratelimit import RateLimiter, RateLimitMiddleware


class _StaticMount(Mount):
    """The dashboard at ``/``, which never claims ``/api`` paths: an unknown API
    path falls through to the router's JSON 404 (or 405) instead of the SPA."""

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        path = scope.get("path", "")
        if path == "/api" or path.startswith("/api/"):
            return Match.NONE, {}
        return super().matches(scope)


def create_app(
    db_path: str | Path,
    *,
    auth: AuthConfig | None = None,
    static_dir: str | Path | None = None,
    notifier: NotifierConfig | None = None,
    api_docs: bool | None = None,
) -> FastAPI:
    config = auth if auth is not None else AuthConfig.from_env()
    docs = api_docs if api_docs is not None else api_docs_enabled(config)
    notifier_config = notifier if notifier is not None else NotifierConfig.from_env()
    # Phase 7.4-7.5: bad LOGR_SOURCES or operator details stop the server here (ValueError)
    enabled_sources()
    site_config = site.SiteConfig.from_env()
    llm_config = llmconfig.load()  # Phase 10: LOGR_LLM_*; None = extraction is off
    # CSRF is an app-wide dependency so it covers every router, auth's included.
    app = FastAPI(title="Logr", docs_url="/api/docs" if docs else None, redoc_url=None,
                  openapi_url="/api/openapi.json", dependencies=[Depends(csrf)])
    app.state.db_path = str(db_path)
    app.state.auth = config
    app.state.notifier = notifier_config
    app.state.site = site_config
    app.state.llm = llm_config
    app.state.limiter = RateLimiter()
    app.state.listings = ListingsCache()  # merged listings between requests (logr.catalog)
    app.add_middleware(BodyLimit)  # 413 over bodylimit.MAX_BODY; inside the rate limit, which counts it
    app.add_middleware(RateLimitMiddleware, limiter=app.state.limiter,
                       db_path=str(db_path) if config.mode == "oauth" else None)
    auth_mod.ensure_users_table(str(db_path))

    @app.exception_handler(limits.LimitReached)
    def _limit_reached(request: Request, exc: limits.LimitReached) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    def _invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        """422 saying where and why, never what was sent. FastAPI's own answer echoes each rejected value
        (``input``), which reflected secrets back to the caller and, for a lone surrogate (JSON ``"\\ud800"``:
        valid JSON, not valid UTF-8), could not be encoded, so the refusal itself became a 500."""
        detail = [{"type": _printable(str(e.get("type", "value_error"))),
                   "loc": [x if isinstance(x, int) else _printable(str(x)) for x in e.get("loc", ())],
                   "msg": _printable(str(e.get("msg", "invalid value")))}
                  for e in exc.errors()[:MAX_ERRORS]]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.exception_handler(UnicodeEncodeError)
    def _unstorable_text(request: Request, exc: UnicodeEncodeError) -> JSONResponse:
        """A string with a lone surrogate (JSON ``"\\ud800"``) passes validation as a plain ``str`` but can't be
        written to SQLite. It is the caller's input, so a 422, not a 500. Any other encoding error is a bug
        on our side: re-raised, so it stays a 500 that Sentry reports."""
        if exc.reason != "surrogates not allowed":
            raise exc
        return JSONResponse({"detail": [{"type": "string_unicode", "loc": ["body"],
                                         "msg": "the text contains a character that can't be stored "
                                                "(an unpaired surrogate)"}]}, status_code=422)

    app.include_router(auth_mod.router)
    app.include_router(hackathons.router)
    app.include_router(tracking.router)
    app.include_router(searches.router)
    app.include_router(sync.router)
    app.include_router(feeds.router)
    app.include_router(account.router)
    app.include_router(admin.router)
    app.include_router(health.router)
    app.include_router(site.router)  # public: operator details for the privacy/terms/contact pages
    # Phase 8.4: hackathons added by hand, suggestions for everyone and their review
    app.include_router(manual_routes.router)
    app.include_router(suggestion_routes.router)
    app.include_router(suggestion_routes.admin_router)
    app.include_router(discovery_routes.router)  # Phase 8.3: not interested, last visit
    app.include_router(stats_routes.router)  # Phase 9.5: the Stats page
    app.include_router(portfolio_routes.router)  # Phase 9.5: GET /api/portfolio
    app.include_router(controls_routes.router)  # Phase 9.3: mutes, one-click unsubscribe
    app.include_router(llm_admin.router)  # Phase 10.1: GET /api/admin/llm
    workspace_routes.install(app)  # Phase 9.2: shared workspaces, invites, and their 404/403/409
    app.include_router(ingest_routes.router)  # Phase 10.1-10.2: drafts read from text or a link
    # Phase 10.2 (c): personal access tokens and the forwarding address
    app.include_router(token_routes.router)
    app.include_router(mailbox_routes.router)

    if static_dir is not None and Path(static_dir).is_dir():
        app.router.routes.append(_StaticMount("/", app=security.DashboardFiles(directory=static_dir),
                                              name="static"))
    security.install(app)  # last, so its headers cover every response
    return app


MAX_ERRORS = 25  # entries in a 422; a body with thousands of bad items must not make a huge answer


def _printable(text: str) -> str:
    """``text`` with anything UTF-8 can't encode (lone surrogates) written out as ``\\udXXX``."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def api_docs_enabled(config: AuthConfig, env: dict[str, str] | None = None) -> bool:
    """Serve the interactive docs page (``/api/docs``)? ``LOGR_API_DOCS=on|off``;
    by default on in local mode only. The page runs Swagger UI's scripts from a
    CDN on the API's own origin, which a server where people sign in shouldn't
    do unless its operator asks. ``/api/openapi.json`` (plain JSON) stays."""
    env = env if env is not None else dict(os.environ)
    value = (env.get("LOGR_API_DOCS") or "").strip().lower()
    if value in ("on", "off"):
        return value == "on"
    if value:
        raise ValueError(f"LOGR_API_DOCS must be on or off, not {value!r}")
    return config.mode == "local"


def trusted_proxies(env: dict[str, str] | None = None) -> str:
    """Addresses whose X-Forwarded-For uvicorn believes (``LOGR_TRUSTED_PROXIES``,
    comma-separated IPs or CIDRs). Default: loopback, i.e. a reverse proxy on the
    same machine; a remote client can't connect from there."""
    env = env if env is not None else dict(os.environ)
    return (env.get("LOGR_TRUSTED_PROXIES") or "").strip() or "127.0.0.1,::1"


def run(db_path: str | Path, host: str = "127.0.0.1", port: int = 8000,
        static_dir: str | Path | None = None) -> None:
    import uvicorn

    if AuthConfig.from_env().mode == "oauth":  # refuse to serve sign-in at an address we'd have to guess
        auth_mod.check_public_base_url(os.environ.get("LOGR_BASE_URL", ""))
    uvicorn.run(AccessTiming(create_app(db_path, static_dir=static_dir)), host=host, port=port,
                log_config=log_config(),
                proxy_headers=True, forwarded_allow_ips=trusted_proxies())

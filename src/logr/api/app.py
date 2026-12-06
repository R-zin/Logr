"""The FastAPI application: JSON API under /api, optional built dashboard at /."""

from __future__ import annotations

import copy
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI
from starlette.routing import Match, Mount
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from logr import auth as auth_mod
from logr.auth import AuthConfig
from logr.notify import NotifierConfig

from . import account, feeds, hackathons, health, searches, sync, tracking
from .deps import csrf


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
) -> FastAPI:
    config = auth if auth is not None else AuthConfig.from_env()
    notifier_config = notifier if notifier is not None else NotifierConfig.from_env()
    # CSRF is an app-wide dependency so it covers every router, auth's included.
    app = FastAPI(title="Logr", docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json",
                  dependencies=[Depends(csrf)])
    app.state.db_path = str(db_path)
    app.state.auth = config
    app.state.notifier = notifier_config
    auth_mod.ensure_users_table(str(db_path))

    app.include_router(auth_mod.router)
    app.include_router(hackathons.router)
    app.include_router(tracking.router)
    app.include_router(searches.router)
    app.include_router(sync.router)
    app.include_router(feeds.router)
    app.include_router(account.router)
    app.include_router(health.router)

    if static_dir is not None and Path(static_dir).is_dir():
        app.router.routes.append(_StaticMount("/", app=StaticFiles(directory=str(static_dir), html=True),
                                              name="static"))
    return app


# Query parameters that are credentials: the calendar-feed token (polled by
# calendar apps for months) and the one-time OAuth code.
_SECRET_PARAMS = re.compile(r"([?&](?:token|code)=)[^&#\s]*")


class RedactSecrets(logging.Filter):
    """Blanks credential query parameters in uvicorn's access-log lines (whose
    args are ``(client, method, path, http_version, status)``)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_SECRET_PARAMS.sub(r"\1[redacted]", a) if isinstance(a, str) else a
                                for a in record.args)
        return True


def log_config() -> dict[str, Any]:
    """Uvicorn's default logging, with ``RedactSecrets`` on the access log."""
    import uvicorn.config

    cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    cfg.setdefault("filters", {})["redact_secrets"] = {"()": RedactSecrets}
    cfg["handlers"]["access"]["filters"] = ["redact_secrets"]
    return cfg


def run(db_path: str | Path, host: str = "127.0.0.1", port: int = 8000,
        static_dir: str | Path | None = None) -> None:
    import uvicorn

    uvicorn.run(create_app(db_path, static_dir=static_dir), host=host, port=port, log_config=log_config())

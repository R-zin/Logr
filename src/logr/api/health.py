"""GET /api/health (public): can Logr serve, and is it keeping up?

200 with ``status: "ok"`` or ``"degraded"`` (and the ``problems``) whenever the
database can be read; 503 when it can't. Nothing secret: no error texts, URLs
or user data — those are in ``/api/sync/status`` and the admin alerts.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from logr import migrations
from logr.models import utcnow
from logr.store import Store

log = logging.getLogger(__name__)
router = APIRouter()

SYNC_STALE = timedelta(hours=24)  # same as the admins' "no successful sync" alert
NOTIFY_STALE = timedelta(hours=1)  # the scheduler's notify job runs every 15 minutes


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=utcnow().tzinfo)


def _ago(td: timedelta) -> str:
    hours = td.total_seconds() / 3600
    return f"{hours:.0f} hours" if hours >= 2 else f"{td.total_seconds() / 60:.0f} minutes"


def check(store: Store, now: datetime) -> dict[str, Any]:
    """Sources turned off by ``LOGR_SOURCES`` aren't synced, so they're left out:
    they'd only ever look stale."""
    db = store.db
    problems: list[str] = []
    sources = []
    for src, last_ok, last_any in db.execute(
            "SELECT source, MAX(CASE WHEN error IS NULL THEN finished_at END), MAX(started_at)"
            " FROM sync_runs GROUP BY source ORDER BY source"):
        if not store.is_enabled(src):
            continue
        sources.append({"source": src, "last_ok_at": _dt(last_ok), "last_run_at": _dt(last_any)})
    oks = [s["last_ok_at"] for s in sources if s["last_ok_at"]]
    if not store.enabled:
        pass  # LOGR_SOURCES=none: nothing is meant to sync
    elif not oks:
        problems.append("no successful sync yet")
    elif now - max(oks) > SYNC_STALE:
        problems.append(f"no successful sync for {_ago(now - max(oks))}")
    jobs = {job: _dt(at) for job, at in db.execute("SELECT job, last_run_at FROM scheduler_state")}
    notify_at = jobs.get("notify")
    if notify_at is not None and now - notify_at > NOTIFY_STALE:
        problems.append(f"reminders last went out {_ago(now - notify_at)} ago")
    return {
        "status": "degraded" if problems else "ok",
        "problems": problems,
        "database": {"ok": True, "schema_version": migrations.version(db)},
        "sources": sources,
        "scheduler": {"notify_last_run_at": notify_at, "sync_last_run_at": jobs.get("sync")},
        "checked_at": now,
    }


@router.get("/api/health")
def health(request: Request) -> JSONResponse:
    now = utcnow()
    try:
        store = Store(request.app.state.db_path)
        try:
            body = check(store, now)
        finally:
            store.close()
    except (sqlite3.Error, OSError, migrations.SchemaTooNew) as exc:
        log.error("health check: database unavailable: %s", exc)
        return JSONResponse({"status": "down", "problems": ["database unavailable"],
                             "database": {"ok": False}, "checked_at": now.isoformat()}, status_code=503)
    return JSONResponse(_jsonable(body), headers={"Cache-Control": "no-store"})


def _jsonable(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat().replace("+00:00", "Z")
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_jsonable(x) for x in v]
    return v

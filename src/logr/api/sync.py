"""Sync: GET /api/sync/status (public), POST /api/sync (admin, background thread)."""

from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, HTTPException, Request

import logr.sync as logr_sync
from logr import locks
from logr.models import Source
from logr.scheduler import luma_scope
from logr.store import Store

from .deps import AdminDep, StoreDep, dt_or_none
from .schemas import SyncRunOut, SyncStarted, SyncStatusOut

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/sync")

def is_running(store: Store) -> bool:
    """A sync is running anywhere: here, in the scheduler, or ``logr sync``
    in another process (they share one lease in the database, ``logr.locks``)."""
    return locks.holder(store.db, locks.SYNC) is not None


def _run(db_path: str, admins: list[str], lease: locks.Lease) -> None:
    store: Store | None = None
    try:
        store = Store(db_path)
        places = luma_scope(store.db, admins=admins)
        opts = logr_sync.SyncOptions(connector_opts={Source.LUMA: {"places": places}})
        logr_sync.sync(store, None, options=opts)  # looked up at call time (tests stub it)
    except Exception:  # a background thread has nobody to raise to
        log.exception("background sync failed")
    finally:
        try:
            store = store or Store(db_path)
            locks.release(store.db, lease)
        except Exception:  # it expires after SYNC_TTL anyway
            log.exception("could not release the sync lock")
        finally:
            if store is not None:
                store.close()


@router.get("/status", response_model=SyncStatusOut)
def sync_status(store: StoreDep) -> SyncStatusOut:
    runs = [
        SyncRunOut(
            source=r["source"], started_at=dt_or_none(r["started_at"]), finished_at=dt_or_none(r["finished_at"]),
            fetched=r["fetched"] or 0, created=r["created"] or 0, updated=r["updated"] or 0,
            enriched=r["enriched"] or 0, enrich_errors=r["enrich_errors"] or 0, delisted=r["delisted"] or 0,
            error=r["error"],
        )
        for r in store.last_runs()
    ]
    return SyncStatusOut(runs=runs, running=is_running(store))


@router.post("", status_code=202, response_model=SyncStarted)
def start_sync(request: Request, admin: AdminDep, store: StoreDep) -> SyncStarted:
    lease = locks.acquire(store.db, locks.SYNC, "dashboard", locks.SYNC_TTL)
    if lease is None:
        current = locks.holder(store.db, locks.SYNC)
        raise HTTPException(status_code=409,
                            detail=locks.busy_message(current) if current else "a sync is already running")
    try:
        cfg = request.app.state.auth
        admins = ["local"] if cfg.mode == "local" else sorted(cfg.admins)
        threading.Thread(target=_run, args=(request.app.state.db_path, admins, lease),
                         name="logr-sync", daemon=True).start()
    except BaseException:
        locks.release(store.db, lease)
        raise
    return SyncStarted(started=True)


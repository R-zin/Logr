"""The signed-in user's account: GET /api/me/export, DELETE /api/me."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from logr import auth, userdata

from .deps import StoreDep, UserDep

router = APIRouter(prefix="/api/me")


@router.get("/export")
def export_me(store: StoreDep, user: UserDep) -> JSONResponse:
    """Everything Logr keeps for you (``logr.userdata`` format), as a download."""
    data = userdata.export_user(store.db, user.id)
    name = f"logr-export-{datetime.now(UTC):%Y%m%d}.json"
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                       "Cache-Control": "no-store"})


@router.delete("", status_code=204)
def delete_me(request: Request, store: StoreDep, user: UserDep) -> Response:
    """Delete the account and all its data, and sign out. Not in local mode:
    there the one user's data is the whole install (use ``logr backup``, then
    delete the database file)."""
    config: auth.AuthConfig = request.app.state.auth
    if config.mode == "local":
        raise HTTPException(status_code=409, detail="local mode has no account to delete")
    userdata.delete_user(store.db, user.id)
    response = Response(status_code=204)
    auth.end_session(response, config)
    return response

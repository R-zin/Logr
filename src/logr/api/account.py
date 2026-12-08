"""The signed-in user's account: GET /api/me/export, DELETE /api/me, and the
list of their sessions (GET /api/me/sessions, DELETE /api/me/sessions/{id})."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from logr import accounts, auth, userdata

from .deps import RowId, StoreDep, UserDep, not_found
from .schemas import SessionOut, SessionsOut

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


@router.get("/sessions", response_model=SessionsOut)
def my_sessions(request: Request, store: StoreDep, user: UserDep) -> SessionsOut:
    """Where you're signed in. Empty in local mode, which has no sessions."""
    if request.app.state.auth.mode == "local":
        return SessionsOut(sessions=[])
    current = auth.current_session_id(request)
    return SessionsOut(sessions=[
        SessionOut(id=x.id, created_at=x.created_at, last_seen_at=x.last_seen_at, user_agent=x.user_agent,
                   current=x.id == current)
        for x in accounts.sessions_of(store.db, user.id)])


@router.delete("/sessions/{session_id}", status_code=204)
def end_my_session(request: Request, session_id: RowId, store: StoreDep, user: UserDep) -> Response:
    """Sign out one of your sessions; ending the current one also clears its cookie."""
    if not accounts.revoke(store.db, user.id, session_id):
        raise not_found("no such session")
    response = Response(status_code=204)
    if session_id == auth.current_session_id(request):
        auth.end_session(response, request.app.state.auth)
    return response

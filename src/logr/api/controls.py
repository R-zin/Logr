"""Phase 9.3 notification controls: muting one tracked hackathon
(/api/tracked/{uid}/mute) and one-click email unsubscribe (/api/unsubscribe)."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from logr import notify, unsubscribe
from logr.scopes import Role, Scope, scope_for
from logr.tracking import Tracker

from .deps import MAX_ID, StoreDep, UserViewDep, View, bad_request, not_found
from .feeds import notifier_config
from .schemas import MuteOut, UnsubscribeOut

router = APIRouter(prefix="/api")

WorkspaceQ = Annotated[int | None, Query(ge=1, le=MAX_ID, description="the workspace's board; leave out for your own")]


def _scope(view: View, workspace_id: int | None) -> Scope:
    """Muting is personal, so a viewer may mute a workspace's hackathon too
    (``deps.tracking_scope`` would ask an editor for a PUT). A workspace the
    caller can't see raises ``scopes.NotFound``, which the app answers with the
    one 404 of every workspace route (Phase 9.2), never naming the id."""
    return scope_for(view.store.db, view.user_id, workspace_id, Role.VIEWER)


def _tracked(view: View, scope: Scope, uid: str) -> bool:
    return Tracker(view.store.db, scope, migrate=False).get(uid) is not None


@router.get("/tracked/{uid}/mute", response_model=MuteOut)
def get_mute(uid: str, view: UserViewDep, workspace_id: WorkspaceQ = None) -> MuteOut:
    scope = _scope(view, workspace_id)
    if not _tracked(view, scope, uid):
        raise not_found(f"not tracking {uid!r}")
    return MuteOut(uid=uid, workspace_id=workspace_id,
                   muted=notify.is_muted(view.store.db, view.user_id, scope, uid))


@router.put("/tracked/{uid}/mute", response_model=MuteOut)
def mute(uid: str, view: UserViewDep, workspace_id: WorkspaceQ = None) -> MuteOut:
    """No reminders or moved alerts about this hackathon from this board, and
    no calendar alarms, for you only (other members of a workspace still get them)."""
    scope = _scope(view, workspace_id)
    if not _tracked(view, scope, uid):
        raise not_found(f"not tracking {uid!r}")
    notify.set_muted(view.store.db, view.user_id, scope, uid, True)  # LimitReached → 400
    return MuteOut(uid=uid, workspace_id=workspace_id, muted=True)


@router.delete("/tracked/{uid}/mute", response_model=MuteOut)
def unmute(uid: str, view: UserViewDep, workspace_id: WorkspaceQ = None) -> MuteOut:
    """Undo a mute (also of a hackathon no longer tracked on that board)."""
    scope = _scope(view, workspace_id)
    changed = notify.set_muted(view.store.db, view.user_id, scope, uid, False)
    if not changed and not _tracked(view, scope, uid):
        raise not_found(f"not tracking {uid!r}")
    return MuteOut(uid=uid, workspace_id=workspace_id, muted=False)


# --- one-click unsubscribe (RFC 8058) ---------------------------------------------------------------


def _secret(request: Request) -> str | None:
    """The key unsubscribe links are made with: the notifier's (from
    LOGR_SESSION_SECRET, as in the scheduler), else the session secret."""
    return notifier_config(request).unsubscribe_secret or getattr(request.app.state.auth, "session_secret", None)


TokenQ = Annotated[str, Query(max_length=unsubscribe.MAX_TOKEN)]


@router.post("/unsubscribe", response_model=UnsubscribeOut)
def unsubscribe_email(request: Request, store: StoreDep, token: TokenQ) -> UnsubscribeOut:
    """Stop email for one kind of message. No sign-in: the token in the link
    is the proof (it is encrypted and signed by the server, and names the
    account and the kind). Mail programs POST here with
    ``List-Unsubscribe=One-Click``; it needs no ``X-Requested-With`` header.
    Doing it twice is harmless."""
    secret = _secret(request)
    found = unsubscribe.read(secret, token) if secret else None
    if found is None:
        raise bad_request("this unsubscribe link isn't valid (it may be from before the server's key changed); "
                          "change your notification settings in Logr instead")
    user_id, kind = found
    exists = user_id == "local" or store.db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone()
    if exists:  # a deleted account has nothing left to change
        notify.unsubscribe_email(store.db, user_id, kind)
    return UnsubscribeOut(kind=kind, done=True)  # type: ignore[arg-type]  # one of unsubscribe.KINDS


@router.get("/unsubscribe", response_class=RedirectResponse, status_code=303)
def unsubscribe_page(token: TokenQ) -> RedirectResponse:
    """A GET changes nothing (link scanners open every link in an email): it
    leads to the page with the button that POSTs."""
    return RedirectResponse(f"/unsubscribe/?token={quote(token, safe='')}", status_code=303)

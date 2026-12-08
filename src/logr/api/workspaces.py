"""Shared workspaces (Phase 9.2, docs/PLAN.md §4): /api/workspaces... and
/api/invites/{token}.

Every route that names a workspace is authorized by ``scopes.scope_for``
through ``_member(need)``, a dependency that runs before the body is read, so
a non-member gets the same 404 (``deps.NO_WORKSPACE``) for a workspace that
exists as for one that doesn't, whatever they send. The domain functions in
``logr.workspaces`` check again. With workspaces off every one of these routes
is a 404, except the list, which says ``enabled: false`` (the dashboard asks
it on every page).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response

from logr import emailconfirm, notify, workspaces
from logr.auth import User
from logr.models import defang, utcnow
from logr.scopes import NotFound, Role, Scope, scope_for, workspaces_enabled

from . import ratelimit
from .deps import MAX_ID, NO_WORKSPACE, RowId, StoreDep, UserDep, View, bad_request, not_found
from .feeds import _base_url, notifier_config
from .schemas import (
    EventOut,
    EventsOut,
    InvitePreviewOut,
    MemberOut,
    MembersOut,
    MoveIn,
    RoleIn,
    TrackedOut,
    TransferIn,
    WorkspaceIn,
    WorkspaceOut,
    WorkspacesOut,
    WsInviteCreated,
    WsInviteIn,
    WsInviteOut,
    WsInvitesOut,
)

router = APIRouter(prefix="/api/workspaces")
invites_router = APIRouter(prefix="/api/invites")

WorkspaceId = Annotated[int, Path(ge=1, le=MAX_ID)]
TOKEN_CHARS = 200


def _member(need: Role):
    """Dependency: the caller is a member with at least ``need``, else 404 / 403."""

    def check(workspace_id: WorkspaceId, store: StoreDep, user: UserDep) -> Scope:
        return scope_for(store.db, user.id, workspace_id, need)

    return Depends(check)


VIEWER, EDITOR, OWNER = _member(Role.VIEWER), _member(Role.EDITOR), _member(Role.OWNER)


def _ws(w: workspaces.Workspace) -> WorkspaceOut:
    return WorkspaceOut(id=w.id, name=w.name, role=w.role.value, members=w.members, created_at=w.created_at)


def _member_out(m: workspaces.Member) -> MemberOut:
    return MemberOut(user_id=m.user_id, role=m.role.value, joined_at=m.joined_at, login=m.login, name=m.name,
                     avatar_url=m.avatar_url)


def _invite_out(i: workspaces.Invite) -> WsInviteOut:
    # an invite is never for an owner (create_invite refuses one), which the type can't tell
    return WsInviteOut(id=i.id, role=i.role.value, created_by=i.created_by,  # type: ignore[arg-type]
                       created_at=i.created_at,
                       expires_at=i.expires_at, max_uses=i.max_uses, uses=i.uses, email=i.email,
                       status=i.status(utcnow()))


# --- workspaces -----------------------------------------------------------------


@router.get("", response_model=WorkspacesOut)
def list_workspaces(store: StoreDep, user: UserDep) -> WorkspacesOut:
    return WorkspacesOut(enabled=workspaces_enabled(), workspaces=[_ws(w) for w in workspaces.mine(store.db, user.id)])


@router.post("", response_model=WorkspaceOut, status_code=201)
def create_workspace(body: WorkspaceIn, store: StoreDep, user: UserDep) -> WorkspaceOut:
    if not workspaces_enabled():
        raise not_found("workspaces are off on this server")
    try:
        return _ws(workspaces.create(store.db, user.id, body.name))
    except ValueError as exc:
        raise bad_request(str(exc)) from None


@router.get("/{workspace_id}", response_model=WorkspaceOut, dependencies=[VIEWER])
def get_workspace(workspace_id: WorkspaceId, store: StoreDep, user: UserDep) -> WorkspaceOut:
    return _ws(workspaces.get(store.db, user.id, workspace_id))


@router.patch("/{workspace_id}", response_model=WorkspaceOut, dependencies=[OWNER])
def rename_workspace(workspace_id: WorkspaceId, body: WorkspaceIn, store: StoreDep, user: UserDep) -> WorkspaceOut:
    try:
        return _ws(workspaces.rename(store.db, user.id, workspace_id, body.name))
    except ValueError as exc:
        raise bad_request(str(exc)) from None


@router.delete("/{workspace_id}", status_code=204, dependencies=[OWNER])
def delete_workspace(workspace_id: WorkspaceId, store: StoreDep, user: UserDep) -> Response:
    workspaces.delete(store.db, user.id, workspace_id)
    return Response(status_code=204)


# --- members --------------------------------------------------------------------


@router.get("/{workspace_id}/members", response_model=MembersOut, dependencies=[VIEWER])
def list_members(workspace_id: WorkspaceId, store: StoreDep, user: UserDep) -> MembersOut:
    return MembersOut(members=[_member_out(m) for m in workspaces.members(store.db, user.id, workspace_id)])


@router.patch("/{workspace_id}/members/{user_id}", response_model=MemberOut, dependencies=[OWNER])
def set_role(workspace_id: WorkspaceId, user_id: str, body: RoleIn, store: StoreDep, user: UserDep) -> MemberOut:
    try:
        return _member_out(workspaces.set_role(store.db, user.id, workspace_id, user_id, Role(body.role)))
    except workspaces.NoSuchMember:
        raise not_found("no such member") from None


@router.delete("/{workspace_id}/members/{user_id}", status_code=204, dependencies=[OWNER])
def remove_member(workspace_id: WorkspaceId, user_id: str, store: StoreDep, user: UserDep) -> Response:
    try:
        workspaces.remove_member(store.db, user.id, workspace_id, user_id)
    except workspaces.NoSuchMember:
        raise not_found("no such member") from None
    return Response(status_code=204)


@router.post("/{workspace_id}/leave", status_code=204, dependencies=[VIEWER])
def leave(workspace_id: WorkspaceId, store: StoreDep, user: UserDep) -> Response:
    workspaces.leave(store.db, user.id, workspace_id)
    return Response(status_code=204)


@router.post("/{workspace_id}/transfer", response_model=WorkspaceOut, dependencies=[OWNER])
def transfer(workspace_id: WorkspaceId, body: TransferIn, store: StoreDep, user: UserDep) -> WorkspaceOut:
    try:
        workspaces.transfer(store.db, user.id, workspace_id, body.user_id)
    except workspaces.NoSuchMember:
        raise not_found("no such member") from None
    return _ws(workspaces.get(store.db, user.id, workspace_id))


# --- invites --------------------------------------------------------------------


@router.get("/{workspace_id}/invites", response_model=WsInvitesOut, dependencies=[OWNER])
def list_invites(workspace_id: WorkspaceId, store: StoreDep, user: UserDep) -> WsInvitesOut:
    return WsInvitesOut(invites=[_invite_out(i) for i in workspaces.invites(store.db, user.id, workspace_id)])


def has_verified_email(store: StoreDep, user: User) -> bool:
    """An address of theirs Logr has confirmed and that hasn't bounced (the
    local user of local mode is exempt, as for reminders)."""
    if not emailconfirm.needs_confirmation(user.id):
        return True
    return store.db.execute("SELECT 1 FROM email_addresses WHERE user_id = ? AND confirmed_at IS NOT NULL"
                            " AND bounced_at IS NULL", (user.id,)).fetchone() is not None


def _join_url(request: Request, token: str) -> str:
    # in the fragment: browsers never send it, so it stays out of server logs and Referer headers
    return f"{_base_url(request)}/join/#{token}"


@router.post("/{workspace_id}/invites", response_model=WsInviteCreated, status_code=201, dependencies=[OWNER])
def create_invite(workspace_id: WorkspaceId, body: WsInviteIn, request: Request, store: StoreDep,
                  user: UserDep) -> WsInviteCreated:
    config = notifier_config(request)
    if body.email is not None:
        if not config.email_enabled:
            raise bad_request("this server can't send email (no SMTP configured); send the link yourself")
        if not has_verified_email(store, user):
            raise bad_request("to invite by email, first confirm an email address of your own in Settings")
        try:
            address = workspaces.check_email(body.email)
        except ValueError as exc:
            raise bad_request(str(exc)) from None
        ratelimit.enforce(request, ratelimit.WORKSPACE_EMAIL, user.id)
        ratelimit.enforce(request, ratelimit.WORKSPACE_EMAIL_TO, address)
    else:
        ratelimit.enforce(request, ratelimit.INVITES, f"ws:{user.id}")
    try:
        inv, token = workspaces.create_invite(store.db, user.id, workspace_id, role=Role(body.role),
                                              max_uses=body.max_uses, email=body.email)
    except ValueError as exc:
        raise bad_request(str(exc)) from None
    url = _join_url(request, token)
    if inv.email is not None:
        try:
            _send_invite(store, user, workspace_id, inv, url, config)
        except notify.ChannelError as exc:
            workspaces.revoke_invite(store.db, user.id, workspace_id, inv.id)
            raise bad_request(f"couldn't send the invitation ({exc}); try again later, or send the link yourself") \
                from None
    return WsInviteCreated(invite=_invite_out(inv), token=token, url=url, emailed=inv.email is not None)


def _send_invite(store: StoreDep, user: User, workspace_id: int, inv: workspaces.Invite, url: str,
                 config: notify.NotifierConfig) -> None:
    """The invitation email: who invited them (a public name, never the
    inviter's address), to which workspace, and the link. Both names are
    chosen by the inviter and go to someone who never asked for this, so they
    are plain text that can't become a link (``models.defang``; the HTML part
    escapes everything): the only link is the invitation's."""
    name = defang(workspaces.get(store.db, user.id, workspace_id).name)
    who = defang((user.name if user.name and "@" not in user.name else None) or "A Logr user")
    days = int(workspaces.INVITE_TTL.total_seconds() // 86400)
    assert inv.email is not None
    notify.EmailChannel(config, inv.email).send(notify.Message(
        kind="invite", key=f"ws-invite:{inv.id}", subject=notify._one_line(f"{who} invited you to “{name}” on Logr"),
        text=(f"{who} invited you to join the workspace “{name}” on Logr as {inv.role.value}: a shared board of "
              f"the hackathons the team is entering.\n\nTo join, open this link and sign in (it works for {days} "
              f"days):\n{url}\n\nIf you don't know who this is, ignore this message: nothing else will be sent.")))


@router.delete("/{workspace_id}/invites/{invite_id}", status_code=204, dependencies=[OWNER])
def revoke_invite(workspace_id: WorkspaceId, invite_id: RowId, store: StoreDep, user: UserDep) -> Response:
    try:
        workspaces.revoke_invite(store.db, user.id, workspace_id, invite_id)
    except workspaces.NoSuchInvite:
        raise not_found("no such invite") from None
    return Response(status_code=204)


# --- the board: moving a hackathon in, the activity log --------------------------------


@router.post("/{workspace_id}/move", response_model=TrackedOut, dependencies=[EDITOR])
def move(workspace_id: WorkspaceId, body: MoveIn, request: Request, store: StoreDep, user: UserDep) -> TrackedOut:
    """Move a hackathon from your own board into the workspace, with its
    status history, team, to-dos and notes (409 if the workspace tracks it)."""
    try:
        t = workspaces.move(store.db, user.id, body.uid, workspace_id)
    except KeyError:
        raise not_found(f"you don't track {body.uid!r} on your own board") from None
    view = View(store, user, cache=getattr(request.app.state, "listings", None), scope=Scope.workspace(workspace_id))
    return view.tracked_out(t)


@router.get("/{workspace_id}/events", response_model=EventsOut, dependencies=[VIEWER])
def list_events(workspace_id: WorkspaceId, store: StoreDep, user: UserDep,
                uid: Annotated[str | None, Query(max_length=300)] = None,
                limit: Annotated[int, Query(ge=1, le=200)] = 50,
                before: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None) -> EventsOut:
    events = workspaces.activity(store.db, user.id, workspace_id, uid=uid, limit=limit, before=before)
    return EventsOut(events=[EventOut(id=e.id, uid=e.uid, actor_id=e.actor_id, kind=e.kind, detail=e.detail,
                                      at=e.at) for e in events])


# --- joining --------------------------------------------------------------------

Token = Annotated[str, Path(max_length=TOKEN_CHARS)]


def _invalid() -> HTTPException:
    return not_found("this invite link is unknown, used up, expired or revoked")


@invites_router.get("/{token}", response_model=InvitePreviewOut)
def preview_invite(token: Token, store: StoreDep, user: UserDep) -> InvitePreviewOut:
    try:
        p = workspaces.preview(store.db, user.id, token)
    except workspaces.InvalidInvite:
        raise _invalid() from None
    return InvitePreviewOut(workspace_id=p.workspace_id, workspace_name=p.workspace_name, role=p.role.value,
                            invited_by=p.invited_by, expires_at=p.expires_at, member=p.member)


@invites_router.post("/{token}/accept", response_model=WorkspaceOut)
def accept_invite(token: Token, store: StoreDep, user: UserDep) -> WorkspaceOut:
    try:
        return _ws(workspaces.accept(store.db, user.id, token))
    except workspaces.InvalidInvite:
        raise _invalid() from None


# --- answering the domain's refusals (installed by app.create_app) --------------------------


def install(app) -> None:
    """``scopes.NotFound`` is 404 with one body for every workspace a caller
    can't see (``deps.NO_WORKSPACE``); ``Forbidden`` 403; ``Conflict`` 409."""
    from fastapi.responses import JSONResponse

    from logr.scopes import Forbidden

    @app.exception_handler(NotFound)
    def _not_found(_request: Request, _exc: NotFound) -> JSONResponse:
        return JSONResponse({"detail": NO_WORKSPACE}, status_code=404)

    @app.exception_handler(Forbidden)
    def _forbidden(_request: Request, exc: Forbidden) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(workspaces.Conflict)
    def _conflict(_request: Request, exc: workspaces.Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    app.include_router(router)
    app.include_router(invites_router)

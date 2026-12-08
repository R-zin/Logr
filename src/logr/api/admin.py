"""Admin: users (list, disable, enable) and invite codes. Admins only."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response

from logr import accounts, auth

from . import ratelimit
from .deps import AdminDep, RowId, StoreDep, not_found
from .schemas import AdminUserOut, AdminUsersOut, InviteCreated, InviteIn, InviteOut, InvitesOut

router = APIRouter(prefix="/api/admin")


def _invite_out(i: accounts.Invite) -> InviteOut:
    return InviteOut(id=i.id, note=i.note, created_by=i.created_by, created_at=i.created_at,
                     expires_at=i.expires_at, used_by=i.used_by, used_at=i.used_at,
                     status=i.status(accounts.utcnow()))


def _user_out(u: accounts.UserSummary, config: auth.AuthConfig) -> AdminUserOut:
    return AdminUserOut(id=u.id, provider=u.provider, login=u.login, name=u.name, created_at=u.created_at,
                        last_login_at=u.last_login_at, disabled_at=u.disabled_at,
                        is_admin=u.id in config.admins, tracked=u.tracked, sessions=u.sessions)


@router.get("/users", response_model=AdminUsersOut)
def users(request: Request, store: StoreDep, _: AdminDep) -> AdminUsersOut:
    config = request.app.state.auth
    return AdminUsersOut(users=[_user_out(u, config) for u in accounts.list_users(store.db)])


def _set_disabled(request: Request, store: StoreDep, admin: auth.User, user_id: str, disabled: bool) -> AdminUserOut:
    config: auth.AuthConfig = request.app.state.auth
    if disabled and user_id == admin.id:
        raise HTTPException(400, "you can't disable your own account")
    if disabled and user_id in config.admins:
        raise HTTPException(400, "admins are set by LOGR_ADMINS; remove them there first")
    if not accounts.set_disabled(store.db, user_id, disabled):
        raise not_found("no such user")
    return next(_user_out(u, config) for u in accounts.list_users(store.db) if u.id == user_id)


@router.post("/users/{user_id}/disable", response_model=AdminUserOut)
def disable(request: Request, user_id: str, store: StoreDep, admin: AdminDep) -> AdminUserOut:
    """Sign the user out everywhere and refuse their sign-ins until re-enabled.
    Their data is kept."""
    return _set_disabled(request, store, admin, user_id, True)


@router.post("/users/{user_id}/enable", response_model=AdminUserOut)
def enable(request: Request, user_id: str, store: StoreDep, admin: AdminDep) -> AdminUserOut:
    return _set_disabled(request, store, admin, user_id, False)


@router.get("/invites", response_model=InvitesOut)
def list_invites(store: StoreDep, _: AdminDep) -> InvitesOut:
    return InvitesOut(invites=[_invite_out(i) for i in accounts.invites(store.db)])


@router.post("/invites", response_model=InviteCreated, status_code=201)
def create_invite(request: Request, body: InviteIn, store: StoreDep, admin: AdminDep) -> InviteCreated:
    ratelimit.enforce(request, ratelimit.INVITES, admin.id)
    invite, code = accounts.create_invite(store.db, admin.id, note=body.note, days=body.days)
    base = request.app.state.auth.base_url
    return InviteCreated(invite=_invite_out(invite), code=code, url=f"{base}/?invite={code}")


@router.delete("/invites/{invite_id}", status_code=204)
def delete_invite(invite_id: RowId, store: StoreDep, _: AdminDep) -> Response:
    if not accounts.delete_invite(store.db, invite_id):
        raise not_found("no such invite")
    return Response(status_code=204)

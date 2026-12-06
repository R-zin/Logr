"""Shared workspaces (Phase 9.2, docs/PLAN.md §4): creating them, members and
roles, invites, moving a personal hackathon in, and the activity log.

Authorization is ``scopes.scope_for`` and nothing else: every function here
that acts on a workspace takes the acting user, asks ``scope_for`` for the
role the action needs, and lets ``NotFound`` (not a member, or workspaces are
off: the API answers 404, so a workspace's existence isn't revealed) and
``Forbidden`` (403) through. Membership is read on every call, so removing a
member cuts their access at once.

Roles: the **owner** (exactly one) manages members, invites, the name, and
deletion, and can hand ownership on; an **editor** changes the board (status,
notes, to-dos, moving hackathons in); a **viewer** reads. An owner can't leave
without handing ownership to someone else first.

Invites: a random token (shown once; only its SHA-256 is stored, like
sessions), for an editor or a viewer, single- or multi-use, expiring after
``INVITE_TTL``, revocable by the owner. Someone the owner removed can't come
back through an invite made before they were removed (a multi-use link still
open): only through a new one (Phase 9 review). One sent by email keeps the address
until it's used up or revoked (``logr prune`` clears it once it expires).
Joining makes the new member's public profile (GitHub login, display name,
avatar; never an email address) visible to the other members.

The activity log (``workspace_events``): ``logr.tracking.Tracker`` records
changes to the board (tracked, untracked, status, note, todo_done) in the same
transaction as the change; this module records membership (joined, left,
removed, role, owner) and moves (moved_in).
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from logr import limits, manual, migrations, userdata
from logr.accounts import token_hash
from logr.scopes import Membership, NotFound, Role, Scope, role_of, scope_for, workspaces_enabled, workspaces_of
from logr.tracking import Tracked, Tracker

INVITE_TTL = timedelta(days=7)
_TOKEN_BYTES = 32  # ~43 URL-safe characters
_TOKEN_MAX = 200  # longer than any token Logr makes: refused without hashing
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")
_EMAIL_CHARS = 254

EventKind = Literal["tracked", "untracked", "status", "note", "todo_done", "joined", "left", "removed", "role",
                    "owner", "moved_in",
                    "restored", "deleted", "archived", "unarchived"]  # Phase 9.4 on a workspace's board
InviteStatus = Literal["open", "used", "expired", "revoked"]


def utcnow() -> datetime:
    """The clock (tests replace it)."""
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    """The same form as ``logr.tracking`` writes."""
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _dt(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)


class Conflict(ValueError):
    """The workspace is in a state that doesn't allow this (the API answers 409):
    the owner leaving, a hackathon it already tracks..."""


class NoSuchMember(LookupError):
    """The user named isn't a member of the workspace (404)."""


class NoSuchInvite(LookupError):
    """No invite with that id in the workspace (404)."""


class InvalidInvite(LookupError):
    """The invite token is unknown, used up, expired or revoked, or workspaces
    are off: all the same to whoever holds it (404)."""


@dataclass(frozen=True)
class Workspace:
    id: int
    name: str
    role: Role  # the caller's
    members: int
    created_at: datetime


@dataclass(frozen=True)
class Member:
    """A member as the other members see them: a public profile only. ``login``
    is a GitHub user name (a Google account's login is its email address, so it
    is None there, and so is a name that is one)."""

    user_id: str
    role: Role
    joined_at: datetime
    login: str | None
    name: str | None
    avatar_url: str | None


@dataclass(frozen=True)
class Invite:
    id: int
    workspace_id: int
    role: Role
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    max_uses: int | None  # None: any number of people may use it
    uses: int
    revoked_at: datetime | None
    email: str | None  # the address it was sent to, until it's used up, revoked or expired

    def status(self, now: datetime) -> InviteStatus:
        if self.revoked_at is not None:
            return "revoked"
        if self.max_uses is not None and self.uses >= self.max_uses:
            return "used"
        if self.expires_at is not None and self.expires_at <= now:
            return "expired"
        return "open"


@dataclass(frozen=True)
class InvitePreview:
    """What the holder of an invite token is shown before joining."""

    workspace_id: int
    workspace_name: str
    role: Role
    invited_by: str | None  # the inviter's public name
    expires_at: datetime | None
    member: bool  # already a member: joining changes nothing


@dataclass(frozen=True)
class Event:
    id: int
    workspace_id: int
    uid: str | None  # the hackathon, for events about one
    actor_id: str  # who did it (migrations.USER_GONE once their account is deleted)
    kind: str
    detail: str | None  # status: "old>new"; todo_done: its text; removed/role/owner: the member's user id
    at: datetime


@contextmanager
def _tx(db: sqlite3.Connection) -> Iterator[None]:
    """One write transaction, taken at once (BEGIN IMMEDIATE), so a check and
    the write that depends on it can't interleave with another process."""
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _log_event(db: sqlite3.Connection, workspace_id: int, actor_id: str, kind: EventKind,
               uid: str | None = None, detail: str | None = None) -> None:
    """Record an event, in the caller's transaction."""
    db.execute("INSERT INTO workspace_events (workspace_id, uid, actor_id, kind, detail, at) VALUES (?,?,?,?,?,?)",
               (workspace_id, uid, actor_id, kind, detail, _iso(utcnow())))


def _check_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("give the workspace a name")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError("a workspace's name is one line of text")
    limits.check_text("a workspace's name", name, limits.WORKSPACE_NAME_CHARS)
    return name


def _memberships(db: sqlite3.Connection, user_id: str) -> int:
    return int(db.execute("SELECT COUNT(*) FROM workspace_members WHERE user_id = ?", (user_id,)).fetchone()[0])


def _workspace(db: sqlite3.Connection, user_id: str, workspace_id: int) -> Workspace:
    """The workspace as ``user_id`` sees it (call after authorizing)."""
    row = db.execute(
        "SELECT w.id, w.name, m.role, w.created_at,"
        " (SELECT COUNT(*) FROM workspace_members x WHERE x.workspace_id = w.id)"
        " FROM workspaces w JOIN workspace_members m ON m.workspace_id = w.id AND m.user_id = ? WHERE w.id = ?",
        (user_id, workspace_id)).fetchone()
    if row is None:  # pragma: no cover - only if it went between the check and this read
        raise NotFound(f"no workspace {workspace_id}")
    return Workspace(int(row[0]), row[1], Role(row[2]), int(row[4]), _dt(row[3]))


# --- workspaces ------------------------------------------------------------------


def create(db: sqlite3.Connection, user_id: str, name: str) -> Workspace:
    """A new workspace with ``user_id`` as its owner (at most
    ``limits.workspaces_per_user()`` memberships each)."""
    migrations.migrate(db)
    if not workspaces_enabled():
        raise NotFound("workspaces are off on this server")
    name = _check_name(name)
    now = _iso(utcnow())
    with _tx(db):
        limits.check_count(_memberships(db, user_id), limits.workspaces_per_user(),
                           "workspaces per user (leave one first)")
        wid = db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES (?,?,?)",
                         (name, user_id, now)).lastrowid
        db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (?,?,?,?)",
                   (wid, user_id, Role.OWNER.value, now))
    assert wid is not None
    return _workspace(db, user_id, wid)


def mine(db: sqlite3.Connection, user_id: str) -> list[Workspace]:
    """The user's workspaces by name (none when workspaces are off)."""
    if not workspaces_enabled():
        return []
    return [Workspace(int(w), name, Role(role), int(n), _dt(at)) for w, name, role, at, n in db.execute(
        "SELECT w.id, w.name, m.role, w.created_at,"
        " (SELECT COUNT(*) FROM workspace_members x WHERE x.workspace_id = w.id)"
        " FROM workspace_members m JOIN workspaces w ON w.id = m.workspace_id"
        " WHERE m.user_id = ? ORDER BY w.name COLLATE NOCASE, w.id", (user_id,))]


def get(db: sqlite3.Connection, user_id: str, workspace_id: int) -> Workspace:
    scope_for(db, user_id, workspace_id, Role.VIEWER)
    return _workspace(db, user_id, workspace_id)


def find(db: sqlite3.Connection, user_id: str, name: str) -> Membership:
    """One of the user's workspaces by name (case-insensitive) or id, for the
    CLI's ``--ws NAME``. NotFound if none; ValueError if the name is ambiguous."""
    key = (name or "").strip()
    mine_ = workspaces_of(db, user_id)
    hits = [m for m in mine_ if str(m.workspace_id) == key] or \
        [m for m in mine_ if m.name.casefold() == key.casefold()]
    if not hits:
        raise NotFound(f"you're not in a workspace called {key!r}")
    if len(hits) > 1:
        raise ValueError(f"more than one of your workspaces is called {key!r}; use its id: "
                         + ", ".join(str(m.workspace_id) for m in hits))
    return hits[0]


def rename(db: sqlite3.Connection, user_id: str, workspace_id: int, name: str) -> Workspace:
    name = _check_name(name)
    with _tx(db):
        scope_for(db, user_id, workspace_id, Role.OWNER)  # in the write's transaction, like every owner action
        db.execute("UPDATE workspaces SET name = ? WHERE id = ?", (name, workspace_id))
    return _workspace(db, user_id, workspace_id)


def delete(db: sqlite3.Connection, user_id: str, workspace_id: int) -> None:
    """Delete the workspace with everything in it (its tracking, members,
    invites and activity). Owner only."""
    with _tx(db):
        scope_for(db, user_id, workspace_id, Role.OWNER)
        userdata.delete_workspace(db, workspace_id)


# --- members ---------------------------------------------------------------------


def _public(provider: str | None, login: str | None, name: str | None) -> tuple[str | None, str | None]:
    """(login, name) other members may see: never an email address."""
    if provider == "github":
        return login, name or login
    return None, (name if name and "@" not in name else None)


def _members(db: sqlite3.Connection, workspace_id: int, only: str | None = None) -> list[Member]:
    sql = ("SELECT m.user_id, m.role, m.joined_at, u.provider, u.login, u.name, u.avatar_url"
           " FROM workspace_members m LEFT JOIN users u ON u.id = m.user_id WHERE m.workspace_id = ?")
    args: list[object] = [workspace_id]
    if only is not None:
        sql += " AND m.user_id = ?"
        args.append(only)
    out = []
    for user, role, joined, provider, login, name, avatar in db.execute(sql, args):
        login, name = _public(provider, login, name)
        out.append(Member(user, Role(role), _dt(joined), login, name, avatar))
    out.sort(key=lambda m: (-m.role.rank, m.joined_at, m.user_id))  # as scopes.members_of
    return out


def members(db: sqlite3.Connection, user_id: str, workspace_id: int) -> list[Member]:
    """Everyone in the workspace (owner first, then editors, then viewers; each
    by when they joined). Any member may see them."""
    scope_for(db, user_id, workspace_id, Role.VIEWER)
    return _members(db, workspace_id)


def _require_member(db: sqlite3.Connection, workspace_id: int, user_id: str) -> Role:
    role = role_of(db, user_id, workspace_id)
    if role is None:
        raise NoSuchMember(f"{user_id} isn't a member of this workspace")
    return role


def set_role(db: sqlite3.Connection, user_id: str, workspace_id: int, target: str, role: Role | str) -> Member:
    """Make a member an editor or a viewer. Owner only; ownership moves with
    ``transfer``."""
    role = Role(role)
    with _tx(db):
        scope_for(db, user_id, workspace_id, Role.OWNER)
        if role is Role.OWNER:
            raise ValueError("to make someone the owner, transfer ownership to them")
        if target == user_id:
            raise Conflict("you're the owner: transfer ownership to another member first")
        _require_member(db, workspace_id, target)
        db.execute("UPDATE workspace_members SET role = ? WHERE workspace_id = ? AND user_id = ?",
                   (role.value, workspace_id, target))
        _log_event(db, workspace_id, user_id, "role", detail=target)
    return _members(db, workspace_id, only=target)[0]


def _drop(db: sqlite3.Connection, workspace_id: int, user_id: str) -> None:
    """Take a member out, in the caller's transaction: their to-dos here become
    everyone's, and their mutes here go."""
    key = Scope.workspace(workspace_id).key
    db.execute("DELETE FROM workspace_members WHERE workspace_id = ? AND user_id = ?", (workspace_id, user_id))
    db.execute("UPDATE tracked_checklist SET assignee_id = NULL WHERE scope_id = ? AND assignee_id = ?",
               (key, user_id))
    db.execute("DELETE FROM tracked_mutes WHERE user_id = ? AND scope_id = ?", (user_id, key))


def remove_member(db: sqlite3.Connection, user_id: str, workspace_id: int, target: str) -> None:
    """Owner only. They lose access at once (membership is read on every request)."""
    with _tx(db):
        scope_for(db, user_id, workspace_id, Role.OWNER)
        if target == user_id:
            raise Conflict("you can't remove yourself: leave instead (an owner hands ownership on first)")
        _require_member(db, workspace_id, target)
        _drop(db, workspace_id, target)
        _log_event(db, workspace_id, user_id, "removed", detail=target)


def leave(db: sqlite3.Connection, user_id: str, workspace_id: int) -> None:
    """Any member but the owner, who must transfer ownership first (or delete it)."""
    scope_for(db, user_id, workspace_id, Role.VIEWER)
    with _tx(db):
        if role_of(db, user_id, workspace_id) is Role.OWNER:
            raise Conflict("you own this workspace: transfer ownership to another member before you leave, "
                           "or delete it")
        _drop(db, workspace_id, user_id)
        _log_event(db, workspace_id, user_id, "left")


def transfer(db: sqlite3.Connection, user_id: str, workspace_id: int, target: str) -> None:
    """Make another member the owner; the old owner stays on as an editor."""
    with _tx(db):
        scope_for(db, user_id, workspace_id, Role.OWNER)
        if target == user_id:
            raise Conflict("you already own this workspace")
        _require_member(db, workspace_id, target)
        db.execute("UPDATE workspace_members SET role = ? WHERE workspace_id = ? AND user_id = ?",
                   (Role.OWNER.value, workspace_id, target))
        db.execute("UPDATE workspace_members SET role = ? WHERE workspace_id = ? AND user_id = ?",
                   (Role.EDITOR.value, workspace_id, user_id))
        _log_event(db, workspace_id, user_id, "owner", detail=target)


# --- invites ---------------------------------------------------------------------

_INVITE_COLS = ("id, workspace_id, role, created_by, created_at, expires_at, max_uses, uses, revoked_at, email")


def _invite(r: sqlite3.Row | tuple) -> Invite:
    r = tuple(r)
    return Invite(int(r[0]), int(r[1]), Role(r[2]), r[3], _dt(r[4]), _dt(r[5]) if r[5] else None,
                  None if r[6] is None else int(r[6]), int(r[7]), _dt(r[8]) if r[8] else None, r[9])


def check_email(address: str) -> str:
    address = (address or "").strip().lower()
    if len(address) > _EMAIL_CHARS or not _EMAIL.fullmatch(address):
        raise ValueError("that doesn't look like an email address")
    return address


def create_invite(db: sqlite3.Connection, user_id: str, workspace_id: int, *, role: Role | str = Role.EDITOR,
                  max_uses: int | None = 1, email: str | None = None) -> tuple[Invite, str]:
    """A new invite and its token (shown this once). Owner only. ``max_uses``
    None: anyone with the link may join until it expires or is revoked."""
    scope_for(db, user_id, workspace_id, Role.OWNER)
    role = Role(role)
    if role is Role.OWNER:
        raise ValueError("an invite makes an editor or a viewer; transfer ownership to make someone the owner")
    if max_uses is not None and not 1 <= max_uses <= limits.workspace_members():
        raise ValueError(f"an invite can be used 1 to {limits.workspace_members()} times, or any number")
    address = check_email(email) if email is not None else None
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    now = utcnow()
    with _tx(db):
        scope_for(db, user_id, workspace_id, Role.OWNER)  # again, in the write's transaction
        open_ = sum(1 for i in _invites(db, workspace_id) if i.status(now) == "open")
        limits.check_count(open_, limits.WORKSPACE_OPEN_INVITES, "open invites per workspace (revoke some first)")
        iid = db.execute(
            "INSERT INTO workspace_invites (workspace_id, token_hash, role, created_by, created_at, expires_at,"
            " max_uses, email) VALUES (?,?,?,?,?,?,?,?)",
            (workspace_id, token_hash(token), role.value, user_id, _iso(now), _iso(now + INVITE_TTL), max_uses,
             address)).lastrowid
    row = db.execute(f"SELECT {_INVITE_COLS} FROM workspace_invites WHERE id = ?", (iid,)).fetchone()
    return _invite(row), token


def _invites(db: sqlite3.Connection, workspace_id: int) -> list[Invite]:
    return [_invite(r) for r in db.execute(
        f"SELECT {_INVITE_COLS} FROM workspace_invites WHERE workspace_id = ? ORDER BY id DESC", (workspace_id,))]


def invites(db: sqlite3.Connection, user_id: str, workspace_id: int) -> list[Invite]:
    """The workspace's invites, newest first (never their tokens). Owner only."""
    scope_for(db, user_id, workspace_id, Role.OWNER)
    return _invites(db, workspace_id)


def revoke_invite(db: sqlite3.Connection, user_id: str, workspace_id: int, invite_id: int) -> None:
    """The link stops working at once; an email address it held is forgotten."""
    with _tx(db):
        scope_for(db, user_id, workspace_id, Role.OWNER)
        found = db.execute("SELECT 1 FROM workspace_invites WHERE id = ? AND workspace_id = ?",
                           (invite_id, workspace_id)).fetchone()
        if found is None:
            raise NoSuchInvite(f"no invite {invite_id} in this workspace")
        db.execute("UPDATE workspace_invites SET revoked_at = coalesce(revoked_at, ?), email = NULL WHERE id = ?",
                   (_iso(utcnow()), invite_id))


def _usable(db: sqlite3.Connection, token: str) -> Invite:
    """The invite this token opens, if it still can be used."""
    if not workspaces_enabled() or not token or len(token) > _TOKEN_MAX:
        raise InvalidInvite("this invite link is unknown, used up, expired or revoked")
    row = db.execute(f"SELECT {_INVITE_COLS} FROM workspace_invites WHERE token_hash = ?",
                     (token_hash(token),)).fetchone()
    inv = _invite(row) if row else None
    if inv is None or inv.status(utcnow()) != "open" or \
            db.execute("SELECT 1 FROM workspaces WHERE id = ?", (inv.workspace_id,)).fetchone() is None:
        raise InvalidInvite("this invite link is unknown, used up, expired or revoked")
    return inv


def preview(db: sqlite3.Connection, user_id: str, token: str) -> InvitePreview:
    migrations.migrate(db)
    inv = _usable(db, token)
    (name,) = db.execute("SELECT name FROM workspaces WHERE id = ?", (inv.workspace_id,)).fetchone()
    who = db.execute("SELECT provider, login, name FROM users WHERE id = ?", (inv.created_by,)).fetchone()
    _, inviter = _public(*tuple(who)) if who else (None, None)
    return InvitePreview(inv.workspace_id, name, inv.role, inviter, inv.expires_at,
                         member=role_of(db, user_id, inv.workspace_id) is not None)


# --- the calendar feed --------------------------------------------------------------------------------

FEED_PREF = "feed_workspaces"  # "no": a member's calendar feed leaves their workspaces' boards out


def validate_feed_pref(value: str) -> str:
    v = value.strip().lower()
    if v in ("yes", "y", "true", "on"):
        return "yes"
    if v in ("no", "n", "false", "off"):
        return "no"
    raise ValueError(f"{FEED_PREF} must be yes or no")


def feed_includes_workspaces(db: sqlite3.Connection, user_id: str) -> bool:
    row = db.execute("SELECT value FROM preferences WHERE user_id = ? AND key = ?", (user_id, FEED_PREF)).fetchone()
    return row is None or row[0] != "no"


def forget_expired_emails(db: sqlite3.Connection, now: datetime) -> int:
    """Clears the address of every email invite that has expired; how many.
    Runs inside the caller's transaction (``logr.retention.prune``)."""
    return db.execute("UPDATE workspace_invites SET email = NULL WHERE email IS NOT NULL"
                      " AND expires_at IS NOT NULL AND replace(expires_at, '+00:00', 'Z') <= ?",
                      (_iso(now),)).rowcount


def _removed_since(db: sqlite3.Connection, workspace_id: int, user_id: str, since: datetime) -> bool:
    """Did an owner remove ``user_id`` from the workspace at or after ``since``?"""
    return any(_dt(at) >= since for (at,) in db.execute(
        "SELECT at FROM workspace_events WHERE workspace_id = ? AND kind = 'removed' AND detail = ?",
        (workspace_id, user_id)))


def accept(db: sqlite3.Connection, user_id: str, token: str) -> Workspace:
    """Join with the invite's role. Already a member: nothing changes (and the
    invite isn't used up). Refused when the workspace is full or the user is in
    as many workspaces as they may be."""
    migrations.migrate(db)
    with _tx(db):
        inv = _usable(db, token)
        wid = inv.workspace_id
        if role_of(db, user_id, wid) is None:
            if _removed_since(db, wid, user_id, inv.created_at):
                raise InvalidInvite("this invite link is unknown, used up, expired or revoked")
            n = int(db.execute("SELECT COUNT(*) FROM workspace_members WHERE workspace_id = ?", (wid,)).fetchone()[0])
            limits.check_count(n, limits.workspace_members(), "members in this workspace")
            limits.check_count(_memberships(db, user_id), limits.workspaces_per_user(),
                               "workspaces per user (leave one first)")
            db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (?,?,?,?)",
                       (wid, user_id, inv.role.value, _iso(utcnow())))
            used_up = inv.max_uses is not None and inv.uses + 1 >= inv.max_uses
            db.execute("UPDATE workspace_invites SET uses = uses + 1, email = CASE WHEN ? THEN NULL ELSE email END"
                       " WHERE id = ?", (used_up, inv.id))
            _log_event(db, wid, user_id, "joined")
    return _workspace(db, user_id, wid)


# --- moving a personal hackathon in ------------------------------------------------------


def move(db: sqlite3.Connection, user_id: str, uid: str, workspace_id: int) -> Tracked:
    """Move a hackathon from the user's own board into a workspace, with its
    status history, team, to-dos, notes and the user's mute: one transaction.
    Needs the editor role; KeyError if the user doesn't track it themselves
    (one in their trash is not on their board: Phase 9.4); Conflict if the
    workspace already does, or has it in its trash (restore that one: moving
    another in would hide it)."""
    mine = Scope.user(user_id).key
    with _tx(db):
        scope = scope_for(db, user_id, workspace_id, Role.EDITOR)
        if db.execute("SELECT 1 FROM tracked WHERE scope_id = ? AND uid = ? AND deleted_at IS NULL",
                      (mine, uid)).fetchone() is None:
            raise KeyError(uid)
        there = db.execute("SELECT deleted_at FROM tracked WHERE scope_id = ? AND uid = ?", (scope.key, uid)).fetchone()
        if there is not None and there[0] is not None:
            raise Conflict("this workspace has that hackathon in its trash: restore it there instead")
        if there is not None:
            raise Conflict("this workspace already tracks that hackathon")
        n = int(db.execute("SELECT COUNT(*) FROM tracked WHERE scope_id = ? AND deleted_at IS NULL",
                           (scope.key,)).fetchone()[0])
        limits.check_count(n, limits.TRACKED_MAX, "tracked hackathons in a workspace")
        for table in migrations.SCOPE_TABLES:
            db.execute(f"UPDATE {table} SET scope_id = ? WHERE scope_id = ? AND uid = ?", (scope.key, mine, uid))
        db.execute("UPDATE tracked_mutes SET scope_id = ? WHERE user_id = ? AND scope_id = ? AND uid = ?",
                   (scope.key, user_id, mine, uid))
        manual.adopt(db, uid, scope)  # one added by hand is the workspace's from now on
        _log_event(db, workspace_id, user_id, "moved_in", uid)
    t = Tracker(db, scope, actor_id=user_id, migrate=False).get(uid)
    assert t is not None
    return t


# --- the activity log --------------------------------------------------------------------

_EVENT_COLS = "id, workspace_id, uid, actor_id, kind, detail, at"


def _event(r: sqlite3.Row | tuple) -> Event:
    r = tuple(r)
    return Event(int(r[0]), int(r[1]), r[2], r[3], r[4], r[5], _dt(r[6]))


def activity(db: sqlite3.Connection, user_id: str, workspace_id: int, *, uid: str | None = None,
             limit: int = 50, before: int | None = None) -> list[Event]:
    """The workspace's events, newest first (only those about ``uid`` if given;
    ``before``: older than that event id, for the next page)."""
    scope_for(db, user_id, workspace_id, Role.VIEWER)
    sql = f"SELECT {_EVENT_COLS} FROM workspace_events WHERE workspace_id = ?"
    args: list[object] = [workspace_id]
    if uid is not None:
        sql += " AND uid = ?"
        args.append(uid)
    if before is not None:
        sql += " AND id < ?"
        args.append(before)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(limit, 200)))
    return [_event(r) for r in db.execute(sql, args)]


def activity_since(db: sqlite3.Connection, user_id: str, since: datetime) -> list[Event]:
    """For digests (9.1): what others did in the user's workspaces after
    ``since``, oldest first. Their own doings aren't news to them."""
    ids = [m.workspace_id for m in workspaces_of(db, user_id)]
    if not ids:
        return []
    # a coarse filter in SQL (times are text, some with fractions of a second), exact below
    floor = _iso(since.astimezone(UTC).replace(microsecond=0) - timedelta(seconds=1))
    rows = db.execute(f"SELECT {_EVENT_COLS} FROM workspace_events WHERE workspace_id IN"
                      f" ({','.join('?' * len(ids))}) AND actor_id != ? AND at >= ? ORDER BY id",
                      [*ids, user_id, floor])
    return [e for e in map(_event, rows) if e.at > since]

"""Who owns tracking data, and who may act on it (Phase 9 contract, docs/PLAN.md §4).

A *scope* owns tracked hackathons: one user's personal board (``u:<user_id>``)
or a shared workspace (``w:<workspace_id>``). Every tracking table keys its rows
by ``scope_id`` = ``Scope.key``, the same form ``hackathons.owner`` uses for a
listing added by hand.

THE authorization rule is ``scope_for``: every request that reads or changes
tracking names at most one workspace and goes through it, so there is one place
that decides. A workspace the user isn't a member of is ``NotFound`` (the API
answers 404, never 403, so a workspace's existence isn't revealed); a member
whose role is below what the action needs is ``Forbidden`` (403). Membership is
read on every call, so removing a member cuts their access at once.

``LOGR_WORKSPACES=on|off`` (``workspaces_enabled``) turns workspaces on for a
deployment; it defaults to on in OAuth mode and off in local mode, which has
one user. When off, every workspace is ``NotFound`` and nobody is a member of
any, but the rows stay: turning it back on brings them back.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

SETTING = "LOGR_WORKSPACES"

ScopeKind = Literal["user", "workspace"]
_PREFIX: dict[str, ScopeKind] = {"u": "user", "w": "workspace"}


def workspaces_enabled(env: Mapping[str, str] | None = None) -> bool:
    """The deployment setting, read here and nowhere else. Raises ValueError
    for anything but on/off (``logr serve`` and ``logr daemon`` check it at start)."""
    env = os.environ if env is None else env
    raw = (env.get(SETTING) or "").strip().lower()
    if not raw:
        return (env.get("LOGR_AUTH") or "").strip().lower() == "oauth"
    if raw not in ("on", "off"):
        raise ValueError(f"{SETTING} must be 'on' or 'off', not {raw!r}")
    return raw == "on"


@dataclass(frozen=True)
class Scope:
    """``kind`` and ``id`` (a user id, or a workspace id as decimal text, so
    equal scopes compare and hash equal however they were made)."""

    kind: ScopeKind
    id: str

    def __post_init__(self) -> None:
        if self.kind == "user":
            if not self.id:
                raise ValueError("a user scope needs a user id")
        elif self.kind == "workspace":
            if not (self.id.isascii() and self.id.isdigit()) or self.id != str(int(self.id)) or int(self.id) < 1:
                raise ValueError(f"not a workspace id: {self.id!r}")
        else:
            raise ValueError(f"unknown scope kind {self.kind!r}")

    @classmethod
    def user(cls, user_id: str) -> Scope:
        return cls("user", user_id)

    @classmethod
    def workspace(cls, workspace_id: int) -> Scope:
        return cls("workspace", str(workspace_id))

    @classmethod
    def parse(cls, key: str) -> Scope:
        """``u:<user_id>`` or ``w:<workspace_id>``; anything else is a ValueError."""
        prefix, sep, rest = key.partition(":")
        if not sep or prefix not in _PREFIX:
            raise ValueError(f"not a scope key: {key!r}")
        return cls(_PREFIX[prefix], rest)

    @property
    def key(self) -> str:
        """What ``scope_id`` columns hold."""
        return f"{self.kind[0]}:{self.id}"

    @property
    def is_workspace(self) -> bool:
        return self.kind == "workspace"

    @property
    def user_id(self) -> str:
        if self.kind != "user":
            raise ValueError(f"{self.key} is a workspace, not a user")
        return self.id

    @property
    def workspace_id(self) -> int:
        if self.kind != "workspace":
            raise ValueError(f"{self.key} is a user, not a workspace")
        return int(self.id)

    def __str__(self) -> str:
        return self.key


_RANK = {"viewer": 0, "editor": 1, "owner": 2}


class Role(StrEnum):
    """A member's role, ordered by what it allows (not alphabetically):
    viewer < editor < owner. Stored as text in ``workspace_members.role``."""

    VIEWER = "viewer"  # read-only
    EDITOR = "editor"  # status, notes and to-dos
    OWNER = "owner"  # members, invites, renaming, deletion, transferring ownership

    @property
    def rank(self) -> int:
        return _RANK[self.value]

    def __lt__(self, other: str) -> bool:
        return self.rank < Role(other).rank

    def __le__(self, other: str) -> bool:
        return self.rank <= Role(other).rank

    def __gt__(self, other: str) -> bool:
        return self.rank > Role(other).rank

    def __ge__(self, other: str) -> bool:
        return self.rank >= Role(other).rank


class NotFound(LookupError):
    """No such workspace for this user: it doesn't exist, they aren't a member,
    or workspaces are off. Callers answer 404 and say nothing more."""


class Forbidden(PermissionError):
    """A member whose role doesn't allow this (403)."""


@dataclass(frozen=True)
class Membership:
    workspace_id: int
    name: str
    role: Role

    @property
    def scope(self) -> Scope:
        return Scope.workspace(self.workspace_id)


def role_of(db: sqlite3.Connection, user_id: str, workspace_id: int) -> Role | None:
    """The user's role in the workspace; None if they aren't a member (or
    workspaces are off)."""
    if not workspaces_enabled():
        return None
    row = db.execute("SELECT role FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                     (workspace_id, user_id)).fetchone()
    return Role(row[0]) if row else None


def scope_for(db: sqlite3.Connection, user_id: str, workspace_id: int | None, need: Role) -> Scope:
    """THE authorization check for tracking. ``workspace_id`` None is the user's
    own board (they may do anything there); otherwise the user must be a member
    (else ``NotFound``) whose role is at least ``need`` (else ``Forbidden``)."""
    return access(db, user_id, workspace_id, need)[0]


def access(db: sqlite3.Connection, user_id: str, workspace_id: int | None, need: Role) -> tuple[Scope, Role]:
    """``scope_for`` that also says the caller's role (owner of their own
    board), from the same one query: the API needs it to say who may change a
    note without asking again."""
    if workspace_id is None:
        return Scope.user(user_id), Role.OWNER
    role = role_of(db, user_id, workspace_id)
    if role is None:
        raise NotFound(f"no workspace {workspace_id}")
    if role < need:
        raise Forbidden(f"this needs the {need.value} role in the workspace; you are a {role.value}")
    return Scope.workspace(workspace_id), role


def members_of(db: sqlite3.Connection, workspace_id: int) -> list[tuple[str, Role]]:
    """(user_id, role): owners first, then editors, then viewers; each by when they joined."""
    rows = [(u, Role(r), at) for u, r, at in db.execute(
        "SELECT user_id, role, joined_at FROM workspace_members WHERE workspace_id = ?", (workspace_id,))]
    rows.sort(key=lambda x: (-x[1].rank, x[2], x[0]))
    return [(u, r) for u, r, _ in rows]


def workspaces_of(db: sqlite3.Connection, user_id: str) -> list[Membership]:
    """The workspaces the user is a member of, by name (none when workspaces are off)."""
    if not workspaces_enabled():
        return []
    return [Membership(int(w), name, Role(role)) for w, name, role in db.execute(
        "SELECT w.id, w.name, m.role FROM workspace_members m JOIN workspaces w ON w.id = m.workspace_id"
        " WHERE m.user_id = ? ORDER BY w.name COLLATE NOCASE, w.id", (user_id,))]


def scopes_of(db: sqlite3.Connection, user_id: str) -> list[Scope]:
    """Every scope whose tracking the user sees: their own board first, then
    their workspaces. Reminders and the calendar feed go over these."""
    return [Scope.user(user_id), *(m.scope for m in workspaces_of(db, user_id))]


def recipients(db: sqlite3.Connection, scope: Scope) -> list[str]:
    """Who hears about a scope's tracked hackathons (deadline reminders): the
    user for a personal board; every member for a workspace (none when
    workspaces are off). Per-member mutes and quiet hours apply after this."""
    if not scope.is_workspace:
        return [scope.user_id]
    if not workspaces_enabled():
        return []
    return [u for u, _ in members_of(db, scope.workspace_id)]

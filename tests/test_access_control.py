"""Phase 7.3: who may call what, for every route the app has.

Two signed-in OAuth users (Alice and Bob), a signed-out caller and an admin.
``ROUTES`` classifies every route; a route missing from it fails
``test_every_route_is_classified``, so each new route has to say who may call it
(and gets the checks below). Then:

- signed out: 401 on every per-user and admin route;
- Bob with Alice's ids: 404 on every route that names one of her resources
  (also when he tracks the same hackathon and names her to-do or teammate), and
  none of her data changes; the same route with Bob's own ids works, so the 404
  is about whose it is, not a wrong path;
- a path that names a key (a preference, a saved search to save) is the
  caller's own: Bob's call changes Bob's data, never Alice's;
- nothing Bob can read shows Alice's data: everything of hers says "alice";
- non-admins get 403 on admin routes (signed out: 401), as ``require_admin``
  has always done;
- every POST, PUT, PATCH and DELETE without ``X-Requested-With: logr`` is refused
  (403), changes nothing, and goes through with it.

Phase 9.2, shared workspaces (workspaces on for this module): Alice and Bob
each own one, with Dave as an editor in both and Carol as a viewer in Alice's.
Every route that names a workspace (``WORKSPACE``), and every tracking route
with ``?workspace_id=`` (``IN_WORKSPACE``), is checked: a non-member gets 404
with the same body as for a made-up id, and nothing changes; a member below
the role it needs gets 403, and nothing changes; a member with it gets
through; a removed member gets 404 at once; with workspaces off, 404.

Phase 10.1-10.2: each user has a pending draft read from text (``draft``),
made through ``POST /api/ingest`` with a ``FakeExtractor`` standing in for the
extractor and a confirmed email address (extraction needs one). Saving it
with ``?workspace_id=`` (to track it on that board) is checked like every
tracking route.

Phase 10.2, personal access tokens: with ``Authorization: Bearer`` and no
cookie, every route answers 403 except the few in ``apitokens.TOKEN_ROUTES``
(the docs and the dashboard's files read no credential at all), and changes
nothing; a revoked token, or one of a disabled account, gets 401 everywhere.

Each test runs on a copy of one database built once through the API.
"""
from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import logr.sync
from logr import accounts, apitokens, auth, extract, notify, unsubscribe, userdata
from logr.api import create_app
from logr.auth import SESSION_COOKIE, AuthConfig
from logr.models import Hackathon, Source
from logr.store import Store

CSRF = {"X-Requested-With": "logr"}
ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "id",
       "LOGR_GITHUB_CLIENT_SECRET": "secret", "LOGR_ADMINS": "github:42"}
NOW = datetime.now(UTC).replace(microsecond=0)
FROM, TO = (NOW - timedelta(days=2)).isoformat(), (NOW + timedelta(days=60)).isoformat()
SHARED = "devpost:shared"  # tracked by Alice and Bob
OPEN = "devpost:open"  # tracked by nobody


@dataclass(frozen=True)
class Owner:
    """One user's resources, as paths name them."""

    user_id: str
    name: str  # in all their text, so a leak is easy to spot
    uid: str  # a hackathon only they track
    todo: int  # a to-do on it
    mate: str  # a teammate on it
    shared_todo: int  # their to-do on SHARED
    shared_mate: str  # their teammate on SHARED
    search: str
    session_id: int
    feed_token: str
    invite_id: int  # an invite the admin made (for the admin routes)
    manual_uid: str  # a hackathon they added by hand (Phase 8.4)
    suggestion_id: int  # their suggestion waiting for review
    community_uid: str  # a community listing (the admin's own suggestion, approved)
    # Phase 9.2: the workspace they own and what's in it
    workspace: int
    ws_member: str  # an editor in it (Dave)
    ws_invite: int  # an open invite of it
    ws_token: str  # that invite's token
    ws_todo: int  # a to-do on its board, on ``uid``
    ws_mate: str  # a teammate on its board, on ``uid``
    # Phase 9.4
    note: int = 0  # their note on ``uid``
    shared_note: int = 0  # their note on SHARED
    trashed: str = ""  # a hackathon they untracked (in their trash)
    # Phase 9 together: on their workspace's board
    ws_note: int = 0  # Dave's note on ``uid`` (an editor may change his own note; the owner anyone's)
    ws_trashed: str = ""  # a hackathon untracked from it (in the workspace's trash)
    draft: int = 0  # Phase 10.1: their pending draft read from text

    # Phase 10.2
    api_token: int = 0  # the id of their personal access token
    token: str = ""  # the token itself


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    json: Any = None
    params: dict[str, str] | None = None
    need: str | None = None  # WORKSPACE: this call needs more than its route (Phase 9 review: delete for good)


PUBLIC = "public"  # anyone; a per-user part of the answer is the caller's own
PER_USER = "per-user"  # signed in; the caller's own data, no id in the path
OWNED = "per-user, names a resource"  # someone else's id: 404
KEYED = "per-user, names a key"  # the key is in the caller's own space
ADMIN = "admin"
AUTH = "auth-flow"
TOKEN = "token"  # the credential is a token in the request, not the session
ONE_CLICK = "one-click"  # a token, and no CSRF header: mail programs send it so (RFC 8058)
DOCS = "docs"
STATIC = "static"
WORKSPACE = "per-workspace"  # names a workspace: a non-member gets 404, a low role 403 (Phase 9.2)
WS_TOKEN = "workspace invite token"  # whoever holds the token may join; signed in
VIEWER, EDITOR, OWNER = "viewer", "editor", "owner"


@dataclass(frozen=True)
class Route:
    kind: str
    calls: Callable[[Owner], list[Call]]  # ids from the Owner (see each test for whose)
    ok: int = 200  # what a caller who may make the call gets
    need: str | None = None  # WORKSPACE: the role it needs (viewer, editor, owner)


def _one(method: str, path: str, json: Any = None, **params: str) -> Callable[[Owner], list[Call]]:
    return lambda o: [Call(method, path, json, params or None)]


def _listing(title: str) -> dict[str, Any]:
    """A hackathon as a person types it in (Phase 8.4)."""
    return {"title": title, "url": "https://typed.example.org/", "registration_closes_at": (NOW + timedelta(days=9))
            .isoformat()}


ROUTES: dict[tuple[str, str], Route] = {
    # the dashboard and API docs
    ("GET", "/"): Route(STATIC, _one("GET", "/")),
    ("GET", "/api/openapi.json"): Route(DOCS, _one("GET", "/api/openapi.json")),
    ("GET", "/api/docs"): Route(DOCS, _one("GET", "/api/docs")),
    ("GET", "/docs/oauth2-redirect"): Route(DOCS, _one("GET", "/docs/oauth2-redirect")),
    # public
    ("GET", "/api/health"): Route(PUBLIC, _one("GET", "/api/health")),
    ("GET", "/api/site"): Route(PUBLIC, _one("GET", "/api/site")),
    ("GET", "/api/sync/status"): Route(PUBLIC, _one("GET", "/api/sync/status")),
    ("GET", "/api/hackathons"): Route(PUBLIC, lambda o: [
        Call("GET", "/api/hackathons"),
        Call("GET", "/api/hackathons", params={"include_closed": "true", "limit": "500"})]),
    ("GET", "/api/hackathons/{uid}"): Route(PUBLIC, lambda o: [
        Call("GET", f"/api/hackathons/{o.uid}"), Call("GET", f"/api/hackathons/{SHARED}")]),
    ("GET", "/api/calendar"): Route(PUBLIC, lambda o: [
        Call("GET", "/api/calendar", params={"from": FROM, "to": TO}),
        Call("GET", "/api/calendar", params={"from": FROM, "to": TO, "scope": "all"})]),
    # signing in and out
    ("GET", "/api/me"): Route(AUTH, _one("GET", "/api/me")),
    ("GET", "/api/auth/{provider}/login"): Route(AUTH, _one("GET", "/api/auth/github/login"), ok=302),
    ("GET", "/api/auth/{provider}/callback"): Route(AUTH, _one("GET", "/api/auth/github/callback",
                                                               code="x", state="y"), ok=400),
    ("POST", "/api/auth/logout"): Route(AUTH, _one("POST", "/api/auth/logout"), ok=204),
    ("POST", "/api/auth/logout-everywhere"): Route(PER_USER, _one("POST", "/api/auth/logout-everywhere"), ok=204),
    # tracking
    ("GET", "/api/tracked"): Route(PER_USER, _one("GET", "/api/tracked")),
    ("GET", "/api/stats"): Route(PER_USER, _one("GET", "/api/stats")),  # Phase 9.5
    ("POST", "/api/tracked"): Route(PER_USER, _one("POST", "/api/tracked", {"uid": OPEN}), ok=201),
    ("PATCH", "/api/tracked/{uid}"): Route(OWNED, lambda o: [
        Call("PATCH", f"/api/tracked/{o.uid}", {"status": "withdrawn", "repo_url": "https://example.com/x"})]),
    ("DELETE", "/api/tracked/{uid}"): Route(OWNED, lambda o: [Call("DELETE", f"/api/tracked/{o.uid}")], ok=204),
    ("POST", "/api/tracked/{uid}/notes"): Route(OWNED, lambda o: [
        Call("POST", f"/api/tracked/{o.uid}/notes", {"text": "mallory was here"})]),
    ("POST", "/api/tracked/{uid}/team"): Route(OWNED, lambda o: [
        Call("POST", f"/api/tracked/{o.uid}/team", {"name": "mallory"})]),
    ("DELETE", "/api/tracked/{uid}/team/{name:path}"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/team/{o.mate}"),
        Call("DELETE", f"/api/tracked/{SHARED}/team/{o.shared_mate}")]),
    ("POST", "/api/tracked/{uid}/todos"): Route(OWNED, lambda o: [
        Call("POST", f"/api/tracked/{o.uid}/todos", {"text": "mallory todo"})], ok=201),
    ("PATCH", "/api/tracked/{uid}/todos/{item_id}"): Route(OWNED, lambda o: [
        Call("PATCH", f"/api/tracked/{o.uid}/todos/{o.todo}", {"done": True}),
        Call("PATCH", f"/api/tracked/{SHARED}/todos/{o.shared_todo}", {"done": True})]),
    ("DELETE", "/api/tracked/{uid}/todos/{item_id}"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/todos/{o.todo}"),
        Call("DELETE", f"/api/tracked/{SHARED}/todos/{o.shared_todo}")]),
    # Phase 9.4: archive, trash, editing notes and to-dos, any teammate's name; the portfolio
    ("POST", "/api/tracked/archive-finished"): Route(PER_USER, _one("POST", "/api/tracked/archive-finished")),
    ("POST", "/api/tracked/{uid}/restore"): Route(OWNED, lambda o: [
        Call("POST", f"/api/tracked/{o.trashed}/restore")]),
    ("PATCH", "/api/tracked/{uid}/notes/{note_id}"): Route(OWNED, lambda o: [
        Call("PATCH", f"/api/tracked/{o.uid}/notes/{o.note}", {"text": "mallory was here"}),
        Call("PATCH", f"/api/tracked/{SHARED}/notes/{o.shared_note}", {"text": "mallory was here"})]),
    ("DELETE", "/api/tracked/{uid}/notes/{note_id}"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/notes/{o.note}"),
        Call("DELETE", f"/api/tracked/{SHARED}/notes/{o.shared_note}")]),
    ("DELETE", "/api/tracked/{uid}/team"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/team", params={"name": o.mate}),
        Call("DELETE", f"/api/tracked/{SHARED}/team", params={"name": o.shared_mate})]),
    ("GET", "/api/portfolio"): Route(PER_USER, lambda o: [
        Call("GET", "/api/portfolio"), Call("GET", "/api/portfolio", params={"format": "md"})]),
    # saved searches and preferences
    ("GET", "/api/searches"): Route(PER_USER, _one("GET", "/api/searches")),
    ("PUT", "/api/searches/{name}"): Route(KEYED, lambda o: [
        Call("PUT", f"/api/searches/{o.search}", {"filter": {"search": "mallory"}})]),
    ("DELETE", "/api/searches/{name}"): Route(OWNED, lambda o: [Call("DELETE", f"/api/searches/{o.search}")], ok=204),
    ("PUT", "/api/searches/{name}/alert"): Route(OWNED, lambda o: [
        Call("PUT", f"/api/searches/{o.search}/alert", {"alert": "daily"})]),
    ("GET", "/api/prefs"): Route(PER_USER, _one("GET", "/api/prefs")),
    ("PUT", "/api/prefs/{key}"): Route(KEYED, _one("PUT", "/api/prefs/tz", {"value": "Asia/Kolkata"})),
    ("DELETE", "/api/prefs/{key}"): Route(KEYED, _one("DELETE", "/api/prefs/tz"), ok=204),
    # discovery (Phase 8.3): each user hid their own hackathon in _populate
    ("GET", "/api/not-interested"): Route(PER_USER, _one("GET", "/api/not-interested")),
    ("POST", "/api/not-interested"): Route(PER_USER, _one("POST", "/api/not-interested", {"uid": OPEN}), ok=201),
    ("DELETE", "/api/not-interested/{uid}"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/not-interested/{o.uid}")], ok=204),
    ("POST", "/api/discover/seen"): Route(PER_USER, _one("POST", "/api/discover/seen")),
    # calendar feed and notifications
    ("GET", "/api/calendar.ics"): Route(TOKEN, lambda o: [
        Call("GET", "/api/calendar.ics", params={"token": o.feed_token})]),
    ("GET", "/api/feed"): Route(PER_USER, _one("GET", "/api/feed")),
    ("POST", "/api/feed/rotate"): Route(PER_USER, _one("POST", "/api/feed/rotate")),
    ("GET", "/api/notify"): Route(PER_USER, _one("GET", "/api/notify")),
    ("POST", "/api/notify/test"): Route(PER_USER, _one("POST", "/api/notify/test")),
    # this server has no SMTP, so there is no link to resend
    ("POST", "/api/notify/email/resend"): Route(PER_USER, _one("POST", "/api/notify/email/resend"), ok=400),
    ("POST", "/api/email/confirm"): Route(TOKEN, _one("POST", "/api/email/confirm", {"token": "no-such-token"}),
                                          ok=400),
    # Phase 9.3: muting a hackathon on your board, and one-click unsubscribe from an email
    ("GET", "/api/tracked/{uid}/mute"): Route(OWNED, lambda o: [Call("GET", f"/api/tracked/{o.uid}/mute")]),
    ("PUT", "/api/tracked/{uid}/mute"): Route(OWNED, lambda o: [Call("PUT", f"/api/tracked/{o.uid}/mute")]),
    ("DELETE", "/api/tracked/{uid}/mute"): Route(OWNED, lambda o: [Call("DELETE", f"/api/tracked/{o.uid}/mute")]),
    ("POST", "/api/unsubscribe"): Route(ONE_CLICK, lambda o: [
        Call("POST", "/api/unsubscribe", params={"token": unsubscribe.make(ENV["LOGR_SESSION_SECRET"], o.user_id,
                                                                           "digest")})]),
    ("GET", "/api/unsubscribe"): Route(TOKEN, lambda o: [
        Call("GET", "/api/unsubscribe", params={"token": unsubscribe.make(ENV["LOGR_SESSION_SECRET"], o.user_id,
                                                                          "digest")})], ok=303),
    # the account
    ("GET", "/api/me/export"): Route(PER_USER, _one("GET", "/api/me/export")),
    ("DELETE", "/api/me"): Route(PER_USER, _one("DELETE", "/api/me"), ok=204),
    ("GET", "/api/me/sessions"): Route(PER_USER, _one("GET", "/api/me/sessions")),
    ("DELETE", "/api/me/sessions/{session_id}"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/me/sessions/{o.session_id}")], ok=204),
    # admin (the Owner is the user the admin acts on)
    ("GET", "/api/admin/users"): Route(ADMIN, _one("GET", "/api/admin/users")),
    ("POST", "/api/admin/users/{user_id}/disable"): Route(ADMIN, lambda o: [
        Call("POST", f"/api/admin/users/{o.user_id}/disable")]),
    ("POST", "/api/admin/users/{user_id}/enable"): Route(ADMIN, lambda o: [
        Call("POST", f"/api/admin/users/{o.user_id}/enable")]),
    ("GET", "/api/admin/invites"): Route(ADMIN, _one("GET", "/api/admin/invites")),
    ("GET", "/api/admin/llm"): Route(ADMIN, _one("GET", "/api/admin/llm")),  # Phase 10.1
    ("POST", "/api/admin/invites"): Route(ADMIN, _one("POST", "/api/admin/invites", {"note": "for carol"}), ok=201),
    ("DELETE", "/api/admin/invites/{invite_id}"): Route(ADMIN, lambda o: [
        Call("DELETE", f"/api/admin/invites/{o.invite_id}")], ok=204),
    ("POST", "/api/sync"): Route(ADMIN, _one("POST", "/api/sync"), ok=202),
    # Phase 8.4: hackathons added by hand (private to whoever added them) and suggestions
    ("POST", "/api/hackathons"): Route(PER_USER, lambda o: [
        Call("POST", "/api/hackathons", _listing(f"{o.name} added another"))], ok=201),
    ("PUT", "/api/hackathons/{uid}"): Route(OWNED, lambda o: [
        Call("PUT", f"/api/hackathons/{o.manual_uid}", _listing("mallory renamed it"))]),
    ("DELETE", "/api/hackathons/{uid}"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/hackathons/{o.manual_uid}")], ok=204),
    ("POST", "/api/suggestions"): Route(PER_USER, lambda o: [
        Call("POST", "/api/suggestions", {"listing": _listing(f"{o.name} suggests more")}),
        Call("POST", "/api/suggestions", {"uid": o.manual_uid})], ok=201),
    ("GET", "/api/suggestions"): Route(PER_USER, _one("GET", "/api/suggestions")),
    ("DELETE", "/api/suggestions/{suggestion_id}/credit"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/suggestions/{o.suggestion_id}/credit")]),
    # admin: the Owner is the user whose suggestion is reviewed
    ("GET", "/api/admin/suggestions"): Route(ADMIN, lambda o: [
        Call("GET", "/api/admin/suggestions"), Call("GET", "/api/admin/suggestions", params={"status": "all"})]),
    ("PUT", "/api/admin/suggestions/{suggestion_id}"): Route(ADMIN, lambda o: [
        Call("PUT", f"/api/admin/suggestions/{o.suggestion_id}", _listing("corrected by the admin"))]),
    ("POST", "/api/admin/suggestions/{suggestion_id}/approve"): Route(ADMIN, lambda o: [
        Call("POST", f"/api/admin/suggestions/{o.suggestion_id}/approve")]),
    ("POST", "/api/admin/suggestions/{suggestion_id}/reject"): Route(ADMIN, lambda o: [
        Call("POST", f"/api/admin/suggestions/{o.suggestion_id}/reject", {"reason": "a duplicate"})]),
    ("POST", "/api/admin/hackathons/{uid}/take-down"): Route(ADMIN, lambda o: [
        Call("POST", f"/api/admin/hackathons/{o.community_uid}/take-down", {"reason": "spam"})], ok=204),
    # Phase 9.2: shared workspaces (the Owner's own workspace)
    ("GET", "/api/workspaces"): Route(PER_USER, _one("GET", "/api/workspaces")),
    ("POST", "/api/workspaces"): Route(PER_USER, lambda o: [
        Call("POST", "/api/workspaces", {"name": f"{o.name}'s second team"})], ok=201),
    ("GET", "/api/workspaces/{workspace_id}"): Route(WORKSPACE, lambda o: [
        Call("GET", f"/api/workspaces/{o.workspace}")], need=VIEWER),
    ("PATCH", "/api/workspaces/{workspace_id}"): Route(WORKSPACE, lambda o: [
        Call("PATCH", f"/api/workspaces/{o.workspace}", {"name": "mallory's now"})], need=OWNER),
    ("DELETE", "/api/workspaces/{workspace_id}"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/workspaces/{o.workspace}")], ok=204, need=OWNER),
    ("GET", "/api/workspaces/{workspace_id}/members"): Route(WORKSPACE, lambda o: [
        Call("GET", f"/api/workspaces/{o.workspace}/members")], need=VIEWER),
    ("PATCH", "/api/workspaces/{workspace_id}/members/{user_id}"): Route(WORKSPACE, lambda o: [
        Call("PATCH", f"/api/workspaces/{o.workspace}/members/{o.ws_member}", {"role": "viewer"})], need=OWNER),
    ("DELETE", "/api/workspaces/{workspace_id}/members/{user_id}"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/workspaces/{o.workspace}/members/{o.ws_member}")], ok=204, need=OWNER),
    # the owner can't leave without handing over (409); any other member may (204)
    ("POST", "/api/workspaces/{workspace_id}/leave"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/workspaces/{o.workspace}/leave")], ok=409, need=VIEWER),
    ("POST", "/api/workspaces/{workspace_id}/transfer"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/workspaces/{o.workspace}/transfer", {"user_id": o.ws_member})], need=OWNER),
    ("GET", "/api/workspaces/{workspace_id}/invites"): Route(WORKSPACE, lambda o: [
        Call("GET", f"/api/workspaces/{o.workspace}/invites")], need=OWNER),
    ("POST", "/api/workspaces/{workspace_id}/invites"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/workspaces/{o.workspace}/invites", {"role": "viewer"})], ok=201, need=OWNER),
    ("DELETE", "/api/workspaces/{workspace_id}/invites/{invite_id}"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/workspaces/{o.workspace}/invites/{o.ws_invite}")], ok=204, need=OWNER),
    ("POST", "/api/workspaces/{workspace_id}/move"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/workspaces/{o.workspace}/move", {"uid": SHARED})], need=EDITOR),
    ("GET", "/api/workspaces/{workspace_id}/events"): Route(WORKSPACE, lambda o: [
        Call("GET", f"/api/workspaces/{o.workspace}/events"),
        Call("GET", f"/api/workspaces/{o.workspace}/events", params={"uid": o.uid})], need=VIEWER),
    ("GET", "/api/invites/{token}"): Route(WS_TOKEN, lambda o: [Call("GET", f"/api/invites/{o.ws_token}")]),
    ("POST", "/api/invites/{token}/accept"): Route(WS_TOKEN, lambda o: [
        Call("POST", f"/api/invites/{o.ws_token}/accept")]),
    ("PUT", "/api/tracked/{uid}/todos/{item_id}/assignee"): Route(OWNED, lambda o: [
        Call("PUT", f"/api/tracked/{o.uid}/todos/{o.todo}/assignee", {"assignee_id": None}),
        Call("PUT", f"/api/tracked/{SHARED}/todos/{o.shared_todo}/assignee", {"assignee_id": o.user_id})]),
    # Phase 10.1-10.2: drafts read from text (each user's pending one, made in _populate)
    ("POST", "/api/ingest"): Route(PER_USER, lambda o: [
        Call("POST", "/api/ingest", {"text": f"{o.name} pasted another hackathon"})], ok=201),
    ("GET", "/api/ingest/drafts"): Route(PER_USER, lambda o: [
        Call("GET", "/api/ingest/drafts"), Call("GET", "/api/ingest/drafts", params={"status": "pending"})]),
    ("GET", "/api/ingest/drafts/{draft_id}"): Route(OWNED, lambda o: [Call("GET", f"/api/ingest/drafts/{o.draft}")]),
    ("POST", "/api/ingest/drafts/{draft_id}/save"): Route(OWNED, lambda o: [
        Call("POST", f"/api/ingest/drafts/{o.draft}/save", {"listing": {"title": "mallory saved it"},
                                                             "track": True, "suggest": True})]),
    ("DELETE", "/api/ingest/drafts/{draft_id}"): Route(OWNED, lambda o: [
        Call("DELETE", f"/api/ingest/drafts/{o.draft}")], ok=204),

    # Phase 10.2 (c): personal access tokens and the forwarding address (a session's, never a token's)
    ("GET", "/api/tokens"): Route(PER_USER, _one("GET", "/api/tokens")),
    ("POST", "/api/tokens"): Route(PER_USER, lambda o: [
        Call("POST", "/api/tokens", {"name": f"{o.name}'s other browser", "expires_days": 30})], ok=201),
    ("DELETE", "/api/tokens/{token_id}"): Route(OWNED, lambda o: [Call("DELETE", f"/api/tokens/{o.api_token}")],
                                                ok=204),
    ("GET", "/api/mailbox"): Route(PER_USER, _one("GET", "/api/mailbox")),
    ("POST", "/api/mailbox"): Route(PER_USER, _one("POST", "/api/mailbox")),
    ("POST", "/api/mailbox/rotate"): Route(PER_USER, _one("POST", "/api/mailbox/rotate")),
    ("DELETE", "/api/mailbox"): Route(PER_USER, _one("DELETE", "/api/mailbox"), ok=204),
}


def _ws(o: Owner, **more: str) -> dict[str, str]:
    return {"workspace_id": str(o.workspace), **more}


# Phase 9.2: every tracking route on a workspace's board (``?workspace_id=``):
# reading needs a viewer, anything else an editor.
IN_WORKSPACE: dict[tuple[str, str], Route] = {
    ("GET", "/api/tracked"): Route(WORKSPACE, lambda o: [
        Call("GET", "/api/tracked", params=_ws(o)),
        # Phase 9.4: the board's archived ones and its trash
        Call("GET", "/api/tracked", params=_ws(o, archived="true")),
        Call("GET", "/api/tracked", params=_ws(o, trash="true"))], need=VIEWER),
    ("POST", "/api/tracked"): Route(WORKSPACE, lambda o: [
        Call("POST", "/api/tracked", {"uid": OPEN}, _ws(o))], ok=201, need=EDITOR),
    ("PATCH", "/api/tracked/{uid}"): Route(WORKSPACE, lambda o: [
        Call("PATCH", f"/api/tracked/{o.uid}", {"status": "withdrawn", "repo_url": "https://example.com/x"},
             _ws(o)),
        # Phase 9.4: links, the outcome, archiving
        Call("PATCH", f"/api/tracked/{o.uid}", {"demo_url": "https://example.com/demo", "placement": "mallory",
                                                "payout_status": "pending", "archived": True}, _ws(o))],
        need=EDITOR),
    ("DELETE", "/api/tracked/{uid}"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}", params=_ws(o)),  # into the workspace's trash (Phase 9.4)
        Call("DELETE", f"/api/tracked/{o.ws_trashed}", params=_ws(o, forever="true"), need=OWNER)], ok=204,
        need=EDITOR),
    ("POST", "/api/tracked/{uid}/notes"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/tracked/{o.uid}/notes", {"text": "mallory was here"}, _ws(o))], need=EDITOR),
    ("POST", "/api/tracked/{uid}/team"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/tracked/{o.uid}/team", {"name": "mallory"}, _ws(o))], need=EDITOR),
    ("DELETE", "/api/tracked/{uid}/team/{name:path}"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/team/{o.ws_mate}", params=_ws(o))], need=EDITOR),
    ("POST", "/api/tracked/{uid}/todos"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/tracked/{o.uid}/todos", {"text": "mallory todo"}, _ws(o))], ok=201, need=EDITOR),
    ("PATCH", "/api/tracked/{uid}/todos/{item_id}"): Route(WORKSPACE, lambda o: [
        Call("PATCH", f"/api/tracked/{o.uid}/todos/{o.ws_todo}", {"done": True}, _ws(o))], need=EDITOR),
    ("DELETE", "/api/tracked/{uid}/todos/{item_id}"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/todos/{o.ws_todo}", params=_ws(o))], need=EDITOR),
    ("PUT", "/api/tracked/{uid}/todos/{item_id}/assignee"): Route(WORKSPACE, lambda o: [
        Call("PUT", f"/api/tracked/{o.uid}/todos/{o.ws_todo}/assignee", {"assignee_id": o.ws_member}, _ws(o))],
        need=EDITOR),
    # Phase 9.4 on a workspace's board: archive, trash, editing notes, any teammate's name
    ("POST", "/api/tracked/archive-finished"): Route(WORKSPACE, lambda o: [
        Call("POST", "/api/tracked/archive-finished", params=_ws(o))], need=EDITOR),
    ("POST", "/api/tracked/{uid}/restore"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/tracked/{o.ws_trashed}/restore", params=_ws(o))], need=EDITOR),
    ("PATCH", "/api/tracked/{uid}/notes/{note_id}"): Route(WORKSPACE, lambda o: [
        Call("PATCH", f"/api/tracked/{o.uid}/notes/{o.ws_note}", {"text": "mallory was here"}, _ws(o))],
        need=EDITOR),
    ("DELETE", "/api/tracked/{uid}/notes/{note_id}"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/notes/{o.ws_note}", params=_ws(o))], need=EDITOR),
    ("DELETE", "/api/tracked/{uid}/team"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/team", params=_ws(o, name=o.ws_mate))], need=EDITOR),
    # Phase 9.3: a mute is the member's own, so a viewer may mute a workspace's hackathon too
    ("GET", "/api/tracked/{uid}/mute"): Route(WORKSPACE, lambda o: [
        Call("GET", f"/api/tracked/{o.uid}/mute", params=_ws(o))], need=VIEWER),
    ("PUT", "/api/tracked/{uid}/mute"): Route(WORKSPACE, lambda o: [
        Call("PUT", f"/api/tracked/{o.uid}/mute", params=_ws(o))], need=VIEWER),
    ("DELETE", "/api/tracked/{uid}/mute"): Route(WORKSPACE, lambda o: [
        Call("DELETE", f"/api/tracked/{o.uid}/mute", params=_ws(o))], need=VIEWER),
    # Phase 9.5: a board's record and its portfolio
    ("GET", "/api/stats"): Route(WORKSPACE, lambda o: [Call("GET", "/api/stats", params=_ws(o))], need=VIEWER),
    ("GET", "/api/portfolio"): Route(WORKSPACE, lambda o: [
        Call("GET", "/api/portfolio", params=_ws(o)), Call("GET", "/api/portfolio", params=_ws(o, format="md"))],
        need=VIEWER),
    ("GET", "/api/hackathons"): Route(WORKSPACE, lambda o: [Call("GET", "/api/hackathons", params=_ws(o))],
                                      need=VIEWER),
    ("GET", "/api/hackathons/{uid}"): Route(WORKSPACE, lambda o: [
        Call("GET", f"/api/hackathons/{o.uid}", params=_ws(o))], need=VIEWER),
    ("GET", "/api/calendar"): Route(WORKSPACE, lambda o: [
        Call("GET", "/api/calendar", params=_ws(o, **{"from": FROM, "to": TO}))], need=VIEWER),
    # Phase 10.1: a confirmed draft tracked on the workspace's board
    ("POST", "/api/ingest/drafts/{draft_id}/save"): Route(WORKSPACE, lambda o: [
        Call("POST", f"/api/ingest/drafts/{o.draft}/save", {"track": True}, _ws(o))], need=EDITOR),
}


def of_kind(*kinds: str) -> list[tuple[str, str]]:
    return [k for k, r in ROUTES.items() if r.kind in kinds]


def app_routes(app) -> set[tuple[str, str]]:
    """(method, path) of every route, included routers flattened."""
    try:
        from fastapi.routing import iter_route_contexts  # FastAPI >= 0.16x nests included routers
        routes: list[Any] = list(iter_route_contexts(app.routes))
    except ImportError:  # pragma: no cover - older FastAPI keeps them flat
        routes = list(app.routes)
    out: set[tuple[str, str]] = set()
    for r in routes:
        methods, path = getattr(r, "methods", None), getattr(r, "path", None)
        if methods is None:  # a mount: the dashboard, GET only
            out.add(("GET", path or "/"))
        else:
            out.update((m, path) for m in methods if m != "HEAD")
    return out


def send(client: TestClient, call: Call, csrf: bool = True) -> httpx.Response:
    return client.request(call.method, call.path, json=call.json, params=call.params,
                          headers=CSRF if csrf else None)


# --- the world: built once through the API, copied for each test -----------------------


def _hackathon(sid: str, title: str) -> Hackathon:
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=title, url=f"https://{sid}.example",
                     registration_closes_at=NOW + timedelta(days=10), starts_at=NOW + timedelta(days=12),
                     ends_at=NOW + timedelta(days=13))


def _ok(r: httpx.Response, *codes: int) -> dict:
    assert r.status_code in (codes or (200,)), (r.request.method, r.request.url, r.status_code, r.text)
    return r.json() if r.content else {}


def _populate(c: TestClient, name: str, uid: str, n: int) -> dict[str, Any]:
    """Every kind of per-user resource there is, all saying ``name``."""
    due = (NOW + timedelta(days=3)).isoformat()
    _ok(c.post("/api/tracked", headers=CSRF, json={"uid": uid, "status": "registered"}), 201)
    _ok(c.patch(f"/api/tracked/{uid}", headers=CSRF, json={
        "status": "team_formed", "status_note": f"{name} status note", "repo_url": f"https://github.com/{name}/repo"}))
    note = _ok(c.post(f"/api/tracked/{uid}/notes", headers=CSRF, json={"text": f"{name} private note"}))
    _ok(c.post(f"/api/tracked/{uid}/team", headers=CSRF, json={"name": f"{name}-mate"}))
    todo = _ok(c.post(f"/api/tracked/{uid}/todos", headers=CSRF, json={"text": f"{name} todo", "due_at": due}), 201)
    status = "registered" if name == "alice" else "interested"
    _ok(c.post("/api/tracked", headers=CSRF, json={"uid": SHARED, "status": status}), 201)
    shared_note = _ok(c.post(f"/api/tracked/{SHARED}/notes", headers=CSRF, json={"text": f"{name} shared note"}))
    _ok(c.post(f"/api/tracked/{SHARED}/team", headers=CSRF, json={"name": f"{name}-shared-mate"}))
    trashed = f"{uid}-old"  # Phase 9.4: tracked, then untracked into the trash
    _ok(c.post("/api/tracked", headers=CSRF, json={"uid": trashed}), 201)
    _ok(c.delete(f"/api/tracked/{trashed}", headers=CSRF), 204)
    shared = _ok(c.post(f"/api/tracked/{SHARED}/todos", headers=CSRF,
                        json={"text": f"{name} shared todo", "due_at": due}), 201)
    _ok(c.put(f"/api/searches/{name}-search", headers=CSRF, json={"filter": {"search": f"{name}query"}}))
    _ok(c.post("/api/not-interested", headers=CSRF, json={"uid": uid}), 201)
    _ok(c.put(f"/api/tracked/{uid}/mute", headers=CSRF))
    for key, value in [("tz", "Pacific/Chatham" if name == "alice" else "Europe/Oslo"),
                       ("default_search", f"{name}-search"), ("notify_email", f"{name}@example.com"),
                       ("notify_discord_webhook", f"https://discord.com/api/webhooks/{10000 + n}/{name}{'x' * 30}"),
                       ("remind_offsets", "2d,3h")]:
        _ok(c.put(f"/api/prefs/{key}", headers=CSRF, json={"value": value}))
    feed = _ok(c.get("/api/feed"))
    (session,) = _ok(c.get("/api/me/sessions"))["sessions"]
    own = _ok(c.post("/api/hackathons", headers=CSRF, json=_listing(f"{name}'s own hackathon")), 201)
    token = _ok(c.post("/api/tokens", headers=CSRF, json={"name": f"{name}'s laptop"}), 201)  # Phase 10.2
    _ok(c.post("/api/mailbox", headers=CSRF))
    suggestion = _ok(c.post("/api/suggestions", headers=CSRF, json={"listing": _listing(f"{name} suggests")}), 201)
    draft = _ok(c.post("/api/ingest", headers=CSRF, json={"text": f"{name} pasted a hackathon"}), 201)
    return {"manual_uid": own["uid"], "suggestion_id": suggestion["id"], "draft": draft["id"],
            "todo": next(i["id"] for i in todo["checklist"] if i["text"] == f"{name} todo"),
            "shared_todo": next(i["id"] for i in shared["checklist"] if i["text"] == f"{name} shared todo"),
            "session_id": session["id"], "feed_token": feed["url"].split("token=")[1],
            "note": note["note_entries"][-1]["id"], "shared_note": shared_note["note_entries"][-1]["id"],
            "trashed": trashed, "api_token": token["api_token"]["id"], "token": token["token"]}


def _populate_workspace(c: dict[str, TestClient], name: str, uid: str) -> dict[str, Any]:
    """The user's own workspace: Dave an editor, Carol a viewer in Alice's, and
    on its board ``uid`` with a teammate, a to-do and a note, all saying ``name``."""
    me = c[name]
    wid = _ok(me.post("/api/workspaces", headers=CSRF, json={"name": f"{name}'s team"}), 201)["id"]
    for who, role in [("dave", "editor"), *([("carol", "viewer")] if name == "alice" else [])]:
        token = _ok(me.post(f"/api/workspaces/{wid}/invites", headers=CSRF, json={"role": role}), 201)["token"]
        _ok(c[who].post(f"/api/invites/{token}/accept", headers=CSRF))
    ws = {"workspace_id": str(wid)}
    _ok(me.post("/api/tracked", headers=CSRF, params=ws, json={"uid": uid}), 201)
    _ok(me.post(f"/api/tracked/{uid}/team", headers=CSRF, params=ws, json={"name": f"{name}-ws-mate"}))
    _ok(me.post(f"/api/tracked/{uid}/notes", headers=CSRF, params=ws, json={"text": f"{name} ws note"}))
    todo = _ok(me.post(f"/api/tracked/{uid}/todos", headers=CSRF, params=ws,
                       json={"text": f"{name} ws todo", "due_at": (NOW + timedelta(days=3)).isoformat()}), 201)
    invite = _ok(me.post(f"/api/workspaces/{wid}/invites", headers=CSRF, json={"role": "viewer", "max_uses": None}),
                 201)
    # Phase 9 together: Dave's note on the board, and a hackathon in the workspace's trash
    dave = _ok(c["dave"].post(f"/api/tracked/{uid}/notes", headers=CSRF, params=ws, json={"text": "dave ws note"}))
    trashed = f"{uid}-old"
    _ok(me.post("/api/tracked", headers=CSRF, params=ws, json={"uid": trashed}), 201)
    _ok(me.delete(f"/api/tracked/{trashed}", headers=CSRF, params=ws), 204)
    return {"workspace": wid, "ws_member": "github:1004", "ws_invite": invite["invite"]["id"],
            "ws_token": invite["token"], "ws_todo": todo["checklist"][0]["id"], "ws_mate": f"{name}-ws-mate",
            "ws_note": next(n["id"] for n in dave["note_entries"] if n["author_id"] == "github:1004"),
            "ws_trashed": trashed}


# Phase 10.2: this server reads forwarded email (the mailbox routes need it)
MAIL_ENV = {"LOGR_INGEST_DOMAIN": "in.example.org", "LOGR_INGEST_IMAP_HOST": "imap.example.org",
            "LOGR_INGEST_IMAP_USER": "logr@example.org", "LOGR_INGEST_IMAP_PASSWORD": "pw"}


@pytest.fixture(scope="module", autouse=True)
def _mail_on():
    with pytest.MonkeyPatch.context() as mp:
        for k, v in MAIL_ENV.items():
            mp.setenv(k, v)
        yield


@pytest.fixture(scope="module", autouse=True)
def _workspaces_on():
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("LOGR_WORKSPACES", "on")
        yield


def _drafted(name: str) -> extract.Extraction:
    return extract.Extraction.model_validate({
        "is_hackathon": True, "reason": "a hackathon",
        "title": {"value": f"{name}'s drafted hack", "confidence": "high", "evidence": f"{name} pasted"},
        "url": {"value": f"https://{name}.example.org/hack", "confidence": "low", "evidence": None}})


@pytest.fixture(scope="module", autouse=True)
def _extraction_on():
    """Phase 10.1: a fake extractor answers for each user by name."""
    fake = extract.FakeExtractor({name: _drafted(name) for name in ("alice", "bob")})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(extract, "get_extractor", lambda db, config=None: fake)
        yield


@dataclass(frozen=True)
class Template:
    db: Path
    static: Path
    tokens: dict[str, str]  # session cookie per user
    alice: Owner
    bob: Owner


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Template:
    root = tmp_path_factory.mktemp("acl")
    static = root / "out"
    static.mkdir()
    (static / "index.html").write_text("<!DOCTYPE html><main>dashboard</main>")
    db = root / "template.db"
    s = Store(db)
    s.upsert_many([_hackathon("a", "Hack A"), _hackathon("b", "Hack B"), _hackathon("shared", "Shared Hack"),
                   _hackathon("open", "Open Hack"), _hackathon("a-old", "Old A"), _hackathon("b-old", "Old B")])
    tokens = {}
    for user_id, login in [("github:1001", "alice"), ("github:1002", "bob"), ("github:42", "root"),
                           ("github:1003", "carol"), ("github:1004", "dave")]:
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                     (user_id, login, login.title(), NOW.isoformat()))
        s.db.execute("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES (?, ?, ?)",
                     (user_id, f"{login}-confirmed@example.com", NOW.isoformat()))  # Phase 10.1 needs one
        s.db.commit()
        tokens[login] = accounts.start_session(s.db, user_id, f"{login}'s browser")
    s.close()
    # docs on, so their routes are checked too
    app = create_app(db, auth=AuthConfig.from_env(ENV), static_dir=static, api_docs=True)
    clients = {login: TestClient(app, cookies={SESSION_COOKIE: t}) for login, t in tokens.items()}
    invite = _ok(clients["root"].post("/api/admin/invites", headers=CSRF, json={"note": "for dave"}), 201)
    mine = _ok(clients["root"].post("/api/suggestions", headers=CSRF, json={"listing": _listing("Root's jam")}), 201)
    community = _ok(clients["root"].post(f"/api/admin/suggestions/{mine['id']}/approve", headers=CSRF))["uid"]
    owners = {}
    for n, (login, uid) in enumerate([("alice", "devpost:a"), ("bob", "devpost:b")]):
        ids = _populate(clients[login], login, uid, n) | _populate_workspace(clients, login, uid)
        owners[login] = Owner(user_id=f"github:{1001 + n}", name=login, uid=uid, mate=f"{login}-mate",
                              shared_mate=f"{login}-shared-mate", search=f"{login}-search",
                              invite_id=invite["invite"]["id"], community_uid=community, **ids)
    return Template(db, static, tokens, owners["alice"], owners["bob"])


@dataclass
class World:
    app: Any
    db: Path
    alice: Owner
    bob: Owner
    a: TestClient  # Alice signed in
    b: TestClient  # Bob signed in
    admin: TestClient
    anon: TestClient  # signed out
    posted: list[str]  # URLs the notification channels POSTed to (none leave the machine)
    carol: TestClient  # a viewer in Alice's workspace
    dave: TestClient  # an editor in both workspaces

    def state_of(self, user_id: str) -> dict[str, Any]:
        """Everything Logr keeps for one user, as it is in the database now."""
        db = sqlite3.connect(self.db)
        try:
            out = userdata.export_user(db, user_id)
            out.pop("exported_at")
            out["sessions"] = db.execute("SELECT id, token_hash, created_at, last_seen_at, user_agent FROM sessions"
                                         " WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
            out["feed"] = db.execute("SELECT token, created_at FROM feed_tokens WHERE user_id = ?",
                                     (user_id,)).fetchall()
            out["account"] = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchall()
            out["workspaces"] = self._workspaces_of(db, user_id)
            # Phase 10.2: tokens (all of each row) and the forwarding address
            out["api_token_rows"] = db.execute("SELECT * FROM api_tokens WHERE user_id = ? ORDER BY id",
                                               (user_id,)).fetchall()
            out["mailbox"] = db.execute("SELECT * FROM ingest_mailboxes WHERE user_id = ?", (user_id,)).fetchall()
            return out
        finally:
            db.close()

    @staticmethod
    def _workspaces_of(db: sqlite3.Connection, user_id: str) -> dict[int, Any]:
        """Phase 9.2: everything in each workspace the user is in (a workspace
        that goes, or that they're taken out of, changes this too)."""
        out: dict[int, Any] = {}
        for (wid,) in db.execute("SELECT workspace_id FROM workspace_members WHERE user_id = ? ORDER BY 1",
                                 (user_id,)).fetchall():
            out[wid] = {t: db.execute(f"SELECT * FROM {t} WHERE workspace_id = ? ORDER BY rowid", (wid,)).fetchall()
                        for t in ("workspace_members", "workspace_invites", "workspace_events")}
            out[wid]["workspace"] = db.execute("SELECT * FROM workspaces WHERE id = ?", (wid,)).fetchall()
            out[wid] |= {t: db.execute(f"SELECT * FROM {t} WHERE scope_id = ? ORDER BY rowid", (f"w:{wid}",)).fetchall()
                         for t in ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist",
                                   "tracked_notes")}
        return out

    def state(self) -> dict[str, Any]:
        db = sqlite3.connect(self.db)
        try:
            invites = db.execute("SELECT * FROM invites ORDER BY id").fetchall()
        finally:
            db.close()
        return {"alice": self.state_of(self.alice.user_id), "bob": self.state_of(self.bob.user_id),
                "admin": self.state_of("github:42"), "invites": invites}


@pytest.fixture
def world(template: Template, tmp_path, monkeypatch) -> World:
    db = tmp_path / "w.db"
    shutil.copy(template.db, db)
    posted: list[str] = []
    real = httpx.Client

    def handler(req: httpx.Request) -> httpx.Response:
        posted.append(str(req.url))
        return httpx.Response(204)

    monkeypatch.setattr(notify.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(logr.sync, "sync", lambda *a, **kw: [])  # the admin's sync runs nothing
    # docs on, so their routes are checked too
    app = create_app(db, auth=AuthConfig.from_env(ENV), static_dir=template.static, api_docs=True)

    def client(login: str | None) -> TestClient:
        cookies = {SESSION_COOKIE: template.tokens[login]} if login else None
        return TestClient(app, cookies=cookies, follow_redirects=False)

    return World(app, db, template.alice, template.bob, client("alice"), client("bob"), client("root"), client(None),
                 posted, client("carol"), client("dave"))


def assert_nothing_of_alice(w: World, r: httpx.Response) -> None:
    seen = (r.text + " " + " ".join(f"{k}: {v}" for k, v in r.headers.items())).lower()
    assert "alice" not in seen, (r.request.method, r.request.url, r.text[:500])
    assert w.alice.feed_token.lower() not in seen


# --- the checks ---------------------------------------------------------------------


def test_every_route_is_classified(world):
    routes = app_routes(world.app)
    unclassified = sorted(routes - ROUTES.keys())
    assert not unclassified, f"say who may call these routes (add them to ROUTES): {unclassified}"
    gone = sorted(ROUTES.keys() - routes)
    assert not gone, f"ROUTES lists routes the app doesn't have: {gone}"


def test_signed_out_callers_get_401_on_per_user_and_admin_routes(world):
    before = world.state()
    for key in of_kind(PER_USER, OWNED, KEYED, ADMIN, WORKSPACE, WS_TOKEN):
        for call in ROUTES[key].calls(world.alice):
            r = send(world.anon, call)
            assert (r.status_code, r.json()) == (401, {"detail": "login required"}), (key, call)
    # public routes with a part that needs a user
    assert world.anon.get("/api/calendar", params={"from": FROM, "to": TO, "scope": "tracked"}).status_code == 401
    assert world.anon.get("/api/hackathons", params={"saved": world.alice.search}).status_code == 401
    for key, route in IN_WORKSPACE.items():  # Phase 9.2: a workspace's board
        for call in route.calls(world.alice):
            r = send(world.anon, call)
            assert (r.status_code, r.json()) == (401, {"detail": "login required"}), (key, call)
    assert world.state() == before


@pytest.mark.parametrize("key", of_kind(OWNED, WORKSPACE), ids=" ".join)
def test_another_users_resource_is_not_found_and_stays_as_it_was(world, key):
    route = ROUTES[key]
    before = world.state_of(world.alice.user_id)
    for call in route.calls(world.alice):
        r = send(world.b, call)
        assert r.status_code == 404, (call, r.status_code, r.text)
    assert world.state_of(world.alice.user_id) == before
    # Bob's own resource on the same route: the 404 above was about whose it is
    for call in route.calls(world.bob):
        r = send(world.b, call)
        assert r.status_code == route.ok, (call, r.status_code, r.text)


@pytest.mark.parametrize("key", of_kind(KEYED), ids=" ".join)
def test_a_key_in_the_path_is_the_callers_own(world, key):
    route = ROUTES[key]
    before_alice, before_bob = world.state_of(world.alice.user_id), world.state_of(world.bob.user_id)
    for call in route.calls(world.alice):  # Alice's names, sent by Bob
        r = send(world.b, call)
        assert r.status_code == route.ok, (call, r.status_code, r.text)
    assert world.state_of(world.alice.user_id) == before_alice
    assert world.state_of(world.bob.user_id) != before_bob  # it was Bob's data that changed


@pytest.mark.parametrize("key", of_kind(PER_USER), ids=" ".join)
def test_per_user_routes_act_on_the_callers_data_only(world, key):
    route = ROUTES[key]
    before = world.state_of(world.alice.user_id)
    for call in route.calls(world.bob):
        r = send(world.b, call)
        assert r.status_code == route.ok, (call, r.status_code, r.text)
        assert_nothing_of_alice(world, r)
    assert world.state_of(world.alice.user_id) == before
    assert world.a.get("/api/me").json()["user"]["id"] == world.alice.user_id  # still signed in
    assert all(f"/{10000 + 1}/" in u for u in world.posted)  # a test send went to Bob's webhook only


def test_nothing_bob_can_read_shows_alices_data(world):
    for key, route in ROUTES.items():
        if key[0] != "GET" or route.kind == ADMIN:
            continue
        # public pages about Alice's hackathon; everything else with Bob's own ids
        for call in route.calls(world.alice if route.kind in (PUBLIC, DOCS, STATIC) else world.bob):
            r = send(world.b, call)
            assert r.status_code == route.ok, (call, r.status_code, r.text)
            assert_nothing_of_alice(world, r)
    alice, bob = world.alice, world.bob
    # the same things by their structure, where a leak needn't say "alice"
    items = {i["uid"]: i for i in world.b.get("/api/hackathons", params={"include_closed": "true"}).json()["items"]}
    assert items[alice.uid]["tracked_status"] is None and items[SHARED]["tracked_status"] == "interested"
    assert world.b.get(f"/api/hackathons/{alice.uid}").json()["tracking"] is None
    shared = world.b.get(f"/api/hackathons/{SHARED}").json()["tracking"]
    assert [i["id"] for i in shared["checklist"]] == [bob.shared_todo] and shared["team"] == [bob.shared_mate]
    events = world.b.get("/api/calendar", params={"from": FROM, "to": TO}).json()["events"]
    assert events and {e["uid"] for e in events} <= {bob.uid, SHARED}
    assert [s["id"] for s in world.b.get("/api/me/sessions").json()["sessions"]] == [bob.session_id]
    assert world.b.get("/api/feed").json()["url"].endswith(bob.feed_token)
    export = world.b.get("/api/me/export").json()
    assert export["user_id"] == bob.user_id and {t["uid"] for t in export["tables"]["tracked"]} == {
        bob.uid, SHARED, bob.trashed}  # what's in his trash is his data too (Phase 9.4)
    assert world.b.get("/api/hackathons", params={"saved": alice.search}).status_code == 404
    ics = world.b.get("/api/calendar.ics", params={"token": bob.feed_token}).text
    assert "Shared Hack" in ics and "Hack A" not in ics


@pytest.mark.parametrize("key", of_kind(ADMIN), ids=" ".join)
def test_admin_routes_refuse_everyone_else(world, key):
    route = ROUTES[key]
    before = world.state()
    for call in route.calls(world.alice):
        r = send(world.b, call)
        assert (r.status_code, r.json()) == (403, {"detail": "admin only"}), (call, r.text)
        assert send(world.anon, call).status_code == 401
    assert world.state() == before
    for call in route.calls(world.alice):
        assert send(world.admin, call).status_code == route.ok, call


def test_reveals_bug_a_disabled_accounts_calendar_feed_kept_working(world):
    # Disabling ended the sessions, but the feed token is a credential too, read
    # by calendar apps for months: whoever had Alice's feed URL kept reading
    # her tracked hackathons and to-dos after an admin shut the account.
    url = {"token": world.alice.feed_token}
    assert world.anon.get("/api/calendar.ics", params=url).status_code == 200
    assert send(world.admin, Call("POST", f"/api/admin/users/{world.alice.user_id}/disable")).status_code == 200
    r = world.anon.get("/api/calendar.ics", params=url)
    assert r.status_code == 404 and "alice" not in r.text.lower()
    assert send(world.admin, Call("POST", f"/api/admin/users/{world.alice.user_id}/enable")).status_code == 200
    assert world.anon.get("/api/calendar.ics", params=url).status_code == 200  # same URL works again


UNSAFE = [k for k in ROUTES if k[0] in ("POST", "PUT", "PATCH", "DELETE") and ROUTES[k].kind != ONE_CLICK]


def test_one_click_unsubscribe_needs_its_token_not_a_session_or_the_header(world):
    """The one route a POST may reach without ``X-Requested-With``: it reads no
    cookie, and only the token (made and signed by the server) says whose
    email stops. Nothing else changes, for anyone."""
    from logr.api.deps import CSRF_EXEMPT
    assert CSRF_EXEMPT == {"/api/unsubscribe"}
    before = world.state()
    for bad in ("x", unsubscribe.make("t" * 40, world.alice.user_id, "digest"),
                unsubscribe.make(ENV["LOGR_SESSION_SECRET"], world.alice.user_id, "digest")[:-3]):
        r = send(world.anon, Call("POST", "/api/unsubscribe", params={"token": bad}), csrf=False)
        assert r.status_code == 400 and "alice" not in r.text.lower()
    assert world.state() == before
    [call] = ROUTES[("POST", "/api/unsubscribe")].calls(world.alice)
    r = send(world.b, call, csrf=False)  # whoever sends it: the token says it's Alice's digests
    assert r.status_code == 200 and r.json() == {"kind": "digest", "done": True}
    after = world.state()
    assert after["bob"] == before["bob"] and after["admin"] == before["admin"]
    prefs = {r["key"]: r["value"] for r in after["alice"]["tables"]["preferences"]}
    assert prefs["notify_routes"] == "digest=telegram,discord,ntfy,webhook"
    assert send(world.anon, call, csrf=False).status_code == 200  # twice is harmless


@pytest.mark.parametrize("key", UNSAFE, ids=" ".join)
def test_unsafe_methods_without_the_csrf_header_are_refused(world, key):
    route = ROUTES[key]
    # someone who may make the call, so the header is the only thing missing
    caller = {ADMIN: world.admin, TOKEN: world.anon}.get(route.kind, world.a)
    before = world.state()
    for call in route.calls(world.alice):
        r = send(caller, call, csrf=False)
        assert r.status_code == 403 and "X-Requested-With" in r.json()["detail"], (call, r.status_code, r.text)
    assert world.state() == before
    for call in route.calls(world.alice):
        assert send(caller, call).status_code == route.ok, call


# --- Phase 9.2: every workspace endpoint ------------------------------------------------------

NO_WORKSPACE = {"detail": "no such workspace"}
WS_ROUTES = [*((k, ROUTES[k]) for k in of_kind(WORKSPACE)), *IN_WORKSPACE.items()]
WS_IDS = [f"{'?ws ' if k in IN_WORKSPACE and r is IN_WORKSPACE[k] else ''}{' '.join(k)}" for k, r in WS_ROUTES]
RANK = {VIEWER: 0, EDITOR: 1, OWNER: 2}


def test_every_tracking_route_takes_a_workspace(world):
    tracking = {k for k in app_routes(world.app) if k[1].startswith("/api/tracked")}
    tracking |= {("GET", "/api/hackathons"), ("GET", "/api/hackathons/{uid}"), ("GET", "/api/calendar"),
                 ("GET", "/api/stats"), ("GET", "/api/portfolio")}  # Phase 9.5: a board's record
    missing = sorted(tracking - IN_WORKSPACE.keys())
    assert not missing, f"say how these routes behave on a workspace's board (add them to IN_WORKSPACE): {missing}"
    assert all(r.need in RANK for _, r in WS_ROUTES)


def _body(r: httpx.Response) -> Any:
    """The JSON answer, or the text of another kind (the Markdown portfolio)."""
    if not r.content:
        return None
    return r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text


def _made_up(o: Owner) -> Owner:
    from dataclasses import replace
    return replace(o, workspace=10**6)


@pytest.mark.parametrize("key,route", WS_ROUTES, ids=WS_IDS)
def test_a_non_member_gets_the_same_404_as_for_a_workspace_that_doesnt_exist(world, key, route):
    before = world.state_of(world.alice.user_id)
    for theirs, nobodys in zip(route.calls(world.alice), route.calls(_made_up(world.alice)), strict=True):
        a, b = send(world.b, theirs), send(world.b, nobodys)
        assert (a.status_code, a.json()) == (b.status_code, b.json()) == (404, NO_WORKSPACE), (theirs, a.text, b.text)
        assert a.headers.get("content-length") == b.headers.get("content-length")
        if theirs.json is not None:  # decided before the body is read: a malformed one changes nothing
            bad = send(world.b, Call(theirs.method, theirs.path, {"unexpected": ["x"]}, theirs.params))
            assert (bad.status_code, bad.json()) == (404, NO_WORKSPACE), (theirs, bad.text)
    assert world.state_of(world.alice.user_id) == before


@pytest.mark.parametrize("key,route", WS_ROUTES, ids=WS_IDS)
@pytest.mark.parametrize("who,role", [("carol", VIEWER), ("dave", EDITOR)])
def test_a_member_needs_the_role_the_route_needs(world, key, route, who, role):
    caller = getattr(world, who)
    before = world.state_of(world.alice.user_id)
    changed = False
    for call in route.calls(world.alice):
        allowed = RANK[role] >= RANK[call.need or route.need or OWNER]
        changed = changed or allowed
        r = send(caller, call)
        if allowed:  # through the check: whatever the action itself answers, never 401/403 or "no such workspace"
            assert r.status_code not in (401, 403) and (r.status_code, _body(r)) != (
                404, NO_WORKSPACE), (who, call, r.status_code, r.text)
        else:
            assert r.status_code == 403 and role in r.json()["detail"], (who, call, r.status_code, r.text)
            if call.json is not None:  # refused before the body is read
                bad = send(caller, Call(call.method, call.path, {"unexpected": ["x"]}, call.params))
                assert bad.status_code == 403, (who, call, bad.status_code, bad.text)
    if not changed:
        assert world.state_of(world.alice.user_id) == before


@pytest.mark.parametrize("key,route", WS_ROUTES, ids=WS_IDS)
def test_a_removed_member_loses_access_at_once(world, key, route):
    alice = world.alice
    assert send(world.carol, Call("GET", "/api/tracked", params=_ws(alice))).status_code == 200
    r = send(world.a, Call("DELETE", f"/api/workspaces/{alice.workspace}/members/github:1003"))
    assert r.status_code == 204
    before = world.state_of(alice.user_id)
    for call in route.calls(alice):
        r = send(world.carol, call)  # the same session, right after
        assert (r.status_code, r.json()) == (404, NO_WORKSPACE), (call, r.text)
    assert world.state_of(alice.user_id) == before


@pytest.mark.parametrize("key,route", WS_ROUTES, ids=WS_IDS)
def test_with_workspaces_off_every_workspace_route_is_404(world, key, route, monkeypatch):
    before = world.state_of(world.alice.user_id)
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    for call in route.calls(world.alice):  # even its owner
        r = send(world.a, call)
        assert (r.status_code, r.json()) == (404, NO_WORKSPACE), (call, r.text)
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    assert world.state_of(world.alice.user_id) == before


@pytest.mark.parametrize("key,route", WS_ROUTES, ids=WS_IDS)
def test_the_owner_may_make_every_call(world, key, route):
    for call in route.calls(world.alice):
        r = send(world.a, call)
        assert r.status_code == route.ok, (call, r.status_code, r.text)


def test_an_invite_token_is_the_credential(world):
    alice = world.alice
    for call in ROUTES[("GET", "/api/invites/{token}")].calls(alice):
        assert send(world.b, call).json()["workspace_name"] == "alice's team"
    made_up = Call("POST", "/api/invites/not-a-real-token/accept")
    assert send(world.b, made_up).status_code == 404
    assert send(world.b, Call("GET", "/api/tracked", params=_ws(alice))).json() == NO_WORKSPACE
    for call in ROUTES[("POST", "/api/invites/{token}/accept")].calls(alice):
        assert send(world.b, call).json()["role"] == "viewer"
    assert send(world.b, Call("GET", "/api/tracked", params=_ws(alice))).status_code == 200


# --- Phase 9 together: a note on a workspace's board -----------------------------------------------


def test_a_note_on_a_workspace_board_is_changed_by_its_author_or_an_owner(world):
    """The role decides first (a viewer never writes); then, among editors,
    only the note's author may change it, and an owner may change anyone's.
    ``can_edit`` says the same to each caller."""
    alice = world.alice
    path = f"/api/tracked/{alice.uid}"
    board = send(world.dave, Call("GET", "/api/tracked", params=_ws(alice))).json()
    alices = next(n for n in board[0]["note_entries"] if n["author_id"] == alice.user_id)
    daves = next(n for n in board[0]["note_entries"] if n["id"] == alice.ws_note)
    assert (alices["can_edit"], daves["can_edit"]) == (False, True)  # as Dave sees them
    r = send(world.dave, Call("PATCH", f"{path}/notes/{alices['id']}", {"text": "dave was here"}, _ws(alice)))
    assert r.status_code == 403 and "author" in r.json()["detail"]
    r = send(world.dave, Call("DELETE", f"{path}/notes/{alices['id']}", params=_ws(alice)))
    assert r.status_code == 403
    r = send(world.a, Call("PATCH", f"{path}/notes/{daves['id']}", {"text": "tidied by the owner"}, _ws(alice)))
    assert r.status_code == 200 and any(n["text"] == "tidied by the owner" for n in r.json()["note_entries"])
    # Dave, made a viewer, may no longer change even his own note, and is told so
    assert send(world.a, Call("PATCH", f"/api/workspaces/{alice.workspace}/members/github:1004",
                              {"role": "viewer"})).status_code == 200
    board = send(world.dave, Call("GET", "/api/tracked", params=_ws(alice))).json()
    assert not any(n["can_edit"] for n in board[0]["note_entries"])
    r = send(world.dave, Call("DELETE", f"{path}/notes/{daves['id']}", params=_ws(alice)))
    assert r.status_code == 403 and "viewer" in r.json()["detail"]


# --- Phase 10.2: personal access tokens -----------------------------------------------------------

# The routes that change or delete a draft are not for tokens: they are for the person looking at the review page.
DRAFT_CHANGES = [("POST", "/api/ingest/drafts/{draft_id}/save"), ("DELETE", "/api/ingest/drafts/{draft_id}")]
NO_CREDENTIAL = (DOCS, STATIC)  # they read no cookie and no token: the same answer for everyone


def send_token(client: TestClient, call: Call, token: str) -> httpx.Response:
    """``call`` signed in with an access token alone: no cookie, no CSRF header."""
    return client.request(call.method, call.path, json=call.json, params=call.params,
                          headers={"Authorization": f"Bearer {token}"})


def _without_token_use(state: dict[str, Any]) -> dict[str, Any]:
    """A state with when tokens were last used left out (using one notes that, and nothing else)."""
    out = {k: v for k, v in state.items()}
    out["api_tokens"] = [{k: v for k, v in t.items() if k != "last_used_at"} for t in state["api_tokens"]]
    out["api_token_rows"] = [tuple(r)[:6] + tuple(r)[7:] for r in state["api_token_rows"]]  # without last_used_at
    return out


def _same_but_token_use(before: dict[str, Any], after: dict[str, Any]) -> None:
    for who in ("alice", "bob", "admin"):
        assert _without_token_use(after[who]) == _without_token_use(before[who]), who
    assert after["invites"] == before["invites"]


def test_every_route_a_token_may_use_exists(world):
    db_routes = app_routes(world.app)
    assert apitokens.TOKEN_ROUTES <= db_routes  # every route a token may use is a real one
    # never a route that manages the account, sessions, tokens or the server
    for method, path in apitokens.TOKEN_ROUTES:
        assert not path.startswith(("/api/admin", "/api/tokens", "/api/me/", "/api/auth", "/api/mailbox")), path
        assert (method, path) not in {("DELETE", "/api/me")}


@pytest.mark.parametrize("key,route", [*ROUTES.items(), *(((m, p + " ?ws"), r) for (m, p), r in IN_WORKSPACE.items())],
                         ids=lambda v: " ".join(v) if isinstance(v, tuple) else None)
def test_a_token_works_only_on_the_routes_tokens_may_use(world, key, route):
    before = world.state()
    for call in route.calls(world.bob):
        r = send_token(world.anon, call, world.bob.token)
        if key in apitokens.TOKEN_ROUTES or route.kind in NO_CREDENTIAL:
            assert r.status_code == route.ok, (call, r.status_code, r.text)
            assert_nothing_of_alice(world, r)
        else:
            assert (r.status_code, r.json()) == (403, {"detail": auth.TOKEN_REFUSED}), (call, r.status_code, r.text)
    after = world.state()
    if key == ("POST", "/api/ingest"):  # the one thing a token may change: it makes Bob a draft, and only a draft
        assert len(after["bob"]["ingest_drafts"]) == len(before["bob"]["ingest_drafts"]) + 1
        assert after["bob"]["ingest_drafts"][:-1] == before["bob"]["ingest_drafts"]
        after = {**after, "bob": {k: v for k, v in after["bob"].items() if k != "ingest_drafts"}}
        before = {**before, "bob": {k: v for k, v in before["bob"].items() if k != "ingest_drafts"}}
    _same_but_token_use(before, after)


@pytest.mark.parametrize("key", DRAFT_CHANGES, ids=lambda k: " ".join(k))
def test_a_token_can_make_and_read_drafts_but_not_save_or_discard_them(world, key):
    assert key not in apitokens.TOKEN_ROUTES and key in ROUTES
    before = world.state()
    for call in ROUTES[key].calls(world.bob):
        r = send_token(world.anon, call, world.bob.token)
        assert (r.status_code, r.json()) == (403, {"detail": auth.TOKEN_REFUSED}), (call, r.status_code, r.text)
    _same_but_token_use(before, world.state())
    assert world.b.get(f"/api/ingest/drafts/{world.bob.draft}").json()["status"] == "pending"  # still there


def test_a_token_is_bobs_alone_whoever_sends_it(world):
    r = send_token(world.a, Call("GET", "/api/me"), world.bob.token)  # Alice's cookie, Bob's token
    assert r.json()["user"]["id"] == world.bob.user_id
    before = world.state()
    for key in UNSAFE:
        if key in apitokens.TOKEN_ROUTES:
            continue
        for call in ROUTES[key].calls(world.alice):  # Alice's ids, with her cookie, and Bob's token
            r = world.a.request(call.method, call.path, json=call.json, params=call.params,
                                headers={"Authorization": f"Bearer {world.bob.token}", **CSRF})
            assert r.status_code == 403, (key, call, r.status_code, r.text)
    _same_but_token_use(before, world.state())


@pytest.mark.parametrize("how", ["revoked", "disabled"])
def test_a_revoked_token_or_a_disabled_accounts_is_401_everywhere(world, how):
    bob = world.bob
    if how == "revoked":
        assert world.b.delete(f"/api/tokens/{bob.api_token}", headers=CSRF).status_code == 204
    else:
        assert send(world.admin, Call("POST", f"/api/admin/users/{bob.user_id}/disable")).status_code == 200
    before = world.state()
    for key, route in ROUTES.items():
        if route.kind in NO_CREDENTIAL:
            continue
        for call in route.calls(bob):
            r = send_token(world.anon, call, bob.token)
            assert r.status_code == 401, (key, call, r.status_code, r.text)
            assert "bob" not in r.text.lower()
    assert world.state() == before  # not even its last use is noted

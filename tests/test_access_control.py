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
from logr import accounts, notify, unsubscribe, userdata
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
    # Phase 9.4
    note: int = 0  # their note on ``uid``
    shared_note: int = 0  # their note on SHARED
    trashed: str = ""  # a hackathon they untracked (in their trash)


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    json: Any = None
    params: dict[str, str] | None = None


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


@dataclass(frozen=True)
class Route:
    kind: str
    calls: Callable[[Owner], list[Call]]  # ids from the Owner (see each test for whose)
    ok: int = 200  # what a caller who may make the call gets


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
    suggestion = _ok(c.post("/api/suggestions", headers=CSRF, json={"listing": _listing(f"{name} suggests")}), 201)
    return {"manual_uid": own["uid"], "suggestion_id": suggestion["id"],
            "todo": next(i["id"] for i in todo["checklist"] if i["text"] == f"{name} todo"),
            "shared_todo": next(i["id"] for i in shared["checklist"] if i["text"] == f"{name} shared todo"),
            "session_id": session["id"], "feed_token": feed["url"].split("token=")[1],
            "note": note["note_entries"][-1]["id"], "shared_note": shared_note["note_entries"][-1]["id"],
            "trashed": trashed}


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
    for user_id, login in [("github:1001", "alice"), ("github:1002", "bob"), ("github:42", "root")]:
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                     (user_id, login, login.title(), NOW.isoformat()))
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
        ids = _populate(clients[login], login, uid, n)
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
            return out
        finally:
            db.close()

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
                 posted)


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
    for key in of_kind(PER_USER, OWNED, KEYED, ADMIN):
        for call in ROUTES[key].calls(world.alice):
            r = send(world.anon, call)
            assert (r.status_code, r.json()) == (401, {"detail": "login required"}), (key, call)
    # public routes with a part that needs a user
    assert world.anon.get("/api/calendar", params={"from": FROM, "to": TO, "scope": "tracked"}).status_code == 401
    assert world.anon.get("/api/hackathons", params={"saved": world.alice.search}).status_code == 401
    assert world.state() == before


@pytest.mark.parametrize("key", of_kind(OWNED), ids=" ".join)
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

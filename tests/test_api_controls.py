"""Phase 9.1 and 9.3 through the API: saved-search alerts, the new channels
and controls in /api/notify and /api/prefs, mutes, and one-click unsubscribe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

import logr.auth
from logr import netguard, unsubscribe
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider, User
from logr.models import Hackathon, Source
from logr.notify import NotifierConfig
from logr.searches import Preferences
from logr.store import Store

H = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
ALPHA, GAMMA = "devfolio:alpha", "devpost:gamma"
SECRET = "x" * 32  # oauth_config's session secret
PUBLIC = "93.184.216.34"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.db"
    s = Store(path)
    s.upsert_many([
        Hackathon(source=Source.DEVFOLIO, source_id="alpha", title="Alpha", url="https://devfolio.co/alpha",
                  registration_closes_at=NOW + timedelta(days=5)),
        Hackathon(source=Source.DEVPOST, source_id="gamma", title="Gamma", url="https://devpost.com/gamma",
                  submission_deadline=NOW + timedelta(days=30)),
    ])
    for uid, login in (("github:1", "alice"), ("github:2", "bob")):
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                     (uid, login, login.title(), NOW.isoformat()))
    s.db.commit()
    s.close()
    return path


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("LOGR_BASE_URL", raising=False)
    monkeypatch.delenv("LOGR_NOTIFY_ALLOW_HTTP", raising=False)
    monkeypatch.setenv("LOGR_WORKSPACES", "on")


def local(db, notifier: NotifierConfig | None = None) -> TestClient:
    return TestClient(create_app(db, auth=AuthConfig(mode="local"), notifier=notifier or NotifierConfig()),
                      follow_redirects=False)


def oauth_config() -> AuthConfig:
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    return AuthConfig(mode="oauth", session_secret=SECRET, providers={"github": gh})


USERS = {"alice": User(id="github:1", provider="github", login="alice", name="Alice"),
         "bob": User(id="github:2", provider="github", login="bob", name="Bob"),
         "carol": User(id="github:3", provider="github", login="carol", name="Carol")}


@pytest.fixture
def oauth(db, monkeypatch):
    monkeypatch.setattr(logr.auth, "_resolve_user", lambda request: USERS.get(request.headers.get("X-Test-User")))
    return TestClient(create_app(db, auth=oauth_config(), notifier=NotifierConfig()), follow_redirects=False)


def as_(who: str) -> dict[str, str]:
    return {**H, "X-Test-User": who}


# --- saved-search alerts (9.1) ---------------------------------------------------------------------


def test_a_saved_searchs_alert_through_the_api(db):
    c = local(db)
    r = c.put("/api/searches/AI", json={"filter": {"themes": ["AI"]}, "alert": "daily"}, headers=H)
    assert r.status_code == 200 and r.json()["alert"] == "daily"
    # saving the filter again keeps the alert (it used to be INSERT OR REPLACE)
    assert c.put("/api/searches/ai", json={"filter": {"themes": ["AI", "Web3"]}}, headers=H).json()["alert"] == "daily"
    assert [(s["name"], s["alert"]) for s in c.get("/api/searches").json()] == [("ai", "daily")]
    assert c.put("/api/searches/ai/alert", json={"alert": "weekly"}, headers=H).json()["alert"] == "weekly"
    assert c.put("/api/searches/ai/alert", json={"alert": "hourly"}, headers=H).status_code == 422
    assert c.put("/api/searches/nope/alert", json={"alert": "daily"}, headers=H).status_code == 404
    assert c.put("/api/searches/ai/alert", json={"alert": "off"}, headers=H).json()["alert"] == "off"


# --- the new channels and controls in /api/notify and /api/prefs (9.3) -------------------------------


def test_notify_shows_the_new_channels_masked_and_the_controls(db):
    c = local(db)
    for key, value in [("notify_ntfy", "https://ntfy.sh/logr-secret-topic-42"),
                       ("notify_webhook", "https://hooks.example.com/in/very-secret-path-9876"),
                       ("notify_webhook_format", "slack"), ("quiet_hours", "23:00-7:00"),
                       ("notify_routes", "digest=email;moved=ntfy,webhook")]:
        r = c.put(f"/api/prefs/{key}", json={"value": value}, headers=H)
        assert r.status_code == 200, (key, r.text)
        assert "secret" not in r.json()["value"]
    n = c.get("/api/notify").json()
    assert n["channels"]["ntfy"]["configured"] and "secret-topic" not in n["channels"]["ntfy"]["destination"]
    assert n["channels"]["webhook"]["destination"].endswith("9876")
    assert "very-secret" not in n["channels"]["webhook"]["destination"]
    assert n["quiet_hours"] == "23:00-07:00" and n["webhook_format"] == "slack"
    assert n["routes"]["digest"] == ["email"] and n["routes"]["moved"] == ["ntfy", "webhook"]
    assert n["routes"]["reminder"] == ["email", "telegram", "discord", "ntfy", "webhook"]
    prefs = c.get("/api/prefs").json()
    assert "secret-topic" not in str(prefs) and "very-secret" not in str(prefs) and prefs["notify_ntfy"]["value"]


@pytest.mark.parametrize("key,value,words", [
    ("notify_webhook", "https://10.1.2.3/hook", "public internet"),
    ("notify_webhook", "http://hooks.example.com/x", "https://"),
    ("notify_ntfy", "https://ntfy.sh/", "topic"),
    ("quiet_hours", "late", "22:00-07:00"),
    ("notify_routes", "reminder=pigeon", "unknown channel"),
])
def test_bad_values_are_refused_with_a_reason(db, key, value, words):
    r = local(db).put(f"/api/prefs/{key}", json={"value": value}, headers=H)
    assert r.status_code == 400 and words in r.json()["detail"]


def test_a_masked_address_is_never_stored_back(db):
    c = local(db)
    for key, value, words in [("notify_ntfy", "https://ntfy.sh/logr-topic-1234", "full ntfy topic address"),
                              ("notify_webhook", "https://hooks.example.com/in/abcdef1234", "full webhook URL")]:
        shown = c.put(f"/api/prefs/{key}", json={"value": value}, headers=H).json()["value"]
        r = c.put(f"/api/prefs/{key}", json={"value": shown}, headers=H)
        assert r.status_code == 400 and words in r.json()["detail"]


def test_a_test_send_reaches_ntfy_and_the_webhook_through_the_guard(db, monkeypatch):
    sent: list[httpx.Request] = []

    class Recorder(httpx.BaseTransport):
        def handle_request(self, request):
            sent.append(request)
            return httpx.Response(200, text="{}")

    monkeypatch.setattr(netguard, "system_resolver", lambda host, port: [PUBLIC])
    monkeypatch.setattr(netguard, "_new_transport", Recorder)
    c = local(db)
    c.put("/api/prefs/notify_ntfy", json={"value": "https://ntfy.example.com/t1"}, headers=H)
    c.put("/api/prefs/notify_webhook", json={"value": "https://hooks.example.com/in/x"}, headers=H)
    assert c.post("/api/notify/test", headers=H).json()["results"] == {"ntfy": "ok", "webhook": "ok"}
    assert sorted(r.headers["host"] for r in sent) == ["hooks.example.com", "ntfy.example.com"]
    assert all(r.url.host == PUBLIC for r in sent)


# --- mutes (9.3) ----------------------------------------------------------------------------------------


def test_mute_a_hackathon_on_your_board(db):
    c = local(db)
    assert c.put(f"/api/tracked/{ALPHA}/mute", headers=H).status_code == 404  # not tracked
    c.post("/api/tracked", json={"uid": ALPHA}, headers=H)
    assert c.get(f"/api/tracked/{ALPHA}/mute").json() == {"uid": ALPHA, "workspace_id": None, "muted": False}
    assert c.put(f"/api/tracked/{ALPHA}/mute", headers=H).json()["muted"] is True
    assert c.get(f"/api/tracked/{ALPHA}/mute").json()["muted"] is True
    assert c.delete(f"/api/tracked/{ALPHA}/mute", headers=H).json()["muted"] is False
    assert c.get(f"/api/tracked/{ALPHA}/mute").json()["muted"] is False
    assert c.put(f"/api/tracked/{ALPHA}/mute").status_code == 403  # the CSRF header, as everywhere


def _workspace(db, members: dict[str, str]) -> int:
    s = Store(db)
    try:
        with s.db:
            wid = s.db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES ('team', ?, ?)",
                               (next(iter(members)), NOW.isoformat())).lastrowid
            for user_id, role in members.items():
                s.db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at)"
                             " VALUES (?,?,?,?)", (wid, user_id, role, NOW.isoformat()))
            s.db.execute("INSERT INTO tracked (scope_id, uid, status, added_at, updated_at) VALUES (?,?,?,?,?)",
                         (f"w:{wid}", GAMMA, "interested", NOW.isoformat(), NOW.isoformat()))
        assert wid is not None
        return wid
    finally:
        s.close()


def test_a_workspace_mute_is_each_members_own(db, oauth):
    wid = _workspace(db, {"github:1": "owner", "github:2": "viewer"})
    q = {"workspace_id": str(wid)}
    r = oauth.put(f"/api/tracked/{GAMMA}/mute", params=q, headers=as_("bob"))  # a viewer may mute for himself
    assert r.status_code == 200 and r.json() == {"uid": GAMMA, "workspace_id": wid, "muted": True}
    assert oauth.get(f"/api/tracked/{GAMMA}/mute", params=q, headers=as_("alice")).json()["muted"] is False
    assert oauth.get(f"/api/tracked/{GAMMA}/mute", params=q, headers=as_("bob")).json()["muted"] is True
    # not a member: as if there were no such workspace
    for method in ("GET", "PUT", "DELETE"):
        r = oauth.request(method, f"/api/tracked/{GAMMA}/mute", params=q, headers=as_("carol"))
        assert r.status_code == 404, method
    # his own board doesn't track it
    assert oauth.put(f"/api/tracked/{GAMMA}/mute", headers=as_("bob")).status_code == 404
    assert oauth.get(f"/api/tracked/{GAMMA}/mute", headers=as_("carol")).status_code == 404
    assert oauth.get(f"/api/tracked/{GAMMA}/mute", params=q).status_code == 401


# --- one-click unsubscribe (9.3) ---------------------------------------------------------------------


def _routes(db, user_id: str) -> str | None:
    s = Store(db)
    try:
        return Preferences(s.db, user_id).get("notify_routes")
    finally:
        s.close()


def test_one_click_unsubscribe_stops_that_kind_of_email(db, oauth):
    token = unsubscribe.make(SECRET, "github:1", "reminder")
    # RFC 8058: a mail program POSTs the form body, with no cookie and no custom header
    r = oauth.post("/api/unsubscribe", params={"token": token}, content=b"List-Unsubscribe=One-Click",
                   headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 200 and r.json() == {"kind": "reminder", "done": True}
    assert _routes(db, "github:1") == "reminder=telegram,discord,ntfy,webhook"
    assert _routes(db, "github:2") is None
    token = unsubscribe.make(SECRET, "github:1", "digest")
    assert oauth.post("/api/unsubscribe", params={"token": token}).status_code == 200
    assert _routes(db, "github:1") == "reminder=telegram,discord,ntfy,webhook;digest=telegram,discord,ntfy,webhook"


@pytest.mark.parametrize("token", ["", "abc", unsubscribe.make("y" * 32, "github:1", "reminder"), "A" * 600])
def test_a_bad_unsubscribe_token_changes_nothing(db, oauth, token):
    r = oauth.post("/api/unsubscribe", params={"token": token})
    assert r.status_code in (400, 422) and "github" not in r.text
    assert _routes(db, "github:1") is None


def test_a_get_only_leads_to_the_page(db, oauth):
    """Link scanners open every link in an email: a GET must change nothing."""
    token = unsubscribe.make(SECRET, "github:1", "moved")
    r = oauth.get("/api/unsubscribe", params={"token": token})
    assert r.status_code == 303 and r.headers["location"].startswith("/unsubscribe/?token=")
    assert _routes(db, "github:1") is None


def test_a_deleted_accounts_token_writes_nothing(db, oauth):
    token = unsubscribe.make(SECRET, "github:99", "digest")
    assert oauth.post("/api/unsubscribe", params={"token": token}).status_code == 200
    assert _routes(db, "github:99") is None


def test_the_notifiers_secret_is_the_one_links_are_made_with(db, monkeypatch):
    monkeypatch.setattr(logr.auth, "_resolve_user", lambda request: None)
    c = TestClient(create_app(db, auth=oauth_config(), notifier=NotifierConfig(unsubscribe_secret="n" * 32)))
    assert c.post("/api/unsubscribe", params={"token": unsubscribe.make(SECRET, "github:1", "digest")}) \
        .status_code == 400
    assert c.post("/api/unsubscribe", params={"token": unsubscribe.make("n" * 32, "github:1", "digest")}) \
        .status_code == 200

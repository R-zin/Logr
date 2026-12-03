"""Phase 7.1: server-side sessions, sign-up policy and invites, disabled users."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_auth import CSRF, client_for, fake_providers, make_app, oauth_env, sign_in, start_login

from logr import accounts, cli, retention
from logr.api import create_app
from logr.auth import SESSION_COOKIE, AuthConfig

GH = {"id": 42, "login": "octo", "name": "Octo Cat", "avatar_url": None}  # the admin (LOGR_ADMINS)


def app_with(tmp_path, **env):
    return make_app(tmp_path, AuthConfig.from_env(oauth_env(LOGR_ADMINS="github:42", **env)))


def as_github(monkeypatch, uid: int, login: str):
    fake_providers(monkeypatch, github={"id": uid, "login": login, "name": login, "avatar_url": None})


def login_with(c: TestClient, provider: str = "github", invite: str | None = None):
    params = {"next": "/mine"} | ({"invite": invite} if invite else {})
    r = c.get(f"/api/auth/{provider}/login", params=params)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    return c.get(f"/api/auth/{provider}/callback", params={"code": "abc", "state": state})


def whoami(c: TestClient):
    return c.get("/t/whoami").json()["user"]


def db_of(app) -> sqlite3.Connection:
    db = sqlite3.connect(app.state.db_path)
    db.row_factory = sqlite3.Row
    return db


@pytest.fixture
def clock(monkeypatch):
    """accounts.utcnow, movable: clock.now += timedelta(...)."""
    class Clock:
        now = datetime(2027, 3, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(accounts, "utcnow", lambda: Clock.now)
    return Clock


# --- sessions ------------------------------------------------------------------------


def test_reveals_bug_a_copied_session_cookie_still_works_after_logout(tmp_path, monkeypatch):
    # Someone who copied the cookie (shared computer, a leaked log, malware)
    # keeps the account after its owner signs out: sessions were only signed
    # cookies, so logout could clear the browser's copy and nothing else.
    fake_providers(monkeypatch)
    app = make_app(tmp_path, AuthConfig.from_env(oauth_env(LOGR_ADMINS="github:42")))
    owner = client_for(app)
    sign_in(owner)
    stolen = owner.cookies[SESSION_COOKIE]
    assert owner.post("/api/auth/logout", headers=CSRF).status_code == 204

    thief = client_for(app)
    thief.cookies.set(SESSION_COOKIE, stolen)
    assert thief.get("/t/whoami").json() == {"user": None}


def test_the_database_holds_no_usable_session_token(tmp_path, monkeypatch):
    fake_providers(monkeypatch)
    app = app_with(tmp_path)
    c = client_for(app)
    sign_in(c)
    token = c.cookies[SESSION_COOKIE]
    assert len(token) >= 40
    raw = (tmp_path / "logr.db").read_bytes() + (
        (tmp_path / "logr.db-wal").read_bytes() if (tmp_path / "logr.db-wal").exists() else b"")
    assert token.encode() not in raw
    [row] = db_of(app).execute("SELECT token_hash, user_agent FROM sessions").fetchall()
    assert row["token_hash"] == accounts.token_hash(token) and row["user_agent"] == "testclient"
    # a stored hash isn't a credential either
    other = client_for(app)
    other.cookies.set(SESSION_COOKIE, row["token_hash"])
    assert whoami(other) is None


def test_tampered_or_garbage_tokens_are_no_session(tmp_path, monkeypatch):
    fake_providers(monkeypatch)
    app = app_with(tmp_path)
    c = client_for(app)
    sign_in(c)
    token = c.cookies[SESSION_COOKIE]
    for bad in (token[:-2] + ("aa" if not token.endswith("aa") else "bb"), "garbage", ""):
        x = client_for(app)
        x.cookies.set(SESSION_COOKIE, bad)
        assert whoami(x) is None
    x = client_for(app)
    x.cookies.set(SESSION_COOKIE, token)
    assert whoami(x) == "github:42"


def test_a_session_ends_after_14_idle_days_but_lives_while_used(tmp_path, monkeypatch, clock):
    fake_providers(monkeypatch)
    app = app_with(tmp_path)
    used, idle = client_for(app), client_for(app)
    sign_in(used)
    sign_in(idle)
    for _ in range(4):  # 4 × 13 days of use keeps one alive...
        clock.now += timedelta(days=13)
        assert whoami(used) == "github:42"
    assert whoami(idle) is None  # ...the other went 52 days unused
    clock.now += accounts.IDLE
    assert whoami(used) is None


def test_a_session_ends_after_90_days_however_much_it_is_used(tmp_path, monkeypatch, clock):
    fake_providers(monkeypatch)
    app = app_with(tmp_path)
    c = client_for(app)
    sign_in(c)
    for _ in range(89):
        clock.now += timedelta(days=1)
        assert whoami(c) == "github:42"
    clock.now += timedelta(days=1)
    assert whoami(c) is None
    assert db_of(app).execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_last_seen_is_written_at_most_every_ten_minutes(tmp_path, monkeypatch, clock):
    fake_providers(monkeypatch)
    app = app_with(tmp_path)
    c = client_for(app)
    sign_in(c)
    start = clock.now

    def seen():
        return db_of(app).execute("SELECT last_seen_at FROM sessions").fetchone()[0]

    clock.now += timedelta(minutes=9)
    whoami(c)
    assert seen() == accounts.iso(start)
    clock.now += timedelta(minutes=2)
    whoami(c)
    assert seen() == accounts.iso(clock.now)


def test_signing_in_replaces_a_session_the_browser_already_had(tmp_path, monkeypatch):
    # Session fixation: a token planted in the victim's browser before they sign
    # in must not become their signed-in session.
    fake_providers(monkeypatch)
    app = app_with(tmp_path, LOGR_SIGNUP="open")
    attacker = client_for(app)
    sign_in(attacker)
    planted = attacker.cookies[SESSION_COOKIE]
    victim = client_for(app)
    victim.cookies.set(SESSION_COOKIE, planted)
    as_github(monkeypatch, 7, "victim")
    r = sign_in(victim)
    [issued] = [h.split(";")[0].split("=", 1)[1] for h in r.headers.get_list("set-cookie")
                if h.startswith(f"{SESSION_COOKIE}=")]
    assert issued != planted
    fresh = client_for(app)
    fresh.cookies.set(SESSION_COOKIE, issued)
    assert whoami(fresh) == "github:7"
    assert whoami(attacker) is None  # the planted token was ended, not reused


def test_session_list_end_one_and_sign_out_everywhere(tmp_path, monkeypatch):
    fake_providers(monkeypatch)
    app = create_app(tmp_path / "l.db", auth=AuthConfig.from_env(oauth_env(LOGR_ADMINS="github:42")))
    laptop, phone, tablet = (TestClient(app, follow_redirects=False, headers={"User-Agent": ua})
                             for ua in ("Laptop", "Phone", "Tablet"))
    for c in (laptop, phone, tablet):
        sign_in(c)
    got = laptop.get("/api/me/sessions").json()["sessions"]
    assert sorted(s["user_agent"] for s in got) == ["Laptop", "Phone", "Tablet"]
    assert [s["user_agent"] for s in got if s["current"]] == ["Laptop"]

    phone_id = next(s["id"] for s in got if s["user_agent"] == "Phone")
    assert laptop.delete(f"/api/me/sessions/{phone_id}").status_code == 403  # CSRF
    r = laptop.delete(f"/api/me/sessions/{phone_id}", headers=CSRF)
    assert r.status_code == 204 and "set-cookie" not in r.headers  # not this browser's
    assert phone.get("/api/me").json()["user"] is None
    assert laptop.get("/api/me").json()["user"]["id"] == "github:42"
    assert laptop.delete(f"/api/me/sessions/{phone_id}", headers=CSRF).status_code == 404

    assert laptop.post("/api/auth/logout-everywhere", headers=CSRF).status_code == 204
    assert laptop.get("/api/me").json()["user"] is None and tablet.get("/api/me").json()["user"] is None


def test_you_cannot_end_someone_elses_session(tmp_path, monkeypatch):
    app = create_app(tmp_path / "l.db", auth=AuthConfig.from_env(oauth_env(LOGR_ADMINS="github:42",
                                                                          LOGR_SIGNUP="open")))
    fake_providers(monkeypatch)
    admin = TestClient(app, follow_redirects=False)
    sign_in(admin)
    as_github(monkeypatch, 7, "bob")
    bob = TestClient(app, follow_redirects=False)
    sign_in(bob)
    admin_sid = admin.get("/api/me/sessions").json()["sessions"][0]["id"]
    assert bob.delete(f"/api/me/sessions/{admin_sid}", headers=CSRF).status_code == 404
    assert admin.get("/api/me").json()["user"]["id"] == "github:42"


def test_sessions_in_local_mode(tmp_path):
    c = TestClient(create_app(tmp_path / "l.db", auth=AuthConfig()))
    assert c.get("/api/me/sessions").json() == {"sessions": []}
    assert c.post("/api/auth/logout-everywhere", headers=CSRF).status_code == 204
    assert c.get("/api/me").json()["user"]["id"] == "local"


# --- sign-up policy --------------------------------------------------------------------


def test_invite_is_the_default_and_a_new_account_needs_one(tmp_path, monkeypatch):
    app = app_with(tmp_path)
    assert app.state.auth.signup == "invite"
    as_github(monkeypatch, 7, "stranger")
    c = client_for(app)
    r = login_with(c)
    assert r.status_code == 302 and r.headers["location"] == "/?login_error=invite_required"
    assert SESSION_COOKIE not in c.cookies and whoami(c) is None
    assert db_of(app).execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_an_invite_admits_one_account_once(tmp_path, monkeypatch):
    app = app_with(tmp_path)
    with db_of(app) as db:
        invite, code = accounts.create_invite(db, "github:42", note="for Ada")
    as_github(monkeypatch, 7, "ada")
    ada = client_for(app)
    r = login_with(ada, invite=code)
    assert r.headers["location"] == "/mine" and whoami(ada) == "github:7"
    used = accounts.invites(db_of(app))[0]
    assert used.used_by == "github:7" and used.status(accounts.utcnow()) == "used"

    as_github(monkeypatch, 8, "eve")
    eve = client_for(app)
    assert login_with(eve, invite=code).headers["location"] == "/?login_error=invite_invalid"
    assert whoami(eve) is None
    # Ada comes back later without the code: existing accounts always sign in
    as_github(monkeypatch, 7, "ada")
    assert login_with(client_for(app)).headers["location"] == "/mine"


def test_expired_wrong_or_deleted_invites_are_refused(tmp_path, monkeypatch, clock):
    app = app_with(tmp_path)
    with db_of(app) as db:
        _, old = accounts.create_invite(db, "cli", days=1)
        gone, deleted = accounts.create_invite(db, "cli")
        accounts.delete_invite(db, gone.id)
    clock.now += timedelta(days=1)
    as_github(monkeypatch, 7, "ada")
    for code in (old, deleted, "not-a-code"):
        r = login_with(client_for(app), invite=code)
        assert r.headers["location"] == "/?login_error=invite_invalid", code


def test_admins_need_no_invite_and_closed_keeps_existing_users(tmp_path, monkeypatch):
    fake_providers(monkeypatch)
    app = app_with(tmp_path, LOGR_SIGNUP="closed")
    assert login_with(client_for(app)).headers["location"] == "/mine"  # admin, first sign-in
    as_github(monkeypatch, 7, "new")
    assert login_with(client_for(app)).headers["location"] == "/?login_error=signup_closed"


@pytest.mark.parametrize("allow,profile,admitted", [
    ("github:7", {"id": 7, "login": "x"}, True),
    ("github:8", {"id": 7, "login": "x"}, False),
    ("@uni.edu", {"sub": "g1", "email": "a@uni.edu", "email_verified": True}, True),
    ("@uni.edu", {"sub": "g1", "email": "a@uni.edu", "email_verified": False}, False),
    ("@uni.edu", {"sub": "g1", "email": "a@evil-uni.edu", "email_verified": True}, False),
    ("a@uni.edu", {"sub": "g1", "email": "A@Uni.edu", "email_verified": True}, True),
    ("google:g1", {"sub": "g1"}, True),
])
def test_allowlist(tmp_path, monkeypatch, allow, profile, admitted):
    app = app_with(tmp_path, LOGR_SIGNUP="allowlist", LOGR_SIGNUP_ALLOW=allow)
    provider = "google" if "sub" in profile else "github"
    fake_providers(monkeypatch, **{provider: {"name": "n", **profile}})
    r = login_with(client_for(app), provider)
    assert (r.headers["location"] == "/mine") is admitted, r.headers["location"]


@pytest.mark.parametrize("env", [{"LOGR_SIGNUP": "whatever"}, {"LOGR_SIGNUP": "allowlist"}])
def test_signup_config_errors(env):
    with pytest.raises(ValueError, match="LOGR_SIGNUP"):
        AuthConfig.from_env(oauth_env(**env))


def test_me_reports_the_policy(tmp_path):
    assert client_for(app_with(tmp_path)).get("/api/me").json()["signup"] == "invite"


# --- disabling ------------------------------------------------------------------------


def _admin_api(tmp_path, monkeypatch):
    app = create_app(tmp_path / "a.db", auth=AuthConfig.from_env(oauth_env(LOGR_ADMINS="github:42",
                                                                          LOGR_SIGNUP="open")))
    fake_providers(monkeypatch)
    admin = TestClient(app, follow_redirects=False)
    sign_in(admin)
    as_github(monkeypatch, 7, "bob")
    bob = TestClient(app, follow_redirects=False)
    sign_in(bob)
    return app, admin, bob


def test_disabling_a_user_signs_them_out_and_keeps_them_out(tmp_path, monkeypatch):
    app, admin, bob = _admin_api(tmp_path, monkeypatch)
    r = admin.post("/api/admin/users/github:7/disable", headers=CSRF)
    assert r.status_code == 200 and r.json()["disabled_at"] and r.json()["sessions"] == 0
    assert bob.get("/api/me").json()["user"] is None
    as_github(monkeypatch, 7, "bob")
    assert login_with(bob).headers["location"] == "/?login_error=account_disabled"
    assert admin.post("/api/admin/users/github:7/enable", headers=CSRF).json()["disabled_at"] is None
    assert login_with(bob).headers["location"] == "/mine"


def test_admin_user_list_and_guards(tmp_path, monkeypatch):
    app, admin, bob = _admin_api(tmp_path, monkeypatch)
    got = {u["id"]: u for u in admin.get("/api/admin/users").json()["users"]}
    assert set(got) == {"github:42", "github:7"}
    assert got["github:42"]["is_admin"] and not got["github:7"]["is_admin"] and got["github:7"]["sessions"] == 1
    assert bob.get("/api/admin/users").status_code == 403
    assert bob.post("/api/admin/users/github:42/disable", headers=CSRF).status_code == 403
    assert TestClient(app).get("/api/admin/users").status_code == 401
    r = admin.post("/api/admin/users/github:42/disable", headers=CSRF)
    assert r.status_code == 400 and "own account" in r.json()["detail"]
    assert admin.post("/api/admin/users/github:999/disable", headers=CSRF).status_code == 404


def test_admin_invites_api(tmp_path, monkeypatch):
    app, admin, bob = _admin_api(tmp_path, monkeypatch)
    r = admin.post("/api/admin/invites", headers=CSRF, json={"note": "for Ada", "days": 3})
    assert r.status_code == 201
    made = r.json()
    assert made["url"] == f"http://127.0.0.1:8000/?invite={made['code']}" and made["invite"]["status"] == "open"
    listed = admin.get("/api/admin/invites").json()["invites"]
    assert [i["note"] for i in listed] == ["for Ada"] and made["code"] not in str(listed)
    assert admin.post("/api/admin/invites", headers=CSRF, json={"days": 91}).status_code == 422
    assert bob.post("/api/admin/invites", headers=CSRF, json={}).status_code == 403
    assert admin.delete(f"/api/admin/invites/{made['invite']['id']}", headers=CSRF).status_code == 204
    assert admin.get("/api/admin/invites").json()["invites"] == []


def test_deleting_an_account_ends_its_sessions_and_unlinks_its_invite(tmp_path, monkeypatch):
    app = create_app(tmp_path / "d.db", auth=AuthConfig.from_env(oauth_env(LOGR_ADMINS="github:42")))
    with db_of(app) as db:
        _, code = accounts.create_invite(db, "github:42")
    as_github(monkeypatch, 7, "bob")
    bob = TestClient(app, follow_redirects=False)
    login_with(bob, invite=code)
    token = bob.cookies[SESSION_COOKIE]
    assert bob.delete("/api/me", headers=CSRF).status_code == 204
    copy = TestClient(app)
    copy.cookies.set(SESSION_COOKIE, token)
    assert copy.get("/api/me").json()["user"] is None
    [inv] = accounts.invites(db_of(app))
    assert inv.used_by == "(deleted)" and inv.status(accounts.utcnow()) == "used"


# --- retention and CLI -------------------------------------------------------------------


def test_prune_removes_expired_sessions_only(tmp_path, clock):
    db = sqlite3.connect(tmp_path / "p.db")
    accounts.start_session(db, "github:1")
    clock.now += timedelta(days=10)
    accounts.start_session(db, "github:2")
    clock.now += timedelta(days=5)  # first: 15 days idle; second: 5
    assert retention.prune(db, clock.now).sessions == 1
    assert [r[0] for r in db.execute("SELECT user_id FROM sessions")] == ["github:2"]


def test_cli_invites_and_users(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("LOGR_BASE_URL", "https://logr.example")
    db = tmp_path / "c.db"
    assert cli.main(["--db", str(db), "invite", "create", "--note", "Ada", "--days", "3"]) == 0
    out = capsys.readouterr().out
    assert "Invite #1, single use" in out and "https://logr.example/?invite=" in out
    assert cli.main(["--db", str(db), "invite", "create", "--days", "0"]) == 2
    assert cli.main(["--db", str(db), "invite", "ls"]) == 0
    assert "#1    open" in capsys.readouterr().out
    assert cli.main(["--db", str(db), "invite", "rm", "1"]) == 0
    assert cli.main(["--db", str(db), "invite", "rm", "1"]) == 1

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES ('github:7','github','bob','Bob',"
                 " '2027-01-01T00:00:00Z')")
    conn.commit()
    accounts.start_session(conn, "github:7")
    capsys.readouterr()
    assert cli.main(["--db", str(db), "users", "ls"]) == 0
    assert "github:7  @bob" in capsys.readouterr().out
    assert cli.main(["--db", str(db), "users", "disable", "github:7"]) == 0
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    assert cli.main(["--db", str(db), "users", "enable", "github:7"]) == 0
    assert cli.main(["--db", str(db), "users", "disable", "github:999"]) == 1


def test_invite_codes_are_redacted_from_access_logs():
    import logging

    from logr.api.app import RedactSecrets
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s"', (
        "1.2.3.4", "GET", "/api/auth/github/login?next=/&invite=Zq9-secret"), None)
    RedactSecrets().filter(rec)
    assert "Zq9-secret" not in rec.getMessage() and "invite=[redacted]" in rec.getMessage()


def test_start_login_still_works_without_invite(tmp_path, monkeypatch):
    fake_providers(monkeypatch)
    r, q = start_login(client_for(app_with(tmp_path)), "github")
    assert r.status_code == 302 and q["state"]

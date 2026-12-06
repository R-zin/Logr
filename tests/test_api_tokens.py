"""Phase 10.2: personal access tokens (the browser extension's credential).

A token is shown once and stored only as its SHA-256 with a short prefix to
tell tokens apart. ``Authorization: Bearer <token>`` signs a request in as the
token's user, but only on the routes in ``apitokens.TOKEN_ROUTES``; every other
route refuses a token (403). A revoked or expired token, or one of a disabled
account, gets 401 at once (checked in the database on every request, like a
session). A Bearer request carries no cookie, so it needs no CSRF header; a
cookie request still does, and a request with both is the token's alone.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from logr import accounts, apitokens, cli, limits, logging_config, userdata
from logr.api import create_app, ratelimit
from logr.auth import SESSION_COOKIE, AuthConfig, current_user
from logr.store import Store

CSRF = {"X-Requested-With": "logr"}
ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "id",
       "LOGR_GITHUB_CLIENT_SECRET": "secret", "LOGR_ADMINS": "github:42"}
ALICE, BOB = "github:1001", "github:1002"
ECHO = "/api/test/echo"  # a write route this module adds and lets tokens use, to test writes without Phase 10 (b)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = datetime(2027, 3, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(accounts, "utcnow", lambda: Clock.now)
    return Clock


def _app(db_path, *, mode: str = "oauth"):
    env = ENV if mode == "oauth" else {}
    app = create_app(db_path, auth=AuthConfig.from_env(env))

    @app.post(ECHO)
    def echo(request: Request) -> dict[str, str | None]:
        user = current_user(request)
        return {"user": user.id if user else None}

    return app


@pytest.fixture
def world(tmp_path, monkeypatch, clock):
    """An OAuth server with Alice and Bob signed in (cookies), and ECHO allowed for tokens."""
    monkeypatch.setattr(apitokens, "TOKEN_ROUTES", apitokens.TOKEN_ROUTES | {("POST", ECHO)})
    path = tmp_path / "t.db"
    s = Store(path)
    cookies = {}
    for uid, login in [(ALICE, "alice"), (BOB, "bob"), ("github:42", "root")]:
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                     (uid, login, login.title(), "2027-01-01T00:00:00Z"))
        s.db.commit()
        cookies[login] = accounts.start_session(s.db, uid)
    s.close()
    app = _app(path)

    class W:
        a = TestClient(app, cookies={SESSION_COOKIE: cookies["alice"]})
        b = TestClient(app, cookies={SESSION_COOKIE: cookies["bob"]})
        admin = TestClient(app, cookies={SESSION_COOKIE: cookies["root"]})
        anon = TestClient(app)

        @staticmethod
        def db() -> sqlite3.Connection:
            return sqlite3.connect(path)

    W.path = path
    W.app = app
    return W


def make_token(c: TestClient, name: str = "laptop", **body) -> dict:
    r = c.post("/api/tokens", headers=CSRF, json={"name": name, **body})
    assert r.status_code == 201, r.text
    return r.json()


# --- creating, listing, revoking ----------------------------------------------------------------


def test_a_token_is_shown_once_and_only_its_hash_and_prefix_are_stored(world):
    made = make_token(world.a, "my laptop", expires_days=30)
    token = made["token"]
    assert token.startswith(apitokens.PREFIX) and len(token) >= len(apitokens.PREFIX) + 40
    info = made["api_token"]
    assert info["name"] == "my laptop" and info["prefix"] == token[:len(apitokens.PREFIX) + apitokens.SHOWN]
    assert info["last_used_at"] is None and info["expires_at"].startswith("20")
    db = world.db()
    rows = db.execute("SELECT user_id, token_hash, prefix FROM api_tokens").fetchall()
    assert rows == [(ALICE, hashlib.sha256(token.encode()).hexdigest(), info["prefix"])]
    db.close()
    raw = world.path.read_bytes() + ((world.path.parent / "t.db-wal").read_bytes()
                                     if (world.path.parent / "t.db-wal").exists() else b"")
    assert token.encode() not in raw and token[len(info["prefix"]):].encode() not in raw
    listed = world.a.get("/api/tokens").json()["tokens"]
    assert [t["name"] for t in listed] == ["my laptop"] and token not in json.dumps(listed)
    # the export names it; never the hash or the prefix
    export = world.a.get("/api/me/export").text
    assert "my laptop" in export and info["prefix"] not in export and rows[0][1] not in export


def test_names_and_expiry_are_checked_and_a_user_has_at_most_so_many(world):
    for bad in ({"name": ""}, {"name": "  "}, {"name": "x" * (limits.API_TOKEN_NAME_CHARS + 1)},
                {"name": "two\nlines"}, {"name": "ok", "expires_days": 0},
                {"name": "ok", "expires_days": apitokens.MAX_DAYS + 1}):
        r = world.a.post("/api/tokens", headers=CSRF, json=bad)
        assert r.status_code in (400, 422), (bad, r.text)
    made = [make_token(world.a, f"t{i}") for i in range(limits.API_TOKENS_MAX)]
    r = world.a.post("/api/tokens", headers=CSRF, json={"name": "one too many"})
    assert r.status_code == 400 and str(limits.API_TOKENS_MAX) in r.json()["detail"]
    assert world.a.delete(f"/api/tokens/{made[0]['api_token']['id']}", headers=CSRF).status_code == 204
    make_token(world.a, "fits again")  # a revoked token no longer counts
    make_token(world.b, "bob's own")  # per user


def test_revoking_is_for_your_own_tokens_and_hides_it_from_the_list(world):
    mine = make_token(world.a)["api_token"]["id"]
    assert world.b.delete(f"/api/tokens/{mine}", headers=CSRF).status_code == 404
    assert [t["id"] for t in world.a.get("/api/tokens").json()["tokens"]] == [mine]
    assert world.a.delete(f"/api/tokens/{mine}", headers=CSRF).status_code == 204
    assert world.a.get("/api/tokens").json()["tokens"] == []
    assert world.a.delete(f"/api/tokens/{mine}", headers=CSRF).status_code == 404  # already revoked
    db = world.db()
    assert db.execute("SELECT revoked_at IS NOT NULL FROM api_tokens WHERE id = ?", (mine,)).fetchone() == (1,)
    db.close()


# --- signing in with one ------------------------------------------------------------------------


def test_bearer_signs_in_as_the_tokens_user_without_a_cookie(world):
    token = make_token(world.b)["token"]
    r = world.anon.get("/api/me", headers=bearer(token))
    assert r.status_code == 200 and r.json()["user"]["id"] == BOB


def test_a_bearer_request_needs_no_csrf_header_but_a_cookie_request_still_does(world):
    token = make_token(world.a)["token"]
    assert world.anon.post(ECHO, headers=bearer(token)).json() == {"user": ALICE}
    r = world.a.post(ECHO)  # the cookie alone, no header
    assert r.status_code == 403 and "X-Requested-With" in r.json()["detail"]
    assert world.a.post(ECHO, headers=CSRF).json() == {"user": ALICE}


def test_with_a_cookie_and_a_token_the_request_is_the_tokens_alone(world):
    bobs = make_token(world.b)["token"]
    assert world.a.get("/api/me", headers=bearer(bobs)).json()["user"]["id"] == BOB
    assert world.a.post(ECHO, headers=bearer(bobs)).json() == {"user": BOB}
    # a route tokens can't use isn't reached with Alice's cookie either: her account stays
    r = world.a.delete("/api/me", headers=bearer(bobs) | CSRF)
    assert r.status_code == 403
    assert world.a.get("/api/me").json()["user"]["id"] == ALICE
    # nor does a bad token fall back to the cookie
    r = world.a.post(ECHO, headers=bearer("logr_pat_not-a-real-one") | CSRF)
    assert r.status_code == 401


@pytest.mark.parametrize("value", ["", "Bearer", "Bearer ", "Bearer logr_pat_nope", "bearer logr_pat_nope"])
def test_a_missing_or_unknown_bearer_token_is_401(world, value):
    r = world.anon.get("/api/me", headers={"Authorization": value})
    if value == "":
        assert r.status_code == 200 and r.json()["user"] is None  # no header at all: signed out
    else:
        assert r.status_code == 401


def test_another_authorization_scheme_is_not_a_token(world):
    # a reverse proxy's Basic auth in front of Logr: the browser sends it with every request
    r = world.a.get("/api/me", headers={"Authorization": "Basic dXNlcjpwYXNz"})
    assert r.status_code == 200 and r.json()["user"]["id"] == ALICE
    assert world.a.post(ECHO, headers={"Authorization": "Basic dXNlcjpwYXNz"}).status_code == 403  # CSRF still


def test_a_revoked_token_is_refused_at_once(world):
    made = make_token(world.a)
    assert world.anon.get("/api/me", headers=bearer(made["token"])).status_code == 200
    assert world.a.delete(f"/api/tokens/{made['api_token']['id']}", headers=CSRF).status_code == 204
    r = world.anon.post(ECHO, headers=bearer(made["token"]))
    assert r.status_code == 401 and "alice" not in r.text.lower()
    assert world.anon.get("/api/me", headers=bearer(made["token"])).status_code == 401


def test_an_expired_token_is_refused(world, clock):
    made = make_token(world.a, expires_days=1)
    assert world.anon.post(ECHO, headers=bearer(made["token"])).status_code == 200
    clock.now += timedelta(days=1, seconds=1)
    assert world.anon.post(ECHO, headers=bearer(made["token"])).status_code == 401
    listed = world.a.get("/api/tokens").json()["tokens"]
    assert [t["expired"] for t in listed] == [True]  # still listed, marked expired, until it's pruned
    never = make_token(world.a, "forever")
    clock.now += timedelta(days=4000)
    assert world.anon.post(ECHO, headers=bearer(never["token"])).status_code == 200


def test_a_disabled_accounts_token_is_refused_until_it_is_enabled(world):
    token = make_token(world.a)["token"]
    assert world.admin.post(f"/api/admin/users/{ALICE}/disable", headers=CSRF).status_code == 200
    assert world.anon.post(ECHO, headers=bearer(token)).status_code == 401
    assert world.anon.get("/api/me", headers=bearer(token)).status_code == 401
    assert world.admin.post(f"/api/admin/users/{ALICE}/enable", headers=CSRF).status_code == 200
    assert world.anon.post(ECHO, headers=bearer(token)).json() == {"user": ALICE}


def test_deleting_the_account_deletes_its_tokens(world):
    token = make_token(world.a)["token"]
    assert world.a.delete("/api/me", headers=CSRF).status_code == 204
    assert world.anon.get("/api/me", headers=bearer(token)).status_code == 401
    db = world.db()
    assert db.execute("SELECT COUNT(*) FROM api_tokens").fetchone() == (0,)
    db.close()


def test_last_used_is_written_at_most_once_a_minute(world, clock):
    made = make_token(world.a)
    tid, token = made["api_token"]["id"], made["token"]

    def used() -> str | None:
        db = world.db()
        try:
            return db.execute("SELECT last_used_at FROM api_tokens WHERE id = ?", (tid,)).fetchone()[0]
        finally:
            db.close()

    assert used() is None
    world.anon.get("/api/me", headers=bearer(token))
    first = used()
    assert first == accounts.iso(clock.now)
    clock.now += timedelta(seconds=59)
    world.anon.get("/api/me", headers=bearer(token))
    assert used() == first
    clock.now += timedelta(seconds=2)
    world.anon.get("/api/me", headers=bearer(token))
    assert used() == accounts.iso(clock.now)
    assert world.a.get("/api/tokens").json()["tokens"][0]["last_used_at"].startswith("2027-03-01T12:01:01")


def test_writes_with_tokens_are_limited_per_user(world, monkeypatch):
    monkeypatch.setattr(ratelimit, "WRITE", ratelimit.Limit("write", 2, 60))
    one, two = make_token(world.a, "one")["token"], make_token(world.a, "two")["token"]
    world.app.state.limiter.reset()
    assert world.anon.post(ECHO, headers=bearer(one)).status_code == 200
    assert world.anon.post(ECHO, headers=bearer(two)).status_code == 200
    r = world.anon.post(ECHO, headers=bearer(one))  # the same user's other token shares the limit
    assert r.status_code == 429 and "Retry-After" in r.headers
    bobs = make_token(world.b)["token"]  # Bob's session made it; then his token has its own limit
    world.app.state.limiter.reset()
    for _ in range(2):
        assert world.anon.post(ECHO, headers=bearer(bobs)).status_code == 200
    assert world.anon.post(ECHO, headers=bearer(one)).status_code == 200


# --- local mode -------------------------------------------------------------------------------


def test_in_local_mode_a_token_of_the_local_user_works_and_a_bad_one_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(apitokens, "TOKEN_ROUTES", apitokens.TOKEN_ROUTES | {("POST", ECHO)})
    db = tmp_path / "local.db"
    app = _app(db, mode="local")
    c = TestClient(app)
    token = make_token(c)["token"]
    assert c.post(ECHO, headers=bearer(token)).json() == {"user": "local"}
    # a bad token is never the local user with the CSRF check skipped
    assert c.post(ECHO, headers=bearer("logr_pat_made-up")).status_code == 401
    s = Store(db)
    _, other = apitokens.create(s.db, "github:7", "from oauth days", days=None)
    s.close()
    assert c.post(ECHO, headers=bearer(other)).status_code == 401


# --- never in logs ------------------------------------------------------------------------------


def test_tokens_are_blanked_in_logs(world):
    token = make_token(world.a)["token"]
    for line in (f"GET /api/me Authorization: Bearer {token}", f"token={token}", f"failed for {token}!"):
        assert token not in logging_config.redact(line) and token[len(apitokens.PREFIX):] not in \
            logging_config.redact(line), line
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.addFilter(logging_config.RedactSecrets())
    log = logging.getLogger("logr.test_tokens")
    log.addHandler(handler)
    try:
        log.warning("request with %s", f"Bearer {token}")
    finally:
        log.removeHandler(handler)
    assert token not in out.getvalue() and apitokens.PREFIX in out.getvalue()


# --- the CLI ------------------------------------------------------------------------------------


def test_cli_creates_lists_and_revokes_tokens(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert cli.main(["--db", db, "tokens", "create", "my script", "--days", "30"]) == 0
    out, err = capsys.readouterr()
    token = next(w for w in out.split() if w.startswith(apitokens.PREFIX))
    assert "shown only now" in (out + err)
    assert cli.main(["--db", db, "tokens", "ls"]) == 0
    out = capsys.readouterr().out
    assert "my script" in out and token[:len(apitokens.PREFIX) + apitokens.SHOWN] in out and token not in out
    s = Store(db)
    (tid, user), = s.db.execute("SELECT id, user_id FROM api_tokens").fetchall()
    s.close()
    assert user == "local"
    assert cli.main(["--db", db, "tokens", "revoke", str(tid)]) == 0
    assert cli.main(["--db", db, "tokens", "revoke", str(tid)]) == 1
    assert cli.main(["--db", db, "tokens", "ls"]) == 0
    assert "No access tokens" in capsys.readouterr().out
    assert cli.main(["--db", db, "tokens", "create", "x" * (limits.API_TOKEN_NAME_CHARS + 1)]) == 2


def test_the_export_of_a_user_with_tokens_holds_no_part_of_one(tmp_path):
    s = Store(tmp_path / "e.db")
    info, token = apitokens.create(s.db, "local", "laptop", days=None)
    text = json.dumps(userdata.export_user(s.db, "local"))
    assert "laptop" in text and token not in text and info.prefix not in text
    assert hashlib.sha256(token.encode()).hexdigest() not in text
    s.close()

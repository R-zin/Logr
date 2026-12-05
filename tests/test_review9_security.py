"""Phase 9 security review (review9-sec): tests that reveal bugs.

Each ``test_reveals_bug_*`` FAILS on the code it was written against
(97c3f3f) because of the bug it names, and should pass once that is fixed.
Nothing here reaches the internet: the one test that opens a socket talks to
a server on 127.0.0.1 that it starts itself.
"""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from logr import accounts, netguard, userdata, workspaces
from logr.api import create_app
from logr.auth import AuthConfig
from logr.models import Hackathon, Source
from logr.notify import NotifierConfig
from logr.scopes import Forbidden, NotFound, Role, members_of
from logr.store import Store

H = {"X-Requested-With": "logr"}
ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "id",
       "LOGR_GITHUB_CLIENT_SECRET": "secret"}
USERS = {"alice": "github:1", "bob": "github:2"}
NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture(autouse=True)
def _workspaces_on(monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")


@pytest.fixture
def world(tmp_path):
    """Alice and Bob signed in on an OAuth server with workspaces on."""
    db = tmp_path / "r.db"
    s = Store(db)
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id="team", title="Team Jam", url="https://team.example",
                             submission_deadline=NOW + timedelta(days=10))])
    tokens = {}
    for login, uid in USERS.items():
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                     (uid, "github", login, login.title(), NOW.isoformat()))
        s.db.commit()
        tokens[login] = accounts.start_session(s.db, uid, f"{login}'s browser")
    s.close()
    app = create_app(db, auth=AuthConfig.from_env(ENV), notifier=NotifierConfig(base_url="https://logr.example"))
    c = {login: TestClient(app, cookies={"logr_session": t}) for login, t in tokens.items()}
    c["_db"] = db  # type: ignore[assignment]
    return c


def ok(r, *codes):
    assert r.status_code in (codes or (200,)), (r.request.method, r.request.url, r.status_code, r.text)
    return r.json() if r.content else None


def ws(wid: int) -> dict[str, str]:
    return {"workspace_id": str(wid)}


def _shared_garage_hack(c) -> tuple[int, str]:
    """Alice's workspace; Bob joins as an editor, adds a hackathon by hand and
    puts it on the workspace's board; Alice writes a note and a to-do there."""
    wid = ok(c["alice"].post("/api/workspaces", headers=H, json={"name": "Team"}), 201)["id"]
    token = ok(c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={"role": "editor"}), 201)["token"]
    ok(c["bob"].post(f"/api/invites/{token}/accept", headers=H))
    uid = ok(c["bob"].post("/api/hackathons", headers=H, json={
        "title": "Garage Hack", "url": "https://garage.example.org/",
        "registration_closes_at": (NOW + timedelta(days=9)).isoformat()}), 201)["uid"]
    ok(c["bob"].post("/api/tracked", headers=H, params=ws(wid), json={"uid": uid}), 201)
    ok(c["alice"].post(f"/api/tracked/{uid}/notes", headers=H, params=ws(wid), json={"text": "booked the van"}))
    ok(c["alice"].post(f"/api/tracked/{uid}/todos", headers=H, params=ws(wid), json={"text": "print posters"}), 201)
    return wid, uid


# --- 1. Whoever added a listing by hand can wipe a workspace's board -------------------------------------
#
# manual.purge (src/logr/manual.py:194) deletes the listing "and every row keyed
# on it" in EVERY scope ("nobody else could see them anyway": no longer true once
# a workspace tracks it, Phase 9.2). So the listing's owner, through routes that
# never ask scope_for (DELETE /api/hackathons/{uid}, DELETE /api/me, import with
# replace), deletes the workspace's tracked row with the other members' notes,
# to-dos and history, for good (no trash, no activity-log entry): as a viewer,
# or after being removed from the workspace.


def test_reveals_bug_listing_owner_wipes_a_workspace_board_after_being_removed(world):
    c = world
    wid, uid = _shared_garage_hack(c)
    # demoted to viewer, Bob may not untrack it from the board...
    ok(c["alice"].patch(f"/api/workspaces/{wid}/members/{USERS['bob']}", headers=H, json={"role": "viewer"}))
    assert c["bob"].delete(f"/api/tracked/{uid}", headers=H, params=ws(wid)).status_code == 403
    # ...and once removed he isn't a member at all
    ok(c["alice"].delete(f"/api/workspaces/{wid}/members/{USERS['bob']}", headers=H), 204)
    assert c["bob"].get("/api/tracked", params=ws(wid)).status_code == 404
    c["bob"].delete(f"/api/hackathons/{uid}", headers=H)  # deleting his own listing (any answer)
    board = ok(c["alice"].get("/api/tracked", params=ws(wid)))
    assert [(t["uid"], [n["text"] for n in t["note_entries"]], [i["text"] for i in t["checklist"]])
            for t in board] == [(uid, ["booked the van"], ["print posters"])], \
        "a non-member deleted the workspace's tracked hackathon with Alice's note and to-do"


def test_reveals_bug_listing_owner_account_deletion_wipes_a_workspace_board(world):
    c = world
    wid, uid = _shared_garage_hack(c)
    db = sqlite3.connect(c["_db"])
    try:
        userdata.delete_user(db, USERS["bob"])  # DELETE /api/me
    finally:
        db.close()
    board = ok(c["alice"].get("/api/tracked", params=ws(wid)))
    # PLAN.md "Account deletion": the user's notes in workspaces get author (deleted);
    # the other members' notes and to-dos are not theirs to take away
    assert [(t["uid"], [n["text"] for n in t["note_entries"]]) for t in board] == [(uid, ["booked the van"])], \
        "deleting Bob's account deleted the workspace's tracked hackathon with Alice's note"


# --- 2. netguard: the "TIMEOUT seconds in all" isn't enforced while the headers arrive --------------------
#
# netguard.post (src/logr/netguard.py:252) checks its total deadline only between
# body chunks; ``tr.handle_request`` returns only when the status line and every
# header have arrived, and each read there gets a fresh ``timeout``. A user's
# webhook or ntfy server that sends one header byte every few seconds holds the
# request for hours (h11 accepts ~100 KB of headers). The notification pass
# (notify._run_pass) sends user after user in one thread under one lock, so every
# user after the attacker gets no reminders; POST /api/notify/test ties up a
# server thread the same way.


def test_reveals_bug_netguard_total_timeout_not_enforced_on_slow_headers(monkeypatch):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(10)
    port = srv.getsockname()[1]
    done = threading.Event()

    def slow_server() -> None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5)
            try:
                conn.recv(65536)
                for b in b"HTTP/1.1 200 OK\r\nX-Slow: aaaaaaaa":  # ~0.15 s a byte: 4.8 s in all
                    if done.is_set():
                        return
                    conn.sendall(bytes([b]))
                    time.sleep(0.15)
            except OSError:
                return

    t = threading.Thread(target=slow_server, daemon=True)
    t.start()
    # the guard's address check isn't what's tested: let it connect to this local server
    monkeypatch.setattr(netguard, "is_public", lambda address: True)
    start = time.monotonic()
    try:
        netguard.post(f"http://hook.example:{port}/x", content=b"{}", allow_http=True, timeout=0.5,
                      resolver=lambda host, port: ["127.0.0.1"])
    except (netguard.NetError, netguard.Refused):
        pass
    finally:
        elapsed = time.monotonic() - start
        done.set()
        srv.close()
        t.join(10)
    assert elapsed < 2.0, f"post(timeout=0.5) took {elapsed:.1f} s: the whole-request deadline isn't enforced"


# --- 3. Owner-only actions check the role outside their transaction ----------------------------------------
#
# workspaces.remove_member, set_role and transfer (src/logr/workspaces.py:342,
# :315, :364) call scope_for(..., OWNER) BEFORE their write transaction (set_role
# has none). A transfer of ownership that commits in between (the owner's other
# tab, a double-click) isn't seen: the new owner is then removed or made a viewer
# by someone who no longer owns the workspace, leaving it with no owner (nobody
# can invite, remove, rename, delete or hand it on any more), or a second
# transfer makes two owners.


@pytest.mark.parametrize("action", ["remove_member", "set_role", "transfer"])
def test_reveals_bug_owner_check_outside_transaction_breaks_the_one_owner_rule(tmp_path, monkeypatch, action):
    path = tmp_path / "race.db"
    store = Store(path)
    db = store.db
    wid = workspaces.create(db, USERS["alice"], "Team").id
    for member in (USERS["bob"], "github:3"):
        _, token = workspaces.create_invite(db, USERS["alice"], wid, role=Role.EDITOR)
        workspaces.accept(db, member, token)

    checked = workspaces.scope_for
    raced: list[bool] = []

    def scope_for_then_concurrent_transfer(conn, user_id, workspace_id, need):
        scope = checked(conn, user_id, workspace_id, need)
        if not raced:  # another request of Alice's (ownership to Bob) commits right after this check
            raced.append(True)
            other = sqlite3.connect(path, timeout=0.2)
            try:
                workspaces.transfer(other, USERS["alice"], wid, USERS["bob"])
            except sqlite3.OperationalError:
                pass  # locked out: the check and the write are one transaction (the fix)
            finally:
                other.close()
        return scope

    monkeypatch.setattr(workspaces, "scope_for", scope_for_then_concurrent_transfer)
    try:
        if action == "remove_member":
            workspaces.remove_member(db, USERS["alice"], wid, USERS["bob"])
        elif action == "set_role":
            workspaces.set_role(db, USERS["alice"], wid, USERS["bob"], Role.VIEWER)
        else:
            workspaces.transfer(db, USERS["alice"], wid, "github:3")
    except (Forbidden, NotFound, workspaces.Conflict, workspaces.NoSuchMember):
        pass  # refused: Alice isn't the owner any more
    owners = [u for u, r in members_of(db, wid) if r is Role.OWNER]
    store.close()
    assert len(owners) == 1, f"{action} by a former owner left workspace {wid} with owners {owners}"

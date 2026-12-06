"""Phase 9 security review (review9-sec): tests that revealed bugs, and the
fixes' own tests.

The first six (sections 1-3 up to "more") failed on the code they were
written against (97c3f3f) because of the bug each names; they were called
``test_reveals_bug_*`` until the fixes made them pass. The rest came with the
fixes (red first: each fails with its fix reverted).
Nothing here reaches the internet: the one test that opens a socket talks to
a server on 127.0.0.1 that it starts itself.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import socket
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from logr import accounts, manual, netguard, notify, unsubscribe, userdata, workspaces
from logr.api import create_app
from logr.auth import AuthConfig
from logr.models import Hackathon, Source
from logr.notify import NotifierConfig
from logr.scopes import Forbidden, NotFound, Role, Scope, members_of
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Tracker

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


def test_listing_owner_wipes_a_workspace_board_after_being_removed(world):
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


def test_listing_owner_account_deletion_wipes_a_workspace_board(world):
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


def test_netguard_total_timeout_not_enforced_on_slow_headers(monkeypatch):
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
def test_owner_check_outside_transaction_breaks_the_one_owner_rule(tmp_path, monkeypatch, action):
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


# --- 1 (more). A listing added by hand belongs to the board it's on (logr.manual) ----------------------


def test_a_listing_on_a_workspace_board_is_the_workspaces_to_edit_and_delete(world):
    c = world
    wid, uid = _shared_garage_hack(c)
    s = Store(c["_db"])
    try:
        assert s.get(uid).owner == f"w:{wid}"  # tracking it there handed it over
    finally:
        s.close()
    fields = {"title": "Garage Hack", "url": "https://garage.example.org/"}
    ok(c["alice"].put(f"/api/hackathons/{uid}", headers=H, json={**fields, "title": "Garage Hack 2"}))  # an owner
    ok(c["alice"].patch(f"/api/workspaces/{wid}/members/{USERS['bob']}", headers=H, json={"role": "viewer"}))
    r = c["bob"].put(f"/api/hackathons/{uid}", headers=H, json={**fields, "title": "Mine"})
    assert r.status_code == 403  # who added it doesn't matter any more: a viewer changes nothing
    ok(c["alice"].delete(f"/api/workspaces/{wid}/members/{USERS['bob']}", headers=H), 204)
    for r in (c["bob"].put(f"/api/hackathons/{uid}", headers=H, json={**fields, "title": "Mine"}),
              c["bob"].delete(f"/api/hackathons/{uid}", headers=H)):
        assert r.status_code == 404, r.text  # a removed member: not his to see, edit or delete
    db = sqlite3.connect(c["_db"])
    try:  # nor through his account: replacing his data, or deleting it
        userdata.import_user(db, userdata.export_user(db, USERS["bob"]), USERS["bob"], replace=True)
        userdata.delete_user(db, USERS["bob"])
    finally:
        db.close()
    board = ok(c["alice"].get("/api/tracked", params=ws(wid)))
    assert [(t["hackathon"]["title"], [n["text"] for n in t["note_entries"]]) for t in board] == [
        ("Garage Hack 2", ["booked the van"])]
    # the workspace's owner deletes it, as she could delete it for good from the board
    ok(c["alice"].delete(f"/api/hackathons/{uid}", headers=H), 204)
    assert ok(c["alice"].get("/api/tracked", params=ws(wid))) == []
    assert c["alice"].get(f"/api/hackathons/{uid}").status_code == 404


def test_purge_hands_a_listing_another_board_tracks_on_instead_of_deleting_it(world):
    """A listing still its adder's while a workspace tracks it (a board from
    before the rule): deleting it, or the adder's account, leaves the
    workspace's tracking alone and the listing passes to the workspace. One
    only on the adder's own board goes as before."""
    c = world
    wid, uid = _shared_garage_hack(c)
    mine = ok(c["bob"].post("/api/hackathons", headers=H, json={
        "title": "Bob's Own", "url": "https://own.example.org/"}), 201)["uid"]
    ok(c["bob"].post("/api/tracked", headers=H, json={"uid": mine}), 201)
    db = sqlite3.connect(c["_db"])
    try:
        with db:
            manual.hand_to(db, uid, f"u:{USERS['bob']}")
        assert c["bob"].delete(f"/api/hackathons/{uid}", headers=H).status_code == 204
        assert db.execute("SELECT owner FROM hackathons WHERE uid = ?", (uid,)).fetchone() == (f"w:{wid}",)
        with db:
            manual.hand_to(db, uid, f"u:{USERS['bob']}")
        out = userdata.delete_user(db, USERS["bob"])
        assert out["hackathons"] == 1  # his own one went, with his tracking of it
        assert db.execute("SELECT COUNT(*) FROM hackathons WHERE uid = ?", (mine,)).fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM tracked WHERE uid = ?", (mine,)).fetchone() == (0,)
        assert db.execute("SELECT owner FROM hackathons WHERE uid = ?", (uid,)).fetchone() == (f"w:{wid}",)
    finally:
        db.close()
    board = ok(c["alice"].get("/api/tracked", params=ws(wid)))
    assert [(t["uid"], [n["text"] for n in t["note_entries"]]) for t in board] == [(uid, ["booked the van"])]


def test_a_workspaces_listing_goes_when_the_workspace_deletes_it_for_good(world):
    c = world
    wid, uid = _shared_garage_hack(c)
    ok(c["alice"].delete(f"/api/tracked/{uid}", headers=H, params={**ws(wid), "forever": "true"}), 204)
    db = sqlite3.connect(c["_db"])
    try:  # nobody could see it any more: it doesn't stay behind
        assert db.execute("SELECT COUNT(*) FROM hackathons WHERE uid = ?", (uid,)).fetchone() == (0,)
    finally:
        db.close()


# --- 2 (more). The deadline covers the name lookup, and a pass doesn't wait on one user's servers ------


def test_netguard_deadline_covers_a_name_lookup_that_hangs():
    def stuck(host, port):
        time.sleep(3)
        return ["93.184.216.34"]

    start = time.monotonic()
    with pytest.raises(netguard.NetError):
        netguard.post("https://hook.example/x", content=b"{}", timeout=0.3, resolver=stuck)
    assert time.monotonic() - start < 1.5


class _Slow:
    """A user's own server (a webhook) that answers, but takes 3 s every time."""

    name = "webhook"

    def __init__(self, clock: list[float], sent: list[str]):
        self.clock, self.sent = clock, sent

    def send(self, msg):
        self.clock[0] += 3.0
        self.sent.append("slow")


class _Quick:
    name = "telegram"

    def __init__(self, sent: list[str]):
        self.sent = sent

    def send(self, msg):
        self.sent.append("quick")


def test_a_slow_own_server_costs_one_budget_per_pass_not_one_per_message(tmp_path, monkeypatch):
    s = Store(tmp_path / "n.db")
    soon = NOW + timedelta(hours=2)
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id=f"h{i}", title=f"Hack {i}",
                             url=f"https://h{i}.example", submission_deadline=soon) for i in range(5)])
    for user, chat in (("github:1", "slow"), ("github:2", "quick")):
        board = Tracker(s.db, Scope.user(user))
        for i in range(5):
            board.track(f"devpost:h{i}")
        Preferences(s.db, user).set("notify_telegram_chat", "1" if chat == "slow" else "2")
    clock = [0.0]
    monkeypatch.setattr(notify, "_monotonic", lambda: clock[0])
    sent: list[str] = []

    def factory(prefs, config):
        return [_Slow(clock, sent)] if prefs.get("notify_telegram_chat") == "1" else [_Quick(sent)]

    notify.run_pass(s, NOW, NotifierConfig(), channel_factory=factory)
    s.close()
    # 0 s spent, then 3 s: then past the 5 s budget, and the other three wait for the next pass
    assert sent.count("slow") == 2 and sent.count("quick") == 5, sent


# --- 4. A removed member and a multi-use link made before they were removed -------------------------------


def test_an_invite_made_before_a_removal_doesnt_let_the_member_back(tmp_path):
    s = Store(tmp_path / "i.db")
    db = s.db
    wid = workspaces.create(db, USERS["alice"], "Team").id
    _, link = workspaces.create_invite(db, USERS["alice"], wid, role=Role.EDITOR, max_uses=None)
    workspaces.accept(db, USERS["bob"], link)
    workspaces.accept(db, "github:3", link)
    workspaces.remove_member(db, USERS["alice"], wid, USERS["bob"])
    with pytest.raises(workspaces.InvalidInvite):
        workspaces.accept(db, USERS["bob"], link)
    workspaces.leave(db, "github:3", wid)  # leaving isn't being removed: the link still works for them
    workspaces.accept(db, "github:3", link)
    _, fresh = workspaces.create_invite(db, USERS["alice"], wid, role=Role.VIEWER)  # the owner's new decision
    workspaces.accept(db, USERS["bob"], fresh)
    assert sorted(u for u, _ in members_of(db, wid)) == sorted([USERS["alice"], USERS["bob"], "github:3"])
    s.close()


# --- 6. Deleting for good on a workspace's board -----------------------------------------------------


def test_only_the_workspaces_owner_deletes_a_hackathon_for_good(world):
    c = world
    wid, uid = _shared_garage_hack(c)  # Bob is an editor
    r = c["bob"].delete(f"/api/tracked/{uid}", headers=H, params={**ws(wid), "forever": "true"})
    assert r.status_code == 403 and "owner" in r.json()["detail"]
    ok(c["bob"].delete(f"/api/tracked/{uid}", headers=H, params=ws(wid)), 204)  # the trash, as before
    assert [t["uid"] for t in ok(c["alice"].get("/api/tracked", params={**ws(wid), "trash": "true"}))] == [uid]
    # the workspace's own listing goes back on its board by tracking it again, as any other would
    assert ok(c["bob"].post("/api/tracked", headers=H, params=ws(wid), json={"uid": uid}))["deleted_at"] is None
    ok(c["alice"].delete(f"/api/tracked/{uid}", headers=H, params={**ws(wid), "forever": "true"}), 204)


# --- 7. Invitation emails ------------------------------------------------------------------------------


class _FakeSMTP:
    outbox: list = []

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **kw):
        pass

    def login(self, *a):
        pass

    def send_message(self, em):
        _FakeSMTP.outbox.append(em)


@pytest.fixture
def mail_world(tmp_path, monkeypatch):
    """Alice and Bob, each with a confirmed address, on a server that sends email."""
    _FakeSMTP.outbox = []
    monkeypatch.setattr(notify.smtplib, "SMTP", _FakeSMTP)
    db = tmp_path / "m.db"
    s = Store(db)
    tokens = {}
    names = {"alice": "Alice: see https://evil.example/login", "bob": "Bob"}
    for login, uid in USERS.items():
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                     (uid, "github", login, names[login], NOW.isoformat()))
        s.db.execute("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES (?,?,?)",
                     (uid, f"{login}@example.com", NOW.isoformat()))
        s.db.commit()
        tokens[login] = accounts.start_session(s.db, uid)
    s.close()
    app = create_app(db, auth=AuthConfig.from_env(ENV), notifier=NotifierConfig(
        smtp_host="smtp.invalid", smtp_port=587, smtp_starttls=True, smtp_from="logr@example.com",
        base_url="https://logr.example"))
    return {login: TestClient(app, cookies={"logr_session": t}) for login, t in tokens.items()}


def test_one_address_gets_three_invitations_a_day_from_everyone_together(mail_world):
    c = mail_world
    team = ok(c["alice"].post("/api/workspaces", headers=H, json={"name": "Team"}), 201)["id"]
    other = ok(c["bob"].post("/api/workspaces", headers=H, json={"name": "Other"}), 201)["id"]
    for _ in range(3):
        ok(c["alice"].post(f"/api/workspaces/{team}/invites", headers=H, json={"email": "Carol@Example.com"}), 201)
    r = c["bob"].post(f"/api/workspaces/{other}/invites", headers=H, json={"email": "carol@example.com"})
    assert r.status_code == 429, r.text
    ok(c["bob"].post(f"/api/workspaces/{other}/invites", headers=H, json={"email": "dave@example.com"}), 201)
    assert [em["To"] for em in _FakeSMTP.outbox] == ["carol@example.com"] * 3 + ["dave@example.com"]


def test_an_invitation_shows_chosen_names_as_plain_text_and_links_only_to_logr(mail_world):
    c = mail_world
    name = 'Prizes <a href="https://evil.example">here</a> www.evil.example'
    wid = ok(c["alice"].post("/api/workspaces", headers=H, json={"name": name}), 201)["id"]
    made = ok(c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={"email": "carol@example.com"}), 201)
    (em,) = _FakeSMTP.outbox
    page = em.get_body(("html",)).get_content()
    text = em.get_body(("plain",)).get_content()
    links = re.findall(r'href="([^"]*)"', page)
    assert made["url"] in links and all(u.startswith("https://logr.example/") for u in links), links  # Logr's own
    assert "&lt;a href=" in page  # markup shown, not obeyed
    for part in (page, text, str(em["Subject"])):
        assert "https://evil" not in part and "www.evil" not in part and "evil.example" not in part, part


# --- 8. Unsubscribe tokens ------------------------------------------------------------------------------


def test_unsubscribe_tokens_all_have_one_length_and_old_ones_still_work():
    secret = "s" * 40
    made = [unsubscribe.make(secret, user, kind) for user in ("local", "github:1", "google:" + "9" * 21)
            for kind in unsubscribe.KINDS]
    assert len({len(t) for t in made}) == 1, sorted({len(t) for t in made})
    assert unsubscribe.read(secret, made[-1]) == ("google:" + "9" * 21, "account")
    # a version 1 token, from an email sent before tokens were padded, still unsubscribes
    enc, mac = unsubscribe._keys(secret)
    nonce, plain = b"\x00" * 12, b"moved\ngithub:1"
    body = b"\x01" + nonce + unsubscribe._xor(plain, unsubscribe._stream(enc, nonce, len(plain)))
    v1 = base64.urlsafe_b64encode(body + hmac.new(mac, body, hashlib.sha256).digest()[:16]).decode().rstrip("=")
    assert unsubscribe.read(secret, v1) == ("github:1", "moved")

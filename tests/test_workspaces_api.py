"""Phase 9.2 through the HTTP API: the checks docs/PLAN.md §4 says shared
workspaces are done when, plus invites (by link and by email), to-do
assignees, the activity log, a listing added by hand on a shared board, and
the workspace board's statement count. The per-endpoint access rules for
every route are in tests/test_access_control.py."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from logr import accounts, notify
from logr.api import create_app
from logr.auth import AuthConfig
from logr.logging_config import redact
from logr.models import Hackathon, Source
from logr.notify import NotifierConfig
from logr.store import Store

H = {"X-Requested-With": "logr"}
ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "id",
       "LOGR_GITHUB_CLIENT_SECRET": "secret"}
USERS = {"alice": "github:1", "bob": "github:2", "carol": "github:3", "dave": "github:4"}
NOW = datetime.now(UTC).replace(microsecond=0)
UID, OTHER = "devpost:team", "devpost:other"
INVALID_INVITE = "this invite link is unknown, used up, expired or revoked"


class FakeSMTP:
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
        FakeSMTP.outbox.append(em)


def _hack(sid: str, title: str, days: int = 10) -> Hackathon:
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=title, url=f"https://{sid}.example",
                     submission_deadline=NOW + timedelta(days=days))


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Four signed-in users on an OAuth server with workspaces on and (fake) SMTP."""
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    FakeSMTP.outbox = []
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    db = tmp_path / "w.db"
    s = Store(db)
    s.upsert_many([_hack("team", "Team Jam"), _hack("other", "Other Jam", 20)])
    tokens = {}
    for login, uid in USERS.items():
        s.db.execute("INSERT INTO users (id, provider, login, name, avatar_url, created_at) VALUES (?,?,?,?,?,?)",
                     (uid, "github", login, login.title(), f"https://avatars.example/{login}", NOW.isoformat()))
        s.db.commit()
        tokens[login] = accounts.start_session(s.db, uid, f"{login}'s browser")
    s.close()
    app = create_app(db, auth=AuthConfig.from_env(ENV), notifier=NotifierConfig(
        smtp_host="smtp.invalid", smtp_port=587, smtp_starttls=True, smtp_from="logr@example.com",
        base_url="https://logr.example"))
    c = {login: TestClient(app, cookies={"logr_session": t}) for login, t in tokens.items()}
    c["anon"] = TestClient(app)
    c["_db"] = db  # type: ignore[assignment]
    return c


def ok(r, *codes):
    assert r.status_code in (codes or (200,)), (r.request.method, r.request.url, r.status_code, r.text)
    return r.json() if r.content else None


def make_team(c, **roles: str) -> int:
    """Alice's workspace "Team", with others joined through invite links."""
    wid = ok(c["alice"].post("/api/workspaces", headers=H, json={"name": "Team"}), 201)["id"]
    for who, role in roles.items():
        token = ok(c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={"role": role}), 201)["token"]
        ok(c[who].post(f"/api/invites/{token}/accept", headers=H))
    return wid


def ws(wid: int) -> dict[str, str]:
    return {"workspace_id": str(wid)}


# --- §4 "done when" ---------------------------------------------------------------------------


def test_two_members_see_the_same_board_and_one_sees_the_others_change(world):
    c = world
    wid = make_team(c, bob="editor")
    ok(c["alice"].post("/api/tracked", headers=H, params=ws(wid), json={"uid": UID}), 201)
    board = ok(c["bob"].get("/api/tracked", params=ws(wid)))
    assert [(t["uid"], t["status"], t["workspace_id"]) for t in board] == [(UID, "interested", wid)]
    ok(c["bob"].patch(f"/api/tracked/{UID}", headers=H, params=ws(wid), json={"status": "registered"}))
    ok(c["bob"].post(f"/api/tracked/{UID}/notes", headers=H, params=ws(wid), json={"text": "booked the room"}))
    seen = ok(c["alice"].get("/api/tracked", params=ws(wid)))[0]
    assert seen["status"] == "registered" and [h["new"] for h in seen["history"]] == ["interested", "registered"]
    assert [(n["author_id"], n["text"]) for n in seen["note_entries"]] == [(USERS["bob"], "booked the room")]
    # nobody's own board has it
    assert ok(c["alice"].get("/api/tracked")) == [] and ok(c["bob"].get("/api/tracked")) == []
    # the hackathon page and Discover in the workspace's scope show the team's status
    page = ok(c["alice"].get(f"/api/hackathons/{UID}", params=ws(wid)))
    assert page["tracking"]["status"] == "registered" and page["tracking"]["workspace_id"] == wid
    assert ok(c["alice"].get(f"/api/hackathons/{UID}"))["tracking"] is None
    listed = {i["uid"]: i["tracked_status"] for i in ok(c["bob"].get("/api/hackathons", params=ws(wid)))["items"]}
    assert listed[UID] == "registered" and listed[OTHER] is None
    events = ok(c["alice"].get("/api/calendar", params={"from": NOW.isoformat(),
                                                         "to": (NOW + timedelta(days=30)).isoformat(), **ws(wid)}))
    assert {e["uid"] for e in events["events"]} == {UID}


WRITES = [
    ("POST", "/api/tracked", {"uid": OTHER}),
    ("PATCH", f"/api/tracked/{UID}", {"status": "won"}),
    ("DELETE", f"/api/tracked/{UID}", None),
    ("POST", f"/api/tracked/{UID}/notes", {"text": "viewer note"}),
    ("POST", f"/api/tracked/{UID}/team", {"name": "Mallory"}),
    ("DELETE", f"/api/tracked/{UID}/team/Asha", None),
    ("POST", f"/api/tracked/{UID}/todos", {"text": "viewer todo"}),
    ("PATCH", f"/api/tracked/{UID}/todos/TODO", {"done": True}),
    ("DELETE", f"/api/tracked/{UID}/todos/TODO", None),
    ("PUT", f"/api/tracked/{UID}/todos/TODO/assignee", {"assignee_id": None}),
]


def _board_rows(db) -> list:
    conn = sqlite3.connect(db)
    try:
        return [conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()
                for t in ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist", "tracked_notes")]
    finally:
        conn.close()


def _seed_board(c, wid) -> int:
    ok(c["alice"].post("/api/tracked", headers=H, params=ws(wid), json={"uid": UID}), 201)
    ok(c["alice"].post(f"/api/tracked/{UID}/team", headers=H, params=ws(wid), json={"name": "Asha"}))
    t = ok(c["alice"].post(f"/api/tracked/{UID}/todos", headers=H, params=ws(wid), json={"text": "deck"}), 201)
    return t["checklist"][0]["id"]


def test_a_viewers_edit_is_refused_and_changes_nothing(world):
    c = world
    wid = make_team(c, carol="viewer")
    todo = _seed_board(c, wid)
    before = _board_rows(c["_db"])
    for method, path, body in WRITES:
        r = c["carol"].request(method, path.replace("TODO", str(todo)), headers=H, params=ws(wid), json=body)
        assert r.status_code == 403 and "editor" in r.json()["detail"], (method, path, r.text)
    assert _board_rows(c["_db"]) == before
    assert ok(c["carol"].get("/api/tracked", params=ws(wid)))[0]["uid"] == UID  # reading is fine
    r = c["carol"].post(f"/api/workspaces/{wid}/move", headers=H, json={"uid": UID})
    assert r.status_code == 403


def test_a_non_member_gets_the_same_404_as_for_a_made_up_workspace(world):
    c = world
    wid = make_team(c, bob="editor")
    todo = _seed_board(c, wid)
    for method, path, body in [("GET", "/api/tracked", None), ("GET", f"/api/hackathons/{UID}", None),
                               *WRITES]:
        path = path.replace("TODO", str(todo))
        theirs = c["dave"].request(method, path, headers=H, params=ws(wid), json=body)
        nobodys = c["dave"].request(method, path, headers=H, params=ws(wid + 1000), json=body)
        assert theirs.status_code == nobodys.status_code == 404, (method, path, theirs.text)
        assert theirs.json() == nobodys.json() == {"detail": "no such workspace"}
    for path in (f"/api/workspaces/{wid}", f"/api/workspaces/{wid}/members", f"/api/workspaces/{wid}/events"):
        assert c["dave"].get(path).json() == c["dave"].get(path.replace(str(wid), str(wid + 1000))).json() == {
            "detail": "no such workspace"}


def test_a_removed_member_loses_access_at_once(world):
    c = world
    wid = make_team(c, bob="editor")
    _seed_board(c, wid)
    assert ok(c["bob"].get("/api/tracked", params=ws(wid)))[0]["uid"] == UID
    ok(c["alice"].delete(f"/api/workspaces/{wid}/members/{USERS['bob']}", headers=H), 204)
    # the same session, the very next request
    for r in (c["bob"].get("/api/tracked", params=ws(wid)), c["bob"].get(f"/api/workspaces/{wid}/members"),
              c["bob"].patch(f"/api/tracked/{UID}", headers=H, params=ws(wid), json={"status": "won"}),
              c["bob"].get(f"/api/hackathons/{UID}", params=ws(wid))):
        assert (r.status_code, r.json()) == (404, {"detail": "no such workspace"})
    assert ok(c["bob"].get("/api/workspaces"))["workspaces"] == []
    assert [e["kind"] for e in ok(c["alice"].get(f"/api/workspaces/{wid}/events"))["events"]][:1] == ["removed"]


def test_moving_a_personal_hackathon_keeps_its_notes_and_todos(world):
    c = world
    wid = make_team(c, bob="viewer")
    ok(c["alice"].post("/api/tracked", headers=H, json={"uid": UID, "status": "registered"}), 201)
    ok(c["alice"].post(f"/api/tracked/{UID}/notes", headers=H, json={"text": "line one\nline two"}))
    ok(c["alice"].post(f"/api/tracked/{UID}/todos", headers=H, json={"text": "deck"}), 201)
    ok(c["alice"].post(f"/api/tracked/{UID}/team", headers=H, json={"name": "bob"}))
    before = ok(c["alice"].get(f"/api/hackathons/{UID}"))["tracking"]
    moved = ok(c["alice"].post(f"/api/workspaces/{wid}/move", headers=H, json={"uid": UID}))
    assert moved["workspace_id"] == wid and moved["notes"] == before["notes"]
    assert ok(c["alice"].get("/api/tracked")) == []
    after = ok(c["bob"].get("/api/tracked", params=ws(wid)))[0]
    for key in ("status", "notes", "checklist", "team", "history", "added_at"):
        assert after[key] == before[key], key
    # the notes, each with its author; whether the caller may change one (Phase 9.4) is per caller
    def entries(t):
        return [{k: v for k, v in n.items() if k != "can_edit"} for n in t["note_entries"]]
    assert entries(after) == entries(before) and entries(after)
    assert [n["can_edit"] for n in after["note_entries"]] == [False]  # Bob, a viewer
    assert [n["can_edit"] for n in moved["note_entries"]] == [True]  # Alice, its author and the owner
    # tracked again on her own board, it can't be moved in twice
    ok(c["alice"].post("/api/tracked", headers=H, json={"uid": UID}), 201)
    r = c["alice"].post(f"/api/workspaces/{wid}/move", headers=H, json={"uid": UID})
    assert r.status_code == 409 and "already" in r.json()["detail"]
    r = c["alice"].post(f"/api/workspaces/{wid}/move", headers=H, json={"uid": OTHER})
    assert r.status_code == 404 and "your own board" in r.json()["detail"]


def test_with_workspaces_off_every_workspace_is_404(world, monkeypatch):
    c = world
    wid = make_team(c, bob="editor")
    _seed_board(c, wid)
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    assert ok(c["alice"].get("/api/workspaces")) == {"enabled": False, "workspaces": []}
    r = c["alice"].post("/api/workspaces", headers=H, json={"name": "X"})
    assert (r.status_code, r.json()) == (404, {"detail": "workspaces are off on this server"})
    for r in (c["alice"].get("/api/tracked", params=ws(wid)), c["alice"].get(f"/api/workspaces/{wid}"),
              c["alice"].delete(f"/api/workspaces/{wid}", headers=H)):
        assert (r.status_code, r.json()) == (404, {"detail": "no such workspace"})
    ok(c["alice"].get("/api/tracked"))  # her own board works as ever
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    assert ok(c["bob"].get("/api/tracked", params=ws(wid)))[0]["uid"] == UID  # back as it was


def test_signed_out_a_workspace_board_is_401(world):
    c = world
    wid = make_team(c)
    for path in ("/api/tracked", "/api/hackathons", f"/api/hackathons/{UID}"):
        r = c["anon"].get(path, params=ws(wid))
        assert (r.status_code, r.json()) == (401, {"detail": "login required"}), path
    assert c["anon"].get("/api/hackathons").status_code == 200  # browsing stays public


# --- workspaces, members, invites ------------------------------------------------------------------


def test_the_owner_manages_the_workspace(world):
    c = world
    wid = make_team(c, bob="editor", carol="viewer")
    mine = ok(c["bob"].get("/api/workspaces"))
    assert mine == {"enabled": True, "workspaces": [
        {"id": wid, "name": "Team", "role": "editor", "members": 3, "created_at": mine["workspaces"][0]["created_at"]}]}
    members = ok(c["carol"].get(f"/api/workspaces/{wid}/members"))["members"]
    assert [(m["login"], m["role"]) for m in members] == [("alice", "owner"), ("bob", "editor"), ("carol", "viewer")]
    assert set(members[0]) == {"user_id", "role", "joined_at", "login", "name", "avatar_url"}
    renamed = ok(c["alice"].patch(f"/api/workspaces/{wid}", headers=H, json={"name": "Night Owls"}))
    assert renamed["name"] == "Night Owls"
    assert c["bob"].patch(f"/api/workspaces/{wid}", headers=H, json={"name": "Mine"}).status_code == 403
    assert ok(c["alice"].patch(f"/api/workspaces/{wid}/members/{USERS['carol']}", headers=H,
                               json={"role": "editor"}))["role"] == "editor"
    assert c["alice"].patch(f"/api/workspaces/{wid}/members/{USERS['carol']}", headers=H,
                            json={"role": "owner"}).status_code == 422  # ownership moves by transfer
    assert c["alice"].patch(f"/api/workspaces/{wid}/members/{USERS['dave']}", headers=H,
                            json={"role": "viewer"}).json() == {"detail": "no such member"}
    r = c["alice"].post(f"/api/workspaces/{wid}/leave", headers=H)
    assert r.status_code == 409 and "transfer ownership" in r.json()["detail"]
    assert ok(c["alice"].post(f"/api/workspaces/{wid}/transfer", headers=H,
                              json={"user_id": USERS["bob"]}))["role"] == "editor"
    ok(c["alice"].post(f"/api/workspaces/{wid}/leave", headers=H), 204)
    assert ok(c["bob"].get(f"/api/workspaces/{wid}"))["role"] == "owner"
    ok(c["bob"].delete(f"/api/workspaces/{wid}", headers=H), 204)
    assert c["bob"].get(f"/api/workspaces/{wid}").status_code == 404


def test_an_invite_link_is_shown_once_and_can_be_revoked(world):
    c = world
    wid = make_team(c)
    made = ok(c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H,
                              json={"role": "viewer", "max_uses": None}), 201)
    token = made["token"]
    assert made["url"] == f"https://logr.example/join/#{token}" and made["invite"]["max_uses"] is None
    listed = ok(c["alice"].get(f"/api/workspaces/{wid}/invites"))
    assert token not in str(listed) and listed["invites"][0]["status"] == "open"
    assert ok(c["bob"].get(f"/api/invites/{token}")) == {
        "workspace_id": wid, "workspace_name": "Team", "role": "viewer", "invited_by": "Alice",
        "expires_at": made["invite"]["expires_at"], "member": False}
    assert ok(c["bob"].post(f"/api/invites/{token}/accept", headers=H))["role"] == "viewer"
    assert ok(c["bob"].get(f"/api/invites/{token}"))["member"] is True
    ok(c["alice"].delete(f"/api/workspaces/{wid}/invites/{made['invite']['id']}", headers=H), 204)
    for r in (c["carol"].get(f"/api/invites/{token}"), c["carol"].post(f"/api/invites/{token}/accept", headers=H)):
        assert (r.status_code, r.json()) == (404, {"detail": INVALID_INVITE})
    assert c["carol"].post("/api/invites/made-up/accept", headers=H).status_code == 404
    assert c["anon"].post(f"/api/invites/{token}/accept", headers=H).status_code == 401
    assert c["alice"].delete(f"/api/workspaces/{wid}/invites/999", headers=H).json() == {"detail": "no such invite"}


def _confirm_email(db, user_id: str, address: str) -> None:
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES (?,?,?)",
                     (user_id, address, NOW.isoformat()))
    conn.close()


def test_an_email_invite_needs_a_confirmed_address_and_is_rate_limited(world):
    c = world
    wid = make_team(c)
    r = c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={"email": "bob@example.com"})
    assert r.status_code == 400 and "confirm an email address" in r.json()["detail"]
    assert FakeSMTP.outbox == []
    _confirm_email(c["_db"], USERS["alice"], "alice-private@example.com")
    made = ok(c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={"email": "Bob@Example.com"}), 201)
    assert made["emailed"] is True and made["invite"]["email"] == "bob@example.com"
    (em,) = FakeSMTP.outbox
    body = em.get_body(("plain",)).get_content()  # Phase 9.3: with an HTML alternative
    assert em["To"] == "bob@example.com" and "Team" in em["Subject"] and made["url"] in body
    assert "alice-private@example.com" not in body + str(em)  # the inviter's address isn't shared
    for i in range(9):  # to different people: one address has a cap of its own (Phase 9 review)
        ok(c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={"email": f"x{i}@example.com"}), 201)
    r = c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={"email": "x@example.com"})
    assert r.status_code == 429 and len(FakeSMTP.outbox) == 10
    ok(c["alice"].post(f"/api/workspaces/{wid}/invites", headers=H, json={}), 201)  # a link still works


def test_an_email_invite_needs_a_server_that_sends_email(world, tmp_path):
    c = world
    db = c["_db"]
    app = create_app(db, auth=AuthConfig.from_env(ENV), notifier=NotifierConfig())
    alice = TestClient(app, cookies=dict(c["alice"].cookies))
    wid = make_team(c)
    _confirm_email(db, USERS["alice"], "alice@example.com")
    r = alice.post(f"/api/workspaces/{wid}/invites", headers=H, json={"email": "bob@example.com"})
    assert r.status_code == 400 and "can't send email" in r.json()["detail"]


# --- the board: assignees, the activity log -----------------------------------------------------


def test_a_todo_is_assigned_to_a_member(world):
    c = world
    wid = make_team(c, bob="editor", carol="viewer")
    _seed_board(c, wid)
    t = ok(c["bob"].post(f"/api/tracked/{UID}/todos", headers=H, params=ws(wid),
                         json={"text": "slides", "assignee_id": USERS["carol"]}), 201)
    item = t["checklist"][-1]
    assert item["assignee_id"] == USERS["carol"]
    r = c["bob"].put(f"/api/tracked/{UID}/todos/{item['id']}/assignee", headers=H, params=ws(wid),
                     json={"assignee_id": USERS["dave"]})
    assert r.status_code == 400 and "member" in r.json()["detail"]
    t = ok(c["bob"].put(f"/api/tracked/{UID}/todos/{item['id']}/assignee", headers=H, params=ws(wid),
                        json={"assignee_id": None}))
    assert t["checklist"][-1]["assignee_id"] is None
    r = c["alice"].put(f"/api/tracked/{UID}/todos/{item['id']}/assignee", headers=H,
                       json={"assignee_id": USERS["bob"]})
    assert r.status_code == 404  # not on her own board


def test_the_activity_log_shows_who_did_what(world):
    c = world
    wid = make_team(c, bob="editor")
    todo = _seed_board(c, wid)
    ok(c["bob"].patch(f"/api/tracked/{UID}", headers=H, params=ws(wid), json={"status": "submitted"}))
    ok(c["bob"].patch(f"/api/tracked/{UID}/todos/{todo}", headers=H, params=ws(wid), json={"done": True}))
    events = ok(c["alice"].get(f"/api/workspaces/{wid}/events", params={"uid": UID}))["events"]
    assert [(e["kind"], e["actor_id"], e["detail"]) for e in events] == [
        ("todo_done", USERS["bob"], "deck"), ("status", USERS["bob"], "interested>submitted"),
        ("tracked", USERS["alice"], None)]
    older = ok(c["alice"].get(f"/api/workspaces/{wid}/events", params={"before": events[1]["id"], "limit": 1}))
    assert [e["kind"] for e in older["events"]] == ["tracked"]


# --- a listing added by hand on a shared board ------------------------------------------------------


def test_a_listing_added_by_hand_is_shared_with_the_workspace_only(world):
    c = world
    wid = make_team(c, bob="editor")
    own = ok(c["alice"].post("/api/hackathons", headers=H, json={
        "title": "Garage Hack", "url": "https://garage.example.org/",
        "registration_closes_at": (NOW + timedelta(days=9)).isoformat()}), 201)["uid"]
    assert c["bob"].get(f"/api/hackathons/{own}").status_code == 404  # not before the workspace tracks it
    assert c["bob"].post("/api/tracked", headers=H, params=ws(wid), json={"uid": own}).status_code == 404
    ok(c["alice"].post("/api/tracked", headers=H, json={"uid": own}), 201)
    ok(c["alice"].post(f"/api/workspaces/{wid}/move", headers=H, json={"uid": own}))
    board = ok(c["bob"].get("/api/tracked", params=ws(wid)))
    assert [(t["uid"], t["hackathon"]["title"], t["hackathon"]["owned"]) for t in board] == [
        (own, "Garage Hack", False)]
    assert ok(c["bob"].get(f"/api/hackathons/{own}"))["title"] == "Garage Hack"
    assert ok(c["bob"].get(f"/api/hackathons/{own}", params=ws(wid)))["tracking"]["uid"] == own
    # he can't put it on another board (not even his own) or find it in Discover; since the move it is the
    # workspace's (Phase 9 review, logr.manual), so he edits it as an editor, but only its owner deletes it
    assert c["bob"].post("/api/tracked", headers=H, json={"uid": own}).status_code == 404
    assert ok(c["bob"].put(f"/api/hackathons/{own}", headers=H, json={
        "title": "Garage Hack", "url": "https://garage.example.org/"}))["owned"] is False
    assert c["bob"].delete(f"/api/hackathons/{own}", headers=H).status_code == 403
    assert own not in {i["uid"] for i in ok(c["bob"].get("/api/hackathons"))["items"]}
    # nobody else sees it
    for who in ("carol", "anon"):
        assert c[who].get(f"/api/hackathons/{own}").status_code == 404
    ok(c["alice"].delete(f"/api/workspaces/{wid}/members/{USERS['bob']}", headers=H), 204)
    assert c["bob"].get(f"/api/hackathons/{own}").status_code == 404


# --- performance and logs ------------------------------------------------------------------------------


def test_a_workspace_board_with_50_tracked_runs_at_most_10_statements(world, monkeypatch):
    c = world
    wid = make_team(c, bob="editor")
    s = Store(c["_db"])
    s.upsert_many([_hack(f"b{i}", f"Board {i}", 5 + i % 20) for i in range(50)])
    s.close()
    for i in range(50):
        uid = f"devpost:b{i}"
        ok(c["alice"].post("/api/tracked", headers=H, params=ws(wid), json={"uid": uid}), 201)
        ok(c["alice"].post(f"/api/tracked/{uid}/todos", headers=H, params=ws(wid),
                           json={"text": "deck", "assignee_id": USERS["bob"]}), 201)
        ok(c["bob"].post(f"/api/tracked/{uid}/notes", headers=H, params=ws(wid), json={"text": "hi"}))
    assert len(ok(c["bob"].get("/api/tracked", params=ws(wid)))) == 50  # warm the listings cache
    log: list[str] = []
    real = sqlite3.connect

    def connect(*a, **kw):
        conn = real(*a, **kw)
        conn.set_trace_callback(log.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    board = ok(c["bob"].get("/api/tracked", params=ws(wid)))
    assert len(board) == 50 and all(t["note_entries"][0]["author_id"] == USERS["bob"] for t in board)
    # the personal budget (10) holds: the membership check is one statement, the tracker's own schema check none
    assert len(log) <= 10, "\n".join(log)
    assert sum("FROM workspace_members" in q for q in log) == 1


def test_invite_tokens_in_paths_are_kept_out_of_logs():
    assert redact("POST /api/invites/abc_DEF-123/accept HTTP/1.1") == "POST /api/invites/[redacted]/accept HTTP/1.1"
    assert redact("GET /api/invites/abc?x=1") == "GET /api/invites/[redacted]?x=1"


def test_the_calendar_feed_setting_is_a_preference(world):
    c = world
    r = c["bob"].put("/api/prefs/feed_workspaces", headers=H, json={"value": "maybe"})
    assert r.status_code == 400 and "yes or no" in r.json()["detail"]
    assert ok(c["bob"].put("/api/prefs/feed_workspaces", headers=H, json={"value": " No"}))["value"] == "no"

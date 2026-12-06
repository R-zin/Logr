"""Phase 9's four parts working together: a workspace's board (9.2) with the
trash and archive (9.4), mutes and quiet hours (9.3), the offline copy and
stats (9.5). Each part has its own tests; these are the seams between them.

- Untracking on a workspace's board moves it to the workspace's trash, which
  its editors restore or empty; viewers only look. The activity log says who
  trashed, restored, archived or deleted what.
- A trashed or archived hackathon leaves the workspace's board, every
  member's reminders and calendar feed, and its calendar; the trash leaves the
  stats too (an archived one is still part of the record, so it counts).
- Moving a personal hackathon in never moves one from the trash, and never
  hides one in the workspace's trash.
- A to-do reminder for its assignee, and the outcome alerts, keep each
  member's mute and quiet hours, exactly like deadline reminders.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from logr import accounts, ics, notify, retention, tracking, workspaces
from logr.api import create_app
from logr.auth import AuthConfig
from logr.models import Hackathon, Source
from logr.notify import NotifierConfig, collect, run_pass, set_muted
from logr.scopes import Role, Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Status, Tracker

H = {"X-Requested-With": "logr"}
ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "id",
       "LOGR_GITHUB_CLIENT_SECRET": "secret"}
ALICE, BOB, CAROL = "github:1", "github:2", "github:3"
USERS = {"alice": ALICE, "bob": BOB, "carol": CAROL}
REAL_NOW = datetime.now(UTC).replace(microsecond=0)
UID, SOLO, PAST = "devpost:team", "devpost:solo", "devpost:past"


@pytest.fixture(autouse=True)
def _workspaces_on(monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")


def _hack(sid: str, title: str, due: datetime, **kw) -> Hackathon:
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=title, url=f"https://{sid}.example",
                     submission_deadline=due, **kw)


def _users(s: Store) -> None:
    with s.db:
        for login, uid in USERS.items():
            s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                         (uid, "github", login, login.title(), "2026-01-01T00:00:00Z"))


def team(db, **roles: str) -> int:
    """Alice's workspace "Team"; the others join with these roles."""
    ws = workspaces.create(db, ALICE, "Team")
    for who, role in roles.items():
        _, token = workspaces.create_invite(db, ALICE, ws.id, role=Role(role))
        workspaces.accept(db, USERS[who], token)
    return ws.id


# --- through the API ---------------------------------------------------------------------------


@pytest.fixture
def api(tmp_path):
    db = tmp_path / "w.db"
    s = Store(db)
    s.upsert_many([_hack("team", "Team Jam", REAL_NOW + timedelta(days=2)),
                   _hack("solo", "Solo Jam", REAL_NOW + timedelta(days=3))])
    _users(s)
    tokens = {login: accounts.start_session(s.db, uid, f"{login}'s browser") for login, uid in USERS.items()}
    wid = team(s.db, bob="editor", carol="viewer")
    s.close()
    app = create_app(db, auth=AuthConfig.from_env(ENV))
    c = {login: TestClient(app, cookies={"logr_session": t}) for login, t in tokens.items()}
    return c, wid, db


def ok(r, *codes):
    assert r.status_code in (codes or (200,)), (r.request.method, r.request.url, r.status_code, r.text)
    return r.json() if r.content else None


def _events(c, wid: int) -> list[tuple[str, str | None, str | None]]:
    """(kind, actor, uid), oldest first."""
    got = ok(c["carol"].get(f"/api/workspaces/{wid}/events"))["events"]
    return [(e["kind"], e["actor_id"], e["uid"]) for e in reversed(got)]


def test_the_workspaces_trash_is_shared_and_only_editors_change_it(api):
    c, wid, _ = api
    ws = {"workspace_id": str(wid)}
    ok(c["alice"].post("/api/tracked", headers=H, params=ws, json={"uid": UID}), 201)
    ok(c["alice"].post(f"/api/tracked/{UID}/notes", headers=H, params=ws, json={"text": "our plan"}))
    ok(c["bob"].delete(f"/api/tracked/{UID}", headers=H, params=ws), 204)  # an editor untracks it
    trash = ok(c["carol"].get("/api/tracked", params={**ws, "trash": "true"}))  # every member sees the trash
    assert [(t["uid"], t["workspace_id"], t["notes"].endswith("our plan")) for t in trash] == [(UID, wid, True)]
    assert trash[0]["deleted_at"] is not None
    assert ok(c["bob"].get("/api/tracked", params={"trash": "true"})) == []  # not Bob's own trash
    assert ok(c["alice"].get("/api/tracked", params=ws)) == []
    # a viewer can't restore it or empty it
    for r in (c["carol"].post(f"/api/tracked/{UID}/restore", headers=H, params=ws),
              c["carol"].delete(f"/api/tracked/{UID}", headers=H, params={**ws, "forever": "true"})):
        assert r.status_code == 403 and "editor" in r.json()["detail"]
    restored = ok(c["bob"].post(f"/api/tracked/{UID}/restore", headers=H, params=ws))
    assert restored["deleted_at"] is None and restored["notes"].endswith("our plan")
    ok(c["bob"].patch(f"/api/tracked/{UID}", headers=H, params=ws, json={"archived": True}))
    ok(c["bob"].patch(f"/api/tracked/{UID}", headers=H, params=ws, json={"archived": False}))
    ok(c["bob"].delete(f"/api/tracked/{UID}", headers=H, params=ws), 204)
    # deleting for good skips the trash and takes everyone's notes: the owner's call (Phase 9 review)
    r = c["bob"].delete(f"/api/tracked/{UID}", headers=H, params={**ws, "forever": "true"})
    assert r.status_code == 403 and "owner" in r.json()["detail"]
    ok(c["alice"].delete(f"/api/tracked/{UID}", headers=H, params={**ws, "forever": "true"}), 204)
    assert ok(c["carol"].get("/api/tracked", params={**ws, "trash": "true"})) == []
    # the activity log says who did each
    kinds = [k for k, _, _ in _events(c, wid) if k != "joined"]
    assert kinds == ["tracked", "note", "untracked", "restored", "archived", "unarchived", "untracked", "deleted"]
    assert {a for k, a, _ in _events(c, wid) if k in ("restored", "archived")} == {BOB}
    assert [a for k, a, _ in _events(c, wid) if k == "deleted"] == [ALICE]


def test_archive_finished_on_a_workspace_board_is_logged_for_each(api):
    c, wid, db = api
    ws = {"workspace_id": str(wid)}
    for uid in (UID, SOLO):
        ok(c["alice"].post("/api/tracked", headers=H, params=ws, json={"uid": uid}), 201)
    ok(c["bob"].patch(f"/api/tracked/{SOLO}", headers=H, params=ws, json={"status": "lost"}))  # an outcome: finished
    assert ok(c["bob"].post("/api/tracked/archive-finished", headers=H, params=ws)) == {"archived": [SOLO]}
    assert [(k, a, u) for k, a, u in _events(c, wid) if k == "archived"] == [("archived", BOB, SOLO)]
    assert ok(c["carol"].get("/api/tracked", params=ws))[0]["uid"] == UID  # the board without it


def test_trashed_and_archived_leave_the_board_its_calendar_and_its_stats(api):
    c, wid, _ = api
    ws = {"workspace_id": str(wid)}
    for uid in (UID, SOLO):
        ok(c["alice"].post("/api/tracked", headers=H, params=ws, json={"uid": uid, "status": "registered"}), 201)
    window = {**ws, "from": REAL_NOW.isoformat(), "to": (REAL_NOW + timedelta(days=30)).isoformat()}
    assert {e["uid"] for e in ok(c["carol"].get("/api/calendar", params=window))["events"]} == {UID, SOLO}
    ok(c["bob"].patch(f"/api/tracked/{SOLO}", headers=H, params=ws, json={"archived": True}))
    ok(c["bob"].delete(f"/api/tracked/{UID}", headers=H, params=ws), 204)
    assert ok(c["carol"].get("/api/tracked", params=ws)) == []
    assert [t["uid"] for t in ok(c["carol"].get("/api/tracked", params={**ws, "archived": "true"}))] == [SOLO]
    assert ok(c["carol"].get("/api/calendar", params=window))["events"] == []
    stats = ok(c["carol"].get("/api/stats", params=ws))
    # the trash isn't part of the record; an archived hackathon is (archiving only puts it away)
    assert (stats["scope"], stats["workspace_id"], stats["total"]) == ("workspace", wid, 1)
    assert ok(c["carol"].get("/api/stats"))["total"] == 0  # Carol's own board


def test_the_portfolio_is_per_board(api):
    c, wid, _ = api
    ws = {"workspace_id": str(wid)}
    ok(c["alice"].post("/api/tracked", headers=H, params=ws, json={"uid": UID, "status": "won"}), 201)
    ok(c["bob"].patch(f"/api/tracked/{UID}", headers=H, params=ws, json={"placement": "1st", "prize_won": "$500"}))
    team_items = ok(c["carol"].get("/api/portfolio", params=ws))["items"]
    assert [(i["uid"], i["placement"]) for i in team_items] == [(UID, "1st")]
    assert ok(c["alice"].get("/api/portfolio"))["items"] == []  # her own board has none
    md = c["carol"].get("/api/portfolio", params={**ws, "format": "md"})
    assert md.status_code == 200 and "1st" in md.text
    ok(c["bob"].delete(f"/api/tracked/{UID}", headers=H, params=ws), 204)
    assert ok(c["carol"].get("/api/portfolio", params=ws))["items"] == []  # the trash isn't in it


def test_moving_in_never_takes_a_hackathon_from_the_trash_or_hides_one_in_it(api):
    c, wid, _ = api
    ws = {"workspace_id": str(wid)}
    # in Alice's own trash: there's nothing on her board to move
    ok(c["alice"].post("/api/tracked", headers=H, json={"uid": SOLO}), 201)
    ok(c["alice"].delete(f"/api/tracked/{SOLO}", headers=H), 204)
    r = c["alice"].post(f"/api/workspaces/{wid}/move", headers=H, json={"uid": SOLO})
    assert r.status_code == 404 and "your own board" in r.json()["detail"]
    assert ok(c["carol"].get("/api/tracked", params={**ws, "trash": "true"})) == []
    assert [t["uid"] for t in ok(c["alice"].get("/api/tracked", params={"trash": "true"}))] == [SOLO]
    # in the workspace's trash: restore that one instead of hiding a second copy behind it
    ok(c["alice"].post("/api/tracked", headers=H, params=ws, json={"uid": UID}), 201)
    ok(c["alice"].delete(f"/api/tracked/{UID}", headers=H, params=ws), 204)
    ok(c["alice"].post("/api/tracked", headers=H, json={"uid": UID}), 201)
    r = c["alice"].post(f"/api/workspaces/{wid}/move", headers=H, json={"uid": UID})
    assert r.status_code == 409 and "trash" in r.json()["detail"]
    assert [t["uid"] for t in ok(c["alice"].get("/api/tracked"))] == [UID]  # still on her own board


# --- reminders: every member's own trash, mute and quiet hours -----------------------------------------

T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)
NOW = datetime(2026, 11, 25, 6, tzinfo=UTC)  # 06:00 UTC


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def store(tmp_path, monkeypatch):
    clock = Clock(T0)
    monkeypatch.setattr(tracking, "utcnow", clock)
    monkeypatch.setattr(workspaces, "utcnow", clock)
    s = Store(tmp_path / "s.db")
    s.upsert_many([_hack("team", "Team Jam", NOW + timedelta(hours=2)),
                   _hack("solo", "Solo Jam", NOW + timedelta(hours=2)),
                   _hack("past", "Past Jam", NOW - timedelta(days=40), ends_at=NOW - timedelta(days=35))])
    _users(s)
    yield s
    s.close()


class Sink:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []  # (who, key, subject)

    def factory(self, prefs, config):
        dest = prefs.get("notify_telegram_chat")
        return [_Chan(dest, self)] if dest else []

    def of(self, who: str) -> list[str]:
        return [subject for d, _, subject in self.sent if d == who]


class _Chan:
    name = "telegram"

    def __init__(self, dest, sink) -> None:
        self.dest, self.sink = dest, sink

    def send(self, msg) -> None:
        self.sink.sent.append((self.dest, msg.key, msg.subject))


def _chats(store: Store, *users: str) -> None:
    for u in users:
        Preferences(store.db, u).set("notify_telegram_chat", u)


def test_every_member_loses_reminders_and_feed_events_of_a_trashed_or_archived_hackathon(store):
    wid = team(store.db, bob="editor", carol="viewer")
    board = Tracker(store.db, Scope.workspace(wid), actor_id=BOB)
    board.track(UID, Status.REGISTERED)
    board.track(SOLO, Status.REGISTERED)
    members = (ALICE, BOB, CAROL)
    _chats(store, *members)

    def reminded(user: str) -> set[str]:
        return {m.uid for m in collect(store, user, NOW, since=None) if m.kind == "reminder"}

    def feed(user: str) -> set[str]:
        return {e.uid.split("/")[0] for e in ics.tracked_events(store, user, NOW)}

    assert all(reminded(u) == {UID, SOLO} and feed(u) == {UID, SOLO} for u in members)
    board.untrack(UID)
    board.archive(SOLO)
    assert all(reminded(u) == set() and feed(u) == set() for u in members)
    Preferences(store.db, CAROL).set("feed_workspaces", "no")  # her feed leaves the workspace out anyway
    board.restore(UID)
    assert feed(CAROL) == set() and feed(ALICE) == {UID} and reminded(CAROL) == {UID}
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert {who for who, key, _ in sink.sent if UID in key} == set(members)
    assert not any(SOLO in key for _, key, _ in sink.sent)


def test_a_todo_reminder_goes_to_its_assignee_unless_they_muted_it_and_waits_out_their_quiet_hours(store):
    wid = team(store.db, bob="editor")
    scope = Scope.workspace(wid)
    board = Tracker(store.db, scope, actor_id=ALICE)
    board.track(PAST, Status.REGISTERED)  # its own dates are over: only the to-do is ahead
    board.add_todo(PAST, "bob's slides", due_at=NOW + timedelta(hours=5), assignee_id=BOB)
    Preferences(store.db, BOB).set("remind_offsets", "6h")
    Preferences(store.db, ALICE).set("remind_offsets", "6h")
    _chats(store, ALICE, BOB)
    todo = "⏰ Past Jam — to-do due in 5 hours: bob's slides"

    set_muted(store.db, BOB, scope, PAST, True)  # Bob muted it on the workspace's board
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert sink.of(BOB) == [] and todo not in sink.of(ALICE)  # nobody: it's Bob's, and Bob muted it

    set_muted(store.db, BOB, scope, PAST, False)
    Preferences(store.db, BOB).set("quiet_hours", "05:00-07:00")  # UTC: Bob has no timezone set
    run_pass(store, NOW + timedelta(minutes=10), NotifierConfig(), channel_factory=sink.factory)
    assert sink.of(BOB) == []  # held: 06:10 is in his quiet hours, and the to-do is due at 11:00
    run_pass(store, NOW + timedelta(hours=1), NotifierConfig(), channel_factory=sink.factory)
    assert sink.of(BOB) == ["⏰ Past Jam — to-do due in 4 hours: bob's slides"]  # sent when they end
    assert all("bob's slides" not in s for s in sink.of(ALICE))


def test_outcome_alerts_on_a_workspace_board_keep_each_members_mute_and_quiet_hours(store, monkeypatch):
    wid = team(store.db, bob="editor", carol="viewer")
    scope = Scope.workspace(wid)
    board = Tracker(store.db, scope, actor_id=ALICE)
    board.track(PAST, Status.WON)
    board.update(PAST, {"prize_won": "$500", "payout_status": "pending",
                                  "results_at": NOW - timedelta(days=31)})
    _chats(store, ALICE, BOB, CAROL)
    set_muted(store.db, ALICE, scope, PAST, True)
    Preferences(store.db, CAROL).set("quiet_hours", "05:00-07:00")
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    payout = [(who, key) for who, key, _ in sink.sent if key.startswith("payout:")]
    assert payout == [(BOB, f"payout:{PAST}")]  # Alice muted it; Carol is in her quiet hours
    run_pass(store, NOW + timedelta(hours=1, minutes=5), NotifierConfig(), channel_factory=sink.factory)
    payout = [(who, key) for who, key, _ in sink.sent if key.startswith("payout:")]
    assert payout == [(BOB, f"payout:{PAST}"), (CAROL, f"payout:{PAST}")]  # once each
    assert notify.PAYOUT_AFTER == timedelta(days=30)


def test_emptying_a_workspaces_trash_clears_every_members_mute_of_it(store):
    wid = team(store.db, bob="editor")
    scope = Scope.workspace(wid)
    board = Tracker(store.db, scope, actor_id=BOB)
    board.track(UID)
    for user in (ALICE, BOB):
        set_muted(store.db, user, scope, UID, True)
    board.untrack(UID)
    assert notify.is_muted(store.db, ALICE, scope, UID)  # kept while it can be restored
    gone = retention.prune(store.db, T0 + timedelta(days=retention.TRASH_DAYS + 1))
    assert gone.trash == 1
    assert not store.db.execute("SELECT 1 FROM tracked_mutes WHERE scope_id = ?", (scope.key,)).fetchall()
    assert not store.db.execute("SELECT 1 FROM tracked WHERE scope_id = ?", (scope.key,)).fetchall()


# --- your data: download, deletion and the clean-up, across the four parts ---------------------------


def test_the_download_has_your_mutes_on_workspace_boards_and_deletion_leaves_nothing_of_yours(store):
    from logr import userdata
    from logr.searches import Filter, SavedSearches

    wid = team(store.db, bob="editor")
    scope = Scope.workspace(wid)
    board = Tracker(store.db, scope, actor_id=BOB)
    board.track(UID)
    board.track(SOLO)
    board.append_note(UID, "bob's idea")
    board.add_todo(UID, "bob's slides", assignee_id=BOB)
    set_muted(store.db, BOB, scope, SOLO, True)  # 9.3 on 9.2's board
    mine = Tracker(store.db, Scope.user(BOB))
    mine.track(PAST, Status.WON)
    mine.update(PAST, {"placement": "1st", "payout_status": "pending"})  # 9.4
    mine.archive(PAST)
    mine.track(UID)
    mine.untrack(UID)  # 9.4: in his own trash
    set_muted(store.db, BOB, Scope.user(BOB), PAST, True)
    SavedSearches(store.db, BOB).save("ai", Filter(themes=["AI"]), alert="daily", now=T0)  # 9.1
    Preferences(store.db, BOB).set("quiet_hours", "22:00-07:00")  # 9.3
    Preferences(store.db, BOB).set("feed_workspaces", "no")  # 9.2

    out = userdata.export_user(store.db, BOB)
    assert out["workspaces"] == [{"name": "Team", "role": "editor", "joined_at": "2026-11-01T12:00:00Z",
                                  "muted": [SOLO]}]
    tracked = {t["uid"]: t for t in out["tables"]["tracked"]}
    assert set(tracked) == {PAST, UID}  # his own board only, the trash too
    assert tracked[UID]["deleted_at"] and tracked[PAST]["archived_at"] and tracked[PAST]["placement"] == "1st"
    assert [m["uid"] for m in out["tables"]["tracked_mutes"]] == [PAST]
    assert {p["key"] for p in out["tables"]["preferences"]} >= {"quiet_hours", "feed_workspaces"}
    # importing brings back his own board (trash and archive as they were), not the workspace
    got = userdata.import_user(store.db, out, CAROL)
    assert got["tracked"] == 2 and got["tracked_mutes"] == 1
    theirs = Tracker(store.db, Scope.user(CAROL))
    assert [t.uid for t in theirs.trash()] == [UID] and [t.uid for t in theirs.all(include_archived=True)] == [PAST]
    assert notify.is_muted(store.db, CAROL, Scope.user(CAROL), PAST)
    assert not notify.is_muted(store.db, CAROL, scope, SOLO)  # a membership comes from an invite

    userdata.delete_user(store.db, BOB)
    for table, col in (("tracked_mutes", "user_id"), ("workspace_members", "user_id"), ("preferences", "user_id"),
                       ("tracked_notes", "author_id"), ("tracked_checklist", "assignee_id"),
                       ("workspace_events", "actor_id"), ("workspace_events", "detail")):
        assert not store.db.execute(f"SELECT 1 FROM {table} WHERE {col} = ?", (BOB,)).fetchall(), (table, col)
    left = Tracker(store.db, scope).get(UID)
    assert left is not None and [n.author_id for n in left.note_entries] == ["(deleted)"]
    assert [i.assignee_id for i in left.checklist] == [None]  # everyone's now


def test_one_clean_up_runs_every_parts_pruning(store):
    from logr.notify import Outbox

    wid = team(store.db, bob="editor")
    board = Tracker(store.db, Scope.workspace(wid), actor_id=BOB)
    board.track(PAST, Status.WON)  # still on the board
    board.track(UID)
    board.untrack(UID)  # in the workspace's trash since T0
    workspaces.create_invite(store.db, ALICE, wid, role=Role.VIEWER, email="carol@example.com")  # expires T0+7d
    old = T0 - timedelta(days=retention.SENT_DAYS + 1)
    outbox = Outbox(store.db)
    for user in (ALICE, BOB):
        for key in (f"payout:{PAST}", f"payout:{UID}", f"reminder:{UID}:x"):
            outbox.mark_sent(user, key, "telegram", old)

    def keys() -> set[tuple[str, str]]:
        return {(u, k) for u, k in store.db.execute("SELECT user_id, key FROM notify_sent")}

    first = retention.prune(store.db, T0 + timedelta(days=1))
    assert (first.trash, first.invite_emails, first.notify_sent) == (0, 0, 2)  # only the old reminders go
    second = retention.prune(store.db, T0 + timedelta(days=retention.TRASH_DAYS + 1))
    assert (second.trash, second.invite_emails) == (1, 1)
    assert store.db.execute("SELECT COUNT(*) FROM workspace_invites WHERE email IS NOT NULL").fetchone()[0] == 0
    third = retention.prune(store.db, T0 + timedelta(days=retention.TRASH_DAYS + 2))
    assert third.notify_sent == 2  # emptied from the trash: nothing left to guard
    assert keys() == {(ALICE, f"payout:{PAST}"), (BOB, f"payout:{PAST}")}  # a board still tracks it

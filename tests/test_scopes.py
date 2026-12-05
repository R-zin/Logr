"""Phase 9 contract: scopes (who owns tracking data) and the one authorization
rule, ``scope_for`` (docs/PLAN.md §4)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from logr import ics, scopes, tracking, userdata
from logr.models import Hackathon, Source, owner_key
from logr.notify import ChannelError, NotifierConfig, collect, run_pass
from logr.scopes import Forbidden, Membership, NotFound, Role, Scope, scope_for
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Status, Tracker

ALICE, BOB, CAROL = "github:1", "github:2", "github:3"
T_TRACK = datetime(2026, 11, 1, 12, tzinfo=UTC)
NOW = datetime(2026, 11, 25, 6, tzinfo=UTC)
DEADLINE = NOW + timedelta(hours=2)  # inside the 3h reminder
UID = "devpost:team"


@pytest.fixture(autouse=True)
def _workspaces_on(monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(tracking, "utcnow", lambda: T_TRACK)
    s = Store(tmp_path / "s.db")
    s.upsert_many([
        Hackathon(source=Source.DEVPOST, source_id="team", title="Team Jam", url="https://team.example",
                  submission_deadline=DEADLINE),
        Hackathon(source=Source.DEVPOST, source_id="solo", title="Solo Jam", url="https://solo.example",
                  submission_deadline=DEADLINE + timedelta(minutes=5)),
    ])
    yield s
    s.close()


def workspace(db: sqlite3.Connection, name: str, members: dict[str, str]) -> int:
    """A workspace made the way agent (b)'s API will: rows in the step-7 tables."""
    with db:
        wid = db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES (?,?,?)",
                         (name, next(iter(members)), "2026-11-01T00:00:00Z")).lastrowid
        for i, (user, role) in enumerate(members.items()):
            db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (?,?,?,?)",
                       (wid, user, role, f"2026-11-0{i + 1}T00:00:00Z"))
    assert wid is not None
    return wid


# --- Scope ------------------------------------------------------------------------------------


def test_scope_keys_round_trip():
    assert Scope.user(ALICE).key == "u:github:1" and str(Scope.user(ALICE)) == "u:github:1"
    assert Scope.workspace(7).key == "w:7"
    assert Scope.user(ALICE).kind == "user" and Scope.workspace(7).kind == "workspace"
    assert Scope.workspace(7).workspace_id == 7 and Scope.user(ALICE).user_id == ALICE
    for s in (Scope.user(ALICE), Scope.user("local"), Scope.workspace(12)):
        assert Scope.parse(s.key) == s and hash(Scope.parse(s.key)) == hash(s)
    # the form a listing added by hand already uses for its owner (Phase 8.4)
    assert Scope.user(ALICE).key == owner_key(ALICE)


@pytest.mark.parametrize("key", ["", "u:", "w:", "x:1", "w:abc", "w:0", "w:-3", "w:07", "w:1.5", "github:1", "W:1"])
def test_bad_scope_keys_are_refused(key):
    with pytest.raises(ValueError):
        Scope.parse(key)


def test_wrong_kind_accessors_raise():
    with pytest.raises(ValueError):
        Scope.workspace(0)
    with pytest.raises(ValueError):
        Scope.user("")
    with pytest.raises(ValueError):
        _ = Scope.user(ALICE).workspace_id
    with pytest.raises(ValueError):
        _ = Scope.workspace(1).user_id


def test_roles_are_ordered_by_power_not_alphabet():
    assert Role.VIEWER < Role.EDITOR < Role.OWNER
    assert Role.OWNER > Role.VIEWER  # "owner" < "viewer" as text
    assert Role.EDITOR >= Role.EDITOR and Role.EDITOR <= Role.OWNER and not Role.VIEWER >= Role.EDITOR
    assert sorted([Role.OWNER, Role.VIEWER, Role.EDITOR]) == [Role.VIEWER, Role.EDITOR, Role.OWNER]
    assert max(Role("viewer"), Role("owner"), Role("editor")) is Role.OWNER
    assert Role.OWNER == "owner"  # stored and sent as text


# --- the deployment setting ---------------------------------------------------------------------


@pytest.mark.parametrize("env,on", [
    ({}, False),
    ({"LOGR_AUTH": "local"}, False),
    ({"LOGR_AUTH": "oauth"}, True),
    ({"LOGR_AUTH": "oauth", "LOGR_WORKSPACES": "off"}, False),
    ({"LOGR_AUTH": "local", "LOGR_WORKSPACES": "on"}, True),
    ({"LOGR_WORKSPACES": " ON "}, True),
    ({"LOGR_AUTH": "oauth", "LOGR_WORKSPACES": ""}, True),
])
def test_workspaces_setting(env, on):
    assert scopes.workspaces_enabled(env) is on


def test_a_bad_workspaces_setting_is_refused():
    with pytest.raises(ValueError, match="LOGR_WORKSPACES"):
        scopes.workspaces_enabled({"LOGR_WORKSPACES": "maybe"})


# --- scope_for: THE authorization rule -------------------------------------------------------------


def test_no_workspace_is_your_own_scope(store, monkeypatch):
    assert scope_for(store.db, ALICE, None, Role.OWNER) == Scope.user(ALICE)
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    assert scope_for(store.db, ALICE, None, Role.OWNER) == Scope.user(ALICE)


@pytest.mark.parametrize("role,need,ok", [
    ("owner", Role.OWNER, True), ("owner", Role.EDITOR, True), ("owner", Role.VIEWER, True),
    ("editor", Role.OWNER, False), ("editor", Role.EDITOR, True), ("editor", Role.VIEWER, True),
    ("viewer", Role.OWNER, False), ("viewer", Role.EDITOR, False), ("viewer", Role.VIEWER, True),
])
def test_a_member_needs_the_role(store, role, need, ok):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: role} if role != "owner" else {BOB: "owner"})
    if ok:
        assert scope_for(store.db, BOB, wid, need) == Scope.workspace(wid)
    else:
        with pytest.raises(Forbidden):
            scope_for(store.db, BOB, wid, need)


def test_a_non_member_cannot_tell_a_workspace_exists(store):
    wid = workspace(store.db, "Secret", {ALICE: "owner"})
    with pytest.raises(NotFound) as theirs:
        scope_for(store.db, CAROL, wid, Role.VIEWER)
    with pytest.raises(NotFound) as nobodys:
        scope_for(store.db, CAROL, wid + 100, Role.VIEWER)
    assert str(theirs.value) == str(nobodys.value).replace(str(wid + 100), str(wid))
    assert "Secret" not in str(theirs.value)


def test_removing_a_member_cuts_access_at_once(store):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "editor"})
    assert scope_for(store.db, BOB, wid, Role.EDITOR) == Scope.workspace(wid)
    with store.db:
        store.db.execute("DELETE FROM workspace_members WHERE workspace_id=? AND user_id=?", (wid, BOB))
    with pytest.raises(NotFound):
        scope_for(store.db, BOB, wid, Role.VIEWER)


def test_with_workspaces_off_even_a_member_gets_not_found(store, monkeypatch):
    wid = workspace(store.db, "Team", {ALICE: "owner"})
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    with pytest.raises(NotFound):
        scope_for(store.db, ALICE, wid, Role.VIEWER)
    assert scopes.workspaces_of(store.db, ALICE) == []
    assert scopes.scopes_of(store.db, ALICE) == [Scope.user(ALICE)]
    assert scopes.recipients(store.db, Scope.workspace(wid)) == []


def test_api_status_codes_for_the_errors():
    # The API maps NotFound to 404 and Forbidden to 403; both are the standard
    # exception families so callers can catch them broadly.
    assert issubclass(NotFound, LookupError) and issubclass(Forbidden, PermissionError)


# --- members, memberships, recipients ------------------------------------------------------------


def test_members_and_memberships(store):
    team = workspace(store.db, "team", {BOB: "viewer", ALICE: "owner", CAROL: "editor"})
    alpha = workspace(store.db, "Alpha", {ALICE: "editor"})
    workspace(store.db, "Not mine", {CAROL: "owner"})
    assert scopes.members_of(store.db, team) == [(ALICE, Role.OWNER), (CAROL, Role.EDITOR), (BOB, Role.VIEWER)]
    assert scopes.workspaces_of(store.db, ALICE) == [Membership(alpha, "Alpha", Role.EDITOR),
                                                     Membership(team, "team", Role.OWNER)]
    assert scopes.workspaces_of(store.db, BOB)[0].scope == Scope.workspace(team)
    assert scopes.scopes_of(store.db, ALICE) == [Scope.user(ALICE), Scope.workspace(alpha), Scope.workspace(team)]
    assert scopes.recipients(store.db, Scope.user(BOB)) == [BOB]
    assert sorted(scopes.recipients(store.db, Scope.workspace(team))) == sorted([ALICE, BOB, CAROL])
    assert scopes.recipients(store.db, Scope.workspace(999)) == []


# --- tracking through a workspace scope ----------------------------------------------------------


def test_two_members_share_one_board(store):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "editor"})
    ws = Scope.workspace(wid)
    alice = Tracker(store.db, ws, actor_id=ALICE)
    bob = Tracker(store.db, ws, actor_id=BOB)
    alice.track(UID)
    alice.append_note(UID, "booked the room")
    bob.set_status(UID, Status.REGISTERED)
    bob.append_note(UID, "paid the fee\nreceipt in the drive")
    bob.add_todo(UID, "deck", due_at=NOW + timedelta(days=1))
    seen = alice.get(UID)
    assert seen is not None and seen.status is Status.REGISTERED
    assert [(n.author_id, n.text) for n in seen.note_entries] == [
        (ALICE, "booked the room"), (BOB, "paid the fee\nreceipt in the drive")]
    assert seen.notes == ("[2026-11-01 12:00 UTC] booked the room\n"
                          "[2026-11-01 12:00 UTC] paid the fee\nreceipt in the drive")
    assert [c.text for c in seen.checklist] == ["deck"]
    assert [h.new for h in alice.history(UID)] == [Status.INTERESTED, Status.REGISTERED]
    # nobody's personal board has it, and the rows say whose they are
    assert Tracker(store.db, Scope.user(ALICE)).all() == [] and Tracker(store.db, Scope.user(BOB)).all() == []
    for table in ("tracked", "tracked_status_history", "tracked_checklist", "tracked_notes"):
        assert {r[0] for r in store.db.execute(f"SELECT scope_id FROM {table}")} == {f"w:{wid}"}, table


def test_the_actor_defaults_to_the_scopes_user_and_a_workspace_needs_one(store):
    mine = Tracker(store.db, Scope.user(ALICE))
    assert mine.actor_id == ALICE and mine.scope == Scope.user(ALICE)
    mine.track(UID)
    t = mine.append_note(UID, "x")
    assert t.note_entries[0].author_id == ALICE
    wid = workspace(store.db, "Team", {ALICE: "owner"})
    reader = Tracker(store.db, Scope.workspace(wid))
    assert reader.actor_id is None
    reader.track(UID)  # tracking doesn't record who (agent (b) logs it in workspace_events)
    with pytest.raises(ValueError, match="actor"):
        reader.append_note(UID, "who wrote this?")


def test_tracker_refuses_a_bare_user_id(store):
    with pytest.raises(TypeError):
        Tracker(store.db, ALICE)  # type: ignore[arg-type]


def test_purging_clears_that_boards_notes_and_mutes_only(store):
    # Phase 9.4: untrack moves to the trash; purge (and emptying the trash) deletes
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "editor"})
    ws, mine = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE), Tracker(store.db, Scope.user(ALICE))
    for tr in (ws, mine):
        tr.track(UID)
        tr.append_note(UID, "n")
    with store.db:
        store.db.executemany("INSERT INTO tracked_mutes (user_id, scope_id, uid) VALUES (?,?,?)",
                             [(BOB, f"w:{wid}", UID), (ALICE, f"u:{ALICE}", UID)])
    assert ws.untrack(UID) and ws.purge(UID)
    rows = {t: sorted(r[0] for r in store.db.execute(f"SELECT scope_id FROM {t}"))
            for t in ("tracked", "tracked_notes", "tracked_mutes")}
    assert rows == {"tracked": [f"u:{ALICE}"], "tracked_notes": [f"u:{ALICE}"], "tracked_mutes": [f"u:{ALICE}"]}


# --- notifications and the calendar feed fan out to members ------------------------------------------


class Sink:
    def __init__(self):
        self.sent: list[tuple[str, str, object]] = []

    def factory(self, prefs, config):
        dest = prefs.get("notify_telegram_chat")
        return [FakeChannel(dest, self)] if dest else []


class FakeChannel:
    name = "telegram"

    def __init__(self, dest, sink):
        self.dest, self.sink = dest, sink

    def send(self, msg):
        if self.dest == "broken":
            raise ChannelError("nope")
        self.sink.sent.append((self.dest, msg.kind, msg))


def _reminders(sink):
    return sorted((dest, m.subject) for dest, kind, m in sink.sent if kind == "reminder")


def test_a_workspace_deadline_reminds_every_member(store):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "viewer"})
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    Tracker(store.db, Scope.user(CAROL)).track("devpost:solo")  # someone else, on her own
    for user, chat in ((ALICE, "alice-chat"), (BOB, "bob-chat"), (CAROL, "carol-chat")):
        Preferences(store.db, user).set("notify_telegram_chat", chat)
    sink = Sink()
    report = run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert _reminders(sink) == [("alice-chat", "⏰ Team Jam — submission due in 2 hours"),
                                ("bob-chat", "⏰ Team Jam — submission due in 2 hours"),
                                ("carol-chat", "⏰ Solo Jam — submission due in 2 hours 5 minutes")]
    assert report.users == 3
    sink.sent.clear()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == []  # each member's copy is marked sent for them


def test_tracking_it_twice_still_reminds_once(store):
    wid = workspace(store.db, "Team", {ALICE: "owner"})
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    Tracker(store.db, Scope.user(ALICE)).track(UID)
    Preferences(store.db, ALICE).set("notify_telegram_chat", "alice-chat")
    sink = Sink()
    preview = run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory, dry_run=True)
    assert [(u, m.subject) for u, _, m in preview.would_send] == [(ALICE, "⏰ Team Jam — submission due in 2 hours")]
    assert len(collect(store, ALICE, NOW, since=None)) == 1
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert _reminders(sink) == [("alice-chat", "⏰ Team Jam — submission due in 2 hours")]


def test_no_fan_out_when_workspaces_are_off(store, monkeypatch):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "editor"})
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    Preferences(store.db, BOB).set("notify_telegram_chat", "bob-chat")
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == []


def test_a_disabled_member_gets_nothing(store):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "editor"})
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    with store.db:
        for user in (ALICE, BOB):
            store.db.execute("INSERT INTO users (id, provider, login, name, created_at, disabled_at)"
                             " VALUES (?, 'github', ?, ?, 't', ?)", (user, user, user, "t" if user == BOB else None))
    for user in (ALICE, BOB):
        Preferences(store.db, user).set("notify_telegram_chat", user)
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert [d for d, *_ in sink.sent] == [ALICE]


def test_each_members_calendar_feed_includes_the_workspace(store):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "viewer"})
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    Tracker(store.db, Scope.user(BOB)).track(UID)  # also on his own board: one set of events
    for user in (ALICE, BOB):
        events = ics.tracked_events(store, user, NOW)
        assert [e.summary for e in events] == ["⏰ Team Jam — submission due"], user
    assert ics.tracked_events(store, CAROL, NOW) == []


# --- account deletion and workspaces --------------------------------------------------------------


def test_deleting_the_last_member_deletes_the_workspace(store):
    wid = workspace(store.db, "Solo team", {ALICE: "owner"})
    ws = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)
    ws.track(UID)
    ws.append_note(UID, "mine")
    other = workspace(store.db, "Other", {BOB: "owner"})
    Tracker(store.db, Scope.workspace(other), actor_id=BOB).track(UID)
    userdata.delete_user(store.db, ALICE)
    for table in ("workspaces", "workspace_members", "tracked", "tracked_notes"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table} WHERE "
                                + ("id=?" if table == "workspaces" else
                                   "workspace_id=?" if table == "workspace_members" else "scope_id=?"),
                                (wid if not table.startswith("tracked") else f"w:{wid}",)).fetchone()[0] == 0
    assert Tracker(store.db, Scope.workspace(other)).get(UID) is not None


def test_deleting_the_owner_hands_the_workspace_on(store):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "viewer", CAROL: "editor"})
    ws = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)
    ws.track(UID)
    ws.append_note(UID, "alice was here")
    item = ws.add_todo(UID, "deck")
    with store.db:
        store.db.execute("UPDATE tracked_checklist SET assignee_id=? WHERE id=?", (ALICE, item.id))
        store.db.execute("INSERT INTO workspace_events (workspace_id, uid, actor_id, kind, detail, at)"
                         " VALUES (?,?,?,?,?,?)", (wid, UID, ALICE, "note", None, "t"))
    userdata.delete_user(store.db, ALICE)
    assert scopes.members_of(store.db, wid) == [(CAROL, Role.OWNER), (BOB, Role.VIEWER)]
    t = Tracker(store.db, Scope.workspace(wid)).get(UID)
    assert t is not None and [(n.author_id, n.text) for n in t.note_entries] == [("(deleted)", "alice was here")]
    assert [tuple(r) for r in store.db.execute("SELECT assignee_id FROM tracked_checklist")] == [(None,)]
    # Phase 9.2: the board logs its own changes too (tracked, note), all by her: every row is scrubbed
    assert {tuple(r) for r in store.db.execute("SELECT actor_id FROM workspace_events")} == {("(deleted)",)}
    assert [tuple(r) for r in store.db.execute("SELECT created_by FROM workspaces")] == [("(deleted)",)]

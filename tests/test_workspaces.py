"""Phase 9.2: shared workspaces in the domain layer (``logr.workspaces``,
docs/PLAN.md §4): creating them, members and roles, invites, moving a
hackathon in, the activity log, to-do assignees and reminders, and listings
added by hand that a workspace tracks.

Every action goes through ``scopes.scope_for``: a non-member gets ``NotFound``
(the API's 404), a member whose role is too low ``Forbidden`` (403)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from logr import accounts, limits, scopes, tracking, userdata, workspaces
from logr.models import Hackathon, Source, owner_key
from logr.notify import NotifierConfig, collect, run_pass
from logr.scopes import Forbidden, NotFound, Role, Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Status, Tracker
from logr.workspaces import Conflict, InvalidInvite, NoSuchMember

ALICE, BOB, CAROL, DAVE = "github:1", "github:2", "github:3", "google:4"
T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)
NOW = datetime(2026, 11, 25, 6, tzinfo=UTC)
DEADLINE = NOW + timedelta(hours=2)
UID = "devpost:team"


@pytest.fixture(autouse=True)
def _workspaces_on(monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def clock(monkeypatch):
    c = Clock(T0)
    monkeypatch.setattr(tracking, "utcnow", c)
    monkeypatch.setattr(workspaces, "utcnow", c)
    return c


@pytest.fixture
def store(tmp_path, clock):
    s = Store(tmp_path / "s.db")
    s.upsert_many([
        Hackathon(source=Source.DEVPOST, source_id="team", title="Team Jam", url="https://team.example",
                  submission_deadline=DEADLINE),
        Hackathon(source=Source.DEVPOST, source_id="solo", title="Solo Jam", url="https://solo.example",
                  submission_deadline=DEADLINE + timedelta(days=3)),
    ])
    with s.db:
        for uid, provider, login, name in [(ALICE, "github", "alice", "Alice A"), (BOB, "github", "bob", "Bob B"),
                                           (CAROL, "github", "carol", "Carol C"),
                                           (DAVE, "google", "dave@example.com", "dave@example.com")]:
            s.db.execute("INSERT INTO users (id, provider, login, name, avatar_url, created_at) VALUES (?,?,?,?,?,?)",
                         (uid, provider, login, name, f"https://avatars.example/{login}", "2026-01-01T00:00:00Z"))
    yield s
    s.close()


def team(db: sqlite3.Connection, **members: str) -> int:
    """Alice's workspace "Team", with these others joined through invites (role by user)."""
    ws = workspaces.create(db, ALICE, "Team")
    for user, role in members.items():
        _, token = workspaces.create_invite(db, ALICE, ws.id, role=Role(role))
        workspaces.accept(db, {"bob": BOB, "carol": CAROL, "dave": DAVE}[user], token)
    return ws.id


# --- creating, listing, renaming, deleting -----------------------------------------------------


def test_create_makes_you_its_owner_and_it_is_listed_as_yours(store):
    ws = workspaces.create(store.db, ALICE, "  Night Owls  ")
    assert (ws.name, ws.role, ws.members) == ("Night Owls", Role.OWNER, 1)
    assert scopes.members_of(store.db, ws.id) == [(ALICE, Role.OWNER)]
    assert [(w.id, w.name, w.role) for w in workspaces.mine(store.db, ALICE)] == [(ws.id, "Night Owls", Role.OWNER)]
    assert workspaces.mine(store.db, BOB) == []


@pytest.mark.parametrize("name", ["", "   ", "x" * (limits.WORKSPACE_NAME_CHARS + 1), "two\nlines"])
def test_a_bad_name_is_refused(store, name):
    with pytest.raises(ValueError):
        workspaces.create(store.db, ALICE, name)


def test_creating_needs_workspaces_on(store, monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    with pytest.raises(NotFound):
        workspaces.create(store.db, ALICE, "Team")
    assert store.db.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 0


def test_at_most_ten_workspaces_per_user_by_default(store, monkeypatch):
    for i in range(limits.workspaces_per_user()):
        workspaces.create(store.db, ALICE, f"W{i}")
    assert limits.workspaces_per_user() == 10
    with pytest.raises(limits.LimitReached, match="10 workspaces"):
        workspaces.create(store.db, ALICE, "one too many")
    monkeypatch.setenv("LOGR_WORKSPACES_PER_USER", "11")  # configurable
    workspaces.create(store.db, ALICE, "now it fits")


@pytest.mark.parametrize("value", ["0", "-1", "lots", "2.5"])
def test_a_bad_limit_setting_is_refused(monkeypatch, value):
    monkeypatch.setenv("LOGR_WORKSPACE_MEMBERS", value)
    with pytest.raises(ValueError, match="LOGR_WORKSPACE_MEMBERS"):
        limits.workspace_members()


def test_only_the_owner_renames_or_deletes(store):
    wid = team(store.db, bob="editor", carol="viewer")
    for user in (BOB, CAROL):
        with pytest.raises(Forbidden):
            workspaces.rename(store.db, user, wid, "Mine now")
        with pytest.raises(Forbidden):
            workspaces.delete(store.db, user, wid)
    with pytest.raises(NotFound):
        workspaces.rename(store.db, DAVE, wid, "Not a member")
    assert workspaces.rename(store.db, ALICE, wid, "Renamed").name == "Renamed"
    assert workspaces.get(store.db, BOB, wid).name == "Renamed"


def test_deleting_removes_everything_in_it(store):
    wid = team(store.db, bob="editor")
    tr = Tracker(store.db, Scope.workspace(wid), actor_id=BOB)
    tr.track(UID)
    tr.append_note(UID, "n")
    tr.add_todo(UID, "deck")
    workspaces.create_invite(store.db, ALICE, wid)
    Tracker(store.db, Scope.user(BOB)).track(UID)  # his own board keeps it
    workspaces.delete(store.db, ALICE, wid)
    for table, col, key in [("workspaces", "id", wid), ("workspace_members", "workspace_id", wid),
                            ("workspace_invites", "workspace_id", wid), ("workspace_events", "workspace_id", wid),
                            ("tracked", "scope_id", f"w:{wid}"), ("tracked_notes", "scope_id", f"w:{wid}"),
                            ("tracked_checklist", "scope_id", f"w:{wid}")]:
        assert store.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (key,)).fetchone()[0] == 0, table
    assert Tracker(store.db, Scope.user(BOB)).get(UID) is not None
    with pytest.raises(NotFound):
        workspaces.get(store.db, BOB, wid)


# --- members and roles ----------------------------------------------------------------------------


def test_members_show_a_public_profile_and_never_an_email_address(store):
    wid = team(store.db, bob="editor", carol="viewer", dave="viewer")
    got = workspaces.members(store.db, CAROL, wid)  # a viewer may see who's in it
    assert [(m.user_id, m.role) for m in got] == [(ALICE, Role.OWNER), (BOB, Role.EDITOR), (CAROL, Role.VIEWER),
                                                   (DAVE, Role.VIEWER)]
    alice = got[0]
    assert (alice.login, alice.name, alice.avatar_url) == ("alice", "Alice A", "https://avatars.example/alice")
    dave = got[3]  # a Google account: its login (and here its name) is an email address
    assert dave.login is None and dave.name is None and dave.avatar_url == "https://avatars.example/dave@example.com"
    assert "@example.com" not in repr([(m.login, m.name) for m in got])
    with pytest.raises(NotFound):
        workspaces.members(store.db, "github:99", wid)


def test_the_owner_changes_roles_but_not_to_owner(store):
    wid = team(store.db, bob="viewer")
    assert workspaces.set_role(store.db, ALICE, wid, BOB, Role.EDITOR).role is Role.EDITOR
    assert scopes.role_of(store.db, BOB, wid) is Role.EDITOR
    with pytest.raises(ValueError, match="transfer"):
        workspaces.set_role(store.db, ALICE, wid, BOB, Role.OWNER)
    with pytest.raises(Conflict, match="transfer"):
        workspaces.set_role(store.db, ALICE, wid, ALICE, Role.EDITOR)  # would leave it without an owner
    with pytest.raises(Forbidden):
        workspaces.set_role(store.db, BOB, wid, BOB, Role.EDITOR)
    with pytest.raises(NoSuchMember):
        workspaces.set_role(store.db, ALICE, wid, CAROL, Role.VIEWER)


def test_removing_a_member_cuts_access_at_once_and_unassigns_their_todos(store):
    wid = team(store.db, bob="editor", carol="editor")
    tr = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)
    tr.track(UID)
    item = tr.add_todo(UID, "deck", assignee_id=BOB)
    with pytest.raises(Forbidden):
        workspaces.remove_member(store.db, CAROL, wid, BOB)  # editors can't
    workspaces.remove_member(store.db, ALICE, wid, BOB)
    with pytest.raises(NotFound):
        scopes.scope_for(store.db, BOB, wid, Role.VIEWER)
    assert [i.assignee_id for i in tr.get(UID).checklist if i.id == item.id] == [None]  # type: ignore[union-attr]
    assert workspaces.activity(store.db, ALICE, wid)[0].kind == "removed"
    with pytest.raises(NoSuchMember):
        workspaces.remove_member(store.db, ALICE, wid, BOB)
    with pytest.raises(Conflict, match="leave"):
        workspaces.remove_member(store.db, ALICE, wid, ALICE)


def test_leaving_and_an_owner_cannot_leave_without_handing_over(store):
    wid = team(store.db, carol="viewer")
    workspaces.leave(store.db, CAROL, wid)  # even a viewer may leave
    assert scopes.role_of(store.db, CAROL, wid) is None
    with pytest.raises(Conflict, match="owner"):
        workspaces.leave(store.db, ALICE, wid)
    assert scopes.role_of(store.db, ALICE, wid) is Role.OWNER
    with pytest.raises(NotFound):
        workspaces.leave(store.db, CAROL, wid)


def test_transferring_ownership(store):
    wid = team(store.db, bob="viewer", carol="editor")
    with pytest.raises(Forbidden):
        workspaces.transfer(store.db, CAROL, wid, CAROL)
    with pytest.raises(NoSuchMember):
        workspaces.transfer(store.db, ALICE, wid, DAVE)
    workspaces.transfer(store.db, ALICE, wid, BOB)
    assert scopes.members_of(store.db, wid) == [(BOB, Role.OWNER), (ALICE, Role.EDITOR), (CAROL, Role.EDITOR)]
    workspaces.leave(store.db, ALICE, wid)  # no longer the owner: she may go
    assert [m.user_id for m in workspaces.members(store.db, BOB, wid)] == [BOB, CAROL]


# --- invites ------------------------------------------------------------------------------------------


def test_an_invite_link_is_stored_hashed_and_shown_once(store):
    wid = workspaces.create(store.db, ALICE, "Team").id
    inv, token = workspaces.create_invite(store.db, ALICE, wid, role=Role.VIEWER)
    assert len(token) >= 40 and inv.role is Role.VIEWER and inv.max_uses == 1 and inv.status(T0) == "open"
    assert inv.expires_at == T0 + timedelta(days=7)
    (stored,) = store.db.execute("SELECT token_hash FROM workspace_invites").fetchall()
    assert stored[0] == accounts.token_hash(token) and token not in repr(workspaces.invites(store.db, ALICE, wid))


def test_only_the_owner_invites(store):
    wid = team(store.db, bob="editor")
    with pytest.raises(Forbidden):
        workspaces.create_invite(store.db, BOB, wid)
    with pytest.raises(Forbidden):
        workspaces.invites(store.db, BOB, wid)
    with pytest.raises(NotFound):
        workspaces.create_invite(store.db, CAROL, wid)
    with pytest.raises(ValueError):
        workspaces.create_invite(store.db, ALICE, wid, role=Role.OWNER)


def test_accepting_joins_with_the_invites_role_and_logs_it(store, clock):
    wid = workspaces.create(store.db, ALICE, "Team").id
    _, token = workspaces.create_invite(store.db, ALICE, wid, role=Role.VIEWER)
    assert workspaces.preview(store.db, BOB, token).workspace_name == "Team"
    ws = workspaces.accept(store.db, BOB, token)
    assert (ws.id, ws.role) == (wid, Role.VIEWER)
    assert scopes.role_of(store.db, BOB, wid) is Role.VIEWER
    (ev,) = [e for e in workspaces.activity(store.db, ALICE, wid) if e.kind == "joined"]
    assert ev.actor_id == BOB and ev.at == T0


def test_a_single_use_link_works_once_and_a_multi_use_one_until_it_expires(store, clock):
    wid = workspaces.create(store.db, ALICE, "Team").id
    _, once = workspaces.create_invite(store.db, ALICE, wid, max_uses=1)
    _, many = workspaces.create_invite(store.db, ALICE, wid, max_uses=None)
    workspaces.accept(store.db, BOB, once)
    with pytest.raises(InvalidInvite):
        workspaces.accept(store.db, CAROL, once)
    workspaces.accept(store.db, CAROL, many)
    workspaces.accept(store.db, CAROL, many)  # already a member: nothing changes, no use counted
    assert [i.uses for i in workspaces.invites(store.db, ALICE, wid)] == [1, 1]
    clock.at = T0 + timedelta(days=7)
    with pytest.raises(InvalidInvite):
        workspaces.accept(store.db, DAVE, many)
    assert scopes.role_of(store.db, DAVE, wid) is None


def test_a_revoked_invite_no_longer_works(store):
    wid = workspaces.create(store.db, ALICE, "Team").id
    inv, token = workspaces.create_invite(store.db, ALICE, wid, max_uses=None)
    workspaces.revoke_invite(store.db, ALICE, wid, inv.id)
    with pytest.raises(InvalidInvite):
        workspaces.preview(store.db, BOB, token)
    with pytest.raises(InvalidInvite):
        workspaces.accept(store.db, BOB, token)
    assert workspaces.invites(store.db, ALICE, wid)[0].status(T0) == "revoked"
    other = workspaces.create(store.db, BOB, "Bob's").id
    with pytest.raises(LookupError):
        workspaces.revoke_invite(store.db, BOB, other, inv.id)  # not an invite of his workspace


@pytest.mark.parametrize("token", ["", "nope", "x" * 300])
def test_an_unknown_token_is_invalid(store, token):
    with pytest.raises(InvalidInvite):
        workspaces.accept(store.db, BOB, token)


def test_an_invite_stops_working_when_workspaces_are_off(store, monkeypatch):
    wid = workspaces.create(store.db, ALICE, "Team").id
    _, token = workspaces.create_invite(store.db, ALICE, wid)
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    with pytest.raises(InvalidInvite):
        workspaces.accept(store.db, BOB, token)


def test_a_full_workspace_and_a_user_in_too_many_refuse_to_join(store, monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACE_MEMBERS", "2")
    wid = workspaces.create(store.db, ALICE, "Team").id
    _, token = workspaces.create_invite(store.db, ALICE, wid, max_uses=None)
    workspaces.accept(store.db, BOB, token)
    with pytest.raises(limits.LimitReached, match="2 members"):
        workspaces.accept(store.db, CAROL, token)
    monkeypatch.setenv("LOGR_WORKSPACE_MEMBERS", "20")
    monkeypatch.setenv("LOGR_WORKSPACES_PER_USER", "1")
    workspaces.create(store.db, CAROL, "Carol's own")
    with pytest.raises(limits.LimitReached, match="1 workspaces"):
        workspaces.accept(store.db, CAROL, token)
    assert scopes.role_of(store.db, CAROL, wid) is None


def test_an_email_invite_keeps_the_address_until_it_is_used_or_revoked(store):
    wid = workspaces.create(store.db, ALICE, "Team").id
    inv, token = workspaces.create_invite(store.db, ALICE, wid, email="Bob@Example.com")
    assert inv.email == "bob@example.com"
    workspaces.accept(store.db, BOB, token)
    assert [i.email for i in workspaces.invites(store.db, ALICE, wid)] == [None]
    other, _ = workspaces.create_invite(store.db, ALICE, wid, email="carol@example.com")
    workspaces.revoke_invite(store.db, ALICE, wid, other.id)
    assert store.db.execute("SELECT COUNT(*) FROM workspace_invites WHERE email IS NOT NULL").fetchone()[0] == 0
    with pytest.raises(ValueError, match="email"):
        workspaces.create_invite(store.db, ALICE, wid, email="not an address")


def test_logr_prune_forgets_the_address_of_an_expired_email_invite(store, clock):
    from logr import retention
    wid = workspaces.create(store.db, ALICE, "Team").id
    workspaces.create_invite(store.db, ALICE, wid, email="bob@example.com")
    clock.at = T0 + timedelta(days=2)
    workspaces.create_invite(store.db, ALICE, wid, email="carol@example.com")
    at = T0 + workspaces.INVITE_TTL + timedelta(hours=1)  # the first has expired, the second hasn't
    assert retention.prune(store.db, at, dry_run=True).invite_emails == 1
    assert len(store.db.execute("SELECT 1 FROM workspace_invites WHERE email IS NOT NULL").fetchall()) == 2
    p = retention.prune(store.db, at)
    assert p.invite_emails == 1 and p.total >= 1
    assert [i.email for i in workspaces.invites(store.db, ALICE, wid)] == ["carol@example.com", None]
    assert retention.prune(store.db, at).invite_emails == 0


# --- moving a personal hackathon into a workspace ---------------------------------------------------


def _personal(store: Store, user: str = ALICE) -> Tracker:
    mine = Tracker(store.db, Scope.user(user))
    mine.track(UID)
    mine.set_status(UID, Status.REGISTERED, "paid")
    mine.append_note(UID, "first note\nsecond line")
    mine.add_member(UID, "Asha")
    mine.add_todo(UID, "deck", due_at=NOW + timedelta(hours=1))
    mine.set_repo(UID, "https://github.com/alice/x")
    return mine


def test_moving_takes_status_history_team_todos_and_notes_along(store):
    wid = team(store.db, bob="editor")
    mine = _personal(store)
    before = mine.get(UID)
    history = mine.history(UID)
    moved = workspaces.move(store.db, ALICE, UID, wid)
    assert mine.get(UID) is None
    for table in ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist", "tracked_notes"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table} WHERE scope_id=?", (f"u:{ALICE}",)).fetchone()[0] == 0
    seen = Tracker(store.db, Scope.workspace(wid)).get(UID)  # Bob's view of the board
    assert seen is not None and before is not None and moved.uid == UID
    assert (seen.status, seen.team, seen.repo_url) == (Status.REGISTERED, ["Asha"], "https://github.com/alice/x")
    assert [(i.id, i.text) for i in seen.checklist] == [(i.id, i.text) for i in before.checklist]
    assert [(n.id, n.text, n.author_id) for n in seen.note_entries] == [
        (n.id, n.text, n.author_id) for n in before.note_entries]
    assert Tracker(store.db, Scope.workspace(wid)).history(UID) == history
    assert [e.kind for e in workspaces.activity(store.db, BOB, wid, uid=UID)] == ["moved_in"]


def test_moving_takes_your_mute_along(store):
    wid = team(store.db)
    _personal(store)
    with store.db:
        store.db.execute("INSERT INTO tracked_mutes (user_id, scope_id, uid) VALUES (?,?,?)",
                         (ALICE, f"u:{ALICE}", UID))
    workspaces.move(store.db, ALICE, UID, wid)
    rows = [tuple(r) for r in store.db.execute("SELECT user_id, scope_id, uid FROM tracked_mutes")]
    assert rows == [(ALICE, f"w:{wid}", UID)]


def test_moving_refuses_when_the_workspace_already_tracks_it(store):
    wid = team(store.db, bob="editor")
    Tracker(store.db, Scope.workspace(wid), actor_id=BOB).track(UID)
    _personal(store)
    with pytest.raises(Conflict, match="already"):
        workspaces.move(store.db, ALICE, UID, wid)
    assert Tracker(store.db, Scope.user(ALICE)).get(UID) is not None  # nothing moved
    assert Tracker(store.db, Scope.workspace(wid)).get(UID).checklist == []  # type: ignore[union-attr]


def test_moving_needs_an_editor_and_something_to_move(store):
    wid = team(store.db, bob="viewer")
    _personal(store, BOB)
    with pytest.raises(Forbidden):
        workspaces.move(store.db, BOB, UID, wid)
    with pytest.raises(NotFound):
        workspaces.move(store.db, CAROL, UID, wid)
    with pytest.raises(KeyError):
        workspaces.move(store.db, ALICE, UID, wid)  # Alice doesn't track it herself
    assert Tracker(store.db, Scope.user(BOB)).get(UID) is not None


def test_moving_is_one_transaction(store, monkeypatch):
    wid = team(store.db)
    _personal(store)
    real = workspaces._log_event

    def boom(*a, **kw):
        real(*a, **kw)
        raise RuntimeError("disk full")

    monkeypatch.setattr(workspaces, "_log_event", boom)
    with pytest.raises(RuntimeError):
        workspaces.move(store.db, ALICE, UID, wid)
    assert Tracker(store.db, Scope.user(ALICE)).get(UID) is not None
    assert Tracker(store.db, Scope.workspace(wid)).get(UID) is None
    assert store.db.execute("SELECT COUNT(*) FROM tracked_notes WHERE scope_id=?", (f"w:{wid}",)).fetchone()[0] == 0


# --- the activity log ---------------------------------------------------------------------------------


def test_the_activity_log_records_who_did_what(store, clock):
    wid = team(store.db, bob="editor", carol="viewer")
    bob = Tracker(store.db, Scope.workspace(wid), actor_id=BOB)
    bob.track(UID)
    clock.at = T0 + timedelta(minutes=1)
    bob.set_status(UID, Status.SUBMITTED)
    item = bob.add_todo(UID, "record the demo")
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).append_note(UID, "great work")
    bob.set_todo_done(UID, item.id)
    bob.set_todo_done(UID, item.id, False)  # reopening isn't news
    workspaces.leave(store.db, CAROL, wid)
    got = [(e.kind, e.actor_id, e.uid, e.detail) for e in workspaces.activity(store.db, ALICE, wid)]
    assert got == [  # newest first
        ("left", CAROL, None, None),
        ("todo_done", BOB, UID, "record the demo"),
        ("note", ALICE, UID, None),
        ("status", BOB, UID, "interested>submitted"),
        ("tracked", BOB, UID, None),
        ("joined", CAROL, None, None),
        ("joined", BOB, None, None),
    ]
    assert [e.kind for e in workspaces.activity(store.db, BOB, wid, uid=UID)] == [
        "todo_done", "note", "status", "tracked"]
    with pytest.raises(NotFound):
        workspaces.activity(store.db, CAROL, wid)  # she left


def test_a_personal_board_logs_nothing(store):
    mine = Tracker(store.db, Scope.user(ALICE))
    mine.track(UID)
    mine.set_status(UID, Status.WON)
    mine.append_note(UID, "x")
    assert store.db.execute("SELECT COUNT(*) FROM workspace_events").fetchone()[0] == 0


def test_activity_since_is_what_a_digest_needs(store, clock):
    wid = team(store.db, bob="editor")
    other = workspaces.create(store.db, CAROL, "Not Alice's").id
    Tracker(store.db, Scope.workspace(other), actor_id=CAROL).track(UID)
    clock.at = T0 + timedelta(hours=1)
    Tracker(store.db, Scope.workspace(wid), actor_id=BOB).track(UID)
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).set_status(UID, Status.REGISTERED)
    got = workspaces.activity_since(store.db, ALICE, T0 + timedelta(minutes=30))
    # in her workspaces, after `since`, not her own doings, oldest first
    assert [(e.workspace_id, e.kind, e.actor_id) for e in got] == [(wid, "tracked", BOB)]


# --- to-dos: assignee and reminders ------------------------------------------------------------------


def test_a_todo_can_be_assigned_to_a_member_only(store):
    wid = team(store.db, bob="editor")
    tr = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)
    tr.track(UID)
    item = tr.add_todo(UID, "deck", assignee_id=BOB)
    assert item.assignee_id == BOB and tr.get(UID).checklist[0].assignee_id == BOB  # type: ignore[union-attr]
    with pytest.raises(ValueError, match="member"):
        tr.add_todo(UID, "x", assignee_id=CAROL)
    t = tr.set_todo_assignee(UID, item.id, None)
    assert t.checklist[0].assignee_id is None
    with pytest.raises(ValueError, match="member"):
        tr.set_todo_assignee(UID, item.id, CAROL)
    with pytest.raises(KeyError):
        tr.set_todo_assignee(UID, item.id + 99, BOB)
    mine = Tracker(store.db, Scope.user(ALICE))
    mine.track(UID)
    with pytest.raises(ValueError, match="workspace"):
        mine.add_todo(UID, "y", assignee_id=BOB)  # your own board has nobody else
    assert mine.add_todo(UID, "z", assignee_id=ALICE).assignee_id is None  # yourself: just yours


class Sink:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def factory(self, prefs, config):
        dest = prefs.get("notify_telegram_chat")
        return [_Chan(dest, self)] if dest else []


class _Chan:
    name = "telegram"

    def __init__(self, dest, sink) -> None:
        self.dest, self.sink = dest, sink

    def send(self, msg) -> None:
        self.sink.sent.append((self.dest, msg.subject))


def test_both_get_the_deadline_only_the_assignee_gets_the_todo_reminder(store):
    wid = team(store.db, bob="editor")
    tr = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)
    tr.track(UID)
    tr.add_todo(UID, "bob's slides", due_at=NOW + timedelta(hours=1), assignee_id=BOB)
    tr.add_todo(UID, "anyone: book a room", due_at=NOW + timedelta(hours=1))
    for user, chat in ((ALICE, "alice"), (BOB, "bob")):
        Preferences(store.db, user).set("notify_telegram_chat", chat)
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    got = sorted(sink.sent)
    assert got == sorted([
        ("alice", "⏰ Team Jam — submission due in 2 hours"),
        ("bob", "⏰ Team Jam — submission due in 2 hours"),
        ("alice", "⏰ Team Jam — to-do due in 1 hour: anyone: book a room"),
        ("bob", "⏰ Team Jam — to-do due in 1 hour: anyone: book a room"),
        ("bob", "⏰ Team Jam — to-do due in 1 hour: bob's slides"),
    ]), got
    assert not any("bob's slides" in m.subject for m in collect(store, ALICE, NOW, since=None))


# --- a listing added by hand, tracked by a workspace -------------------------------------------------


def _alices_own(store: Store) -> str:
    h = Hackathon(source=Source.MANUAL, source_id="garage1", title="Garage Hack", url="https://garage.example",
                  owner=owner_key(ALICE), submission_deadline=DEADLINE)
    store.upsert_many([h])
    return h.uid


def test_a_listing_added_by_hand_is_seen_by_the_workspace_that_tracks_it_and_nobody_else(store):
    wid = team(store.db, bob="viewer")
    uid = _alices_own(store)
    assert store.get_for(uid, BOB) is None  # not before the workspace tracks it
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(uid)
    assert store.get_for(uid, BOB) is not None and store.get_for(uid, ALICE) is not None
    assert store.get_for(uid, CAROL) is None and store.get_for(uid, None) is None
    assert [h.uid for h in store.shared_listings(BOB)] == [uid] and store.shared_listings(CAROL) == []
    # Phase 9 review: on the workspace's board it is the workspace's (logr.manual), so Alice sees it as a member
    assert store.get(uid).owner == Scope.workspace(wid).key and [h.uid for h in store.shared_listings(ALICE)] == [uid]
    # Carol (in a workspace of her own) tracking it on her own board doesn't make it hers to see
    workspaces.create(store.db, CAROL, "Carol's")
    Tracker(store.db, Scope.user(CAROL)).track(uid)
    assert store.get_for(uid, CAROL) is None
    workspaces.remove_member(store.db, ALICE, wid, BOB)
    assert store.get_for(uid, BOB) is None  # gone with the membership


def test_a_shared_listing_is_hidden_when_workspaces_are_off(store, monkeypatch):
    wid = team(store.db, bob="viewer")
    uid = _alices_own(store)
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(uid)
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    assert store.get_for(uid, BOB) is None and store.shared_listings(BOB) == []


def test_members_get_reminders_for_a_shared_listing_added_by_hand(store):
    wid = team(store.db, bob="viewer")
    uid = _alices_own(store)
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(uid)
    Preferences(store.db, BOB).set("notify_telegram_chat", "bob")
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == [("bob", "⏰ Garage Hack — submission due in 2 hours")]


# --- account deletion ----------------------------------------------------------------------------------


def test_deleting_an_account_scrubs_it_from_the_activity_log(store):
    wid = team(store.db, bob="editor")
    workspaces.remove_member(store.db, ALICE, wid, BOB)
    userdata.delete_user(store.db, BOB)
    rows = store.db.execute("SELECT kind, actor_id, detail FROM workspace_events ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("joined", "(deleted)", None), ("removed", ALICE, "(deleted)")]
    assert BOB not in repr(store.db.execute("SELECT * FROM workspace_events").fetchall())


def test_an_export_lists_your_memberships_for_you_to_read(store):
    wid = team(store.db, bob="viewer")
    out = userdata.export_user(store.db, BOB)
    assert out["workspaces"] == [{"name": "Team", "role": "viewer", "joined_at": "2026-11-01T12:00:00Z",
                                  "muted": []}]
    assert wid  # and importing ignores it: memberships come from invites
    assert userdata.import_user(store.db, out, "github:77")["tracked"] == 0


# --- the calendar feed ---------------------------------------------------------------------------------


def test_the_calendar_feed_includes_your_workspaces_unless_you_turn_that_off(store):
    from logr import ics
    from logr.searches import PREF_KEYS
    wid = team(store.db, bob="viewer")
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    Tracker(store.db, Scope.user(BOB)).track("devpost:solo")
    assert {e.uid.split("/")[0] for e in ics.tracked_events(store, BOB, NOW)} == {UID, "devpost:solo"}
    assert "feed_workspaces" in PREF_KEYS
    assert workspaces.validate_feed_pref(" No ") == "no" and workspaces.validate_feed_pref("yes") == "yes"
    with pytest.raises(ValueError, match="yes or no"):
        workspaces.validate_feed_pref("sometimes")
    Preferences(store.db, BOB).set("feed_workspaces", "no")
    assert {e.uid.split("/")[0] for e in ics.tracked_events(store, BOB, NOW)} == {"devpost:solo"}
    assert {e.uid.split("/")[0] for e in ics.tracked_events(store, ALICE, NOW)} == {UID}  # hers is her own setting


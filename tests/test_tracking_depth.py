"""Phase 9.4: tracking depth (docs/PLAN.md "Phase 9", 9.4) and the portfolio (9.5).

The domain rules, for any scope (a personal board and a workspace):
- the new statuses (applied, waitlisted, accepted, rejected): where they sit,
  which are terminal, what each still has to act on;
- submission links (https only) and the outcome (placement, prize, payout, results date);
- housekeeping: archive (by hand and "every finished one"), untrack into a
  30-day trash with undo, trashed and archived rows left out where they should be;
- notes and to-dos editable (a workspace note only by its author or an owner);
- the 30-day payout reminder and the "results are out" alert, each once;
- the portfolio (finished hackathons, Markdown safe for a README, JSON).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from logr import ics, notify, portfolio, retention, tracking
from logr import store as store_mod
from logr.models import Deadline, Hackathon, Round, Source
from logr.notify import ChannelError, NotifierConfig, collect, run_pass
from logr.scopes import Forbidden, Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import ATTENDING, PIPELINE, TERMINAL, Status, Tracked, Tracker, finished, upcoming

ALICE, BOB, CAROL = "github:1", "github:2", "github:3"
T_TRACK = datetime(2026, 11, 1, 12, tzinfo=UTC)
NOW = datetime(2026, 11, 25, 6, tzinfo=UTC)
UID = "devpost:team"
PAST = "devpost:past"  # ended a month ago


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
    c = Clock(T_TRACK)
    monkeypatch.setattr(tracking, "utcnow", c)
    return c


@pytest.fixture
def store(tmp_path, clock):
    s = Store(tmp_path / "d.db")
    s.upsert_many([
        Hackathon(source=Source.DEVPOST, source_id="team", title="Team Jam", url="https://team.example",
                  registration_closes_at=NOW + timedelta(days=2), submission_deadline=NOW + timedelta(hours=2),
                  starts_at=NOW + timedelta(days=3), ends_at=NOW + timedelta(days=4), winners_announced=False),
        Hackathon(source=Source.DEVPOST, source_id="past", title="Past | *Jam* <b>", url="https://past.example/a b",
                  submission_deadline=NOW - timedelta(days=40), starts_at=NOW - timedelta(days=42),
                  ends_at=NOW - timedelta(days=30), organizer="Org [x](javascript:alert(1))"),
    ])
    yield s
    s.close()


def workspace(db: sqlite3.Connection, name: str, members: dict[str, str]) -> int:
    with db:
        wid = db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES (?,?,?)",
                         (name, next(iter(members)), "2026-11-01T00:00:00Z")).lastrowid
        for i, (user, role) in enumerate(members.items()):
            db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (?,?,?,?)",
                       (wid, user, role, f"2026-11-0{i + 1}T00:00:00Z"))
    assert wid is not None
    return wid


@pytest.fixture(params=["personal", "workspace"])
def board(request, store) -> Tracker:
    """The same rules on a personal board and on a workspace's."""
    if request.param == "personal":
        return Tracker(store.db, Scope.user(ALICE))
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "editor", CAROL: "viewer"})
    return Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)


# --- statuses ------------------------------------------------------------------------------------


def test_new_statuses_sit_in_the_flow_and_rejected_is_terminal():
    assert [s.value for s in PIPELINE] == [
        "interested", "applied", "waitlisted", "accepted", "registered", "team_formed", "submitted",
        "shortlisted", "won", "lost", "rejected", "withdrawn"]
    assert TERMINAL == {Status.WON, Status.LOST, Status.REJECTED, Status.WITHDRAWN}
    assert Status.ACCEPTED in ATTENDING and Status.APPLIED not in ATTENDING
    assert Status.WAITLISTED not in TERMINAL and Status.ACCEPTED not in TERMINAL


def _t(status: Status) -> Tracked:
    return Tracked(uid=UID, status=status, added_at=T_TRACK, updated_at=T_TRACK)


def test_what_each_new_status_still_has_to_act_on():
    h = Hackathon(source=Source.DEVPOST, source_id="team", title="T", url="https://t.example",
                  registration_closes_at=NOW + timedelta(days=2), submission_deadline=NOW + timedelta(days=9),
                  starts_at=NOW + timedelta(days=5))
    labels = {s: [d.label for d in upcoming(h, _t(s), NOW)] for s in Status}
    # applied or on the waitlist: you've applied, so no registration cutoff; not going yet
    assert labels[Status.APPLIED] == labels[Status.WAITLISTED] == ["submission due"]
    # accepted: you're going, like registered
    assert labels[Status.ACCEPTED] == labels[Status.REGISTERED] == ["event starts", "submission due"]
    assert labels[Status.REJECTED] == []  # terminal: nothing, not even to-dos
    assert labels[Status.INTERESTED] == ["registration closes", "submission due"]


def test_new_statuses_are_set_and_recorded(board):
    board.track(UID, Status.APPLIED)
    board.set_status(UID, Status.WAITLISTED, "on the list")
    board.set_status(UID, Status.ACCEPTED)
    t = board.set_status(UID, Status.REJECTED)
    assert t.status is Status.REJECTED and not t.is_active
    assert [(c.old, c.new) for c in board.history(UID)] == [
        (None, Status.APPLIED), (Status.APPLIED, Status.WAITLISTED), (Status.WAITLISTED, Status.ACCEPTED),
        (Status.ACCEPTED, Status.REJECTED)]


# --- submission links and outcome -------------------------------------------------------------------


def test_links_and_outcome_are_kept(board, clock):
    board.track(UID)
    clock.at = T_TRACK + timedelta(hours=1)
    t = board.update(UID, {"demo_url": " https://demo.example/x ", "deck_url": "https://deck.example/d",
                           "submission_url": "https://devpost.com/software/x"})
    assert (t.demo_url, t.deck_url, t.submission_url) == (
        "https://demo.example/x", "https://deck.example/d", "https://devpost.com/software/x")
    assert t.updated_at == clock.at
    results = datetime(2026, 11, 20, 18, tzinfo=UTC)
    t = board.update(UID, {"placement": "  2nd   place\n", "prize_won": "$500", "payout_status": "pending",
                           "results_at": results})
    assert (t.placement, t.prize_won, t.payout_status, t.results_at) == ("2nd place", "$500", "pending", results)
    t = board.update(UID, {"deck_url": None, "payout_status": "paid", "placement": "  "})
    assert t.deck_url is None and t.payout_status == "paid" and t.placement is None
    assert board.get(UID) == t


@pytest.mark.parametrize("field,value", [
    ("demo_url", "http://demo.example/x"),  # https only
    ("demo_url", "javascript:alert(1)"),
    ("deck_url", "https://" + "a" * 600 + ".example"),  # length cap
    ("submission_url", "https://user:pw@x.example/"),
    ("placement", "x" * 201),
    ("prize_won", "y" * 201),
    ("payout_status", "sent"),
    ("results_at", datetime(2026, 11, 20)),  # naive
    ("status", "won"),  # not a field update() sets
])
def test_bad_links_and_outcomes_are_refused(board, field, value):
    board.track(UID)
    with pytest.raises(ValueError):
        board.update(UID, {field: value})
    assert board.get(UID).demo_url is None


# --- archive ---------------------------------------------------------------------------------


def _listings(store):
    return lambda uid: store.get(uid)


def test_finished_means_terminal_or_over(store):
    past, team = store.get(PAST), store.get(UID)
    assert finished(past, _t(Status.SUBMITTED), NOW)  # ended a month ago
    assert finished(team, _t(Status.WON), NOW)  # an outcome, even before the end
    assert not finished(team, _t(Status.SUBMITTED), NOW)
    assert not finished(None, _t(Status.SUBMITTED), NOW)  # listing gone: unknown, not finished
    undated = Hackathon(source=Source.DEVPOST, source_id="u", title="U", url="https://u.example")
    assert not finished(undated, _t(Status.REGISTERED), NOW)


def test_archive_by_hand_and_every_finished_one(board, store):
    board.track(UID)
    board.track(PAST, Status.SUBMITTED)
    board.track("devpost:gone", Status.LOST)  # the listing is gone, the outcome isn't
    t = board.archive(UID)
    assert t.archived_at == T_TRACK
    assert [x.uid for x in board.all()] == [PAST, "devpost:gone"]  # archived rows aren't in the active list
    assert [x.uid for x in board.all(include_archived=True)] == [UID, PAST, "devpost:gone"]
    assert board.get(UID) is not None  # still tracked: it opens, and can still be changed
    assert board.unarchive(UID).archived_at is None
    assert board.archive_finished(_listings(store), NOW) == [PAST, "devpost:gone"]
    assert [x.uid for x in board.all()] == [UID]
    assert board.archive_finished(_listings(store), NOW) == []  # nothing left to archive


# --- trash -----------------------------------------------------------------------------------------


def test_untrack_moves_to_the_trash_with_undo(board, clock):
    board.track(UID, Status.REGISTERED)
    board.append_note(UID, "booked the room")
    board.add_todo(UID, "slides")
    board.add_member(UID, "Asha")
    clock.at = T_TRACK + timedelta(days=1)
    assert board.untrack(UID) is True
    assert board.get(UID) is None and board.all(include_archived=True) == []
    assert [t.uid for t in board.trash()] == [UID]
    assert board.trash()[0].deleted_at == clock.at
    assert board.untrack(UID) is False  # already in the trash
    for change in (lambda: board.append_note(UID, "into the trash"), lambda: board.set_status(UID, Status.WON),
                   lambda: board.set_repo(UID, "https://github.com/a/b"), lambda: board.update(UID, {"placement": "1"}),
                   lambda: board.archive(UID), lambda: board.add_member(UID, "Ravi"),
                   lambda: board.add_todo(UID, "more")):
        with pytest.raises(KeyError):  # nothing in the trash changes
            change()
    t = board.restore(UID)
    assert t.deleted_at is None and t.status is Status.REGISTERED
    assert t.notes.endswith("booked the room") and t.team == ["Asha"] and t.checklist[0].text == "slides"
    with pytest.raises(KeyError):
        board.restore(UID)  # not in the trash any more


def test_tracking_a_trashed_hackathon_again_restores_it(board):
    board.track(UID, Status.REGISTERED)
    board.append_note(UID, "kept")
    board.untrack(UID)
    assert board.in_trash(UID)
    t = board.track(UID, Status.INTERESTED)  # the status argument is ignored, as for a tracked one
    assert t.status is Status.REGISTERED and t.notes.endswith("kept") and not board.in_trash(UID)
    assert len(board.history(UID)) == 1  # no second "started tracking"


def test_purge_deletes_at_once(board, store):
    board.track(UID)
    board.append_note(UID, "n")
    board.untrack(UID)
    assert board.purge(UID) is True
    for table in ("tracked", "tracked_notes", "tracked_status_history"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert board.purge(UID) is False
    assert board.track(UID).notes == ""  # a fresh start


def test_the_trash_is_capped(board, monkeypatch, clock):
    monkeypatch.setattr(tracking.limits, "TRACKED_MAX", 2)
    for i in range(3):
        clock.at = T_TRACK + timedelta(minutes=i)
        board.track(f"devpost:{i}")
        board.untrack(f"devpost:{i}")
    assert [t.uid for t in board.trash()] == ["devpost:2", "devpost:1"]  # newest first; the oldest went


def test_trashed_rows_dont_count_against_the_tracking_limit(board, monkeypatch):
    monkeypatch.setattr(tracking.limits, "TRACKED_MAX", 1)
    board.track("devpost:a")
    board.untrack("devpost:a")
    board.track("devpost:b")  # room again
    with pytest.raises(tracking.limits.LimitReached):
        board.restore("devpost:a")  # but restoring would go over


def test_retention_purges_the_trash_after_30_days(board, store, clock):
    board.track(UID)
    board.append_note(UID, "n")
    board.track(PAST)
    clock.at = NOW - timedelta(days=31)
    board.untrack(UID)
    clock.at = NOW - timedelta(days=29)
    board.untrack(PAST)
    with store.db:
        store.db.execute("INSERT INTO tracked_mutes (user_id, scope_id, uid) VALUES (?,?,?)",
                         (ALICE, board.scope_id, UID))
    p = retention.prune(store.db, NOW)
    assert p.trash == 1
    assert [t.uid for t in board.trash()] == [PAST]  # 29 days: still there
    for table in ("tracked", "tracked_notes", "tracked_status_history", "tracked_mutes"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table} WHERE uid=?", (UID,)).fetchone()[0] == 0, table


def test_the_admins_user_list_counts_what_is_tracked_not_the_trash(store):
    from logr import accounts

    with store.db:
        store.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                         (ALICE, "alice", "Alice", "2026-11-01T00:00:00Z"))
    me = Tracker(store.db, Scope.user(ALICE))
    me.track(UID)
    me.track(PAST)
    me.untrack(PAST)
    [u] = accounts.list_users(store.db)
    assert u.tracked == 1


# --- notes and to-dos editable ---------------------------------------------------------------------


def test_notes_are_edited_and_deleted(board, clock):
    board.track(UID)
    a = board.append_note(UID, "first\nwith a second line").note_entries[0]
    board.append_note(UID, "second")
    clock.at = T_TRACK + timedelta(hours=3)
    t = board.edit_note(UID, a.id, "  first, fixed\nstill two lines ")
    e = t.note_entries[0]
    assert (e.id, e.text, e.created_at, e.edited_at) == (a.id, "first, fixed\nstill two lines", T_TRACK, clock.at)
    assert t.updated_at == clock.at
    t = board.delete_note(UID, a.id)
    assert [n.text for n in t.note_entries] == ["second"]
    with pytest.raises(KeyError):
        board.edit_note(UID, a.id, "gone")
    with pytest.raises(ValueError):
        board.edit_note(UID, t.note_entries[0].id, "   ")
    with pytest.raises(tracking.limits.LimitReached):
        board.edit_note(UID, t.note_entries[0].id, "x" * (tracking.limits.NOTE_CHARS + 1))


def test_a_note_of_another_hackathon_or_board_isnt_found(store):
    mine, theirs = Tracker(store.db, Scope.user(ALICE)), Tracker(store.db, Scope.user(BOB))
    for tr in (mine, theirs):
        tr.track(UID)
        tr.track(PAST)
    bobs = theirs.append_note(UID, "bob's").note_entries[0].id
    other = mine.append_note(PAST, "on the other one").note_entries[0].id
    with pytest.raises(KeyError):
        mine.edit_note(UID, bobs, "mallory")
    with pytest.raises(KeyError):
        mine.delete_note(UID, other)
    assert theirs.get(UID).note_entries[0].text == "bob's"


def test_in_a_workspace_only_the_author_or_an_owner_changes_a_note(store):
    wid = workspace(store.db, "Team", {ALICE: "owner", BOB: "editor", CAROL: "editor"})
    ws = Scope.workspace(wid)
    alice, bob, carol = (Tracker(store.db, ws, actor_id=u) for u in (ALICE, BOB, CAROL))
    alice.track(UID)
    note = bob.append_note(UID, "bob's note").note_entries[0].id
    with pytest.raises(Forbidden):
        carol.edit_note(UID, note, "carol was here")
    with pytest.raises(Forbidden):
        carol.delete_note(UID, note)
    assert bob.edit_note(UID, note, "bob's, edited").note_entries[0].text == "bob's, edited"
    with pytest.raises(Forbidden):
        alice.edit_note(UID, note, "the owner, without saying so")  # an owner must say they act as one
    assert alice.edit_note(UID, note, "the owner fixed it", others=True).note_entries[0].text == "the owner fixed it"
    assert alice.delete_note(UID, note, others=True).note_entries == []


def test_on_a_personal_board_every_note_is_yours(store):
    mine = Tracker(store.db, Scope.user(ALICE))
    mine.track(UID)
    note = mine.append_note(UID, "imported").note_entries[0].id
    with store.db:  # e.g. from an import, or a deleted co-author
        store.db.execute("UPDATE tracked_notes SET author_id='(deleted)'")
    assert mine.edit_note(UID, note, "still mine").note_entries[0].text == "still mine"


def test_todos_are_edited(board, clock):
    board.track(UID)
    item = board.add_todo(UID, "slides", NOW)
    clock.at = T_TRACK + timedelta(minutes=5)
    t = board.edit_todo(UID, item.id, text="  final slides ", due_at=NOW + timedelta(days=1))
    assert (t.checklist[0].text, t.checklist[0].due_at) == ("final slides", NOW + timedelta(days=1))
    assert t.updated_at == clock.at
    t = board.edit_todo(UID, item.id, due_at=None)
    assert (t.checklist[0].text, t.checklist[0].due_at) == ("final slides", None)
    with pytest.raises(ValueError):
        board.edit_todo(UID, item.id, text=" ")
    with pytest.raises(ValueError):
        board.edit_todo(UID, item.id, due_at=datetime(2026, 12, 1))  # naive
    with pytest.raises(KeyError):
        board.edit_todo(UID, item.id + 99, text="x")


# --- left out where they should be: reminders, the calendar feed -------------------------------------


class Sink:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []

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
        self.sink.sent.append((self.dest, msg))


def _subjects(sink: Sink) -> list[tuple[str, str]]:
    return sorted((d, m.subject) for d, m in sink.sent)  # type: ignore[attr-defined]


def _chat(store, *users: str) -> None:
    for u in users:
        Preferences(store.db, u).set("notify_telegram_chat", f"{u}-chat")


@pytest.mark.parametrize("how", ["archived", "trashed"])
def test_archived_and_trashed_get_no_reminders_or_calendar_events(board, store, how):
    board.track(UID, Status.REGISTERED)
    _chat(store, ALICE)
    assert {m.kind for m in collect(store, ALICE, NOW, since=None)} == {"reminder"}
    assert ics.tracked_events(store, ALICE, NOW) != []
    if how == "archived":
        board.archive(UID)
    else:
        board.untrack(UID)
    assert collect(store, ALICE, NOW, since=None) == []
    assert ics.tracked_events(store, ALICE, NOW) == []
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == []


# --- the 30-day payout reminder ----------------------------------------------------------------


RESULTS = datetime(2026, 10, 20, 12, tzinfo=UTC)  # NOW is 35 days later


def _payout(sink: Sink) -> list[tuple[str, str]]:
    return [(d, m.subject) for d, m in sink.sent if m.key.startswith("payout:")]  # type: ignore[attr-defined]


def test_the_payout_reminder_fires_once_30_days_after_results(board, store):
    board.track(PAST, Status.WON)
    board.update(PAST, {"prize_won": "$500", "payout_status": "pending", "results_at": RESULTS})
    members = [ALICE] if not board.scope.is_workspace else [ALICE, BOB, CAROL]
    _chat(store, *members)
    sink = Sink()
    run_pass(store, RESULTS + timedelta(days=29, hours=23), NotifierConfig(), channel_factory=sink.factory)
    assert _payout(sink) == []  # not yet
    run_pass(store, RESULTS + timedelta(days=30), NotifierConfig(), channel_factory=sink.factory)
    assert _payout(sink) == [(f"{u}-chat", "💸 Past | *Jam* <b>: prize not received yet?") for u in members]
    text = sink.sent[0][1].text  # type: ignore[attr-defined]
    assert "$500" in text and "30 days" in text and "https://past.example/a b" in text
    sink.sent.clear()
    for later in (NOW, NOW + timedelta(days=200)):  # once: never again, however long it stays pending
        run_pass(store, later, NotifierConfig(), channel_factory=sink.factory)
    retention.prune(store.db, NOW + timedelta(days=200))  # past the sent log's 90 days
    run_pass(store, NOW + timedelta(days=201), NotifierConfig(), channel_factory=sink.factory)
    assert _payout(sink) == []
    # once nobody tracks it, the record goes like any other after 90 days
    assert board.untrack(PAST) and board.purge(PAST)
    retention.prune(store.db, NOW + timedelta(days=200))
    assert store.db.execute("SELECT COUNT(*) FROM notify_sent WHERE key LIKE 'payout:%'").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["paid", "no results date", "unset", "trashed", "archived"])
def test_no_payout_reminder_unless_pending_with_results_and_kept(board, store, change):
    board.track(PAST, Status.WON)
    board.update(PAST, {"prize_won": "$500", "payout_status": "pending", "results_at": RESULTS})
    if change == "paid":
        board.update(PAST, {"payout_status": "paid"})
    elif change == "no results date":
        board.update(PAST, {"results_at": None})
    elif change == "unset":
        board.update(PAST, {"payout_status": None})
    elif change == "trashed":
        board.untrack(PAST)
    else:
        board.archive(PAST)
    _chat(store, ALICE)
    keys = [m.key for m in collect(store, ALICE, NOW, since=None)]
    # an archived hackathon still reminds you of a prize you're owed
    assert keys == (["payout:devpost:past"] if change == "archived" else [])


def test_a_failed_payout_reminder_is_tried_again(store):
    tr = Tracker(store.db, Scope.user(ALICE))
    tr.track(PAST, Status.WON)
    tr.update(PAST, {"payout_status": "pending", "results_at": RESULTS})
    Preferences(store.db, ALICE).set("notify_telegram_chat", "broken")
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    Preferences(store.db, ALICE).set("notify_telegram_chat", "fixed")
    run_pass(store, NOW + timedelta(hours=1), NotifierConfig(), channel_factory=sink.factory)
    assert _payout(sink) == [("fixed", "💸 Past | *Jam* <b>: prize not received yet?")]


def test_payout_reminder_once_when_on_two_boards(store):
    wid = workspace(store.db, "Team", {ALICE: "owner"})
    for tr in (Tracker(store.db, Scope.user(ALICE)), Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)):
        tr.track(PAST, Status.WON)
        tr.update(PAST, {"payout_status": "pending", "results_at": RESULTS})
    _chat(store, ALICE)
    sink = Sink()
    run_pass(store, NOW, NotifierConfig(), channel_factory=sink.factory)
    assert len(_payout(sink)) == 1


# --- "results are out" (Devpost's winners_announced) ---------------------------------------------


def _announce(store, monkeypatch, at: datetime, value: bool = True) -> None:
    monkeypatch.setattr(store_mod, "utcnow", lambda: at)
    h = store.get(UID)
    store.upsert_many([h.model_copy(update={"winners_announced": value})])


def _results(sink: Sink) -> list[tuple[str, str]]:
    return [(d, m.subject) for d, m in sink.sent if m.key.startswith("results:")]  # type: ignore[attr-defined]


def test_the_flip_is_recorded_as_a_change(store, monkeypatch):
    _announce(store, monkeypatch, NOW)
    rows = [(r["field"], r["old_value"], r["new_value"]) for r in store.history(UID)]
    assert rows == [("winners_announced", "not announced", "announced")]


def test_results_are_out_alert_fires_once_per_flip(board, store, monkeypatch):
    board.track(UID, Status.SUBMITTED)
    members = [ALICE] if not board.scope.is_workspace else [ALICE, BOB, CAROL]
    _chat(store, *members)
    sink = Sink()
    run_pass(store, NOW - timedelta(hours=1), NotifierConfig(), channel_factory=sink.factory)
    assert _results(sink) == []
    _announce(store, monkeypatch, NOW)
    run_pass(store, NOW + timedelta(minutes=15), NotifierConfig(), channel_factory=sink.factory)
    assert _results(sink) == [(f"{u}-chat", "🏆 Results are out: Team Jam") for u in members]
    msg = next(m for _, m in sink.sent if m.key.startswith("results:"))  # type: ignore[attr-defined]
    assert "https://team.example" in msg.text and msg.uid == UID
    sink.sent.clear()
    for later in (timedelta(hours=1), timedelta(days=3)):
        run_pass(store, NOW + later, NotifierConfig(), channel_factory=sink.factory)
    assert _results(sink) == []


def test_no_results_alert_for_a_flip_before_tracking_or_long_ago(store, monkeypatch, clock):
    _announce(store, monkeypatch, NOW - timedelta(days=2))
    clock.at = NOW - timedelta(days=1)
    Tracker(store.db, Scope.user(ALICE)).track(UID)  # tracked after the winners were out
    _chat(store, ALICE)
    assert [m.key for m in collect(store, ALICE, NOW, since=None) if m.key.startswith("results:")] == []
    # tracked before the flip, but the first pass is a month later: old news
    clock.at = NOW - timedelta(days=60)
    Tracker(store.db, Scope.user(BOB)).track(UID)
    assert [m.key for m in collect(store, BOB, NOW + timedelta(days=30), since=None)
            if m.key.startswith("results:")] == []


@pytest.mark.parametrize("how", ["trashed", "results date set", "flipped back"])
def test_no_results_alert_when_trashed_known_or_unannounced(store, monkeypatch, how):
    tr = Tracker(store.db, Scope.user(ALICE))
    tr.track(UID, Status.SUBMITTED)
    _announce(store, monkeypatch, NOW)
    if how == "trashed":
        tr.untrack(UID)
    elif how == "results date set":
        tr.update(UID, {"results_at": NOW - timedelta(hours=1)})
    else:
        _announce(store, monkeypatch, NOW + timedelta(minutes=1), value=False)
    assert [m.key for m in collect(store, ALICE, NOW + timedelta(minutes=5), since=None)
            if m.key.startswith("results:")] == []


def test_archived_still_hears_results(store, monkeypatch):
    tr = Tracker(store.db, Scope.user(ALICE))
    tr.track(UID, Status.SUBMITTED)
    tr.archive(UID)
    _announce(store, monkeypatch, NOW)
    assert [m.key for m in collect(store, ALICE, NOW + timedelta(minutes=5), since=None)] == [f"results:{UID}"]


# --- portfolio ---------------------------------------------------------------------------------


def _portfolio_board(store) -> Tracker:
    tr = Tracker(store.db, Scope.user(ALICE))
    tr.track(PAST, Status.WON)
    tr.update(PAST, {"placement": "1st | best *hack*", "prize_won": "$500 [cash]", "payout_status": "paid",
                     "results_at": RESULTS, "demo_url": "https://demo.example/(x)|y",
                     "submission_url": "https://devpost.com/software/x"})
    tr.set_repo(PAST, "https://github.com/a/b")
    tr.add_member(PAST, "@octocat <script>")
    tr.add_member(PAST, "Ravi_K")
    tr.track(UID, Status.SUBMITTED)  # not over yet
    tr.track("devpost:gone", Status.LOST)  # finished, listing gone
    tr.track("devpost:skipped", Status.WITHDRAWN)  # finished, but you didn't take part
    tr.track("devpost:trashed", Status.WON)
    tr.untrack("devpost:trashed")
    return tr


def test_portfolio_lists_finished_hackathons_you_took_part_in(store):
    tr = _portfolio_board(store)
    items = portfolio.build(tr, store.get, NOW)
    assert [e.uid for e in items] == [PAST, "devpost:gone"]
    e = items[0]
    assert (e.title, e.url, e.status, e.placement, e.prize_won) == (
        "Past | *Jam* <b>", "https://past.example/a b", "won", "1st | best *hack*", "$500 [cash]")
    assert e.team == ["@octocat <script>", "Ravi_K"] and e.links["repo"] == "https://github.com/a/b"
    data = json.loads(json.dumps(portfolio.to_json(items)))
    assert data[0]["results_at"] == "2026-10-20T12:00:00Z" and data[0]["payout_status"] == "paid"
    assert data[1] == {**data[1], "uid": "devpost:gone", "title": "devpost:gone", "url": None, "status": "lost"}
    tr.archive(PAST)
    assert [e.uid for e in portfolio.build(tr, store.get, NOW)] == [PAST, "devpost:gone"]  # archived still counts


def test_portfolio_markdown_is_safe_to_paste(store):
    md = portfolio.to_markdown(portfolio.build(_portfolio_board(store), store.get, NOW))
    lines = md.splitlines()
    table = [ln for ln in lines if ln.startswith("|")]
    assert len(table) == 4  # header, rule, two rows: nothing broke out of the table
    assert all(ln.count("|") - ln.count("\\|") == 7 for ln in table), table
    row = table[2]
    assert "[Past \\| \\*Jam\\* &lt;b&gt;](https://past.example/a%20b)" in row
    assert "1st \\| best \\*hack\\*" in row and "\\$500 \\[cash\\]" in row  # GitHub reads $…$ as math
    assert "\\@octocat &lt;script&gt;" in row and "Ravi\\_K" in row
    assert "[Demo](https://demo.example/%28x%29%7Cy)" in row and "[Repo](https://github.com/a/b)" in row
    assert "<script>" not in md and "javascript:" not in md
    assert "devpost:gone" in table[3] and "](" not in table[3].split("|")[1]  # no listing: no link


def test_markdown_never_links_a_non_web_address():
    e = portfolio.Entry(uid="x:1", title="T", url="javascript:alert(1)", organizer=None, source="x",
                        date=None, status="won", placement=None, prize_won=None, payout_status=None,
                        results_at=None, links={"demo": "data:text/html,hi"}, team=[], archived=False)
    md = portfolio.to_markdown([e])
    assert "javascript:" not in md and "data:" not in md


def test_empty_portfolio(store):
    assert portfolio.build(Tracker(store.db, Scope.user(ALICE)), store.get, NOW) == []
    assert "No finished hackathons yet" in portfolio.to_markdown([])


def test_deadline_helpers_ignore_the_new_fields():
    # the outcome doesn't change what you still have to do
    t = _t(Status.SUBMITTED)
    h = Hackathon(source=Source.DEVPOST, source_id="r", title="R", url="https://r.example",
                  rounds=[Round(name="Final Submission", starts_at=NOW + timedelta(days=1),
                                ends_at=NOW + timedelta(days=2))])
    assert upcoming(h, t, NOW) == [Deadline("Final Submission ends", NOW + timedelta(days=2), False)]


def test_notify_constants():
    assert notify.PAYOUT_AFTER == timedelta(days=30) and retention.TRASH_DAYS == 30


def test_a_muted_hackathon_sends_no_payout_or_results_alert(board, store):
    """Merge of 9.3 and 9.4: muting a hackathon (per member) silences its outcome
    alerts too, as it does its deadline reminders; unmuting brings them back."""
    from logr.notify import set_muted

    board.track(PAST, Status.WON)
    board.update(PAST, {"prize_won": "$500", "payout_status": "pending", "results_at": RESULTS})
    _chat(store, ALICE)
    set_muted(store.db, ALICE, board.scope, PAST, True)
    assert not [m.key for m in collect(store, ALICE, NOW, since=None) if m.key.startswith(("payout:", "results:"))]
    set_muted(store.db, ALICE, board.scope, PAST, False)
    assert [m.key for m in collect(store, ALICE, NOW, since=None) if m.key.startswith("payout:")] == [f"payout:{PAST}"]

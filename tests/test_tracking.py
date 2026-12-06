import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest

from logr import tracking
from logr.models import Deadline, Hackathon, Round, Source
from logr.scopes import Scope
from logr.store import Store
from logr.tracking import (
    LOCAL_USER,
    PIPELINE,
    TERMINAL,
    ChecklistItem,
    Status,
    Tracked,
    Tracker,
    next_action,
    upcoming,
)

UTC = UTC
T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)
NOW = datetime(2026, 11, 25, 6, tzinfo=UTC)
UID = "unstop:1794479"


class Clock:
    """Deterministic replacement for ``utcnow``: each call advances a minute."""

    def __init__(self, start=T0):
        self.t = start - timedelta(minutes=1)

    def __call__(self):
        self.t += timedelta(minutes=1)
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(tracking, "utcnow", c)
    return c


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "logr.db")
    yield s
    s.close()


@pytest.fixture
def tr(store, clock):
    return Tracker(store.db, Scope.user("local"))


def hk(**kw):
    return Hackathon(source=Source.UNSTOP, source_id="1794479", title="Hack", url="https://x.example", **kw)


# --- track / untrack / get / all --------------------------------------------


def test_track_creates_record_and_initial_history(tr):
    t = tr.track(UID)
    assert t.uid == UID and t.status is Status.INTERESTED
    assert t.added_at == t.updated_at == T0
    assert t.added_at.tzinfo is not None
    assert t.notes == "" and t.repo_url is None and t.team == [] and t.checklist == []
    [h] = tr.history(UID)
    assert h.old is None and h.new is Status.INTERESTED and h.changed_at == T0 and h.note is None


def test_track_is_idempotent(tr):
    first = tr.track(UID, Status.REGISTERED)
    again = tr.track(UID, Status.WON)  # status ignored when already tracked
    assert again == first and again.status is Status.REGISTERED
    assert len(tr.history(UID)) == 1
    assert len(tr.all()) == 1


def test_get_unknown_is_none(tr):
    assert tr.get("nope:1") is None
    assert tr.history("nope:1") == []


def test_purge_cascades_and_retrack_starts_fresh(tr, store):
    # Phase 9.4: untrack moves a hackathon to the trash (tests/test_tracking_depth.py);
    # purge is what deletes it with everything attached, as untrack used to.
    tr.track(UID)
    tr.set_status(UID, Status.REGISTERED)
    tr.append_note(UID, "hi", now=NOW)
    tr.set_repo(UID, "https://github.com/a/b")
    tr.add_member(UID, "Asha")
    tr.add_todo(UID, "slides", NOW)
    assert tr.untrack(UID) is True
    assert tr.get(UID) is None
    assert tr.purge(UID) is True
    assert tr.get(UID) is None and tr.history(UID) == []
    for table in ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist", "tracked_notes"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert tr.untrack(UID) is False

    t = tr.track(UID)
    assert t.status is Status.INTERESTED and t.notes == "" and t.repo_url is None
    assert t.team == [] and t.checklist == []
    assert len(tr.history(UID)) == 1


def test_untrack_leaves_others_alone(tr):
    tr.track("a:1")
    tr.track("b:2")
    tr.add_member("b:2", "Ravi")
    tr.untrack("a:1")
    assert [t.uid for t in tr.all()] == ["b:2"]
    assert tr.get("b:2").team == ["Ravi"]


def test_all_ordering_and_status_filter(tr):
    tr.track("c:3")
    tr.track("a:1", Status.REGISTERED)
    tr.track("b:2")
    tr.set_status("b:2", Status.WON)
    assert [t.uid for t in tr.all()] == ["c:3", "a:1", "b:2"]  # oldest added first, not by uid
    assert [t.uid for t in tr.all([Status.INTERESTED])] == ["c:3"]
    assert [t.uid for t in tr.all(TERMINAL)] == ["b:2"]
    assert [t.uid for t in tr.all([Status.REGISTERED, Status.WON])] == ["a:1", "b:2"]
    assert tr.all([]) == []
    assert tr.all(None) == tr.all()


# --- status ---------------------------------------------------------------------


def test_set_status_records_history_in_order(tr):
    tr.track(UID)
    tr.set_status(UID, Status.REGISTERED, note="paid fee")
    t = tr.set_status(UID, Status.TEAM_FORMED)
    assert t.status is Status.TEAM_FORMED
    hist = tr.history(UID)
    assert [(h.old, h.new, h.note) for h in hist] == [
        (None, Status.INTERESTED, None),
        (Status.INTERESTED, Status.REGISTERED, "paid fee"),
        (Status.REGISTERED, Status.TEAM_FORMED, None),
    ]
    assert [h.changed_at for h in hist] == sorted(h.changed_at for h in hist)
    assert all(h.changed_at.tzinfo is not None for h in hist)


def test_status_history_keeps_only_the_latest_changes(tr, store, monkeypatch):
    # A script flipping a status back and forth must not grow the table (and
    # every GET /api/tracked) without bound: the oldest entries go.
    from logr import limits
    monkeypatch.setattr(limits, "HISTORY_MAX", 4, raising=False)
    tr.track(UID)
    tr.track("devpost:other")
    flips = [Status.REGISTERED, Status.INTERESTED] * 5
    for s in flips:
        tr.set_status(UID, s)
    hist = tr.history(UID)
    assert [(h.old, h.new) for h in hist] == [(Status.INTERESTED, Status.REGISTERED),
                                             (Status.REGISTERED, Status.INTERESTED)] * 2
    assert store.db.execute("SELECT COUNT(*) FROM tracked_status_history WHERE uid=?", (UID,)).fetchone()[0] == 4
    assert len(tr.history("devpost:other")) == 1  # other hackathons keep theirs


def test_set_status_any_direction(tr):
    tr.track(UID)
    tr.set_status(UID, Status.WITHDRAWN)
    t = tr.set_status(UID, Status.INTERESTED, note="oops")
    assert t.status is Status.INTERESTED and t.is_active
    assert tr.history(UID)[-1].old is Status.WITHDRAWN


def test_set_same_status_is_noop(tr):
    before = tr.track(UID)
    after = tr.set_status(UID, Status.INTERESTED, note="ignored")
    assert after == before  # updated_at not bumped either
    assert len(tr.history(UID)) == 1


def test_status_accepts_plain_strings(tr):
    tr.track(UID, "registered")
    assert tr.set_status(UID, "submitted").status is Status.SUBMITTED


def test_is_active():
    for s in PIPELINE:
        t = Tracked(uid=UID, status=s, added_at=T0, updated_at=T0)
        assert t.is_active is (s not in {Status.WON, Status.LOST, Status.REJECTED, Status.WITHDRAWN})


# --- notes / repo / team ------------------------------------------------------------


def test_append_note_format(tr):
    tr.track(UID)
    t = tr.append_note(UID, "registered on site", now=datetime(2026, 11, 2, 9, 5, 59, tzinfo=UTC))
    assert t.notes == "[2026-11-02 09:05 UTC] registered on site"
    # non-UTC `now` is rendered in UTC
    ist = timezone(timedelta(hours=5, minutes=30))
    t = tr.append_note(UID, "team call", now=datetime(2026, 11, 3, 10, 0, tzinfo=ist))
    assert t.notes == "[2026-11-02 09:05 UTC] registered on site\n[2026-11-03 04:30 UTC] team call"


def test_append_note_defaults_to_utcnow(tr):
    tr.track(UID)  # clock reads 12:00
    t = tr.append_note(UID, "x")  # next clock read is 12:01
    assert t.notes == "[2026-11-01 12:01 UTC] x"


def test_set_repo_and_clear(tr):
    tr.track(UID)
    assert tr.set_repo(UID, "https://github.com/me/proj").repo_url == "https://github.com/me/proj"
    assert tr.set_repo(UID, None).repo_url is None


def test_team_add_dedupe_and_remove(tr):
    tr.track(UID)
    tr.add_member(UID, "  Asha ")
    tr.add_member(UID, "Ravi")
    t = tr.add_member(UID, "ASHA")  # case-insensitive duplicate ignored
    assert t.team == ["Asha", "Ravi"]
    with pytest.raises(ValueError):
        tr.add_member(UID, "   ")
    t = tr.remove_member(UID, "asha")
    assert t.team == ["Ravi"]
    with pytest.raises(ValueError):
        tr.remove_member(UID, "Asha")
    assert tr.get(UID).team == ["Ravi"]


# --- checklist -------------------------------------------------------------------


def test_todo_lifecycle(tr):
    tr.track(UID)
    a = tr.add_todo(UID, "  make slides ", datetime(2026, 12, 1, tzinfo=UTC))
    b = tr.add_todo(UID, "record demo")
    assert isinstance(a, ChecklistItem)
    assert a.text == "make slides" and a.done is False and a.due_at == datetime(2026, 12, 1, tzinfo=UTC)
    assert b.due_at is None and b.id != a.id
    assert [i.id for i in tr.get(UID).checklist] == [a.id, b.id]

    t = tr.set_todo_done(UID, a.id)
    assert [i.done for i in t.checklist] == [True, False]
    t = tr.set_todo_done(UID, a.id, done=False)
    assert [i.done for i in t.checklist] == [False, False]

    t = tr.remove_todo(UID, a.id)
    assert [i.id for i in t.checklist] == [b.id]
    with pytest.raises(KeyError):
        tr.remove_todo(UID, a.id)


def test_todo_due_converted_to_utc(tr):
    tr.track(UID)
    ist = timezone(timedelta(hours=5, minutes=30))
    item = tr.add_todo(UID, "x", datetime(2026, 12, 1, 5, 30, tzinfo=ist))
    assert item.due_at == datetime(2026, 12, 1, tzinfo=UTC) and item.due_at.tzinfo == UTC
    assert tr.get(UID).checklist[0].due_at.utcoffset() == timedelta(0)


def test_todo_validation(tr):
    tr.track(UID)
    with pytest.raises(ValueError):
        tr.add_todo(UID, "  ")
    with pytest.raises(ValueError):
        tr.add_todo(UID, "naive", datetime(2026, 12, 1))
    assert tr.get(UID).checklist == []


def test_todo_wrong_uid_is_keyerror(tr):
    tr.track("a:1")
    tr.track("b:2")
    item = tr.add_todo("a:1", "only a's")
    with pytest.raises(KeyError):
        tr.set_todo_done("b:2", item.id)
    with pytest.raises(KeyError):
        tr.remove_todo("b:2", item.id)
    with pytest.raises(KeyError):
        tr.set_todo_done("a:1", item.id + 999)
    assert tr.get("a:1").checklist[0].done is False


@pytest.mark.parametrize("call", [
    lambda tr: tr.set_status(UID, Status.REGISTERED),
    lambda tr: tr.append_note(UID, "x", now=NOW),
    lambda tr: tr.set_repo(UID, "https://x"),
    lambda tr: tr.add_member(UID, "Asha"),
    lambda tr: tr.remove_member(UID, "Asha"),
    lambda tr: tr.add_todo(UID, "x"),
    lambda tr: tr.set_todo_done(UID, 1),
    lambda tr: tr.remove_todo(UID, 1),
])
def test_mutations_on_untracked_raise_keyerror(tr, call):
    with pytest.raises(KeyError):
        call(tr)
    assert tr.get(UID) is None


# --- updated_at ------------------------------------------------------------------


def test_every_mutation_bumps_updated_at(tr):
    t = tr.track(UID)
    seen = [t.updated_at]

    def bumped(t):
        assert t.updated_at > seen[-1]
        assert t.added_at == T0
        seen.append(t.updated_at)

    bumped(tr.set_status(UID, Status.REGISTERED))
    bumped(tr.append_note(UID, "n", now=NOW))
    bumped(tr.set_repo(UID, "https://r"))
    bumped(tr.add_member(UID, "Asha"))
    bumped(tr.remove_member(UID, "Asha"))
    item = tr.add_todo(UID, "t")
    bumped(tr.get(UID))
    bumped(tr.set_todo_done(UID, item.id))
    bumped(tr.set_todo_done(UID, item.id, False))
    bumped(tr.remove_todo(UID, item.id))


# --- upcoming / next_action --------------------------------------------------------


@pytest.fixture
def listing():
    return hk(
        registration_closes_at=datetime(2026, 11, 28, tzinfo=UTC),
        submission_deadline=datetime(2026, 12, 10, tzinfo=UTC),
        rounds=[Round(name="Idea Submission", ends_at=datetime(2026, 11, 20, tzinfo=UTC)),  # past
                Round(name="Prototype Round", ends_at=datetime(2026, 12, 3, tzinfo=UTC))],
        approx_fields=["submission_deadline"],
    )


def _t(status, checklist=()):
    return Tracked(uid=UID, status=status, added_at=T0, updated_at=T0, checklist=list(checklist))


def test_upcoming_interested_includes_registration(listing):
    assert upcoming(listing, _t(Status.INTERESTED), NOW) == [
        Deadline("registration closes", datetime(2026, 11, 28, tzinfo=UTC), False),
        Deadline("Prototype Round ends", datetime(2026, 12, 3, tzinfo=UTC), False),
        Deadline("submission due", datetime(2026, 12, 10, tzinfo=UTC), True),
    ]


@pytest.mark.parametrize("status", [Status.REGISTERED, Status.TEAM_FORMED])
def test_upcoming_registered_drops_registration(listing, status):
    assert [d.label for d in upcoming(listing, _t(status), NOW)] == ["Prototype Round ends", "submission due"]


@pytest.fixture
def staged():
    """Idea round open now; prototype round starts later."""
    return hk(
        submission_deadline=datetime(2026, 12, 20, tzinfo=UTC),
        rounds=[Round(name="Idea Submission", starts_at=datetime(2026, 11, 1, tzinfo=UTC),
                      ends_at=datetime(2026, 11, 30, tzinfo=UTC)),
                Round(name="Prototype Submission", starts_at=datetime(2026, 12, 5, tzinfo=UTC),
                      ends_at=datetime(2026, 12, 20, tzinfo=UTC))],
    )


@pytest.mark.parametrize("status", [Status.SUBMITTED, Status.SHORTLISTED])
def test_upcoming_after_submitting_only_later_stages(staged, status):
    # the open idea round and the generic "submission due" are done for you;
    # the prototype round hasn't started, so it's still ahead
    assert [d.label for d in upcoming(staged, _t(status), NOW)] == ["Prototype Submission ends"]


def test_upcoming_after_submitting_single_stage_leaves_only_todos(listing):
    t = _t(Status.SUBMITTED, [ChecklistItem(1, "record demo video", False, datetime(2026, 12, 1, tzinfo=UTC))])
    assert [d.label for d in upcoming(listing, t, NOW)] == ["todo: record demo video"]


def test_reveals_bug_registered_event_has_no_next_action():
    # Luma publishes no registration cutoff, so the event start stands in for it
    # (approximate). Registering drops "registration closes", and nothing used to
    # replace it: a registered Luma event had no next action and got no reminders.
    start = datetime(2026, 12, 1, 13, tzinfo=UTC)
    h = Hackathon(source=Source.LUMA, source_id="evt", title="Meetup Hack", url="https://lu.ma/x",
                  starts_at=start, ends_at=start + timedelta(hours=8),
                  registration_closes_at=start, approx_fields=["registration_closes_at"])
    assert next_action(h, _t(Status.REGISTERED), NOW) == Deadline("event starts", start, False)
    assert next_action(h, _t(Status.TEAM_FORMED), NOW) == Deadline("event starts", start, False)
    # interested users still see the registration cutoff, not a second entry for the start
    assert [d.label for d in upcoming(h, _t(Status.INTERESTED), NOW)] == ["registration closes"]


def test_reveals_bug_shortlisted_team_not_reminded_of_finale():
    # Unstop: the on-ground finale is an event round; its start is also ``starts_at``.
    finale = datetime(2027, 2, 19, 2, 30, tzinfo=UTC)
    demo = datetime(2027, 2, 25, 9, tzinfo=UTC)
    h = hk(starts_at=finale, rounds=[
        Round(name="Round 1: Idea Submission", starts_at=datetime(2026, 11, 1, tzinfo=UTC),
              ends_at=datetime(2026, 11, 20, tzinfo=UTC)),
        Round(name="On-Ground Final Round", starts_at=finale, ends_at=finale + timedelta(days=1)),
        Round(name="Demo Day", starts_at=demo, ends_at=demo + timedelta(hours=4)),
    ])
    # one entry per instant, named after the round when a round starts then
    assert upcoming(h, _t(Status.SHORTLISTED), NOW) == [
        Deadline("On-Ground Final Round starts", finale, False),
        Deadline("Demo Day starts", demo, False),
    ]
    # submitted (not yet shortlisted): the finale may not apply to you, so stay quiet
    assert upcoming(h, _t(Status.SUBMITTED), NOW) == []


def test_registration_tie_does_not_hide_round_deadline():
    # Live case (Inceptrix 3.0): registration and Round 1 close at the same minute.
    same = datetime(2026, 12, 24, 18, 29, tzinfo=UTC)
    h = hk(registration_closes_at=same,
           rounds=[Round(name="Round 1: Idea Submission", ends_at=same)])
    assert [d.label for d in h.deadlines()] == ["registration closes", "Round 1: Idea Submission ends"]
    assert next_action(h, _t(Status.REGISTERED), NOW).label == "Round 1: Idea Submission ends"


@pytest.mark.parametrize("status", sorted(TERMINAL))
def test_upcoming_terminal_is_empty(listing, status):
    t = _t(status, [ChecklistItem(1, "x", False, datetime(2026, 12, 1, tzinfo=UTC))])
    assert upcoming(listing, t, NOW) == []
    assert next_action(listing, t, NOW) is None


def test_upcoming_includes_open_todos_sorted(listing):
    t = _t(Status.REGISTERED, [
        ChecklistItem(1, "book train", False, datetime(2026, 11, 30, tzinfo=UTC)),
        ChecklistItem(2, "done already", True, datetime(2026, 11, 29, tzinfo=UTC)),
        ChecklistItem(3, "no date", False, None),
        ChecklistItem(4, "overdue", False, datetime(2026, 11, 24, tzinfo=UTC)),
    ])
    assert upcoming(listing, t, NOW) == [
        Deadline("todo: book train", datetime(2026, 11, 30, tzinfo=UTC), False),
        Deadline("Prototype Round ends", datetime(2026, 12, 3, tzinfo=UTC), False),
        Deadline("submission due", datetime(2026, 12, 10, tzinfo=UTC), True),
    ]
    assert next_action(listing, t, NOW).label == "todo: book train"


def test_upcoming_excludes_past_but_keeps_exactly_now(listing):
    at = datetime(2026, 11, 28, tzinfo=UTC)
    assert upcoming(listing, _t(Status.INTERESTED), at)[0].at == at
    assert upcoming(listing, _t(Status.INTERESTED), datetime(2027, 1, 1, tzinfo=UTC)) == []


def test_upcoming_without_listing_only_todos():
    t = _t(Status.INTERESTED, [ChecklistItem(1, "a", False, datetime(2026, 12, 1, tzinfo=UTC))])
    assert upcoming(None, t, NOW) == [Deadline("todo: a", datetime(2026, 12, 1, tzinfo=UTC), False)]
    assert upcoming(None, _t(Status.INTERESTED), NOW) == []
    assert next_action(None, _t(Status.INTERESTED), NOW) is None


def test_upcoming_with_tracker_todos(tr, listing):
    tr.track(UID, Status.REGISTERED)
    item = tr.add_todo(UID, "pitch deck", datetime(2026, 12, 5, tzinfo=UTC))
    t = tr.get(UID)
    assert "todo: pitch deck" in [d.label for d in upcoming(listing, t, NOW)]
    t = tr.set_todo_done(UID, item.id)
    assert "todo: pitch deck" not in [d.label for d in upcoming(listing, t, NOW)]


# --- storage --------------------------------------------------------------------------


def test_persists_across_reopen(tmp_path, clock):
    path = tmp_path / "logr.db"
    s = Store(path)
    tr = Tracker(s.db, Scope.user("local"))
    tr.track(UID)
    tr.set_status(UID, Status.REGISTERED, note="n1")
    tr.append_note(UID, "hello", now=NOW)
    tr.set_repo(UID, "https://github.com/a/b")
    tr.add_member(UID, "Asha")
    tr.add_todo(UID, "slides", datetime(2026, 12, 1, tzinfo=UTC))
    before, hist = tr.get(UID), tr.history(UID)
    s.close()

    s2 = Store(path)
    tr2 = Tracker(s2.db, Scope.user("local"))  # CREATE TABLE IF NOT EXISTS on an existing db
    assert tr2.get(UID) == before
    assert tr2.history(UID) == hist
    assert [r[0] for r in s2.db.execute("SELECT scope_id FROM tracked")] == [Scope.user(LOCAL_USER).key]
    s2.close()


def test_works_without_row_factory(tmp_path, clock):
    db = sqlite3.connect(str(tmp_path / "plain.db"))  # tuples, not sqlite3.Row
    tr = Tracker(db, Scope.user("local"))
    tr.track(UID)
    tr.add_member(UID, "Asha")
    tr.add_todo(UID, "x")
    tr.set_status(UID, Status.SUBMITTED)
    t = tr.get(UID)
    assert t.status is Status.SUBMITTED and t.team == ["Asha"] and len(t.checklist) == 1
    assert len(tr.history(UID)) == 2 and len(tr.all()) == 1
    db.close()


def test_timestamps_stored_as_utc_z(tr, store):
    tr.track(UID)
    tr.add_todo(UID, "x", datetime(2026, 12, 1, tzinfo=UTC))
    added, = store.db.execute("SELECT added_at FROM tracked").fetchone()
    due, = store.db.execute("SELECT due_at FROM tracked_checklist").fetchone()
    assert added.endswith("Z") and due == "2026-12-01T00:00:00Z"


# --- two requests at once (double click, two tabs) ----------------------------
#
# Model tests: the interleaving can't be forced through the API, so the first
# request's connection is wrapped and the second request runs to completion on
# its own connection just before the first one's INSERT — after any "already
# there?" check the first did. That's what two web workers do with real timing.


class _Racing:
    """Proxy for a sqlite3 connection: runs ``other()`` once, just before the
    first statement containing ``when`` executes."""

    def __init__(self, db, when, other):
        self._db, self._when, self._other = db, when, other

    def execute(self, sql, *args):
        if self._other and self._when in sql:
            other, self._other = self._other, None
            other()
        return self._db.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._db, name)

    def __enter__(self):
        return self._db.__enter__()

    def __exit__(self, *exc):
        return self._db.__exit__(*exc)


def test_reveals_bug_double_track_raises(tmp_path, clock):
    path = tmp_path / "race.db"
    a, b = Store(path), Store(path)
    second = Tracker(b.db, Scope.user("local"))
    first = Tracker(_Racing(a.db, "INSERT INTO tracked (", lambda: second.track(UID)), Scope.user("local"))
    t = first.track(UID)  # used to raise sqlite3.IntegrityError (HTTP 500)
    assert t.status is Status.INTERESTED
    hist = a.db.execute("SELECT old_status, new_status FROM tracked_status_history WHERE uid=?", (UID,)).fetchall()
    assert [tuple(r) for r in hist] == [(None, "interested")]


def test_reveals_bug_double_add_member_raises(tmp_path, clock):
    path = tmp_path / "race.db"
    a, b = Store(path), Store(path)
    Tracker(a.db, Scope.user("local")).track(UID)
    second = Tracker(b.db, Scope.user("local"))
    first = Tracker(_Racing(a.db, "INSERT INTO tracked_team", lambda: second.add_member(UID, "Asha")),
                    Scope.user("local"))
    t = first.add_member(UID, "asha ")  # used to raise sqlite3.IntegrityError (HTTP 500)
    assert t.team == ["Asha"]


def test_many_tracked_filtered_by_status_keeps_each_ones_team(tr):
    # > 50 uids: team/checklist/history are loaded for the whole user and split up
    for i in range(60):
        uid = f"devpost:m{i}"
        tr.track(uid)
        tr.add_member(uid, f"P{i}")
        tr.add_todo(uid, f"todo {i}")
        if i < 55:
            tr.set_status(uid, Status.REGISTERED)
    got = tr.all([Status.REGISTERED])
    assert [t.uid for t in got] == [f"devpost:m{i}" for i in range(55)]
    assert all(t.team == [f"P{i}"] and [c.text for c in t.checklist] == [f"todo {i}"] for i, t in enumerate(got))
    hist = tr.histories([t.uid for t in got])
    assert [c.new for c in hist["devpost:m7"]] == [Status.INTERESTED, Status.REGISTERED]
    assert tr.get("devpost:m59").team == ["P59"]

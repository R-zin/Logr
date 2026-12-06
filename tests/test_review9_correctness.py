"""Adversarial correctness review of Phase 9 (review9-cor). The first twelve
tests failed on the code they were written against because of the bug each
names (they were ``test_reveals_bug_*`` until fixed); the docstring says what a
user saw and where the cause was. The ones after them came with the fixes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from logr import ics, manual, notify, stats, tracking, userdata, workspaces
from logr import store as store_mod
from logr.manual import ListingFields
from logr.models import Hackathon, Source
from logr.notify import Message, NotifierConfig, collect, run_pass
from logr.scopes import Role, Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Status, Tracker

ALICE, BOB = "github:1", "github:2"
T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)
D = datetime(2026, 12, 3, 10, tzinfo=UTC)
UID = "devpost:jam"
CFG = NotifierConfig()


@pytest.fixture(autouse=True)
def _workspaces_on(monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(tracking, "utcnow", lambda: T0)
    s = Store(tmp_path / "r.db")
    with s.db:
        for uid, login in ((ALICE, "alice"), (BOB, "bob")):
            s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                         (uid, "github", login, login.title(), "2026-01-01T00:00:00Z"))
    yield s
    s.close()


def jam(sid: str = "jam", **kw) -> Hackathon:
    kw.setdefault("url", f"https://{sid}.example")
    kw.setdefault("submission_deadline", D)
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=f"{sid.title()} Hack", **kw)


def team(db) -> int:
    """Alice's workspace with Bob as an editor."""
    ws = workspaces.create(db, ALICE, "Team")
    _, token = workspaces.create_invite(db, ALICE, ws.id, role=Role.EDITOR)
    workspaces.accept(db, BOB, token)
    return ws.id


class Sink:
    def __init__(self):
        self.sent: list[tuple[str, str, Message]] = []

    def factory(self, prefs, config):
        """Email (usable only once confirmed, or for the local user) and Telegram."""
        return [_Fake(name, prefs[key], self) for name, key in (("email", "notify_email"),
                                                                 ("telegram", "notify_telegram_chat"))
                if prefs.get(key)]


class _Fake:
    def __init__(self, name, dest, sink):
        self.name, self.dest, self.sink = name, dest, sink

    def send(self, msg):
        self.sink.sent.append((self.name, self.dest, msg))


# --- 9.2 x the calendar feed: one hackathon on two of your boards ---------------------------------


def test_feed_drops_the_workspace_board_of_a_hackathon_also_on_your_own(store):
    """The feed keeps ONE row per uid (your own board's) and throws the
    workspace's row away before anything else is looked at (ics.py:200-204), so
    (a) a to-do the workspace assigned to you, and (b) every deadline of the
    team's entry when your own row is terminal, vanish from your calendar,
    while reminders (notify._collect_user, which goes over every board) still
    come for both. PLAN §4: each member's feed includes their workspaces."""
    store.upsert_many([jam("todo"), jam("team")])
    wid = team(store.db)
    ws = Tracker(store.db, Scope.workspace(wid), actor_id=BOB)
    mine = Tracker(store.db, Scope.user(ALICE))
    # (a) on both boards; the team's to-do is Alice's
    mine.track("devpost:todo")
    ws.track("devpost:todo", Status.REGISTERED)
    ws.add_todo("devpost:todo", "record the demo", D - timedelta(days=1), assignee_id=ALICE)
    # (b) Alice withdrew on her own board, the team is still in
    mine.track("devpost:team", Status.WITHDRAWN)
    ws.track("devpost:team", Status.REGISTERED)

    # the reminder pass sees both of the team's items (3 hours before each)
    todo_due = [m.subject for m in collect(store, ALICE, D - timedelta(days=1, hours=2), since=None)]
    assert any("record the demo" in s for s in todo_due), todo_due
    deadline_due = [m.subject for m in collect(store, ALICE, D - timedelta(hours=2), since=None)]
    assert any("Team Hack" in s for s in deadline_due), deadline_due
    feed = [e.summary for e in ics.tracked_events(store, ALICE, D - timedelta(days=2))]
    missing = [what for what, hit in (("(a) the to-do assigned to Alice", any("record the demo" in s for s in feed)),
                                      ("(b) the team's deadline", any("Team Hack" in s for s in feed))) if not hit]
    assert missing == [], f"Alice's calendar feed lacks {missing}: {feed}"


def test_feed_alarms_for_a_todo_assigned_to_another_member(store):
    """PLAN §4: "A to-do reminder goes to its assignee". The reminder pass
    follows it (notify._for_member), but the calendar feed puts every to-do of
    the workspace in every member's calendar with VALARMs (ics.py:242-252 loops
    over ``t.checklist`` without ``_for_member``), so Alice's phone rings for
    Bob's to-do."""
    store.upsert_many([jam()])
    wid = team(store.db)
    ws = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)
    ws.track(UID, Status.REGISTERED)
    ws.add_todo(UID, "bob films the demo", D - timedelta(days=1), assignee_id=BOB)
    at = D - timedelta(days=1, hours=2)
    assert any("bob films the demo" in m.subject for m in collect(store, BOB, at, since=None))
    assert not any("bob films the demo" in m.subject for m in collect(store, ALICE, at, since=None))
    alarmed = [e.summary for e in ics.tracked_events(store, ALICE, D - timedelta(days=2))
               if "bob films the demo" in e.summary and e.alarm_before]
    assert alarmed == [], f"Alice's calendar alarms for Bob's to-do: {alarmed}"


# --- 9.2 x 8.4 x account deletion ----------------------------------------------------------------


def test_deleting_an_account_wipes_the_workspaces_entry_for_its_hand_added_listing(store):
    """The Phase 9 contract: deleting an account sets its notes in workspaces
    to "(deleted)" and keeps the workspace's data. But a hackathon the user
    added by hand and put on the team's board (members see it:
    Store.shared_with) goes with everything any member wrote about it:
    userdata.delete_user calls manual.purge (userdata.py:523), which deletes the
    tracking rows of every scope for that uid (manual.py:194-203, "nobody else
    could see them anyway", no longer true since 9.2)."""
    wid = team(store.db)
    h = manual.add(store, ALICE, ListingFields(title="Campus Hack", url="https://campus.example/hack",
                                               submission_deadline=D))
    Tracker(store.db, Scope.workspace(wid), actor_id=ALICE).track(h.uid, Status.REGISTERED)
    bob_board = Tracker(store.db, Scope.workspace(wid), actor_id=BOB)
    bob_board.append_note(h.uid, "Bob: I booked the room")
    bob_board.add_todo(h.uid, "print the poster", assignee_id=BOB)
    assert store.get_for(h.uid, BOB) is not None  # Bob sees the listing through the workspace

    userdata.delete_user(store.db, ALICE)

    kept = Tracker(store.db, Scope.workspace(wid), actor_id=BOB).get(h.uid)
    assert kept is not None, "the team's tracked hackathon, Bob's note and his to-do were deleted with Alice"
    assert [n.text for n in kept.note_entries] == ["Bob: I booked the room"]


# --- 9.5 x 9.2: the stats of a workspace's board -------------------------------------------------


def test_workspace_stats_hide_a_listing_the_workspace_shares(store):
    """Every member of a workspace sees a listing added by hand that the
    workspace tracks (Store.get_for / shared_with, PLAN §4), and its portfolio
    shows it; but the Stats page treats it as someone else's private listing:
    stats._rows only lets through owners {the viewer, the workspace}
    (stats.py:173-181), so Bob's "Wins and placements" lose the title and the
    theme counts lose its themes."""
    wid = team(store.db)
    h = manual.add(store, ALICE, ListingFields(title="Campus Hack", url="https://campus.example/hack",
                                               themes=["Robotics"], submission_deadline=D))
    board = Tracker(store.db, Scope.workspace(wid), actor_id=ALICE)
    board.track(h.uid, Status.REGISTERED)
    board.set_status(h.uid, Status.WON)
    board.update(h.uid, {"placement": "1st", "prize_won": "USD 500"})
    seen = store.get_for(h.uid, BOB)
    assert seen is not None and seen.title == "Campus Hack"
    s = stats.compute(store.db, Scope.workspace(wid), viewer_id=BOB, tz=UTC, tz_name="UTC", now=D)
    assert [(p.uid, p.title) for p in s.placements] == [(h.uid, "Campus Hack")]
    assert [t.name for t in s.themes] == ["Robotics"]


# --- 9.3: what quiet hours hold, and a mute or untrack in between ---------------------------------


def _upsert(store, monkeypatch, h, at):
    monkeypatch.setattr(store_mod, "utcnow", lambda: at)
    store.upsert_many([h])


@pytest.mark.parametrize("change", ["Bob mutes it", "the team untracks it", "Bob is removed from the workspace",
                                    "nothing changes"])
def test_an_alert_held_by_quiet_hours_is_sent_after_a_mute_untrack_or_removal(store, monkeypatch, change):
    """A moved alert that Bob's quiet hours hold is parked in notify_retry
    (notify.py:943-947 -> _keep_for_retry) and replayed verbatim when they end
    (notify.py:935-941 appends every retry without asking whether Bob still
    sees that hackathon on that board, or muted it since). set_muted promises
    "no reminders or moved alerts about it from that board"; PLAN §4: "a
    removed member loses access immediately", yet he is told about the team's
    board in the morning."""
    _upsert(store, monkeypatch, jam(registration_closes_at=D + timedelta(days=10)), T0 - timedelta(days=1))
    monkeypatch.setattr(workspaces, "utcnow", lambda: T0)  # Bob joined before the change (moved alerts check)
    wid = team(store.db)
    board = Scope.workspace(wid)
    Tracker(store.db, board, actor_id=ALICE).track(UID)
    p = Preferences(store.db, BOB)
    p.set("notify_telegram_chat", "222")
    p.set("quiet_hours", "22:00-08:00")
    sink = Sink()
    night = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)
    run_pass(store, night - timedelta(hours=1), CFG, channel_factory=sink.factory)
    _upsert(store, monkeypatch, jam(registration_closes_at=D + timedelta(days=12)), night - timedelta(minutes=5))
    run_pass(store, night, CFG, channel_factory=sink.factory)  # held for Bob
    assert sink.sent == []
    held = store.db.execute("SELECT key FROM notify_retry WHERE user_id = ?", (BOB,)).fetchall()
    assert [k for (k,) in held if k.startswith("moved:")], held  # kept for the morning
    if change == "Bob mutes it":
        notify.set_muted(store.db, BOB, board, UID, True)
    elif change == "the team untracks it":
        Tracker(store.db, board, actor_id=ALICE).untrack(UID)
    elif change == "Bob is removed from the workspace":
        workspaces.remove_member(store.db, ALICE, wid, BOB)
    run_pass(store, datetime(2026, 12, 3, 8, 0, tzinfo=UTC), CFG, channel_factory=sink.factory)
    if change == "nothing changes":  # the control: held, then sent when the hours end
        assert [m.subject for _, _, m in sink.sent if m.kind == "moved"] == ["📅 Deadline moved: Jam Hack"]
    else:
        assert [m.subject for _, _, m in sink.sent] == [], f"after {change}"


# --- budgets: PLAN §6, GET /api/tracked with 50 tracked runs at most 10 statements -----------------


def test_a_workspace_board_with_a_shared_listing_breaks_the_statement_budget(tmp_path, monkeypatch):
    """docs/PERFORMANCE.md says a workspace's board with 50 tracked runs 10
    statements, like your own. It does only while none of them is a listing
    added by hand: then View.listing_for asks for the viewer's own listings
    AND for the workspace-shared ones (deps.py:223, own_listings then
    shared_listings), on top of the membership check: 12."""
    import sqlite3

    from fastapi.testclient import TestClient

    from logr import accounts
    from logr.api import create_app
    from logr.auth import AuthConfig, OAuthProvider

    path = tmp_path / "b.db"
    s = Store(path)
    s.upsert_many([jam(f"b{i}", submission_deadline=datetime.now(UTC) + timedelta(days=5 + i % 20))
                   for i in range(49)])
    with s.db:
        for uid in (ALICE, BOB):
            s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                         (uid, "github", uid, uid, "2026-01-01T00:00:00Z"))
    bob_session = accounts.start_session(s.db, BOB)
    wid = team(s.db)
    board = Tracker(s.db, Scope.workspace(wid), actor_id=ALICE)
    for i in range(49):
        board.track(f"devpost:b{i}")
    own = manual.add(s, ALICE, ListingFields(title="Campus Hack", url="https://campus.example/hack",
                                             submission_deadline=datetime.now(UTC) + timedelta(days=3)))
    board.track(own.uid)
    s.close()
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    app = create_app(path, auth=AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh}))
    c = TestClient(app, cookies={"logr_session": bob_session})
    assert len(c.get("/api/tracked", params={"workspace_id": wid}).json()) == 50  # warm the listings cache
    log: list[str] = []
    real = sqlite3.connect

    def connect(*a, **kw):
        conn = real(*a, **kw)
        conn.set_trace_callback(log.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    got = c.get("/api/tracked", params={"workspace_id": wid}).json()
    assert {t["uid"]: (t["hackathon"] or {}).get("title") for t in got}[own.uid] == "Campus Hack"
    assert len(log) <= 10, "\n".join(q[:100] for q in log)


# --- 9.2 x moved alerts: a member who joins later -------------------------------------------------


def test_a_new_member_gets_moved_alerts_from_before_they_joined(store, monkeypatch):
    """Moved alerts are "changes since the previous pass, but never from before
    the user tracked it" (notify.py:1301): ``after = max(since, t.added_at)``.
    On a workspace's board ``added_at`` is when the TEAM tracked it, and a user
    the notification pass never visited (nothing on their own board, no alert:
    the usual new teammate) has no ``since``; so their first pass replays every
    date change since the team tracked each hackathon, from before they joined."""
    monkeypatch.setattr(workspaces, "utcnow", lambda: T0)
    _upsert(store, monkeypatch, jam(submission_deadline=D), T0 - timedelta(days=1))
    ws = workspaces.create(store.db, ALICE, "Team")
    Tracker(store.db, Scope.workspace(ws.id), actor_id=ALICE).track(UID, Status.REGISTERED)  # at T0
    moved_at = T0 + timedelta(days=5)
    _upsert(store, monkeypatch, jam(submission_deadline=D + timedelta(days=2)), moved_at)
    sink = Sink()
    Preferences(store.db, ALICE).set("notify_telegram_chat", "111")
    run_pass(store, moved_at + timedelta(hours=1), CFG, channel_factory=sink.factory)
    assert [(who, m.kind) for _, who, m in sink.sent] == [("111", "moved")]  # Alice heard of it then
    joined = T0 + timedelta(days=10)
    monkeypatch.setattr(workspaces, "utcnow", lambda: joined)
    _, token = workspaces.create_invite(store.db, ALICE, ws.id, role=Role.EDITOR)
    workspaces.accept(store.db, BOB, token)
    Preferences(store.db, BOB).set("notify_telegram_chat", "222")
    run_pass(store, joined + timedelta(hours=1), CFG, channel_factory=sink.factory)
    old_news = [m.subject for _, who, m in sink.sent if who == "222" and m.kind == "moved"]
    assert old_news == [], f"Bob joined on day 10 and was told of a day-5 change: {old_news}"


# --- 9.4: "results are out" for a hackathon listed on Devpost and elsewhere ------------------------


def test_no_results_alert_when_you_track_the_non_devpost_copy(store, monkeypatch):
    """Only Devpost says whether winners are announced; the merged listing
    takes it from the Devpost twin (dedupe.FILLED_FROM_TWINS), so the dashboard
    shows "winners announced" whichever copy you track. But the alert reads
    date_changes of only the tracked uid and the group's primary
    (notify._results_flip, notify.py:1713), never of the twin that recorded the
    flip: track the Devfolio copy of a hackathon also on Devpost (Devfolio wins
    the primary on equal precision) and "Results are out" never comes."""
    start = T0 + timedelta(days=2)
    devpost = Hackathon(source=Source.DEVPOST, source_id="jam", title="Team Jam", url="https://devpost.example/jam",
                        starts_at=start, submission_deadline=start + timedelta(days=2), winners_announced=False)
    devfolio = Hackathon(source=Source.DEVFOLIO, source_id="jam", title="Team Jam", url="https://devfolio.example/jam",
                         starts_at=start, submission_deadline=start + timedelta(days=2))
    _upsert(store, monkeypatch, devpost, T0 - timedelta(days=1))
    _upsert(store, monkeypatch, devfolio, T0 - timedelta(days=1))
    Tracker(store.db, Scope.user("local")).track("devfolio:jam", Status.SUBMITTED)
    Preferences(store.db, "local").set("notify_email", "me@example.com")
    announced = start + timedelta(days=10)
    _upsert(store, monkeypatch, devpost.model_copy(update={"winners_announced": True}), announced)
    best = notify._best_map(store)["devfolio:jam"]
    assert best.uid == "devfolio:jam" and best.winners_announced is True  # what the user is shown
    sink = Sink()
    run_pass(store, announced + timedelta(minutes=15), CFG, channel_factory=sink.factory)
    assert [m.subject for _, _, m in sink.sent if m.key.startswith("results:")] == ["🏆 Results are out: Team Jam"]


# --- 9.4 x reminders: editing a to-do -------------------------------------------------------------


def test_fixing_a_typo_in_a_todo_sends_its_reminder_again(store):
    """Phase 9.4 lets you edit a to-do's text. A reminder's key is
    ``rem:<uid>:<label>:<at>:<offset>`` and a to-do's label is ``todo: <text>``
    (notify._rem_key, notify.py:1196; tracking.upcoming), so after an edit the
    stage already sent no longer matches (``_stages_done_before`` looks the
    label up too): the same 1-day reminder comes a second time."""
    store.upsert_many([jam(submission_deadline=D + timedelta(days=30))])
    board = Tracker(store.db, Scope.user("local"))
    board.track(UID, Status.REGISTERED)
    item = board.add_todo(UID, "fnish the deck", D)
    p = Preferences(store.db, "local")
    p.set("notify_email", "me@example.com")
    p.set("remind_offsets", "1d")
    sink = Sink()
    run_pass(store, D - timedelta(hours=23), CFG, channel_factory=sink.factory)
    assert [m.subject for _, _, m in sink.sent] == ["⏰ Jam Hack — to-do due in 23 hours: fnish the deck"]
    board.edit_todo(UID, item.id, text="finish the deck")  # a typo fixed; same to-do, same due date
    run_pass(store, D - timedelta(hours=22), CFG, channel_factory=sink.factory)
    assert len(sink.sent) == 1, [m.subject for _, _, m in sink.sent]


# --- 9.3: quiet hours on the night the clocks go back ---------------------------------------------


def test_quiet_hours_end_in_the_past_in_the_repeated_hour(store):
    """On 1 Nov 2026 New York's 01:00-02:00 happens twice. In the second one,
    quiet hours "22:00-01:30" are taken to be on (the wall clock says 01:15)
    but to end at the FIRST 01:30, 05:30 UTC, already past
    (notify.quiet_until, notify.py:477: ``datetime.combine`` with fold=0).
    _held then measures the 1-hour margin from that past time, so a reminder
    for a deadline 45 minutes away is held instead of going now."""
    now = datetime(2026, 11, 1, 6, 15, tzinfo=UTC)  # 01:15 EST, the second 01:15
    store.upsert_many([jam(submission_deadline=now + timedelta(minutes=45))])
    Tracker(store.db, Scope.user("local")).track(UID, Status.REGISTERED)
    p = Preferences(store.db, "local")
    for k, v in {"tz": "America/New_York", "quiet_hours": "22:00-01:30", "remind_offsets": "1h",
                 "notify_email": "me@example.com"}.items():
        p.set(k, v)
    sink = Sink()
    run_pass(store, now, CFG, channel_factory=sink.factory)
    end = notify.quiet_until(p.all(), now)
    assert [m.subject for _, _, m in sink.sent] == ["⏰ Jam Hack — submission due in 45 minutes"], \
        f"held: quiet hours 'end' at {end:%H:%M} UTC, before now ({now:%H:%M} UTC)" if end else "held"


def test_quiet_hours_end_when_they_should_on_both_nights_the_clocks_change(store):
    """Both transitions of 2026 in New York. Back (1 Nov): in the first 01:15
    the end is the first 01:30, in the second the second one. Forward
    (8 Mar): 02:30 doesn't exist; the hours never end before it would have."""
    p = {"tz": "America/New_York", "quiet_hours": "22:00-01:30"}
    first, second = datetime(2026, 11, 1, 5, 15, tzinfo=UTC), datetime(2026, 11, 1, 6, 15, tzinfo=UTC)
    assert notify.quiet_until(p, first) == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert notify.quiet_until(p, second) == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    spring = {"tz": "America/New_York", "quiet_hours": "22:00-02:30"}
    end = notify.quiet_until(spring, datetime(2026, 3, 8, 6, 45, tzinfo=UTC))  # 01:45 EST, inside
    assert end is not None and end >= datetime(2026, 3, 8, 7, 0, tzinfo=UTC)  # 03:00 EDT, when 02:30 is gone
    assert notify.quiet_until(spring, datetime(2026, 3, 8, 7, 45, tzinfo=UTC)) is None  # 03:45 EDT: over


# --- suspicions checked: the portfolio's Markdown, and a digest with nowhere to go ------------------


def test_portfolio_markdown_doesnt_let_github_link_a_bare_address():
    """portfolio.md_text promises "a title can't ... add a link", but GitHub
    links a bare https://… or www.… (and a host name) in any table cell."""
    from logr import portfolio

    e = portfolio.Entry(uid="x:1", title="Win at https://evil.example/claim", url=None, organizer=None,
                        source="x", date=None, status="won", placement="1st, see www.evil.example",
                        prize_won="paid via evil.example", payout_status=None, results_at=None, links={},
                        team=["visit https://evil.example"], archived=False)
    md = portfolio.to_markdown([e])
    assert "https://" not in md and "www." not in md and "evil.example" not in md, md
    assert "Win at https" in md  # still readable


def test_a_digest_waits_for_a_channel_that_can_deliver_it(store, monkeypatch):
    """An alert digest for a user whose only channel can't be used yet (an
    email address not confirmed) used up the period: the windows moved on and
    those matches were never sent, even once the address was confirmed."""
    from logr import alerts
    from logr.searches import Filter, SavedSearches

    user = "github:9"
    on_at = datetime(2026, 12, 1, 10, tzinfo=UTC)
    s = SavedSearches(store.db, user)
    s.save("ai", Filter(themes=["AI"]))
    s.set_alert("ai", "daily", now=on_at)
    Preferences(store.db, user).set("notify_email", "me@example.com")  # not confirmed
    _upsert(store, monkeypatch, jam("ai1", themes=["AI"], submission_deadline=D + timedelta(days=60)),
            on_at + timedelta(hours=2))
    morning = datetime(2026, 12, 2, alerts.DIGEST_HOUR, tzinfo=UTC)
    sink = Sink()
    run_pass(store, morning, CFG, channel_factory=sink.factory)
    assert sink.sent == []
    with store.db:
        store.db.execute("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES (?,?,?)",
                         (user, "me@example.com", morning.isoformat()))
    run_pass(store, morning + timedelta(hours=1), CFG, channel_factory=sink.factory)
    assert [(name, m.kind) for name, _, m in sink.sent] == [("email", "digest")]
    assert "Ai1 Hack" in sink.sent[0][2].text


def test_a_todo_reminder_sent_before_keys_used_its_id_isnt_sent_again(store):
    """notify_sent rows written before to-do reminders were keyed by id hold
    the text: an upgrade in the middle of a reminder's window mustn't repeat it."""
    store.upsert_many([jam(submission_deadline=D + timedelta(days=30))])
    board = Tracker(store.db, Scope.user("local"))
    board.track(UID, Status.REGISTERED)
    board.add_todo(UID, "finish the deck", D)
    p = Preferences(store.db, "local")
    p.set("notify_email", "me@example.com")
    p.set("remind_offsets", "1d")
    notify.Outbox(store.db).mark_sent("local", f"rem:{UID}:todo: finish the deck:{D.isoformat()}:86400", "email",
                                      D - timedelta(hours=23))  # what an older version wrote
    sink = Sink()
    run_pass(store, D - timedelta(hours=22), CFG, channel_factory=sink.factory)
    assert sink.sent == []

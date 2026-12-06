"""Phase 9.3: notification controls (quiet hours, per-hackathon mutes, routing by
kind, HTML email with one-click unsubscribe, calendar alarms from the reminder
times, one SMTP connection per pass) and the ntfy and webhook channels.

Never touches the network: fake channels, a fake SMTP class, httpx transports
that record requests, and a patched resolver."""

from __future__ import annotations

import json
import smtplib
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from logr import netguard, notify, scheduler, tracking, unsubscribe
from logr import store as store_mod
from logr.ics import tracked_events
from logr.models import Hackathon, Source
from logr.notify import (
    ChannelError,
    EmailChannel,
    Message,
    NotifierConfig,
    NtfyChannel,
    WebhookChannel,
    channels_for,
    quiet_until,
    run_pass,
    set_muted,
    validate_pref,
)
from logr.scopes import Scope
from logr.searches import Filter, Preferences, SavedSearches
from logr.store import Store
from logr.tracking import Status, Tracker

T_TRACK = datetime(2026, 11, 1, 12, tzinfo=UTC)
D = datetime(2026, 12, 3, 10, tzinfo=UTC)  # the deadline in most tests
UID = "unstop:1"
PUBLIC = "93.184.216.34"
CFG = NotifierConfig()
ALICE, BOB = "github:1", "github:2"
SECRET = "s" * 40
BASE = "https://logr.example"


@pytest.fixture(autouse=True)
def _workspaces_on(monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    monkeypatch.delenv("LOGR_NOTIFY_ALLOW_HTTP", raising=False)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(tracking, "utcnow", lambda: T_TRACK)
    s = Store(tmp_path / "c.db")
    yield s
    s.close()


def hk(sid="1", title="Inceptrix 3.0", **kw):
    kw.setdefault("url", f"https://unstop.example/{sid}")
    return Hackathon(source=Source.UNSTOP, source_id=sid, title=title, **kw)


def upsert(store, monkeypatch, h, at):
    monkeypatch.setattr(store_mod, "utcnow", lambda: at)
    store.upsert_many([h])


class Sink:
    """channel_factory recording (channel, destination, Message)."""

    NAMES = (("email", "notify_email"), ("telegram", "notify_telegram_chat"), ("ntfy", "notify_ntfy"),
             ("webhook", "notify_webhook"))

    def __init__(self):
        self.sent: list[tuple[str, str, Message]] = []

    def factory(self, prefs, config):
        return [Fake(name, prefs[key], self) for name, key in self.NAMES if prefs.get(key)]

    def of(self, kind=None, channel=None, dest=None):
        return [m for c, d, m in self.sent if (kind is None or m.kind == kind)
                and (channel is None or c == channel) and (dest is None or d == dest)]


class Fake:
    def __init__(self, name, dest, sink):
        self.name, self.dest, self.sink = name, dest, sink

    def send(self, msg):
        self.sink.sent.append((self.name, self.dest, msg))


def prefs(user_id="local", **values):
    p = Preferences(store_db[0], user_id)
    for k, v in values.items():
        p.set(k, v)


store_db: list = [None]


@pytest.fixture(autouse=True)
def _db(store):
    store_db[0] = store.db


def track(store, uid=UID, user_id="local", scope=None, status=Status.INTERESTED):
    Tracker(store.db, scope or Scope.user(user_id), actor_id=user_id).track(uid, status)


def confirm(store, user_id, address):
    from logr import emailconfirm
    emailconfirm.confirm(store.db, emailconfirm.start(store.db, user_id, address))


def workspace(db, members):
    with db:
        wid = db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES ('team', ?, ?)",
                         (members[0], "2026-11-01T00:00:00Z")).lastrowid
        for i, u in enumerate(members):
            db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (?,?,?,?)",
                       (wid, u, "owner" if i == 0 else "editor", f"2026-11-0{i + 1}T00:00:00Z"))
    return Scope.workspace(wid)


# --- validation of the new preferences ------------------------------------------------------------


@pytest.mark.parametrize("key,value,expected", [
    ("quiet_hours", "22:00-07:00", "22:00-07:00"),
    ("quiet_hours", " 7:30 - 9:05 ", "07:30-09:05"),
    ("notify_routes", "digest=email; reminder=telegram,email", "reminder=email,telegram;digest=email"),
    ("notify_routes", "moved=none;account=all", "moved=none"),
    ("notify_routes", "reminder=all", ""),
    ("notify_ntfy", "https://ntfy.sh/logr-Alerts_42", "https://ntfy.sh/logr-Alerts_42"),
    ("notify_ntfy", "https://example.com/ntfy/mytopic", "https://example.com/ntfy/mytopic"),
    ("notify_webhook", "https://hooks.slack.com/services/T0/B0/xyz", "https://hooks.slack.com/services/T0/B0/xyz"),
    ("notify_webhook_format", "slack", "slack"),
    ("notify_webhook_format", " JSON ", "json"),
])
def test_new_prefs_validate(key, value, expected):
    assert validate_pref(key, value) == expected


@pytest.mark.parametrize("key,value", [
    ("quiet_hours", "22:00"),
    ("quiet_hours", "25:00-07:00"),
    ("quiet_hours", "22:00-22:00"),
    ("quiet_hours", "ten-six"),
    ("notify_routes", "reminders=email"),
    ("notify_routes", "reminder=pigeon"),
    ("notify_routes", "reminder"),
    ("notify_routes", "reminder=email;reminder=telegram"),
    ("notify_ntfy", "http://ntfy.sh/topic"),
    ("notify_ntfy", "https://ntfy.sh/"),
    ("notify_ntfy", "https://ntfy.sh/a/b?x=1"),
    ("notify_ntfy", "https://ntfy.sh/bad topic"),
    ("notify_ntfy", "https://127.0.0.1/topic"),
    ("notify_webhook", "http://hooks.example.com/x"),
    ("notify_webhook", "https://169.254.169.254/latest"),
    ("notify_webhook", "https://user:pw@hooks.example.com/x"),
    ("notify_webhook", "https://localhost/x"),
    ("notify_webhook_format", "xml"),
])
def test_new_prefs_refused(key, value):
    with pytest.raises(ValueError) as e:
        validate_pref(key, value)
    assert "SECRETPATH" not in str(e.value)


@pytest.mark.parametrize("value", ["24:00-07:00", "22:60-07:00", "22:00-07:75"])
def test_quiet_hours_out_of_range_say_why(value):
    with pytest.raises(ValueError, match="hours go from 00 to 23"):
        validate_pref("quiet_hours", value)


def test_http_for_ntfy_and_webhooks_only_when_the_operator_allows_it(monkeypatch):
    with pytest.raises(ValueError):
        validate_pref("notify_ntfy", "http://ntfy.home.example/topic")
    monkeypatch.setenv("LOGR_NOTIFY_ALLOW_HTTP", "on")
    assert validate_pref("notify_ntfy", "http://ntfy.home.example/topic") == "http://ntfy.home.example/topic"
    assert NotifierConfig.from_env({"LOGR_NOTIFY_ALLOW_HTTP": "on"}).allow_http is True
    assert NotifierConfig.from_env({}).allow_http is False
    with pytest.raises(ValueError):
        NotifierConfig.from_env({"LOGR_NOTIFY_ALLOW_HTTP": "maybe"})


def test_channel_urls_are_secrets():
    from logr.searches import PREF_KEYS, SECRET_PREF_KEYS
    for key in ("notify_ntfy", "notify_webhook"):
        assert key in SECRET_PREF_KEYS and key in PREF_KEYS and key in notify.VALIDATED_PREF_KEYS
    for key in ("quiet_hours", "notify_routes", "notify_webhook_format"):
        assert key in PREF_KEYS and key in notify.VALIDATED_PREF_KEYS
    assert "xyz9" in notify.mask_secret("https://hooks.slack.com/services/T0/B0/abcdxyz9")
    assert "services" not in notify.mask_secret("https://hooks.slack.com/services/T0/B0/abcdxyz9")


# --- quiet hours ----------------------------------------------------------------------------------


def test_quiet_until_in_the_users_timezone():
    p = {"quiet_hours": "22:00-07:00", "tz": "Asia/Kolkata"}  # UTC+5:30
    assert quiet_until(p, datetime(2026, 12, 2, 17, 0, tzinfo=UTC)) == datetime(2026, 12, 3, 1, 30, tzinfo=UTC)
    assert quiet_until(p, datetime(2026, 12, 2, 0, 0, tzinfo=UTC)) == datetime(2026, 12, 2, 1, 30, tzinfo=UTC)
    assert quiet_until(p, datetime(2026, 12, 2, 1, 30, tzinfo=UTC)) is None  # 07:00 there: over
    assert quiet_until(p, datetime(2026, 12, 2, 10, 0, tzinfo=UTC)) is None
    assert quiet_until({"quiet_hours": "13:00-15:00"}, datetime(2026, 12, 2, 14, tzinfo=UTC)) == \
        datetime(2026, 12, 2, 15, tzinfo=UTC)
    assert quiet_until({}, datetime(2026, 12, 2, 14, tzinfo=UTC)) is None
    assert quiet_until({"quiet_hours": "garbage"}, datetime(2026, 12, 2, 14, tzinfo=UTC)) is None


def test_a_reminder_held_by_quiet_hours_is_sent_when_they_end(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    track(store)
    prefs(notify_email="me@example.com", remind_offsets="3h", quiet_hours="22:00-08:00")
    sink = Sink()
    run_pass(store, D - timedelta(hours=3), CFG, channel_factory=sink.factory)  # 07:00: quiet
    assert sink.sent == []
    run_pass(store, D - timedelta(hours=2, minutes=30), CFG, channel_factory=sink.factory)  # 07:30: quiet
    assert sink.sent == []
    run_pass(store, D - timedelta(hours=2), CFG, channel_factory=sink.factory)  # 08:00: over
    [m] = sink.of("reminder")
    assert "in 2 hours" in m.subject
    run_pass(store, D - timedelta(hours=1), CFG, channel_factory=sink.factory)
    assert len(sink.sent) == 1


def test_quiet_hours_never_hold_a_reminder_past_its_deadline(store, monkeypatch):
    """Quiet hours end at 08:00 and the deadline is 08:30: waiting would leave
    too little time (the next pass might come after it), so it goes now."""
    deadline = datetime(2026, 12, 3, 8, 30, tzinfo=UTC)
    upsert(store, monkeypatch, hk(registration_closes_at=deadline), T_TRACK)
    track(store)
    prefs(notify_email="me@example.com", remind_offsets="3h", quiet_hours="22:00-08:00")
    sink = Sink()
    run_pass(store, deadline - timedelta(hours=3), CFG, channel_factory=sink.factory)  # 05:30, quiet
    [m] = sink.of("reminder")
    assert "in 3 hours" in m.subject


def test_a_reminder_is_held_only_while_quiet_hours_leave_the_margin(store, monkeypatch):
    deadline = datetime(2026, 12, 3, 8, 0, tzinfo=UTC) + notify.QUIET_MARGIN  # exactly the margin after 08:00
    upsert(store, monkeypatch, hk(registration_closes_at=deadline), T_TRACK)
    track(store)
    prefs(notify_email="me@example.com", remind_offsets="6h", quiet_hours="22:00-08:00")
    sink = Sink()
    run_pass(store, deadline - timedelta(hours=6), CFG, channel_factory=sink.factory)
    assert sink.sent == []  # it can wait: 08:00 is still a margin before the deadline
    run_pass(store, datetime(2026, 12, 3, 8, 0, tzinfo=UTC), CFG, channel_factory=sink.factory)
    assert len(sink.of("reminder")) == 1


def test_a_moved_alert_during_quiet_hours_comes_after_them_once(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D + timedelta(days=10)), T_TRACK - timedelta(days=1))
    track(store)
    prefs(notify_email="me@example.com", quiet_hours="22:00-08:00")
    sink = Sink()
    night = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)
    run_pass(store, night - timedelta(hours=1), CFG, channel_factory=sink.factory)  # before the move
    upsert(store, monkeypatch, hk(registration_closes_at=D + timedelta(days=12)), night - timedelta(minutes=5))
    run_pass(store, night, CFG, channel_factory=sink.factory)
    run_pass(store, night + timedelta(hours=4), CFG, channel_factory=sink.factory)
    assert sink.sent == []
    run_pass(store, datetime(2026, 12, 3, 8, 0, tzinfo=UTC), CFG, channel_factory=sink.factory)
    run_pass(store, datetime(2026, 12, 3, 8, 15, tzinfo=UTC), CFG, channel_factory=sink.factory)
    [m] = sink.of("moved")
    assert "moved" in m.text


def test_a_digest_waits_for_quiet_hours_to_end(store, monkeypatch):
    s = SavedSearches(store.db, "local")
    s.save("ai", Filter(themes=["AI"]), alert="instant", now=D - timedelta(days=1))
    prefs(notify_email="me@example.com", quiet_hours="22:00-08:00")
    upsert(store, monkeypatch, hk("9", "AI Jam", themes=["AI"], submission_deadline=D + timedelta(days=20)),
           datetime(2026, 12, 2, 23, 0, tzinfo=UTC))
    sink = Sink()
    run_pass(store, datetime(2026, 12, 2, 23, 30, tzinfo=UTC), CFG, channel_factory=sink.factory)
    assert sink.sent == []
    run_pass(store, datetime(2026, 12, 3, 8, 0, tzinfo=UTC), CFG, channel_factory=sink.factory)
    assert len(sink.of("digest")) == 1


def test_matches_found_during_quiet_hours_come_as_one_digest(store, monkeypatch):
    """Two syncs at night each add a match for an instant alert: one digest at 08:00, not two."""
    SavedSearches(store.db, "local").save("ai", Filter(themes=["AI"]), alert="instant", now=D - timedelta(days=1))
    prefs(notify_email="me@example.com", quiet_hours="22:00-08:00")
    sink = Sink()
    for i, at in enumerate((datetime(2026, 12, 2, 23, tzinfo=UTC), datetime(2026, 12, 3, 2, tzinfo=UTC))):
        jam = hk(f"9{i}", f"AI Jam {i}", themes=["AI"], submission_deadline=D + timedelta(days=20))
        upsert(store, monkeypatch, jam, at)
        run_pass(store, at + timedelta(minutes=15), CFG, channel_factory=sink.factory)
    assert sink.sent == []
    run_pass(store, datetime(2026, 12, 3, 8, 0, tzinfo=UTC), CFG, channel_factory=sink.factory)
    run_pass(store, datetime(2026, 12, 3, 8, 15, tzinfo=UTC), CFG, channel_factory=sink.factory)
    [m] = sink.of("digest")
    assert "AI Jam 0" in m.text and "AI Jam 1" in m.text


def test_a_deadline_moved_into_quiet_hours_is_announced_at_once(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D + timedelta(days=10)), T_TRACK - timedelta(days=1))
    track(store)
    prefs(notify_email="me@example.com", quiet_hours="22:00-08:00", remind_offsets="30m")
    sink = Sink()
    night = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)
    run_pass(store, night - timedelta(hours=1), CFG, channel_factory=sink.factory)
    soon = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)  # before the quiet hours end
    upsert(store, monkeypatch, hk(registration_closes_at=soon), night - timedelta(minutes=5))
    run_pass(store, night, CFG, channel_factory=sink.factory)
    assert len(sink.of("moved")) == 1


def test_a_retried_alert_keeps_its_deadline_through_quiet_hours(store, monkeypatch):
    """A moved alert that failed just before quiet hours, about a deadline
    inside them, is retried during them: holding it would miss the deadline."""
    upsert(store, monkeypatch, hk(registration_closes_at=D + timedelta(days=10)), T_TRACK - timedelta(days=1))
    track(store)
    prefs(notify_email="me@example.com", quiet_hours="22:00-08:00", remind_offsets="30m")
    evening = datetime(2026, 12, 2, 21, 50, tzinfo=UTC)
    run_pass(store, evening - timedelta(hours=1), CFG, channel_factory=lambda p, c: [])
    upsert(store, monkeypatch, hk(registration_closes_at=datetime(2026, 12, 3, 6, 0, tzinfo=UTC)),
           evening - timedelta(minutes=5))
    sent: list[Message] = []
    down = [True]

    class Flaky:
        name = "email"

        def send(self, msg):
            if down[0]:
                down[0] = False
                raise ChannelError("email: down")
            sent.append(msg)

    assert run_pass(store, evening, CFG, channel_factory=lambda p, c: [Flaky()]).failed
    run_pass(store, evening + timedelta(minutes=15), CFG, channel_factory=lambda p, c: [Flaky()])  # 22:05, quiet
    assert [m.kind for m in sent] == ["moved"]


# --- per-hackathon mute ----------------------------------------------------------------------------


def test_mute_silences_reminders_and_moved_alerts_for_that_hackathon(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK - timedelta(days=1))
    upsert(store, monkeypatch, hk("2", "Other Jam", registration_closes_at=D), T_TRACK - timedelta(days=1))
    track(store)
    track(store, "unstop:2")
    prefs(notify_email="me@example.com")
    assert set_muted(store.db, "local", Scope.user("local"), UID, True) is True
    upsert(store, monkeypatch, hk(registration_closes_at=D + timedelta(hours=1)), T_TRACK + timedelta(days=1))
    sink = Sink()
    run_pass(store, D - timedelta(hours=2), CFG, channel_factory=sink.factory)
    assert [m.uid for _, _, m in sink.sent] == ["unstop:2"]
    assert set_muted(store.db, "local", Scope.user("local"), UID, False) is True
    run_pass(store, D - timedelta(hours=1, minutes=30), CFG, channel_factory=sink.factory)
    assert [m.uid for m in sink.of("reminder")] == ["unstop:2", UID]


def test_a_workspace_mute_is_per_member(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    ws = workspace(store.db, [ALICE, BOB])
    track(store, scope=ws, user_id=ALICE)
    for u, addr in ((ALICE, "alice@example.com"), (BOB, "bob@example.com")):
        prefs(u, notify_email=addr)
        confirm(store, u, addr)
    set_muted(store.db, ALICE, ws, UID, True)
    sink = Sink()
    run_pass(store, D - timedelta(hours=2), CFG, channel_factory=sink.factory)
    assert [d for _, d, _ in sink.sent] == ["bob@example.com"]


def test_a_mute_on_one_board_leaves_the_same_hackathon_on_another(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    ws = workspace(store.db, [ALICE])
    track(store, scope=ws, user_id=ALICE)
    track(store, user_id=ALICE)
    prefs(ALICE, notify_email="alice@example.com")
    confirm(store, ALICE, "alice@example.com")
    set_muted(store.db, ALICE, ws, UID, True)
    sink = Sink()
    run_pass(store, D - timedelta(hours=2), CFG, channel_factory=sink.factory)
    assert len(sink.of("reminder")) == 1


def test_muted_hackathons_have_no_calendar_alarms(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    upsert(store, monkeypatch, hk("2", "Other Jam", registration_closes_at=D), T_TRACK)
    track(store)
    track(store, "unstop:2")
    set_muted(store.db, "local", Scope.user("local"), UID, True)
    events = {e.uid: e for e in tracked_events(store, "local", D - timedelta(days=2))}
    assert events["unstop:1/registration-closes@logr"].alarm_before in (None, [])
    assert events["unstop:2/registration-closes@logr"].alarm_before


def test_mutes_are_limited(store, monkeypatch):
    monkeypatch.setattr(notify.limits, "MUTES_MAX", 2)
    for i in range(2):
        set_muted(store.db, "local", Scope.user("local"), f"x:{i}", True)
    with pytest.raises(notify.limits.LimitReached):
        set_muted(store.db, "local", Scope.user("local"), "x:9", True)
    assert set_muted(store.db, "local", Scope.user("local"), "x:0", True) is False  # already: no new row


# --- routing by kind --------------------------------------------------------------------------------


def test_routes_send_each_kind_only_to_its_channels(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK - timedelta(days=1))
    track(store)
    s = SavedSearches(store.db, "local")
    s.save("ai", Filter(themes=["AI"]), alert="instant", now=T_TRACK)
    upsert(store, monkeypatch, hk("9", "AI Jam", themes=["AI"], submission_deadline=D + timedelta(days=20)),
           T_TRACK + timedelta(hours=1))
    upsert(store, monkeypatch, hk(registration_closes_at=D + timedelta(hours=1)), T_TRACK + timedelta(days=1))
    prefs(notify_email="me@example.com", notify_ntfy="https://ntfy.sh/mytopic",
          notify_routes="reminder=ntfy;digest=email;moved=none")
    sink = Sink()
    run_pass(store, D - timedelta(hours=2), CFG, channel_factory=sink.factory)
    assert {(c, m.kind) for c, _, m in sink.sent} == {("ntfy", "reminder"), ("email", "digest")}
    # nothing waits for a channel its kind isn't routed to
    assert store.db.execute("SELECT COUNT(*) FROM notify_retry").fetchone()[0] == 0


def test_health_alerts_follow_the_account_route(store, monkeypatch):
    store.db.execute("INSERT INTO sync_runs (source, started_at, finished_at, fetched, error)"
                     " VALUES ('devpost', '2026-12-01T00:00:00Z', '2026-12-01T00:01:00Z', 0, 'boom')")
    store.db.commit()
    prefs("admin", notify_email="admin@example.com", notify_ntfy="https://ntfy.sh/adm",
          notify_routes="account=ntfy")
    confirm(store, "admin", "admin@example.com")
    sink = Sink()
    run_pass(store, D, CFG, admins=["admin"], channel_factory=sink.factory)
    assert {c for c, _, m in sink.sent if m.kind == "health"} == {"ntfy"}


# --- email: HTML part, List-Unsubscribe, one connection --------------------------------------------


class FakeSMTP:
    instances: list = []
    disconnect_next = False

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port
        self.calls, self.sent = [], []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append("login")

    def send_message(self, msg):
        if FakeSMTP.disconnect_next:
            FakeSMTP.disconnect_next = False
            raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
        self.calls.append("send_message")
        self.sent.append(msg)


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.disconnect_next = False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def smtp_cfg(**kw):
    base = dict(smtp_host="smtp.example.com", smtp_user="bot@example.com", smtp_password="pw")
    base.update(kw)
    return NotifierConfig(**base)


def sent_mails(fake):
    return [m for s in fake.instances for m in s.sent]


EVIL = Message(kind="reminder", key="k", subject="<script>alert(1)</script> Jam — closes in 1 day",
               text="Jam <b>bold</b> & co: closes in 1 day.\nLink: https://unstop.example/1?a=1&b=<2>\n"
                    "Rules <i>here</i>: https://unstop.example/rules\n"
                    "Not a link: javascript:alert(1)", url="https://unstop.example/1", uid=UID)


def test_email_has_a_text_part_and_an_escaped_html_part(fake_smtp):
    EmailChannel(smtp_cfg(), "me@example.com").send(EVIL)
    [m] = sent_mails(fake_smtp)
    assert m.get_content_type() == "multipart/alternative"
    text = m.get_body(("plain",)).get_content()
    html = m.get_body(("html",)).get_content()
    assert "Jam <b>bold</b> & co" in text  # the text part is the plain text, untouched
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<b>bold</b>" not in html and "&lt;b&gt;bold&lt;/b&gt;" in html
    assert 'href="https://unstop.example/1?a=1&amp;b=&lt;2&gt;"' in html
    assert "Rules &lt;i&gt;here&lt;/i&gt;: <a href=" in html  # text before a link is escaped too
    assert 'href="javascript' not in html


def test_reminder_email_carries_one_click_unsubscribe(fake_smtp):
    cfg = smtp_cfg(base_url=BASE, unsubscribe_secret=SECRET)
    msg = notify.with_unsubscribe(EVIL, "github:7", cfg)
    EmailChannel(cfg, "me@example.com").send(msg)
    [m] = sent_mails(fake_smtp)
    header = m["List-Unsubscribe"]
    assert header.startswith(f"<{BASE}/api/unsubscribe?token=") and header.endswith(">")
    assert m["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    token = header[len(f"<{BASE}/api/unsubscribe?token="):-1]
    assert unsubscribe.read(SECRET, token) == ("github:7", "reminder")
    assert "github:7" not in header and "github" not in token
    assert f"{BASE}/unsubscribe/?token={token}" in m.get_body(("plain",)).get_content()
    assert f"{BASE}/settings/" in m.get_body(("html",)).get_content()


@pytest.mark.parametrize("kind", ["test", "confirm"])
def test_no_unsubscribe_on_test_and_confirmation_mail(fake_smtp, kind):
    cfg = smtp_cfg(base_url=BASE, unsubscribe_secret=SECRET)
    msg = notify.with_unsubscribe(Message(kind=kind, key="t", subject="s", text="t"), "github:7", cfg)
    EmailChannel(cfg, "me@example.com").send(msg)
    [m] = sent_mails(fake_smtp)
    assert m["List-Unsubscribe"] is None and m["List-Unsubscribe-Post"] is None


def test_no_unsubscribe_without_a_secret_or_base_url(fake_smtp):
    for cfg in (smtp_cfg(base_url=BASE), smtp_cfg(unsubscribe_secret=SECRET)):
        EmailChannel(cfg, "me@example.com").send(notify.with_unsubscribe(EVIL, "github:7", cfg))
    assert all(m["List-Unsubscribe"] is None for m in sent_mails(fake_smtp))


def many_users(store, monkeypatch, n):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    for i in range(n):
        u = f"github:{100 + i}"
        track(store, user_id=u)
        prefs(u, notify_email=f"u{i}@example.com")
        confirm(store, u, f"u{i}@example.com")


def test_one_smtp_connection_for_every_email_of_a_pass(store, monkeypatch, fake_smtp):
    many_users(store, monkeypatch, 3)
    rep = run_pass(store, D - timedelta(hours=2), smtp_cfg())
    assert rep.sent == 3 and len(fake_smtp.instances) == 1
    [conn] = fake_smtp.instances
    assert conn.calls == ["starttls", "login", "send_message", "send_message", "send_message", "quit"]
    assert sorted(m["To"] for m in conn.sent) == ["u0@example.com", "u1@example.com", "u2@example.com"]


def test_large_passes_send_in_batches(store, monkeypatch, fake_smtp):
    many_users(store, monkeypatch, 5)
    rep = run_pass(store, D - timedelta(hours=2), smtp_cfg(smtp_batch=2))
    assert rep.sent == 5 and [len(s.sent) for s in fake_smtp.instances] == [2, 2, 1]
    assert all(s.calls[-1] == "quit" for s in fake_smtp.instances)


def test_a_dropped_connection_is_reopened_once(store, monkeypatch, fake_smtp):
    many_users(store, monkeypatch, 2)
    fake_smtp.disconnect_next = True
    rep = run_pass(store, D - timedelta(hours=2), smtp_cfg())
    assert rep.sent == 2 and rep.failed == [] and len(sent_mails(fake_smtp)) == 2


def test_smtp_batch_from_env():
    assert NotifierConfig.from_env({}).smtp_batch == notify.SMTP_BATCH
    assert NotifierConfig.from_env({"LOGR_SMTP_BATCH": "25"}).smtp_batch == 25
    for bad in ("0", "-3", "lots"):
        with pytest.raises(ValueError):
            NotifierConfig.from_env({"LOGR_SMTP_BATCH": bad})


def test_the_pass_adds_the_unsubscribe_token_for_its_user(store, monkeypatch, fake_smtp):
    many_users(store, monkeypatch, 1)
    run_pass(store, D - timedelta(hours=2), smtp_cfg(base_url=BASE, unsubscribe_secret=SECRET))
    [m] = sent_mails(fake_smtp)
    token = m["List-Unsubscribe"].split("token=")[1].rstrip(">")
    assert unsubscribe.read(SECRET, token) == ("github:100", "reminder")


# --- ntfy and webhooks ----------------------------------------------------------------------------


class Recorder(httpx.BaseTransport):
    def __init__(self, status=200):
        self.requests: list[httpx.Request] = []
        self.status = status

    def handle_request(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, text="{}")


def resolve_to(*ips):
    return lambda host, port: list(ips)


MSG = Message(kind="reminder", key="k", subject="⏰ Jam & co — closes in 1 day",
              text="Jam: closes in 1 day.\nLink: https://unstop.example/1", url="https://unstop.example/1", uid=UID)


def test_ntfy_publishes_json_to_the_server(monkeypatch):
    tr = Recorder()
    NtfyChannel("https://ntfy.example.com/sub/path/mytopic", transport=tr, resolver=resolve_to(PUBLIC)).send(MSG)
    [req] = tr.requests
    assert req.url.host == PUBLIC and req.headers["host"] == "ntfy.example.com"
    assert req.url.raw_path == b"/sub/path/"
    body = json.loads(req.content)
    assert body["topic"] == "mytopic" and body["title"] == MSG.subject
    assert body["message"] == MSG.text and body["click"] == "https://unstop.example/1"


def test_webhook_json_and_slack_formats():
    tr = Recorder()
    WebhookChannel("https://hooks.example.com/in/abc", transport=tr, resolver=resolve_to(PUBLIC)).send(MSG)
    WebhookChannel("https://hooks.example.com/in/abc", "slack", transport=tr, resolver=resolve_to(PUBLIC)).send(MSG)
    plain, slack = (json.loads(r.content) for r in tr.requests)
    assert plain == {"kind": "reminder", "subject": MSG.subject, "text": MSG.text, "url": MSG.url,
                     "hackathon_uid": UID}
    assert slack == {"text": "*⏰ Jam &amp; co — closes in 1 day*\nJam: closes in 1 day.\n"
                             "Link: https://unstop.example/1"}
    assert all(r.headers["content-type"] == "application/json" for r in tr.requests)


@pytest.mark.parametrize("ip", ["10.0.0.5", "169.254.169.254", "127.0.0.1", "::1", "100.64.3.4"])
def test_a_channel_url_that_leads_inside_is_refused_at_send_time(ip):
    tr = Recorder()
    for ch in (NtfyChannel("https://ntfy.example.com/topic", transport=tr, resolver=resolve_to(ip)),
               WebhookChannel("https://hooks.example.com/SECRETPATH", transport=tr, resolver=resolve_to(ip))):
        with pytest.raises(ChannelError) as e:
            ch.send(MSG)
        assert "SECRETPATH" not in str(e.value) and str(e.value).startswith(f"{ch.name}: ")
    assert tr.requests == []


def test_http_channel_addresses_need_the_operator_setting_at_send_time():
    tr = Recorder()
    for ch in (WebhookChannel("http://hooks.example.com/x", transport=tr, resolver=resolve_to(PUBLIC)),
               NtfyChannel("http://ntfy.example.com/t", transport=tr, resolver=resolve_to(PUBLIC))):
        with pytest.raises(ChannelError, match="https://"):
            ch.send(MSG)
    assert tr.requests == []
    WebhookChannel("http://hooks.example.com/x", allow_http=True, transport=tr, resolver=resolve_to(PUBLIC)).send(MSG)
    NtfyChannel("http://ntfy.example.com/t", allow_http=True, transport=tr, resolver=resolve_to(PUBLIC)).send(MSG)
    assert [r.url.scheme for r in tr.requests] == ["http", "http"]


def test_channel_http_errors_never_echo_the_url():
    for status in (301, 404, 500):
        ch = WebhookChannel("https://hooks.example.com/SECRETPATH", transport=Recorder(status),
                            resolver=resolve_to(PUBLIC))
        with pytest.raises(ChannelError) as e:
            ch.send(MSG)
        assert "SECRETPATH" not in str(e.value)


def test_channels_for_builds_ntfy_and_webhook():
    chans = channels_for({"notify_ntfy": "https://ntfy.sh/t1", "notify_webhook": "https://hooks.example.com/x",
                          "notify_webhook_format": "slack"}, CFG)
    assert [c.name for c in chans] == ["ntfy", "webhook"]
    assert chans[1].format == "slack"
    assert channels_for({"notify_webhook": "https://10.0.0.1/x"}, CFG) == []  # stored before a stricter check


def test_a_failing_webhook_never_blocks_other_users(store, monkeypatch):
    """Alice's webhook leads into the server's network; Bob's ntfy works."""
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    for u in (ALICE, BOB):
        track(store, user_id=u)
    prefs(ALICE, notify_webhook="https://evil.example/hook")
    prefs(BOB, notify_ntfy="https://ntfy.example.com/bob")
    tr = Recorder()
    monkeypatch.setattr(netguard, "system_resolver",
                        lambda host, port: ["10.0.0.1"] if host == "evil.example" else [PUBLIC])
    monkeypatch.setattr(netguard, "_new_transport", lambda: tr)
    rep = run_pass(store, D - timedelta(hours=2), CFG)
    assert rep.sent == 1 and len(tr.requests) == 1 and tr.requests[0].headers["host"] == "ntfy.example.com"
    assert rep.failed and rep.failed[0].startswith(f"{ALICE}/webhook: webhook: ")


def test_a_dead_webhook_is_tried_once_per_pass(store, monkeypatch):
    """Each try can take the full timeout: after one failure the user's other
    messages for that channel wait for the next pass (email still goes)."""
    for sid in ("1", "2", "3"):
        upsert(store, monkeypatch, hk(sid, f"Jam {sid}", registration_closes_at=D), T_TRACK)
        track(store, f"unstop:{sid}")
    tries: list[str] = []
    sink = Sink()

    class Dead:
        name = "webhook"

        def send(self, msg):
            tries.append(msg.key)
            raise ChannelError("webhook: network error (ConnectTimeout)")

    rep = run_pass(store, D - timedelta(hours=2), CFG,
                   channel_factory=lambda p, c: [Fake("email", "me@example.com", sink), Dead()])
    assert len(tries) == 1 and len(rep.failed) == 1 and len(sink.of("reminder")) == 3


def test_send_test_covers_the_new_channels():
    sink = Sink()
    res = notify.send_test({"notify_ntfy": "https://ntfy.sh/t", "notify_webhook": "https://hooks.example.com/x"},
                           CFG, channel_factory=sink.factory)
    assert res == {"ntfy": "ok", "webhook": "ok"}


# --- calendar alarms from the reminder times ----------------------------------------------------------


def test_calendar_alarms_follow_the_users_reminder_times(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    track(store)
    [ev] = [e for e in tracked_events(store, "local", D - timedelta(days=5)) if "registration" in e.uid]
    assert ev.alarm_before == [1440, 180]  # unset: the calendar's usual two
    prefs(remind_offsets="2d,90m")
    [ev] = [e for e in tracked_events(store, "local", D - timedelta(days=5)) if "registration" in e.uid]
    assert ev.alarm_before == [2880, 90]


# --- the scheduler runs a pass right after a sync -------------------------------------------------------


def _sched(tmp_path, added):
    ran: list[tuple[str, datetime]] = []
    s = scheduler.Scheduler(tmp_path / "s.db", sync_every=timedelta(hours=6), notify_every=timedelta(minutes=15),
                            initial_sync_delay=timedelta(minutes=1),
                            sync_fn=lambda now: ran.append(("sync", now)) or added,
                            notify_fn=lambda now: ran.append(("notify", now)))
    return s, ran


def test_a_sync_that_added_listings_is_followed_by_a_notification_pass(tmp_path):
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    s, ran = _sched(tmp_path, 3)  # the sync job returns how many listings it added
    s.tick(t0)
    s.tick(t0 + timedelta(minutes=1))  # the first sync
    assert s.next_due() == t0 + timedelta(minutes=1)
    s.tick(t0 + timedelta(minutes=1))
    assert [name for name, _ in ran] == ["notify", "sync", "notify"]


def test_a_sync_that_added_nothing_leaves_the_schedule_alone(tmp_path):
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    s, ran = _sched(tmp_path, 0)
    s.tick(t0)
    s.tick(t0 + timedelta(minutes=1))
    assert s.next_due() == t0 + timedelta(minutes=15)
    assert [name for name, _ in ran] == ["notify", "sync"]


def test_the_default_sync_job_reports_how_many_listings_it_added():
    from logr.sync import SourceReport

    class R:
        def __init__(self, created):
            self.created = created

    reports = [SourceReport(Source.DEVPOST, 5, R(2), None),  # type: ignore[arg-type]
               SourceReport(Source.UNSTOP, 1, None, "boom"),
               SourceReport(Source.MLH, 4, R(1), None)]  # type: ignore[arg-type]
    assert scheduler.added_by(reports) == 3
    assert scheduler.added_by([]) == 0


# --- export, import and account deletion ----------------------------------------------------------------


def _alice_with_controls(store, monkeypatch):
    upsert(store, monkeypatch, hk(registration_closes_at=D), T_TRACK)
    ws = workspace(store.db, [ALICE])
    track(store, user_id=ALICE)
    track(store, scope=ws, user_id=ALICE)
    set_muted(store.db, ALICE, Scope.user(ALICE), UID, True)
    set_muted(store.db, ALICE, ws, UID, True)
    prefs(ALICE, quiet_hours="22:00-07:00", notify_routes="digest=email", notify_ntfy="https://ntfy.sh/t1",
          notify_webhook="https://hooks.example.com/in/abc", notify_webhook_format="slack")
    SavedSearches(store.db, ALICE).save("ai", Filter(themes=["AI"]), alert="daily", now=T_TRACK)
    return ws


def test_controls_are_in_the_export_and_import_back(store, monkeypatch):
    from logr import userdata
    _alice_with_controls(store, monkeypatch)
    data = json.loads(json.dumps(userdata.export_user(store.db, ALICE)))
    assert data["tables"]["tracked_mutes"] == [{"uid": UID}]  # her own board's; the workspace's stays there
    assert {r["key"]: r["value"] for r in data["tables"]["preferences"]}["quiet_hours"] == "22:00-07:00"
    counts = userdata.import_user(store.db, data, BOB)
    assert counts["tracked_mutes"] == 1
    assert notify.mutes_of(store.db, BOB) == {(Scope.user(BOB).key, UID)}
    p = Preferences(store.db, BOB).all()
    assert (p["quiet_hours"], p["notify_routes"], p["notify_webhook_format"]) == ("22:00-07:00", "digest=email",
                                                                                 "slack")
    assert SavedSearches(store.db, BOB).alerts() == {"ai": "daily"}


def _set_pref(d, key, value):
    for r in d["tables"]["preferences"]:
        if r["key"] == key:
            r["value"] = value


@pytest.mark.parametrize("edit", [
    lambda d: d["tables"]["tracked_mutes"].append({"uid": 5}),
    lambda d: d["tables"]["tracked_mutes"].append({"uid": UID, "scope_id": "w:1"}),
    lambda d: _set_pref(d, "notify_webhook", "https://10.0.0.1/x"),
    lambda d: _set_pref(d, "quiet_hours", "9-5"),
])
def test_an_edited_export_is_checked_like_the_settings(store, monkeypatch, edit):
    from logr import userdata
    _alice_with_controls(store, monkeypatch)
    data = json.loads(json.dumps(userdata.export_user(store.db, ALICE)))
    edit(data)
    with pytest.raises(userdata.BadExport):
        userdata.import_user(store.db, data, BOB)


def test_too_many_mutes_in_a_file_are_refused(store, monkeypatch):
    from logr import userdata
    monkeypatch.setattr(notify.limits, "MUTES_MAX", 2)
    data = {"format": "logr-export", "version": 2, "tables": {"tracked_mutes": [{"uid": f"x:{i}"} for i in range(3)]}}
    with pytest.raises(userdata.BadExport, match="muted"):
        userdata.import_user(store.db, data, BOB)


def test_deleting_the_account_deletes_every_mute(store, monkeypatch):
    from logr import userdata
    _alice_with_controls(store, monkeypatch)
    userdata.delete_user(store.db, ALICE)
    assert store.db.execute("SELECT COUNT(*) FROM tracked_mutes").fetchone()[0] == 0

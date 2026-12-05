"""Phase 9.1: saved-search alerts sent as digests (logr.alerts, through notify.run_pass).

Done when: a daily-alert search sends exactly one digest after a sync that adds
matches, and none otherwise."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from logr import alerts, discovery, notify
from logr import store as store_mod
from logr.models import Hackathon, Mode, Source
from logr.notify import NotifierConfig, Outbox, run_pass
from logr.searches import Filter, Preferences, SavedSearches
from logr.store import Store

T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)  # a Tuesday; the alert is turned on here
SYNC = T0 + timedelta(hours=2)  # a sync adds listings
NEXT_MORNING = datetime(2026, 12, 2, alerts.DIGEST_HOUR, tzinfo=UTC)
FAR = datetime(2027, 3, 1, tzinfo=UTC)
CFG = NotifierConfig()


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "a.db")
    yield s
    s.close()


def hk(sid: str, title: str, *, source=Source.DEVPOST, **kw) -> Hackathon:
    kw.setdefault("submission_deadline", FAR)
    kw.setdefault("url", f"https://{source.value}.example/{sid}")
    return Hackathon(source=source, source_id=sid, title=title, **kw)


def sync(store: Store, monkeypatch, at: datetime, *items: Hackathon) -> None:
    """What a sync does to the catalog: the listings are first seen at ``at``."""
    monkeypatch.setattr(store_mod, "utcnow", lambda: at)
    store.upsert_many(list(items))


class Sink:
    def __init__(self):
        self.sent: list[tuple[str, str, notify.Message]] = []
        self.failing: set[str] = set()

    def factory(self, prefs, config):
        out = []
        for name, key in (("email", "notify_email"), ("telegram", "notify_telegram_chat")):
            if prefs.get(key):
                out.append(Fake(name, prefs[key], self))
        return out

    def digests(self, dest=None):
        return [m for _, d, m in self.sent if m.kind == "digest" and (dest is None or d == dest)]


class Fake:
    def __init__(self, name, dest, sink):
        self.name, self.dest, self.sink = name, dest, sink

    def send(self, msg):
        if self.name in self.sink.failing:
            raise notify.ChannelError(f"{self.name}: down")
        self.sink.sent.append((self.name, self.dest, msg))


def alert_user(store, *, user_id="local", name="ai", alert="daily", at=T0, f=None, **prefs):
    s = SavedSearches(store.db, user_id)
    s.save(name, f or Filter(themes=["AI"]))
    s.set_alert(name, alert, now=at)
    p = Preferences(store.db, user_id)
    for k, v in {"notify_email": "me@example.com", **prefs}.items():
        p.set(k, v)
    return s


def run(store, now, sink, **kw):
    return run_pass(store, now, CFG, channel_factory=sink.factory, **kw)


# --- saving a search keeps its alert (INSERT OR REPLACE reset it) --------------------------------


def test_saving_a_search_again_keeps_its_alert_and_window(store):
    s = SavedSearches(store.db, "local")
    s.save("ai", Filter(themes=["AI"]))
    assert s.alert("ai") == ("off", None)
    s.set_alert("ai", "daily", now=T0)
    s.save("ai", Filter(themes=["AI"], modes=[Mode.ONLINE]))  # edit the filter
    assert s.alert("ai") == ("daily", T0)
    assert s.get("ai") == Filter(themes=["AI"], modes=[Mode.ONLINE])


def test_save_can_set_the_alert_and_turning_it_on_starts_the_window(store):
    s = SavedSearches(store.db, "local")
    s.save("ai", Filter(themes=["AI"]), alert="weekly", now=T0)
    assert s.alert("ai") == ("weekly", T0)
    s.set_alert("ai", "daily", now=T0 + timedelta(days=3))  # weekly -> daily keeps the window
    assert s.alert("ai") == ("daily", T0)
    s.set_alert("ai", "off", now=T0 + timedelta(days=4))
    assert s.alert("ai") == ("off", None)
    s.set_alert("ai", "instant", now=T0 + timedelta(days=5))  # on again: only what's new from now
    assert s.alert("ai") == ("instant", T0 + timedelta(days=5))


@pytest.mark.parametrize("bad", ["hourly", "", "DAILY ", None])
def test_bad_alert_values_are_refused(store, bad):
    s = SavedSearches(store.db, "local")
    s.save("ai", Filter(themes=["AI"]))
    with pytest.raises(ValueError):
        s.set_alert("ai", bad, now=T0)
    assert s.set_alert("nope", "daily", now=T0) is False


# --- the done-when -------------------------------------------------------------------------------


def test_daily_alert_sends_exactly_one_digest_after_a_sync_that_adds_matches(store, monkeypatch):
    alert_user(store)
    sink = Sink()
    sync(store, monkeypatch, SYNC, hk("a1", "AI Agents Jam", themes=["AI"]), hk("w1", "Web Jam", themes=["Web"]))
    run(store, SYNC + timedelta(minutes=15), sink)  # the same day: a daily digest waits for the morning
    assert sink.digests() == []
    run(store, NEXT_MORNING, sink)
    [d] = sink.digests()
    assert "AI Agents Jam" in d.text and "Web Jam" not in d.text and "https://devpost.example/a1" in d.text
    assert "ai" in d.subject
    for later in (NEXT_MORNING + timedelta(minutes=15), NEXT_MORNING + timedelta(hours=6)):
        run(store, later, sink)
    assert len(sink.digests()) == 1
    # the next morning, nothing new matched: no digest
    sync(store, monkeypatch, NEXT_MORNING + timedelta(hours=3), hk("w2", "Another Web Jam", themes=["Web"]))
    run(store, NEXT_MORNING + timedelta(days=1), sink)
    assert len(sink.digests()) == 1


def test_no_digest_when_nothing_matches_but_the_period_is_used_up(store, monkeypatch):
    alert_user(store)
    sink = Sink()
    sync(store, monkeypatch, SYNC, hk("w1", "Web Jam", themes=["Web"]))
    run(store, NEXT_MORNING, sink)
    assert sink.digests() == []
    assert SavedSearches(store.db, "local").alert("ai") == ("daily", NEXT_MORNING)
    # a match later that day waits for tomorrow's digest, not this one
    sync(store, monkeypatch, NEXT_MORNING + timedelta(hours=2), hk("a1", "AI Jam", themes=["AI"]))
    run(store, NEXT_MORNING + timedelta(hours=3), sink)
    assert sink.digests() == []
    run(store, NEXT_MORNING + timedelta(days=1), sink)
    assert [("AI Jam" in d.text) for d in sink.digests()] == [True]


def test_listings_seen_before_the_alert_was_turned_on_are_not_sent(store, monkeypatch):
    sync(store, monkeypatch, T0 - timedelta(days=2), hk("old", "Old AI Jam", themes=["AI"]))
    alert_user(store)
    sink = Sink()
    run(store, NEXT_MORNING, sink)
    assert sink.digests() == []


def test_instant_alert_after_each_sync_that_adds_matches(store, monkeypatch):
    alert_user(store, alert="instant")
    sink = Sink()
    run(store, T0 + timedelta(minutes=15), sink)
    assert sink.digests() == []
    sync(store, monkeypatch, SYNC, hk("a1", "AI One", themes=["AI"]))
    run(store, SYNC + timedelta(minutes=1), sink)
    assert [("AI One" in d.text) for d in sink.digests()] == [True]
    run(store, SYNC + timedelta(minutes=16), sink)
    assert len(sink.digests()) == 1
    sync(store, monkeypatch, SYNC + timedelta(hours=6), hk("a2", "AI Two", themes=["AI"]))
    run(store, SYNC + timedelta(hours=6, minutes=1), sink)
    second = sink.digests()[1]
    assert "AI Two" in second.text and "AI One" not in second.text


def test_weekly_alert_waits_for_monday_morning_in_the_users_timezone(store, monkeypatch):
    alert_user(store, alert="weekly", tz="Asia/Kolkata")
    sink = Sink()
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    # Monday 7 Dec 2026, 08:00 in Kolkata is 02:30 UTC
    monday = datetime(2026, 12, 7, 2, 30, tzinfo=UTC)
    run(store, monday - timedelta(minutes=1), sink)
    run(store, NEXT_MORNING, sink)
    assert sink.digests() == []
    run(store, monday, sink)
    assert len(sink.digests()) == 1


def test_daily_boundary_is_the_users_local_morning(store, monkeypatch):
    # turned on at 05:00 New York time; 08:00 there is 13:00 UTC in December
    alert_user(store, tz="America/New_York")
    sink = Sink()
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    run(store, datetime(2026, 12, 1, 12, 59, tzinfo=UTC), sink)
    assert sink.digests() == []
    run(store, datetime(2026, 12, 1, 13, 0, tzinfo=UTC), sink)
    assert len(sink.digests()) == 1


# --- one digest per user per period --------------------------------------------------------------


def test_several_searches_make_one_digest_and_a_listing_appears_once(store, monkeypatch):
    s = alert_user(store, name="ai")
    s.save("online", Filter(modes=[Mode.ONLINE]), alert="daily", now=T0)
    s.save("quiet", Filter(themes=["Biology"]), alert="daily", now=T0)
    sync(store, monkeypatch, SYNC, hk("a1", "AI Online Jam", themes=["AI"], mode=Mode.ONLINE),
         hk("o1", "Online Web Jam", themes=["Web"], mode=Mode.ONLINE))
    sink = Sink()
    run(store, NEXT_MORNING, sink)
    [d] = sink.digests()
    assert d.text.count("AI Online Jam") == 1 and "Online Web Jam" in d.text
    assert "quiet" not in d.text  # a search with nothing new isn't listed


def test_instant_and_daily_due_together_are_one_message(store, monkeypatch):
    s = alert_user(store, name="ai", alert="daily")
    s.save("web", Filter(themes=["Web"]), alert="instant", now=T0)
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]), hk("w1", "Web Jam", themes=["Web"]))
    sink = Sink()
    run(store, NEXT_MORNING, sink)  # the first pass after the sync is also the daily boundary
    [d] = sink.digests()
    assert "AI Jam" in d.text and "Web Jam" in d.text


# --- what counts as a match ----------------------------------------------------------------------


def test_hidden_private_and_disabled_source_listings_are_left_out(store, monkeypatch, tmp_path):
    alert_user(store, user_id="github:1")
    from logr import emailconfirm
    emailconfirm.confirm(store.db, emailconfirm.start(store.db, "github:1", "me@example.com"))
    sync(store, monkeypatch, SYNC,
         hk("ok", "AI Visible", themes=["AI"]),
         hk("hid", "AI Hidden", themes=["AI"]),
         hk("mine", "AI Someone Elses", source=Source.MANUAL, themes=["AI"], owner="u:github:2"),
         hk("u1", "AI Disabled Source", source=Source.UNSTOP, themes=["AI"]))
    discovery.NotInterested(store.db, "github:1").add("devpost:hid")
    monkeypatch.setenv("LOGR_SOURCES", "devpost")
    s2 = Store(tmp_path / "a.db")  # LOGR_SOURCES is read when a Store opens
    try:
        sink = Sink()
        run(s2, NEXT_MORNING, sink)
    finally:
        s2.close()
    [d] = sink.digests()
    assert "AI Visible" in d.text
    for gone in ("AI Hidden", "AI Someone Elses", "AI Disabled Source"):
        assert gone not in d.text


def test_a_listing_merged_with_an_older_twin_is_not_new(store, monkeypatch):
    alert_user(store)
    sync(store, monkeypatch, T0 - timedelta(days=3), hk("x", "AI Twin Jam", themes=["AI"]))
    sync(store, monkeypatch, SYNC, hk("x", "AI Twin Jam", source=Source.DEVFOLIO, themes=["AI"]))
    sink = Sink()
    run(store, NEXT_MORNING, sink)
    assert sink.digests() == []


def test_closed_listings_do_not_match(store, monkeypatch):
    alert_user(store)
    sync(store, monkeypatch, SYNC, hk("c", "AI Closed", themes=["AI"], submission_deadline=SYNC + timedelta(hours=1)))
    sink = Sink()
    run(store, NEXT_MORNING, sink)
    assert sink.digests() == []


# --- who is visited, and delivery -----------------------------------------------------------------


def test_a_user_who_tracks_nothing_gets_digests(store, monkeypatch):
    alert_user(store, user_id="github:9", notify_telegram_chat="42")
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    sink = Sink()
    rep = run(store, NEXT_MORNING, sink)
    assert rep.users == 1 and [d for _, d, _ in sink.sent] == ["42"]


def test_a_disabled_account_gets_no_digest(store, monkeypatch):
    alert_user(store, user_id="github:9", notify_telegram_chat="42")
    with store.db:
        store.db.execute("INSERT INTO users (id, provider, login, name, created_at, disabled_at)"
                         " VALUES ('github:9','github','x','X','2026-01-01T00:00:00Z','2026-11-01T00:00:00Z')")
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    sink = Sink()
    assert run(store, NEXT_MORNING, sink).users == 0 and sink.sent == []


def test_a_failed_channel_gets_the_same_digest_next_pass_and_the_other_is_not_repeated(store, monkeypatch):
    alert_user(store, notify_telegram_chat="42")
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    sink = Sink()
    sink.failing = {"email"}
    rep = run(store, NEXT_MORNING, sink)
    assert [c for c, _, _ in sink.sent] == ["telegram"] and rep.failed == ["local/email: email: down"]
    sync(store, monkeypatch, NEXT_MORNING + timedelta(minutes=5), hk("a2", "AI Later", themes=["AI"]))
    sink.failing = set()
    run(store, NEXT_MORNING + timedelta(minutes=15), sink)
    assert [c for c, _, _ in sink.sent] == ["telegram", "email"]
    assert sink.sent[1][2].key == sink.sent[0][2].key and "AI Later" not in sink.sent[1][2].text
    run(store, NEXT_MORNING + timedelta(minutes=30), sink)
    assert len(sink.sent) == 2


def test_a_claimed_digest_survives_a_crash_before_sending(store, monkeypatch):
    """The window moves and the digest is queued in one transaction, so a pass
    that dies before sending neither loses it nor builds it twice."""
    alert_user(store)
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))

    class Crash(BaseException):  # the process dies mid-send (a kill, not a channel error)
        pass

    def crash(prefs, config):
        class Dies:
            name = "email"

            def send(self, msg):
                raise Crash()
        return [Dies()]

    with pytest.raises(Crash):
        run_pass(store, NEXT_MORNING, CFG, channel_factory=crash)
    sink = Sink()
    run(store, NEXT_MORNING + timedelta(minutes=15), sink)
    run(store, NEXT_MORNING + timedelta(minutes=30), sink)
    assert [("AI Jam" in d.text) for d in sink.digests()] == [True]


def test_overlapping_passes_send_one_digest(store, monkeypatch, tmp_path):
    alert_user(store)
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    sink, other = Sink(), Store(tmp_path / "a.db")
    reports = []

    class Overlapping(Fake):
        def send(self, msg):
            if not reports:
                reports.append(run_pass(other, NEXT_MORNING, CFG, channel_factory=sink.factory))
            super().send(msg)

    run_pass(store, NEXT_MORNING, CFG,
             channel_factory=lambda p, c: [Overlapping(ch.name, ch.dest, sink) for ch in sink.factory(p, c)])
    other.close()
    assert len(sink.digests()) == 1 and reports[0].busy


def test_dry_run_shows_the_digest_and_claims_nothing(store, monkeypatch):
    alert_user(store)
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    sink = Sink()
    rep = run(store, NEXT_MORNING, sink, dry_run=True)
    assert sink.sent == [] and [m.kind for _, _, m in rep.would_send] == ["digest"]
    assert SavedSearches(store.db, "local").alert("ai") == ("daily", T0)
    run(store, NEXT_MORNING, sink)
    assert len(sink.digests()) == 1


def test_digest_lists_at_most_the_limit_per_search_and_counts_the_rest(store, monkeypatch):
    alert_user(store)
    n = alerts.DIGEST_ITEMS + 3
    sync(store, monkeypatch, SYNC, *(hk(f"a{i}", f"AI Jam {i:02d}", themes=["AI"]) for i in range(n)))
    sink = Sink()
    run(store, NEXT_MORNING, sink)
    [d] = sink.digests()
    assert sum(f"AI Jam {i:02d}" in d.text for i in range(n)) == alerts.DIGEST_ITEMS
    assert "and 3 more" in d.text


def test_digest_text_links_the_dashboard_when_the_base_url_is_set(store, monkeypatch):
    alert_user(store)
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    sink = Sink()
    run_pass(store, NEXT_MORNING, NotifierConfig(base_url="https://logr.example"), channel_factory=sink.factory)
    [d] = sink.digests()
    assert "https://logr.example/?saved=ai" in d.text
    assert "https://logr.example/hackathon/?uid=devpost%3Aa1" in d.text


def test_an_imported_search_with_an_alert_starts_its_window_at_the_first_pass(store, monkeypatch):
    sync(store, monkeypatch, T0, hk("old", "AI Old", themes=["AI"]))
    s = SavedSearches(store.db, "local")
    s.save("ai", Filter(themes=["AI"]))
    with store.db:  # what an import writes: the alert, without the bookkeeping
        store.db.execute("UPDATE saved_searches SET alert='instant', alert_sent_at=NULL")
    Preferences(store.db, "local").set("notify_email", "me@example.com")
    sink = Sink()
    run(store, SYNC, sink)
    assert sink.digests() == [] and s.alert("ai") == ("instant", SYNC)
    sync(store, monkeypatch, SYNC + timedelta(minutes=5), hk("new", "AI New", themes=["AI"]))
    run(store, SYNC + timedelta(minutes=15), sink)
    assert ["AI New" in d.text and "AI Old" not in d.text for d in sink.digests()] == [True]


def test_outbox_records_the_digest_as_sent(store, monkeypatch):
    alert_user(store)
    sync(store, monkeypatch, SYNC, hk("a1", "AI Jam", themes=["AI"]))
    sink = Sink()
    run(store, NEXT_MORNING, sink)
    [d] = sink.digests()
    assert Outbox(store.db).was_sent("local", d.key, "email")
    assert store.db.execute("SELECT COUNT(*) FROM notify_retry").fetchone()[0] == 0


def test_a_window_that_moved_since_it_was_read_is_not_claimed(store):
    """The pass reads the searches, then claims them; if the user changed the
    alert in between (or another pass claimed it), the claim is refused and
    the user's change stands."""
    alert_user(store)
    [stale] = alerts.alert_searches(store.db, "local")
    s = SavedSearches(store.db, "local")
    s.set_alert("ai", "off", now=SYNC)
    s.set_alert("ai", "daily", now=SYNC + timedelta(minutes=1))
    with store.db:
        assert alerts.move_windows(store.db, "local", [stale], NEXT_MORNING) is False
    assert s.alert("ai") == ("daily", SYNC + timedelta(minutes=1))
    [fresh] = alerts.alert_searches(store.db, "local")
    with store.db:
        assert alerts.move_windows(store.db, "local", [fresh], NEXT_MORNING) is True
    assert s.alert("ai") == ("daily", NEXT_MORNING)

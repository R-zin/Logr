"""logr.retention: what's pruned, and what must never be."""

from datetime import UTC, datetime, timedelta

import pytest

from logr import notify, retention
from logr.models import Hackathon, Source
from logr.notify import Outbox, collect, run_pass
from logr.scopes import Scope
from logr.store import Store
from logr.tracking import Tracker

NOW = datetime(2027, 6, 1, 12, tzinfo=UTC)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def hk(sid, **kw):
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=f"H {sid}", url=f"https://{sid}.example", **kw)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "r.db")
    yield s
    s.close()


def delist(store, uid, at):
    store.db.execute("UPDATE hackathons SET delisted_at=? WHERE uid=?", (iso(at), uid))
    store.db.commit()


def test_sent_log_outlives_every_reminder_it_guards():
    # A key may go only once its deadline (≤ MAX_OFFSET after sending, plus a
    # refined date's REFINE_WINDOW) is well past.
    assert timedelta(days=retention.SENT_DAYS) > notify.MAX_OFFSET + notify.REFINE_WINDOW + timedelta(days=7)


def test_old_notify_sent_rows_go(store):
    ob = Outbox(store.db)
    ob.mark_sent("u", "rem:old", "email", NOW - timedelta(days=91))
    ob.mark_sent("u", "rem:recent", "email", NOW - timedelta(days=89))
    got = retention.prune(store.db, NOW)
    assert got.notify_sent == 1
    assert [r[0] for r in store.db.execute("SELECT key FROM notify_sent")] == ["rem:recent"]


def test_health_alert_of_a_sources_latest_run_is_kept(store):
    # The source hasn't run since its last failure 100 days ago. Pruning the key
    # would make the next pass send the same health alert again.
    run = store.start_run(Source.DEVPOST)
    store.finish_run(run, fetched=0, result=None, error="HTTP 500")
    old = store.start_run(Source.UNSTOP)
    store.finish_run(old, fetched=0, result=None, error="HTTP 500")
    newer = store.start_run(Source.UNSTOP)
    store.finish_run(newer, fetched=5, result=None, error=None)
    ob = Outbox(store.db)
    for key in (f"health:error:devpost:{run}", f"health:error:unstop:{old}"):
        ob.mark_sent("local", key, "email", NOW - timedelta(days=100))
    retention.prune(store.db, NOW)
    assert [r[0] for r in store.db.execute("SELECT key FROM notify_sent")] == [f"health:error:devpost:{run}"]


def test_pruned_reminders_are_not_sent_again(store, monkeypatch):
    # End to end: a reminder sent long ago, its key pruned, another pass: nothing.
    store.upsert_many([hk("a", registration_closes_at=NOW - timedelta(days=95, hours=-20))])
    Tracker(store.db, Scope.user("local")).track("devpost:a")
    sent = []

    class Ch:
        name = "email"

        def send(self, msg):
            sent.append(msg.subject)

    at = NOW - timedelta(days=96)  # 20 hours before that deadline
    run_pass(store, at, notify.NotifierConfig(), channel_factory=lambda p, c: [Ch()])
    assert len(sent) == 1
    assert retention.prune(store.db, NOW).notify_sent == 1
    run_pass(store, NOW, notify.NotifierConfig(), channel_factory=lambda p, c: [Ch()])
    assert collect(store, "local", NOW, since=None) == [] and len(sent) == 1


def test_delisted_listings_lose_their_cache_then_go_unless_tracked(store):
    store.upsert_many([hk("old"), hk("tracked"), hk("month"), hk("live")])
    for uid in ("devpost:old", "devpost:tracked", "devpost:month", "devpost:live"):
        store.save_enrichment(uid, {"themes": ["x"]})
        store.db.execute("INSERT INTO date_changes (uid, field, old_value, new_value, changed_at) VALUES (?,?,?,?,?)",
                         (uid, "starts_at", None, "2027-01-01", iso(NOW - timedelta(days=400))))
    store.db.commit()
    Tracker(store.db, Scope.user("someone")).track("devpost:tracked")
    delist(store, "devpost:old", NOW - timedelta(days=366))
    delist(store, "devpost:tracked", NOW - timedelta(days=500))
    delist(store, "devpost:month", NOW - timedelta(days=31))

    got = retention.prune(store.db, NOW)
    assert (got.listings, got.date_changes) == (1, 1)
    assert got.enrichments == 2  # "tracked" and "month" (old's went with the listing)
    assert {h.uid for h in store.all(include_delisted=True)} == {"devpost:tracked", "devpost:month", "devpost:live"}
    assert store.get_enrichment("devpost:live") is not None
    assert store.get_enrichment("devpost:month") is None
    assert {r[0] for r in store.db.execute("SELECT uid FROM date_changes")} == {
        "devpost:tracked", "devpost:month", "devpost:live"}


def test_dry_run_changes_nothing(store):
    Outbox(store.db).mark_sent("u", "rem:old", "email", NOW - timedelta(days=200))
    assert retention.prune(store.db, NOW, dry_run=True).notify_sent == 1
    assert store.db.execute("SELECT COUNT(*) FROM notify_sent").fetchone()[0] == 1


def test_cli_prune_and_scheduled_sync_prune(tmp_path, capsys, monkeypatch):
    from logr import cli, scheduler
    from logr import sync as sync_mod

    db = tmp_path / "c.db"
    s = Store(db)
    Outbox(s.db).mark_sent("u", "rem:old", "email", datetime.now(UTC) - timedelta(days=200))
    Outbox(s.db).mark_sent("u", "rem:older", "email", datetime.now(UTC) - timedelta(days=300))
    s.close()
    assert cli.main(["--db", str(db), "prune", "--dry-run"]) == 0
    assert "Would remove 2 sent-notification records" in capsys.readouterr().out
    monkeypatch.setattr(sync_mod, "sync", lambda *a, **kw: [])
    scheduler.default_sync_fn(db)(datetime.now(UTC))
    assert cli.main(["--db", str(db), "prune"]) == 0
    assert "Removed 0 sent-notification records" in capsys.readouterr().out

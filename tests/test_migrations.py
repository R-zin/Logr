"""logr.migrations: numbered steps tracked by PRAGMA user_version."""

import sqlite3

import pytest

from logr import migrations
from logr.ics import FeedTokens
from logr.migrations import Migration, SchemaTooNew
from logr.notify import Outbox
from logr.searches import Preferences, SavedSearches
from logr.store import Store
from logr.tracking import Tracker

TABLES = {
    "hackathons", "date_changes", "enrichments", "sync_runs", "users", "tracked", "tracked_status_history",
    "tracked_team", "tracked_checklist", "saved_searches", "preferences", "feed_tokens", "notify_sent",
    "notify_state", "notify_retry", "scheduler_state", "locks", "sessions", "invites", "email_addresses",
    "catalog_version", "suggestions", "not_interested",
}


def tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def test_new_store_has_every_table_at_the_latest_version(tmp_path):
    s = Store(tmp_path / "a.db")
    assert migrations.version(s.db) == migrations.latest() >= 1
    assert tables(s.db) == TABLES


def test_reopening_runs_no_schema_statements(tmp_path):
    # Every request opens a Store and builds per-user objects; that used to
    # re-run every CREATE TABLE IF NOT EXISTS each time.
    Store(tmp_path / "a.db").close()
    s = Store(tmp_path / "a.db")
    seen = []
    s.db.set_trace_callback(seen.append)
    Tracker(s.db, "u")
    SavedSearches(s.db, "u")
    Preferences(s.db, "u")
    Outbox(s.db)
    FeedTokens(s.db)
    assert seen == ["PRAGMA user_version"] * 5


def test_phase1_database_is_upgraded_to_the_fresh_schema(tmp_path):
    old = sqlite3.connect(tmp_path / "v1.db")
    old.executescript("""
        CREATE TABLE hackathons (uid TEXT PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL,
          title TEXT NOT NULL, url TEXT NOT NULL, registration_closes_at TEXT, submission_deadline TEXT,
          starts_at TEXT, data TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL);
        CREATE TABLE sync_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
          started_at TEXT NOT NULL, finished_at TEXT, fetched INTEGER DEFAULT 0, created INTEGER DEFAULT 0,
          updated INTEGER DEFAULT 0, error TEXT);
    """)
    old.close()
    up, fresh = Store(tmp_path / "v1.db"), Store(tmp_path / "fresh.db")

    def cols(db, t):
        return sorted((r[1], r[2], r[3], r[4]) for r in db.execute(f"PRAGMA table_info({t})"))

    assert migrations.version(up.db) == migrations.latest()
    for t in TABLES:
        assert cols(up.db, t) == cols(fresh.db, t), t


def test_database_from_a_newer_logr_is_refused(tmp_path):
    db = sqlite3.connect(tmp_path / "new.db")
    db.execute(f"PRAGMA user_version = {migrations.latest() + 1}")
    db.close()
    with pytest.raises(SchemaTooNew, match="upgrade Logr"):
        Store(tmp_path / "new.db")


def test_failed_step_leaves_nothing_behind(tmp_path, monkeypatch):
    Store(tmp_path / "a.db").close()

    def half_done(db):
        db.execute("CREATE TABLE half (x)")
        db.execute("ALTER TABLE hackathons ADD COLUMN half TEXT")
        raise RuntimeError("step failed")

    monkeypatch.setattr(migrations, "STEPS", [*migrations.STEPS, Migration(migrations.latest() + 1, "x", half_done)])
    db = sqlite3.connect(tmp_path / "a.db")
    with pytest.raises(RuntimeError, match="step failed"):
        migrations.migrate(db)
    assert migrations.version(db) == migrations.latest() - 1
    assert "half" not in tables(db)
    assert "half" not in {r[1] for r in db.execute("PRAGMA table_info(hackathons)")}


def test_steps_apply_in_order_once(tmp_path, monkeypatch):
    Store(tmp_path / "a.db").close()
    ran = []
    base = migrations.latest()
    monkeypatch.setattr(migrations, "STEPS", [
        *migrations.STEPS,
        Migration(base + 1, "a", lambda db: ran.append(base + 1)),
        Migration(base + 2, "b", lambda db: ran.append(base + 2)),
    ])
    db = sqlite3.connect(tmp_path / "a.db")
    assert migrations.migrate(db) == [base + 1, base + 2]
    assert migrations.migrate(db) == []
    assert ran == [base + 1, base + 2] and migrations.version(db) == base + 2


def test_statements_ignore_semicolons_in_comments():
    sql = "CREATE TABLE a (x TEXT -- one; two\n);\n-- trailing comment\n"
    assert list(migrations.statements(sql)) == ["CREATE TABLE a (x TEXT -- one; two\n);"]
    with pytest.raises(ValueError):
        list(migrations.statements("CREATE TABLE b (x"))


def test_v2_database_with_users_upgrades_to_sessions(tmp_path, monkeypatch):
    # A Phase 6 database: its users keep their rows and become enabled accounts.
    db = sqlite3.connect(tmp_path / "v2.db")
    monkeypatch.setattr(migrations, "STEPS", migrations.STEPS[:2])
    migrations.migrate(db)
    db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES ('github:1','github','a','A','t')")
    db.commit()
    monkeypatch.undo()
    assert migrations.migrate(db) == [3, 4, 5, 6]
    assert db.execute("SELECT id, disabled_at FROM users").fetchall() == [("github:1", None)]
    assert {"sessions", "invites"} <= tables(db)


def test_v3_database_upgrades_to_email_confirmation(tmp_path, monkeypatch):
    # A database that already ran step 3 (accounts) gets step 4 on its own;
    # rows already in notify_sent were real deliveries.
    db = sqlite3.connect(tmp_path / "v3.db")
    monkeypatch.setattr(migrations, "STEPS", migrations.STEPS[:3])
    migrations.migrate(db)
    assert "email_addresses" not in tables(db)
    db.execute("INSERT INTO notify_sent (user_id, key, channel, sent_at)"
               " VALUES ('u','k','email','2026-01-01T00:00:00Z')")
    db.commit()
    monkeypatch.undo()
    assert migrations.migrate(db) == [4, 5, 6]
    assert "email_addresses" in tables(db)
    assert db.execute("SELECT suppressed FROM notify_sent").fetchall() == [(0,)]


def test_v4_database_with_listings_gets_a_working_catalog_version(tmp_path, monkeypatch):
    # Step 5 adds the row and triggers to a database that already has listings;
    # from then on every listing write moves the version (logr.catalog).
    db = sqlite3.connect(tmp_path / "v4.db")
    monkeypatch.setattr(migrations, "STEPS", migrations.STEPS[:4])
    migrations.migrate(db)
    db.execute("INSERT INTO hackathons (uid, source, source_id, title, url, data, first_seen_at, last_seen_at)"
               " VALUES ('devpost:a','devpost','a','A','https://a','{}','t','t')")
    db.commit()
    monkeypatch.undo()
    assert migrations.migrate(db) == [5, 6]
    v = db.execute("SELECT version FROM catalog_version").fetchone()[0]
    with db:
        db.execute("UPDATE hackathons SET last_seen_at = 'u'")
    assert db.execute("SELECT version FROM catalog_version").fetchone()[0] == v
    with db:
        db.execute("UPDATE hackathons SET data = '[1]'")
    assert db.execute("SELECT version FROM catalog_version").fetchone()[0] == v + 1

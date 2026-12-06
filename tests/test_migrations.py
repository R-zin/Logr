"""logr.migrations: numbered steps tracked by PRAGMA user_version."""

import sqlite3

import pytest

from logr import migrations
from logr.ics import FeedTokens
from logr.migrations import Migration, SchemaTooNew
from logr.notify import Outbox
from logr.scopes import Scope
from logr.searches import Preferences, SavedSearches
from logr.store import Store
from logr.tracking import Tracker

TABLES = {
    "hackathons", "date_changes", "enrichments", "sync_runs", "users", "tracked", "tracked_status_history",
    "tracked_team", "tracked_checklist", "saved_searches", "preferences", "feed_tokens", "notify_sent",
    "notify_state", "notify_retry", "scheduler_state", "locks", "sessions", "invites", "email_addresses",
    "catalog_version", "suggestions", "not_interested",
    # Phase 9 (step 7)
    "tracked_notes", "tracked_mutes", "workspaces", "workspace_members", "workspace_invites", "workspace_events",
    # Phase 10 (step 8)
    "api_tokens", "llm_usage", "llm_cache", "llm_formats", "ingest_drafts", "ingest_mailboxes", "ingest_messages",
    "round_checks",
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
    Tracker(s.db, Scope.user("u"))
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
    assert migrations.migrate(db) == [3, 4, 5, 6, 7, 8]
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
    assert migrations.migrate(db) == [4, 5, 6, 7, 8]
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
    assert migrations.migrate(db) == [5, 6, 7, 8]
    v = db.execute("SELECT version FROM catalog_version").fetchone()[0]
    with db:
        db.execute("UPDATE hackathons SET last_seen_at = 'u'")
    assert db.execute("SELECT version FROM catalog_version").fetchone()[0] == v
    with db:
        db.execute("UPDATE hackathons SET data = '[1]'")
    assert db.execute("SELECT version FROM catalog_version").fetchone()[0] == v + 1


# --- step 7: Phase 9's scopes, workspaces and tracking depth -------------------------------------


def _db_at(path, version, monkeypatch):
    """A database exactly as Logr left it after step ``version``."""
    db = sqlite3.connect(path)
    with monkeypatch.context() as m:
        m.setattr(migrations, "STEPS", migrations.STEPS[:version])
        migrations.migrate(db)
    assert migrations.version(db) == version
    return db


def _cols(db, t):
    return sorted((r[1], r[2], r[3], r[4], r[5]) for r in db.execute(f"PRAGMA table_info({t})"))


def _indexes(db):
    return {r[0]: r[1] for r in db.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='index'"
                                             " AND name NOT LIKE 'sqlite_autoindex%'")}


NOTES_LOCAL = ("[2026-11-02 09:05 UTC] registered on site\n"
               "[2026-11-03 04:30 UTC] team call\nagenda: idea, roles\n\nthen lunch\n"
               "[2026-11-04 18:00 UTC] submitted the idea")
NOTES_ODD = "written before timestamps\nsecond line\n[2026-11-05 10:15 UTC] dated one"


def _fill_v6(db):
    """Rows as Phase 8 wrote them: two users, history with a pruned gap, a
    deleted to-do (so the sequence is past the largest id), and notes."""
    db.executemany(
        "INSERT INTO tracked (user_id, uid, status, added_at, updated_at, notes, repo_url) VALUES (?,?,?,?,?,?,?)",
        [("local", "devpost:a", "registered", "2026-11-01T10:00:00Z", "2026-11-04T18:00:00Z", NOTES_LOCAL,
          "https://github.com/me/a"),
         ("github:7", "devpost:a", "interested", "2026-11-02T00:00:00Z", "2026-11-06T08:00:00Z", NOTES_ODD, None),
         ("local", "unstop:b", "won", "2026-11-03T00:00:00Z", "2026-11-03T00:00:00Z", "", None)])
    db.executemany(
        "INSERT INTO tracked_status_history (id, user_id, uid, old_status, new_status, changed_at, note)"
        " VALUES (?,?,?,?,?,?,?)",
        [(1, "local", "devpost:a", None, "interested", "2026-11-01T10:00:00Z", None),
         (5, "local", "devpost:a", "interested", "registered", "2026-11-02T10:00:00Z", "paid")])
    db.executemany("INSERT INTO tracked_team (user_id, uid, name, name_key) VALUES (?,?,?,?)",
                   [("local", "devpost:a", "Asha", "asha"), ("github:7", "devpost:a", "Asha", "asha")])
    db.executemany("INSERT INTO tracked_checklist (user_id, uid, text, done, due_at) VALUES (?,?,?,?,?)",
                   [("local", "devpost:a", "deck", 1, "2026-12-01T00:00:00Z"),
                    ("github:7", "devpost:a", "video", 0, None), ("local", "devpost:a", "gone", 0, None)])
    db.execute("DELETE FROM tracked_checklist WHERE text = 'gone'")
    db.execute("INSERT INTO saved_searches (user_id, name, filter, updated_at) VALUES ('local', 'ai', '{}', 't')")
    db.commit()


def test_v6_tracking_moves_to_scopes_and_notes_become_rows(tmp_path, monkeypatch):
    db = _db_at(tmp_path / "v6.db", 6, monkeypatch)
    _fill_v6(db)
    assert migrations.migrate(db) == [7, 8]
    assert migrations.migrate(db) == []

    assert db.execute("SELECT scope_id, uid, status, added_at, updated_at, repo_url FROM tracked ORDER BY rowid"
                      ).fetchall() == [
        ("u:local", "devpost:a", "registered", "2026-11-01T10:00:00Z", "2026-11-04T18:00:00Z",
         "https://github.com/me/a"),
        ("u:github:7", "devpost:a", "interested", "2026-11-02T00:00:00Z", "2026-11-06T08:00:00Z", None),
        ("u:local", "unstop:b", "won", "2026-11-03T00:00:00Z", "2026-11-03T00:00:00Z", None)]
    new_cols = ("demo_url", "deck_url", "submission_url", "placement", "prize_won", "payout_status",
                "results_at", "archived_at", "deleted_at")
    assert db.execute(f"SELECT {', '.join(new_cols)} FROM tracked").fetchall() == [(None,) * 9] * 3
    for t in ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist"):
        cols = {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
        assert "scope_id" in cols and "user_id" not in cols, t
    assert "notes" not in {r[1] for r in db.execute("PRAGMA table_info(tracked)")}

    # ids are kept: users see to-do numbers, and history keeps its order
    assert db.execute("SELECT id, scope_id, new_status, note FROM tracked_status_history ORDER BY id").fetchall() == [
        (1, "u:local", "interested", None), (5, "u:local", "registered", "paid")]
    assert db.execute("SELECT id, scope_id, text, done, due_at, assignee_id FROM tracked_checklist ORDER BY id"
                      ).fetchall() == [(1, "u:local", "deck", 1, "2026-12-01T00:00:00Z", None),
                                       (2, "u:github:7", "video", 0, None, None)]
    assert db.execute("SELECT scope_id, uid, name, name_key FROM tracked_team ORDER BY id").fetchall() == [
        ("u:local", "devpost:a", "Asha", "asha"), ("u:github:7", "devpost:a", "Asha", "asha")]

    # one row per entry: a multi-line note stays one entry; text before the
    # first timestamp gets the tracked row's updated_at
    assert db.execute("SELECT scope_id, uid, author_id, text, created_at, edited_at FROM tracked_notes ORDER BY id"
                      ).fetchall() == [
        ("u:local", "devpost:a", "local", "registered on site", "2026-11-02T09:05:00Z", None),
        ("u:local", "devpost:a", "local", "team call\nagenda: idea, roles\n\nthen lunch", "2026-11-03T04:30:00Z",
         None),
        ("u:local", "devpost:a", "local", "submitted the idea", "2026-11-04T18:00:00Z", None),
        ("u:github:7", "devpost:a", "github:7", "written before timestamps\nsecond line", "2026-11-06T08:00:00Z",
         None),
        ("u:github:7", "devpost:a", "github:7", "dated one", "2026-11-05T10:15:00Z", None)]

    # the tracker reads them back as the same text it always showed
    t = Tracker(db, Scope.user("local")).get("devpost:a")
    assert t is not None and t.notes == NOTES_LOCAL and t.team == ["Asha"] and t.repo_url == "https://github.com/me/a"
    assert [c.id for c in t.checklist] == [1]
    # the sequence isn't moved back: a new to-do never reuses a deleted one's number
    assert Tracker(db, Scope.user("local")).add_todo("devpost:a", "new").id == 4

    # the rest of step 7
    assert db.execute("SELECT alert, alert_sent_at FROM saved_searches").fetchall() == [("off", None)]
    for bad in ("UPDATE saved_searches SET alert = 'hourly'", "UPDATE tracked SET payout_status = 'maybe'",
                "INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (1, 'x', 'admin', 't')",
                "INSERT INTO tracked_team (scope_id, uid, name, name_key) VALUES ('u:local','devpost:a','ASHA','asha')",
                "INSERT INTO tracked (scope_id, uid, status, added_at, updated_at)"
                " VALUES ('u:local', 'devpost:a', 'x', 't', 't')"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(bad)
    db.rollback()
    db.execute("UPDATE tracked SET payout_status = 'paid' WHERE uid = 'unstop:b'")
    db.execute("UPDATE saved_searches SET alert = 'weekly'")
    assert {k: v for k, v in _indexes(db).items() if k.startswith(("ix_tracked", "ix_workspace"))} == {
        "ix_tracked_hist": "tracked_status_history", "ix_tracked_checklist": "tracked_checklist",
        "ix_tracked_notes": "tracked_notes", "ix_workspace_members_user": "workspace_members",
        "ix_workspace_invites": "workspace_invites", "ix_workspace_events": "workspace_events"}


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6, 7])
def test_every_older_database_with_tracking_upgrades_to_the_fresh_schema(tmp_path, monkeypatch, version):
    db = _db_at(tmp_path / f"v{version}.db", version, monkeypatch)
    if version < 7:  # tracking keyed by user, notes as one text
        db.execute("INSERT INTO tracked (user_id, uid, status, added_at, updated_at, notes) VALUES ('local',"
                   " 'devpost:a', 'interested', 't0', '2026-01-02T03:04:05Z', '[2026-01-01 10:00 UTC] hi')")
        db.execute("INSERT INTO tracked_checklist (user_id, uid, text) VALUES ('github:1', 'devpost:a', 'x')")
    else:  # Phase 9: by scope, notes as rows
        db.execute("INSERT INTO tracked (scope_id, uid, status, added_at, updated_at) VALUES"
                   " ('u:local', 'devpost:a', 'interested', 't0', '2026-01-02T03:04:05Z')")
        db.execute("INSERT INTO tracked_notes (scope_id, uid, author_id, text, created_at) VALUES"
                   " ('u:local', 'devpost:a', 'local', 'hi', '2026-01-01T10:00:00Z')")
        db.execute("INSERT INTO tracked_checklist (scope_id, uid, text) VALUES ('u:github:1', 'devpost:a', 'x')")
    db.commit()
    assert migrations.migrate(db) == list(range(version + 1, migrations.latest() + 1))
    fresh = Store(tmp_path / "fresh.db").db
    for t in TABLES:
        assert _cols(db, t) == _cols(fresh, t), t
    assert _indexes(db) == _indexes(fresh)
    assert db.execute("SELECT scope_id, uid FROM tracked").fetchall() == [("u:local", "devpost:a")]
    assert db.execute("SELECT scope_id FROM tracked_checklist").fetchall() == [("u:github:1",)]
    assert db.execute("SELECT author_id, text, created_at FROM tracked_notes").fetchall() == [
        ("local", "hi", "2026-01-01T10:00:00Z")]


def test_fresh_database_has_no_rows_to_backfill(tmp_path):
    s = Store(tmp_path / "a.db")
    for t in ("tracked", "tracked_notes", "workspaces", "workspace_members", "tracked_mutes"):
        assert s.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


# --- step 8: Phase 10's ingestion, extractor, tokens and round checks ----------------------------

PHASE10 = {"api_tokens", "llm_usage", "llm_cache", "llm_formats", "ingest_drafts", "ingest_mailboxes",
           "ingest_messages", "round_checks"}


def _shape(db, t):
    """(name, type, not null, default, position in the primary key) per column, in order."""
    return [(r[1], r[2], r[3], r[4], r[5]) for r in db.execute(f"PRAGMA table_info({t})")]


def _index_cols(db, name):
    return [r[2] for r in db.execute(f"PRAGMA index_info({name})")]


def _fill_v7(db):
    """A few Phase 9 rows: they must come through step 8 untouched."""
    db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES ('github:1','github','a','A','t')")
    db.execute("INSERT INTO hackathons (uid, source, source_id, title, url, data, first_seen_at, last_seen_at)"
               " VALUES ('hack2skill:x','hack2skill','x','X','https://x.example','{}','t','t')")
    db.execute("INSERT INTO tracked (scope_id, uid, status, added_at, updated_at) VALUES"
               " ('u:github:1', 'hack2skill:x', 'registered', 't0', 't1')")
    db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES ('Team', 'github:1', 't')")
    db.execute("INSERT INTO workspace_members VALUES (1, 'github:1', 'owner', 't')")
    db.execute("INSERT INTO saved_searches (user_id, name, filter, updated_at, alert) VALUES"
               " ('github:1', 'ai', '{}', 't', 'daily')")
    db.commit()


def test_step8_adds_phase10s_tables_and_changes_nothing_else(tmp_path, monkeypatch):
    db = _db_at(tmp_path / "v7.db", 7, monkeypatch)
    _fill_v7(db)
    before = {t: db.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables(db)}
    shapes = {t: _shape(db, t) for t in before}
    assert migrations.migrate(db) == [8]
    assert migrations.migrate(db) == []  # applied once
    assert tables(db) - set(before) == PHASE10
    for t, rows in before.items():
        assert _shape(db, t) == shapes[t], t
        assert db.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() == rows, t
    for t in PHASE10:
        assert db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t

    assert _shape(db, "api_tokens") == [
        ("id", "INTEGER", 0, None, 1), ("user_id", "TEXT", 1, None, 0), ("name", "TEXT", 1, None, 0),
        ("token_hash", "TEXT", 1, None, 0), ("prefix", "TEXT", 1, None, 0), ("created_at", "TEXT", 1, None, 0),
        ("last_used_at", "TEXT", 0, None, 0), ("expires_at", "TEXT", 0, None, 0),
        ("revoked_at", "TEXT", 0, None, 0)]
    assert _shape(db, "llm_usage") == [
        ("id", "INTEGER", 0, None, 1), ("user_id", "TEXT", 0, None, 0), ("at", "TEXT", 1, None, 0),
        ("purpose", "TEXT", 1, None, 0), ("base_url", "TEXT", 1, None, 0), ("model", "TEXT", 1, None, 0),
        ("json_mode", "TEXT", 0, None, 0), ("input_tokens", "INTEGER", 1, "0", 0),
        ("output_tokens", "INTEGER", 1, "0", 0), ("cost_usd", "REAL", 1, "0", 0), ("cached", "INTEGER", 1, "0", 0),
        ("outcome", "TEXT", 1, None, 0)]
    assert _shape(db, "llm_cache") == [
        ("key", "TEXT", 0, None, 1), ("result", "TEXT", 1, None, 0), ("created_at", "TEXT", 1, None, 0)]
    assert _shape(db, "llm_formats") == [
        ("base_url", "TEXT", 1, None, 1), ("model", "TEXT", 1, None, 2), ("json_mode", "TEXT", 1, None, 0),
        ("recorded_at", "TEXT", 1, None, 0)]
    assert _shape(db, "ingest_drafts") == [
        ("id", "INTEGER", 0, None, 1), ("user_id", "TEXT", 1, None, 0), ("created_at", "TEXT", 1, None, 0),
        ("source_kind", "TEXT", 1, None, 0), ("source_url", "TEXT", 0, None, 0),
        ("input_sha256", "TEXT", 1, None, 0), ("draft", "TEXT", 1, None, 0),
        ("status", "TEXT", 1, "'pending'", 0), ("saved_uid", "TEXT", 0, None, 0)]
    assert _shape(db, "ingest_mailboxes") == [
        ("user_id", "TEXT", 0, None, 1), ("address_token", "TEXT", 1, None, 0), ("created_at", "TEXT", 1, None, 0)]
    assert _shape(db, "ingest_messages") == [
        ("user_id", "TEXT", 1, None, 1), ("message_id", "TEXT", 1, None, 2), ("received_at", "TEXT", 1, None, 0),
        ("draft_id", "INTEGER", 0, None, 0)]
    assert _shape(db, "round_checks") == [
        ("uid", "TEXT", 0, None, 1), ("last_checked_at", "TEXT", 0, None, 0), ("next_check_at", "TEXT", 1, None, 0),
        ("last_outcome", "TEXT", 0, None, 0)]

    new_indexes = {k: v for k, v in _indexes(db).items() if v in PHASE10}
    assert new_indexes == {"ix_api_tokens_user": "api_tokens", "ix_llm_usage_at": "llm_usage",
                           "ix_llm_usage_user": "llm_usage", "ix_ingest_drafts_user": "ingest_drafts"}
    assert _index_cols(db, "ix_api_tokens_user") == ["user_id"]
    assert _index_cols(db, "ix_llm_usage_at") == ["at"]
    assert _index_cols(db, "ix_llm_usage_user") == ["user_id", "at"]
    assert _index_cols(db, "ix_ingest_drafts_user") == ["user_id", "created_at"]


def test_step8_constraints(tmp_path):
    db = Store(tmp_path / "a.db").db
    db.execute("INSERT INTO api_tokens (user_id, name, token_hash, prefix, created_at)"
               " VALUES ('u', 'cli', 'h1', 'lg_a', 't')")
    db.execute("INSERT INTO ingest_drafts (user_id, created_at, source_kind, input_sha256, draft)"
               " VALUES ('u', 't', 'url', 's', '{}')")
    assert tuple(db.execute("SELECT status FROM ingest_drafts").fetchone()) == ("pending",)
    db.execute("INSERT INTO ingest_mailboxes VALUES ('u', 'tok1', 't')")
    db.execute("INSERT INTO ingest_messages (user_id, message_id, received_at) VALUES ('u', '<m@x>', 't')")
    # the same email may reach two users' addresses: processed once for each
    db.execute("INSERT INTO ingest_messages (user_id, message_id, received_at) VALUES ('v', '<m@x>', 't')")
    db.execute("INSERT INTO llm_formats VALUES ('https://openrouter.ai/api/v1', 'm', 'json_schema', 't')")
    db.execute("INSERT INTO llm_usage (at, purpose, base_url, model, outcome) VALUES ('t','round_check','b','m','ok')")
    db.execute("INSERT INTO llm_cache VALUES ('k', '{}', 't')")
    db.execute("INSERT INTO round_checks (uid, next_check_at) VALUES ('hack2skill:x', 't')")
    db.commit()
    for bad in (
        "INSERT INTO api_tokens (user_id, name, token_hash, prefix, created_at) VALUES ('v','x','h1','lg_b','t')",
        "INSERT INTO ingest_drafts (user_id, created_at, source_kind, input_sha256, draft)"
        " VALUES ('u', 't', 'pdf', 's', '{}')",
        "INSERT INTO ingest_drafts (user_id, created_at, source_kind, input_sha256, draft, status)"
        " VALUES ('u', 't', 'text', 's', '{}', 'approved')",
        "INSERT INTO ingest_drafts (user_id, created_at, source_kind, input_sha256) VALUES ('u', 't', 'text', 's')",
        "INSERT INTO ingest_mailboxes VALUES ('v', 'tok1', 't')",  # one address, one user
        "INSERT INTO ingest_mailboxes VALUES ('u', 'tok2', 't')",  # one address per user
        "INSERT INTO ingest_messages (user_id, message_id, received_at) VALUES ('u', '<m@x>', 't')",
        "INSERT INTO llm_formats VALUES ('https://openrouter.ai/api/v1', 'm', 'guided_json', 't')",
        "INSERT INTO llm_usage (at, purpose, base_url, model, outcome, cached) VALUES ('t','x','b','m','ok', 2)",
        "INSERT INTO llm_cache VALUES ('k', '[]', 't')",
        "INSERT INTO round_checks (uid, next_check_at) VALUES ('hack2skill:x', 't')",
        "INSERT INTO round_checks (uid) VALUES ('hack2skill:y')",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(bad)
    for kind in ("text", "url", "email", "extension"):
        db.execute("INSERT INTO ingest_drafts (user_id, created_at, source_kind, input_sha256, draft, status)"
                   " VALUES ('u', 't', ?, 's', '{}', 'saved')", (kind,))
    db.execute("UPDATE ingest_drafts SET status = 'discarded'")

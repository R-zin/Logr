"""Versioned schema migrations, tracked by ``PRAGMA user_version``.

Every table Logr uses is created here, nowhere else. ``migrate(db)`` brings a
database up to ``LATEST``: when it already is, that's one ``PRAGMA`` read and
nothing is written, so opening a store per request costs nothing. Otherwise
the missing steps run in order inside one ``BEGIN IMMEDIATE`` transaction
(the version is re-read under the lock, so two processes starting together
apply each step once); a step that fails rolls back with nothing applied.

Adding a step: append ``Migration(N, "what it does", fn)`` to ``STEPS``. A step
gets the connection inside the transaction and must use ``db.execute`` (never
``executescript``, which commits). Steps are never edited once released.

A database whose version is newer than ``LATEST`` was written by a newer Logr;
it's refused (``SchemaTooNew``) rather than half-understood.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime


class SchemaTooNew(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


# --- 001: the schema as of Phase 6 ------------------------------------------------

_BASELINE = """
-- listings (store.py)
CREATE TABLE IF NOT EXISTS hackathons (
    uid                    TEXT PRIMARY KEY,
    source                 TEXT NOT NULL,
    source_id              TEXT NOT NULL,
    title                  TEXT NOT NULL,
    url                    TEXT NOT NULL,
    registration_closes_at TEXT,
    submission_deadline    TEXT,
    starts_at              TEXT,
    data                   TEXT NOT NULL,
    first_seen_at          TEXT NOT NULL,
    last_seen_at           TEXT NOT NULL,
    missing_syncs          INTEGER NOT NULL DEFAULT 0,
    delisted_at            TEXT,
    fetch_scope            TEXT
);
CREATE INDEX IF NOT EXISTS ix_h_reg ON hackathons(registration_closes_at);
CREATE INDEX IF NOT EXISTS ix_h_sub ON hackathons(submission_deadline);
CREATE INDEX IF NOT EXISTS ix_h_source ON hackathons(source);

CREATE TABLE IF NOT EXISTS date_changes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        TEXT NOT NULL REFERENCES hackathons(uid),
    field      TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT,
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS enrichments (
    uid        TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    patch      TEXT,            -- JSON patch overlaid on the listing; NULL = nothing extra found
    error      TEXT
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    fetched     INTEGER DEFAULT 0,
    created     INTEGER DEFAULT 0,
    updated     INTEGER DEFAULT 0,
    error       TEXT,
    enriched    INTEGER DEFAULT 0,
    enrich_errors INTEGER DEFAULT 0,
    delisted    INTEGER DEFAULT 0
);

-- accounts (auth.py)
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    login TEXT NOT NULL,
    name TEXT NOT NULL,
    avatar_url TEXT,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

-- tracking (tracking.py)
CREATE TABLE IF NOT EXISTS tracked (
    user_id    TEXT NOT NULL DEFAULT 'local',
    uid        TEXT NOT NULL,
    status     TEXT NOT NULL,
    added_at   TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    notes      TEXT NOT NULL DEFAULT '',
    repo_url   TEXT,
    PRIMARY KEY (user_id, uid)
);

CREATE TABLE IF NOT EXISTS tracked_status_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT NOT NULL DEFAULT 'local',
    uid        TEXT NOT NULL,
    old_status TEXT,
    new_status TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    note       TEXT
);
CREATE INDEX IF NOT EXISTS ix_tracked_hist ON tracked_status_history(user_id, uid);

CREATE TABLE IF NOT EXISTS tracked_team (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id  TEXT NOT NULL DEFAULT 'local',
    uid      TEXT NOT NULL,
    name     TEXT NOT NULL,
    name_key TEXT NOT NULL,             -- casefolded name, for case-insensitive uniqueness
    UNIQUE (user_id, uid, name_key)
);

CREATE TABLE IF NOT EXISTS tracked_checklist (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL DEFAULT 'local',
    uid     TEXT NOT NULL,
    text    TEXT NOT NULL,
    done    INTEGER NOT NULL DEFAULT 0,
    due_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_tracked_checklist ON tracked_checklist(user_id, uid);

-- saved searches and preferences (searches.py)
CREATE TABLE IF NOT EXISTS saved_searches (
    user_id    TEXT NOT NULL DEFAULT 'local',
    name       TEXT NOT NULL,
    filter     TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, name)
);

CREATE TABLE IF NOT EXISTS preferences (
    user_id    TEXT NOT NULL DEFAULT 'local',
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);

-- calendar feed (ics.py)
CREATE TABLE IF NOT EXISTS feed_tokens (
    user_id    TEXT PRIMARY KEY,
    token      TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

-- notifications (notify.py)
CREATE TABLE IF NOT EXISTS notify_sent (
    user_id TEXT NOT NULL,
    key     TEXT NOT NULL,
    channel TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    UNIQUE (user_id, key, channel)
);
CREATE TABLE IF NOT EXISTS notify_state (
    user_id      TEXT PRIMARY KEY,
    last_pass_at TEXT
);
-- moved alerts a channel failed to deliver; collect() won't produce them again
-- once last_pass has moved past the change, so they're kept here for retrying.
CREATE TABLE IF NOT EXISTS notify_retry (
    user_id    TEXT NOT NULL,
    key        TEXT NOT NULL,
    channel    TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key, channel)
);

-- scheduler (scheduler.py) and leases (locks.py)
CREATE TABLE IF NOT EXISTS scheduler_state (job TEXT PRIMARY KEY, last_run_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS locks (
    name        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
"""

# Columns added (Phases 2-6) before migrations existed; CREATE TABLE IF NOT
# EXISTS leaves an old table alone, so add them before creating indexes.
_LEGACY_COLUMNS = [
    ("hackathons", "missing_syncs", "INTEGER NOT NULL DEFAULT 0"),
    ("hackathons", "delisted_at", "TEXT"),
    ("hackathons", "fetch_scope", "TEXT"),
    ("sync_runs", "enriched", "INTEGER DEFAULT 0"),
    ("sync_runs", "enrich_errors", "INTEGER DEFAULT 0"),
    ("sync_runs", "delisted", "INTEGER DEFAULT 0"),
]


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _baseline(db: sqlite3.Connection) -> None:
    for table, col, ddl in _LEGACY_COLUMNS:
        cols = _columns(db, table)
        if cols and col not in cols:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    for stmt in statements(_BASELINE):
        db.execute(stmt)


def _sync_coverage(db: sqlite3.Connection) -> None:
    # share (0..1) of a successful run's listings that had a deadline, a known
    # location (online counts) and a prize; NULL for failed and older runs
    for col in COVERAGE_FIELDS:
        db.execute(f"ALTER TABLE sync_runs ADD COLUMN cov_{col} REAL")


COVERAGE_FIELDS = ("deadline", "location", "prize")

_ACCOUNTS = """
-- one row per signed-in browser; the cookie holds a random token and only its
-- SHA-256 is stored, so a copy of the database can't be used to sign in
CREATE TABLE sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash   TEXT NOT NULL UNIQUE,
    user_id      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    user_agent   TEXT
);
CREATE INDEX ix_sessions_user ON sessions(user_id);

-- single-use sign-up codes (LOGR_SIGNUP=invite); only the hash is stored
CREATE TABLE invites (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash  TEXT NOT NULL UNIQUE,
    note       TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    used_by    TEXT,
    used_at    TEXT
);

ALTER TABLE users ADD COLUMN disabled_at TEXT;
"""

_EMAIL = """
-- reminder email addresses a user has proved they own (logr.emailconfirm);
-- token_hash is set while a confirmation link is outstanding
CREATE TABLE email_addresses (
    user_id          TEXT NOT NULL,
    address          TEXT NOT NULL,
    token_hash       TEXT UNIQUE,
    token_created_at TEXT,
    confirmed_at     TEXT,
    bounced_at       TEXT,
    PRIMARY KEY (user_id, address)
);

-- 1 for a stage marked done without sending (tracked too late for it); the
-- daily message cap counts only real deliveries
ALTER TABLE notify_sent ADD COLUMN suppressed INTEGER NOT NULL DEFAULT 0;
"""


_CATALOG = """
-- One row, bumped by the triggers below inside the writer's own transaction
-- whenever what the listings cache (logr.catalog) holds could change: a listing
-- added, deleted, its record (data) or source changed, or it was delisted or
-- came back. A web server checks it with one tiny read per request, so it sees a
-- sync made by another process (logr daemon, logr sync) at once. Bookkeeping
-- (last_seen_at, missing_syncs, fetch_scope) doesn't count: a sync that changes
-- nothing keeps the cache. Enrichment patches reach listings only through
-- hackathons.data, and date_changes isn't cached, so neither has a trigger.
CREATE TABLE catalog_version (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL
);
INSERT INTO catalog_version (id, version) VALUES (1, 1);
CREATE TRIGGER catalog_on_insert AFTER INSERT ON hackathons
BEGIN
    UPDATE catalog_version SET version = version + 1 WHERE id = 1;
END;
CREATE TRIGGER catalog_on_delete AFTER DELETE ON hackathons
BEGIN
    UPDATE catalog_version SET version = version + 1 WHERE id = 1;
END;
CREATE TRIGGER catalog_on_update AFTER UPDATE ON hackathons
WHEN OLD.data IS NOT NEW.data OR OLD.delisted_at IS NOT NEW.delisted_at
     OR OLD.source IS NOT NEW.source OR OLD.uid IS NOT NEW.uid
BEGIN
    UPDATE catalog_version SET version = version + 1 WHERE id = 1;
END;
"""


_DISCOVERY = """
-- Model v3 (Phase 8). Columns copied out of hackathons.data for filtering and
-- privacy; Store.upsert_many writes them with the record.
-- owner: who may see a listing added by hand ("u:<user_id>"; Phase 9 adds
-- "w:<workspace_id>"). NULL = the public catalog. Every public read filters on it.
ALTER TABLE hackathons ADD COLUMN owner TEXT;
ALTER TABLE hackathons ADD COLUMN kind TEXT;
ALTER TABLE hackathons ADD COLUMN country_code TEXT;
UPDATE hackathons SET owner = json_extract(data, '$.owner'), kind = json_extract(data, '$.kind'),
    country_code = json_extract(data, '$.place.country_code');
CREATE INDEX ix_h_owner ON hackathons(owner) WHERE owner IS NOT NULL;
CREATE INDEX ix_h_kind ON hackathons(kind);
CREATE INDEX ix_h_country ON hackathons(country_code);

-- The listings cache holds public listings only, so a change to a private one
-- (added by hand) mustn't make every web process rebuild it.
DROP TRIGGER catalog_on_insert;
DROP TRIGGER catalog_on_delete;
DROP TRIGGER catalog_on_update;
CREATE TRIGGER catalog_on_insert AFTER INSERT ON hackathons
WHEN NEW.owner IS NULL
BEGIN
    UPDATE catalog_version SET version = version + 1 WHERE id = 1;
END;
CREATE TRIGGER catalog_on_delete AFTER DELETE ON hackathons
WHEN OLD.owner IS NULL
BEGIN
    UPDATE catalog_version SET version = version + 1 WHERE id = 1;
END;
CREATE TRIGGER catalog_on_update AFTER UPDATE ON hackathons
WHEN (OLD.owner IS NULL OR NEW.owner IS NULL)
     AND (OLD.data IS NOT NEW.data OR OLD.delisted_at IS NOT NEW.delisted_at
          OR OLD.source IS NOT NEW.source OR OLD.uid IS NOT NEW.uid OR OLD.owner IS NOT NEW.owner)
BEGIN
    UPDATE catalog_version SET version = version + 1 WHERE id = 1;
END;

-- "Suggest for everyone" (8.4): a hackathon a user proposes for the public
-- catalog, waiting for an admin. data holds the proposed Hackathon fields
-- (JSON); uid is the community listing an approval created.
CREATE TABLE suggestions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,
    data        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    created_at  TEXT NOT NULL,
    reviewed_by TEXT,
    reviewed_at TEXT,
    reason      TEXT,
    uid         TEXT
);
CREATE INDEX ix_suggestions_status ON suggestions(status, created_at);
CREATE INDEX ix_suggestions_user ON suggestions(user_id);

-- "Not interested" (8.3): listings a user hid from their own lists
CREATE TABLE not_interested (
    user_id TEXT NOT NULL,
    uid     TEXT NOT NULL,
    at      TEXT NOT NULL,
    PRIMARY KEY (user_id, uid)
);
"""


# --- 007: Phase 9 (scopes, workspaces, tracking depth, alerts) ------------------------

# The four tracking tables, rebuilt with ``scope_id`` ("u:<user_id>" or
# "w:<workspace_id>", ``logr.scopes``) where they had ``user_id``. SQLite can't
# change a primary key in place, so each is rebuilt: create *_new, copy (ids and
# row order kept), drop the old one, rename, recreate its index. No trigger, view or
# foreign key names these tables.
_SCOPED_TRACKING = {
    "tracked": """
CREATE TABLE tracked_new (
    scope_id       TEXT NOT NULL,
    uid            TEXT NOT NULL,
    status         TEXT NOT NULL,
    added_at       TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    repo_url       TEXT,
    -- 9.4 tracking depth: submission links, the outcome, housekeeping
    demo_url       TEXT,
    deck_url       TEXT,
    submission_url TEXT,
    placement      TEXT,
    prize_won      TEXT,
    payout_status  TEXT CHECK (payout_status IS NULL OR payout_status IN ('pending', 'paid')),
    results_at     TEXT,
    archived_at    TEXT,
    deleted_at     TEXT,            -- in the trash since (untrack keeps it 30 days)
    PRIMARY KEY (scope_id, uid)
)""",
    "tracked_status_history": """
CREATE TABLE tracked_status_history_new (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_id   TEXT NOT NULL,
    uid        TEXT NOT NULL,
    old_status TEXT,
    new_status TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    note       TEXT
)""",
    "tracked_team": """
CREATE TABLE tracked_team_new (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_id TEXT NOT NULL,
    uid      TEXT NOT NULL,
    name     TEXT NOT NULL,
    name_key TEXT NOT NULL,
    UNIQUE (scope_id, uid, name_key)
)""",
    "tracked_checklist": """
CREATE TABLE tracked_checklist_new (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_id    TEXT NOT NULL,
    uid         TEXT NOT NULL,
    text        TEXT NOT NULL,
    done        INTEGER NOT NULL DEFAULT 0,
    due_at      TEXT,
    assignee_id TEXT                -- a workspace member; NULL = everyone
)""",
}
_SCOPED_INDEXES = (
    "CREATE INDEX ix_tracked_hist ON tracked_status_history(scope_id, uid)",
    "CREATE INDEX ix_tracked_checklist ON tracked_checklist(scope_id, uid)",
)

_PHASE9 = """
-- Notes as entries (they were one text column, tracked.notes). author_id is
-- who wrote it ('(deleted)' once their account is gone); edited_at is set when
-- it's changed.
CREATE TABLE tracked_notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_id   TEXT NOT NULL,
    uid        TEXT NOT NULL,
    author_id  TEXT NOT NULL,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    edited_at  TEXT
);
CREATE INDEX ix_tracked_notes ON tracked_notes(scope_id, uid);

-- 9.3: a member's mute of one tracked hackathon in one scope
CREATE TABLE tracked_mutes (
    user_id  TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    uid      TEXT NOT NULL,
    PRIMARY KEY (user_id, scope_id, uid)
);

-- 9.2 shared workspaces (docs/PLAN.md §4). No foreign keys (Logr runs without
-- PRAGMA foreign_keys): code deletes a workspace's rows itself
-- (userdata.delete_workspace).
CREATE TABLE workspaces (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE workspace_members (
    workspace_id INTEGER NOT NULL,
    user_id      TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    joined_at    TEXT NOT NULL,
    PRIMARY KEY (workspace_id, user_id)
);
CREATE INDEX ix_workspace_members_user ON workspace_members(user_id);
-- by link or by email; only the token's hash is stored
CREATE TABLE workspace_invites (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    token_hash   TEXT NOT NULL UNIQUE,
    role         TEXT NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT,
    max_uses     INTEGER,            -- NULL = unlimited
    uses         INTEGER NOT NULL DEFAULT 0,
    revoked_at   TEXT,
    email        TEXT                -- set for an invite sent by email
);
CREATE INDEX ix_workspace_invites ON workspace_invites(workspace_id);
-- the activity log: who changed a status, added a note, completed a to-do...
CREATE TABLE workspace_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    uid          TEXT,               -- the hackathon, if the event is about one
    actor_id     TEXT NOT NULL,
    kind         TEXT NOT NULL,
    detail       TEXT,
    at           TEXT NOT NULL
);
CREATE INDEX ix_workspace_events ON workspace_events(workspace_id, at);

-- 9.1 saved-search alerts; alert_sent_at: when the last digest covered it
ALTER TABLE saved_searches ADD COLUMN alert TEXT NOT NULL DEFAULT 'off'
    CHECK (alert IN ('off', 'instant', 'daily', 'weekly'));
ALTER TABLE saved_searches ADD COLUMN alert_sent_at TEXT;
"""

# "[2026-11-20 09:12 UTC] text", the line Tracker.append_note wrote before step 7
_NOTE_LINE = re.compile(r"\[(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}) UTC\] ?(.*)", re.DOTALL)


def split_legacy_notes(notes: str) -> list[tuple[str | None, str]]:
    """The entries of a notes text as Logr wrote it before step 7, as
    ``(created_at or None, text)``: each ``[YYYY-MM-DD HH:MM UTC]`` line starts
    an entry and the lines after it, up to the next such line, continue it (a
    note with line breaks was one entry, which the dashboard showed as several).
    Text before the first timestamp is an entry without one. Used by step 7 and
    by imports of version-1 exports, so the two agree."""
    entries: list[tuple[str | None, list[str]]] = []
    for line in notes.split("\n"):
        m = _NOTE_LINE.fullmatch(line.strip("\r"))
        at = None
        if m:
            try:
                at = datetime.strptime(f"{m[1]} {m[2]}", "%Y-%m-%d %H:%M").strftime("%Y-%m-%dT%H:%M:00Z")
            except ValueError:
                pass  # not a real date: an ordinary line
        if at is not None and m is not None:
            entries.append((at, [m[3]]))
        elif entries:
            entries[-1][1].append(line)
        else:
            entries.append((None, [line]))
    return [(at, text) for at, lines in entries if (text := "\n".join(lines).strip())]


def _rebuild_scoped(db: sqlite3.Connection, table: str) -> None:
    old_cols = _columns(db, table)
    db.execute(_SCOPED_TRACKING[table])
    new_cols = [r[1] for r in db.execute(f"PRAGMA table_info({table}_new)")]
    copy = [c for c in new_cols if c in old_cols and c != "scope_id"]
    owner = "'u:' || user_id" if "user_id" in old_cols else "'u:local'"
    seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone() \
        if "id" in old_cols else None
    db.execute(f"INSERT INTO {table}_new (scope_id, {', '.join(copy)})"  # ids copied; rows kept in order
               f" SELECT {owner}, {', '.join(copy)} FROM {table} ORDER BY rowid")
    db.execute(f"DROP TABLE {table}")
    db.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
    if seq is not None:  # never hand out an id a deleted row had (to-dos are numbered for users)
        db.execute("UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = ?", (seq[0], table))
        db.execute("INSERT INTO sqlite_sequence (name, seq) SELECT ?, ? WHERE NOT EXISTS"
                   " (SELECT 1 FROM sqlite_sequence WHERE name = ?)", (table, seq[0], table))


def _phase9(db: sqlite3.Connection) -> None:
    for stmt in statements(_PHASE9):
        db.execute(stmt)
    # notes: one row per entry, by the user whose board it was
    if "notes" in _columns(db, "tracked"):
        owner = "user_id" if "user_id" in _columns(db, "tracked") else "'local'"
        rows = db.execute(f"SELECT {owner}, uid, notes, updated_at FROM tracked"
                          " WHERE notes IS NOT NULL AND notes != '' ORDER BY rowid").fetchall()
        for user_id, uid, notes, updated_at in rows:
            for at, text in split_legacy_notes(notes):
                db.execute("INSERT INTO tracked_notes (scope_id, uid, author_id, text, created_at) VALUES (?,?,?,?,?)",
                           (f"u:{user_id}", uid, user_id, text, at or updated_at))
    for table in _SCOPED_TRACKING:
        _rebuild_scoped(db, table)
    for stmt in _SCOPED_INDEXES:
        db.execute(stmt)


# --- 008: Phase 10 (ingestion, the LLM extractor, access tokens, round checks) -------------------
# The whole of Phase 10's schema (docs/PLAN.md, "Phase 10 contract"): the agents
# building on it add no step. No CHECK on values those agents choose
# (llm_usage.purpose and outcome, llm_formats.json_mode, round_checks.last_outcome).

_PHASE10 = """
-- 10.2 personal access tokens (the browser extension sends Authorization: Bearer).
-- Only the token's SHA-256 is stored; prefix is its first few characters, shown
-- in Settings so the user can tell their tokens apart. revoked_at/expires_at set:
-- refused. Deleted with the account, and by retention a while after either.
CREATE TABLE api_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL,
    name         TEXT NOT NULL,
    token_hash   TEXT NOT NULL UNIQUE,
    prefix       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_used_at TEXT,
    expires_at   TEXT,
    revoked_at   TEXT
);
CREATE INDEX ix_api_tokens_user ON api_tokens(user_id);

-- 10.1 one row per extraction request (a cache hit too, with cached = 1): the
-- monthly budget, the per-user daily cap and the admin's cost page. user_id NULL:
-- Logr's own request (a round check), or the account was deleted or the row is
-- old enough that retention forgot whose it was. No text of the request is kept.
CREATE TABLE llm_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       TEXT,
    at            TEXT NOT NULL,
    purpose       TEXT NOT NULL,            -- e.g. 'ingest', 'round_check'
    base_url      TEXT NOT NULL,
    model         TEXT NOT NULL,
    json_mode     TEXT,                     -- the structured-output format used; NULL for a cache hit
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0,
    cached        INTEGER NOT NULL DEFAULT 0 CHECK (cached IN (0, 1)),
    outcome       TEXT NOT NULL             -- e.g. 'ok', 'invalid', 'error'
);
CREATE INDEX ix_llm_usage_at ON llm_usage(at);
CREATE INDEX ix_llm_usage_user ON llm_usage(user_id, at);

-- extraction results by input, so repeating one is free (extract.cache_key: the
-- SHA-256 of the model, the schema version and the normalized input). Not keyed
-- by user; retention deletes entries after a while.
CREATE TABLE llm_cache (
    key        TEXT PRIMARY KEY,
    result     TEXT NOT NULL,               -- the validated Extraction, as JSON
    created_at TEXT NOT NULL
);

-- the structured-output format that worked for each endpoint and model (§5 auto mode)
CREATE TABLE llm_formats (
    base_url    TEXT NOT NULL,
    model       TEXT NOT NULL,
    json_mode   TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (base_url, model)
);

-- 10.1 what an extraction proposed, waiting for the user to confirm (nothing is
-- saved without that): draft is extract.Draft as JSON; saved_uid is the listing
-- a confirmed draft became (a hackathon added by hand).
CREATE TABLE ingest_drafts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    source_kind  TEXT NOT NULL CHECK (source_kind IN ('text', 'url', 'email', 'extension')),
    source_url   TEXT,
    input_sha256 TEXT NOT NULL,
    draft        TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'saved', 'discarded')),
    saved_uid    TEXT
);
CREATE INDEX ix_ingest_drafts_user ON ingest_drafts(user_id, created_at);

-- 10.2 forwarded email: each user's plus-address token (logr+<token>@...), and the
-- messages already turned into drafts, so a poll never processes one twice.
-- Keyed by user too: one email can be sent to two users' addresses.
CREATE TABLE ingest_mailboxes (
    user_id       TEXT PRIMARY KEY,
    address_token TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL
);
CREATE TABLE ingest_messages (
    user_id     TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    received_at TEXT NOT NULL,
    draft_id    INTEGER,
    PRIMARY KEY (user_id, message_id)
);

-- 10.3 Hack2skill rounds read by the extractor from a tracked event's public
-- page, re-checked weekly. Rows of listings that no longer exist are pruned.
CREATE TABLE round_checks (
    uid             TEXT PRIMARY KEY,
    last_checked_at TEXT,
    next_check_at   TEXT NOT NULL,
    last_outcome    TEXT
);
"""


def _phase10(db: sqlite3.Connection) -> None:
    for stmt in statements(_PHASE10):
        db.execute(stmt)


def _accounts(db: sqlite3.Connection) -> None:
    for stmt in statements(_ACCOUNTS):
        db.execute(stmt)


def _email(db: sqlite3.Connection) -> None:
    for stmt in statements(_EMAIL):
        db.execute(stmt)


def _catalog(db: sqlite3.Connection) -> None:
    for stmt in statements(_CATALOG):
        db.execute(stmt)


def _discovery(db: sqlite3.Connection) -> None:
    for stmt in statements(_DISCOVERY):
        db.execute(stmt)


STEPS: list[Migration] = [
    Migration(1, "baseline: every table as of Phase 6", _baseline),
    Migration(2, "sync_runs: field coverage (drift detection)", _sync_coverage),
    Migration(3, "accounts: server-side sessions, invites, disabled users", _accounts),
    Migration(4, "email: confirmed reminder addresses, bounces; deliveries apart from skipped stages", _email),
    Migration(5, "catalog_version: bumped on every listing change, for the listings cache", _catalog),
    Migration(6, "model v3: owner, kind, country columns; suggestions; not interested", _discovery),
    Migration(7, "Phase 9: tracking keyed by scope; workspaces; notes as rows; tracking depth; alerts", _phase9),
    Migration(8, "Phase 10: access tokens; extractor usage, cache and formats; ingestion drafts and email; "
                 "round checks", _phase10),
]

# Tables holding one user's data, keyed by ``user_id`` (``users`` by ``id``):
# what account deletion covers (and export, for the ones in userdata.EXPORT_TABLES).
USER_TABLES = (
    "saved_searches", "preferences", "feed_tokens", "notify_sent", "notify_state", "notify_retry",
    "sessions", "email_addresses", "suggestions", "not_interested",
    "workspace_members", "tracked_mutes",
    # Phase 10
    "api_tokens", "llm_usage", "ingest_drafts", "ingest_mailboxes", "ingest_messages",
)
# Of USER_TABLES, those whose rows outlive the account without saying whose they
# were: account deletion sets their ``user_id`` to NULL instead of deleting them.
# llm_usage is the cost record the monthly LLM budget is counted from; deleting
# an account mustn't hand that money back.
USER_FORGOTTEN = ("llm_usage",)
# Tracking tables, keyed by ``scope_id`` (``logr.scopes``): a user's own rows are
# those of ``Scope.user(user_id).key``; a workspace's go with the workspace.
SCOPE_TABLES = ("tracked", "tracked_status_history", "tracked_team", "tracked_checklist", "tracked_notes")
# Columns that name a user in rows that aren't theirs (a workspace's): account
# deletion sets them to USER_GONE, or to NULL where NULL means "nobody".
USER_GONE = "(deleted)"
USER_REFS = (("tracked_notes", "author_id", USER_GONE), ("tracked_checklist", "assignee_id", None),
             ("workspaces", "created_by", USER_GONE), ("workspace_invites", "created_by", USER_GONE),
             ("workspace_events", "actor_id", USER_GONE),
             # Phase 9.2: the member an owner removed, made an owner, or changed the role of
             ("workspace_events", "detail", USER_GONE))
# Listings a user added by hand are rows of ``hackathons`` with ``owner =
# models.owner_key(user_id)``: export, import and account deletion cover them too.


# --- running them -------------------------------------------------------------


def latest() -> int:
    return STEPS[-1].version if STEPS else 0


def version(db: sqlite3.Connection) -> int:
    return int(db.execute("PRAGMA user_version").fetchone()[0])


def statements(script: str) -> Iterator[str]:
    """Split a script into single statements (``db.execute`` runs one).
    ``complete_statement`` ignores a ``;`` inside a ``--`` comment; comment
    lines travel with the statement after them."""
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            yield buf.strip()
            buf = ""
    if any(ln.strip() and not ln.strip().startswith("--") for ln in buf.splitlines()):
        raise ValueError(f"incomplete SQL statement: {buf.strip()[:60]!r}")


def migrate(db: sqlite3.Connection) -> list[int]:
    """Apply every step the database hasn't had; return their versions
    (``[]`` when it was up to date — then nothing is written)."""
    target = latest()
    current = version(db)
    if current == target:
        return []
    if current > target:
        raise SchemaTooNew(f"the database is at schema version {current}, but this Logr only knows up to "
                           f"{target}: upgrade Logr (or restore a backup made with this version)")
    if db.in_transaction:
        db.commit()  # BEGIN fails inside an open transaction
    db.execute("BEGIN IMMEDIATE")
    applied: list[int] = []
    try:
        current = version(db)  # another process may have migrated while we waited for the lock
        if current > target:
            raise SchemaTooNew(f"the database is at schema version {current}, newer than {target}")
        for step in STEPS:
            if step.version > current:
                step.apply(db)
                db.execute(f"PRAGMA user_version = {int(step.version)}")
                applied.append(step.version)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return applied

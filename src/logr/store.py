"""SQLite persistence: listings, enrichment cache, date-change history, sync log."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from logr import migrations
from logr.models import DATE_FIELDS, USER_SOURCES, Hackathon, Source, owner_key, utcnow
from logr.scopes import workspaces_enabled
from logr.sources import CONNECTORS, DEFAULT_OFF

TRACKED_DATES = DATE_FIELDS
# Phase 8.3: other facts whose changes ``date_changes`` records (shown on the
# detail page; Phase 9 may alert on them). Reminders and "deadline moved"
# alerts read only the date rows: ``DATE_CHANGE_SQL``. Phase 9.4: Devpost's
# ``winners_announced`` too ("not announced" → "announced"), which the "results
# are out" alert reads (``notify``).
TRACKED_FIELDS = ("prize", "mode", "location", "team_size", "winners_announced")
WINNERS = {True: "announced", False: "not announced"}  # winners_announced as date_changes words it
DATE_CHANGE_SQL = (f"(field IN ({','.join(repr(f) for f in TRACKED_DATES)}) OR field LIKE 'round: %')")
DELIST_AFTER = 3  # consecutive successful syncs a listing must be missing from
SOURCES_ENV = "LOGR_SOURCES"


def enabled_sources(env: Mapping[str, str] | None = None) -> frozenset[Source]:
    """The sources this server syncs and lists: ``LOGR_SOURCES``, a comma-separated
    list (``none`` turns every source off); unset or blank means every source Logr
    has a connector for except those in ``DEFAULT_OFF``. The operator turns a source off when its owner asks, or
    while permission is pending (docs/SOURCES.md).

    Raises ValueError naming any unknown source: a typo must stop the server at
    start-up, not quietly show a source that was meant to be off."""
    env = os.environ if env is None else env
    raw = (env.get(SOURCES_ENV) or "").strip()
    if not raw:
        return frozenset(CONNECTORS) - DEFAULT_OFF
    names = [n.strip().lower() for n in raw.split(",") if n.strip()]
    valid = ", ".join(s.value for s in CONNECTORS)
    if not names:
        raise ValueError(f"{SOURCES_ENV} lists no sources; use a comma-separated list of {valid}, or 'none'")
    if names == ["none"]:
        return frozenset()
    bad = [n for n in names if n not in {s.value for s in CONNECTORS}]
    if bad:
        raise ValueError(f"{SOURCES_ENV}: unknown source {', '.join(map(repr, bad))}; "
                         f"use a comma-separated list of {valid}, or 'none'")
    return frozenset(Source(n) for n in names)


def source_enabled(source: Source | str, enabled: Iterable[Source]) -> bool:
    """THE check for whether a source's data may be synced and shown publicly;
    ``enabled`` is ``enabled_sources()``. Every public read goes through it,
    via ``Store.is_enabled``: ``Store.all()`` (listings, search, merging, the
    calendar, reminders' best records), ``Store.last_runs()`` (sync status,
    health), ``sync.sync`` and ``retention.prune``. ``Store.get(uid)`` doesn't,
    because a user's own tracked hackathons stay visible to them; code that shows
    one listing publicly checks ``is_enabled`` itself.

    Listings people add (``USER_SOURCES``) are always enabled; any other source
    is enabled only when listed, so a name Logr no longer knows, or a source
    whose connector isn't registered yet, is not."""
    try:
        src = Source(source)
    except ValueError:
        return False
    return src in enabled or src in USER_SOURCES


def _iso(dt: datetime | None) -> str | None:
    """UTC ISO-8601 with a 'Z' suffix — same form pydantic writes into ``data``."""
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z") if dt else None


def _round_map(data: dict[str, Any]) -> dict[str, str]:
    return {r["name"]: f"{r.get('starts_at') or '—'} → {r.get('ends_at') or '—'}" for r in data.get("rounds") or []}


def _columns(h: Hackathon) -> tuple[Any, ...]:
    """The columns copied out of the record, for queries and filters."""
    return (h.title, h.url, _iso(h.registration_closes_at), _iso(h.submission_deadline), _iso(h.starts_at),
            h.owner, h.kind.value if h.kind else None, h.country_code)


def insert_listing(db: sqlite3.Connection, h: Hackathon, now: str, *, blob: str | None = None) -> None:
    """Add a listing not stored yet, in the caller's transaction: ``upsert_many``,
    and ``userdata.import_user``, which must not commit half an import."""
    if blob is None:
        blob = json.dumps(h.model_dump(mode="json", exclude={"fetched_at"}), sort_keys=True)
    db.execute(
        "INSERT INTO hackathons (uid, source, source_id, title, url, registration_closes_at,"
        " submission_deadline, starts_at, owner, kind, country_code, data, first_seen_at, last_seen_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (h.uid, h.source.value, h.source_id, *_columns(h), blob, now, now),
    )


@dataclass
class UpsertResult:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    date_changes: list[tuple[str, str, str | None, str | None]] = field(default_factory=list)


@dataclass
class Enrichment:
    fetched_at: datetime
    patch: dict[str, Any] | None
    error: str | None


@dataclass
class Meta:
    first_seen_at: str
    last_seen_at: str
    delisted_at: str | None


class Store:
    def __init__(self, path: str | Path, *, sources: Iterable[Source] | None = None) -> None:
        """``sources``: the enabled sources (default ``enabled_sources()``, from
        ``LOGR_SOURCES``); see ``is_enabled``."""
        self.enabled = frozenset(sources) if sources is not None else enabled_sources()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the web server may open a Store in one worker
        # thread and use it in another; each request gets its own Store.
        self.db = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        if str(path) != ":memory:":
            # WAL lets the web server read while a sync writes.
            self.db.execute("PRAGMA journal_mode=WAL")
        self._migrate()

    def _migrate(self) -> None:
        migrations.migrate(self.db)  # one PRAGMA read when already up to date

    def close(self) -> None:
        self.db.close()

    # --- source permissions (LOGR_SOURCES) ----------------------------------

    def is_enabled(self, source: Source | str) -> bool:
        """Whether this source's data may be synced and shown publicly
        (``source_enabled`` with this store's ``LOGR_SOURCES``)."""
        return source_enabled(source, self.enabled)

    def disabled_sources(self) -> list[Source]:
        """Sources turned off, for SQL filters."""
        return [s for s in Source if not self.is_enabled(s)]

    # --- listings ---------------------------------------------------------

    def upsert_many(self, items: Iterable[Hackathon]) -> UpsertResult:
        res = UpsertResult()
        now = _iso(utcnow()) or ""
        with self.db:
            for h in items:
                row = self.db.execute("SELECT data FROM hackathons WHERE uid = ?", (h.uid,)).fetchone()
                payload = h.model_dump(mode="json", exclude={"fetched_at"})
                blob = json.dumps(payload, sort_keys=True)
                cols = _columns(h)
                if row is None:
                    insert_listing(self.db, h, now, blob=blob)
                    res.created += 1
                    continue
                old_raw = json.loads(row["data"])
                if json.dumps(old_raw, sort_keys=True) == blob:
                    self.db.execute("UPDATE hackathons SET last_seen_at = ? WHERE uid = ?", (now, h.uid))
                    res.unchanged += 1
                    continue
                for f, old_v, new_v in self._changes(old_raw, payload):
                    self.db.execute(
                        "INSERT INTO date_changes (uid, field, old_value, new_value, changed_at) VALUES (?,?,?,?,?)",
                        (h.uid, f, old_v, new_v, now),
                    )
                    res.date_changes.append((h.uid, f, old_v, new_v))
                self.db.execute(
                    "UPDATE hackathons SET title=?, url=?, registration_closes_at=?, submission_deadline=?,"
                    " starts_at=?, owner=?, kind=?, country_code=?, data=?, last_seen_at=? WHERE uid=?",
                    (*cols, blob, now, h.uid),
                )
                res.updated += 1
        return res

    @classmethod
    def _changes(cls, old_raw: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str | None, str | None]]:
        """Every row ``date_changes`` gets for one update: date moves, then the
        other tracked facts, sorted by field."""
        old = Hackathon.model_validate(old_raw).model_dump(mode="json")
        return sorted(cls._date_diff(old, new) + cls._field_diff(old, new))

    @staticmethod
    def _field_diff(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str | None, str | None]]:
        """Changes to prize, mode, location, team size ("Prize TBA" → "$5,000")
        and whether the winners are announced. As with dates, a value
        published for the first time (often a detail page read after the
        listing) isn't a change; one taken away is."""
        def team(d: dict[str, Any]) -> str | None:
            lo, hi = d.get("team_size_min"), d.get("team_size_max")
            return None if lo is None and hi is None else f"{lo or '?'}–{hi or '?'}"

        def value(d: dict[str, Any], f: str) -> str | None:
            if f == "winners_announced":
                w = d.get(f)
                return WINNERS[w] if isinstance(w, bool) else None
            v = team(d) if f == "team_size" else d.get(f)
            return None if v in (None, "") or (f == "mode" and v == "unknown") else str(v)

        out = []
        for f in TRACKED_FIELDS:
            old_v, new_v = value(old, f), value(new, f)
            if old_v is not None and old_v != new_v:
                out.append((f, old_v, new_v))
        return out

    @staticmethod
    def _date_diff(old_raw: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str | None, str | None]]:
        """Real date moves only. An approximate date being replaced by the exact
        one (or a round timeline appearing for the first time) is refinement,
        not the organizer changing anything, so it isn't logged."""
        old = Hackathon.model_validate(old_raw).model_dump(mode="json")
        changes = []
        for f in TRACKED_DATES:
            if old.get(f) != new.get(f) and f not in old.get("approx_fields", []):
                if old.get(f) is None:
                    continue  # newly published, not moved
                changes.append((f, old.get(f), new.get(f)))
        ro, rn = _round_map(old), _round_map(new)
        if ro:
            for name in ro.keys() | rn.keys():
                if ro.get(name) != rn.get(name):
                    changes.append((f"round: {name}", ro.get(name), rn.get(name)))
        return sorted(changes)

    def mark_seen(self, source: Source, seen_uids: set[str], *, scope: str = "",
                  delist_after: int = DELIST_AFTER) -> int:
        """After a *successful* sync: reset seen listings, count misses for the
        rest, and delist those missing ``delist_after`` times in a row.
        Returns how many were newly delisted.

        ``scope`` is what the connector searched (``Connector.scope``). A listing
        last seen under another scope (Luma: other cities) wasn't looked for, so
        it isn't counted as missing; rows from before scopes were recorded are."""
        now = _iso(utcnow())
        with self.db:
            known = {r["uid"] for r in self.db.execute("SELECT uid FROM hackathons WHERE source=?", (source.value,))}
            seen = known & seen_uids
            missing = known - seen_uids
            self.db.executemany("UPDATE hackathons SET missing_syncs=0, delisted_at=NULL, fetch_scope=? WHERE uid=?",
                                [(scope, u) for u in seen])
            self.db.executemany("UPDATE hackathons SET missing_syncs=missing_syncs+1 "
                                "WHERE uid=? AND (fetch_scope IS NULL OR fetch_scope=?)",
                                [(u, scope) for u in missing])
            cur = self.db.execute(
                "UPDATE hackathons SET delisted_at=? WHERE source=? AND delisted_at IS NULL AND missing_syncs>=?",
                (now, source.value, delist_after),
            )
        return cur.rowcount

    # --- enrichment cache -------------------------------------------------

    def get_enrichment(self, uid: str) -> Enrichment | None:
        r = self.db.execute("SELECT * FROM enrichments WHERE uid=?", (uid,)).fetchone()
        if not r:
            return None
        return Enrichment(datetime.fromisoformat(r["fetched_at"].replace("Z", "+00:00")),
                          json.loads(r["patch"]) if r["patch"] else None, r["error"])

    def save_enrichment(self, uid: str, patch: dict[str, Any] | None, error: str | None = None) -> None:
        """On error the previous patch is kept, so a flaky detail page doesn't
        throw away good dates."""
        now = _iso(utcnow())
        with self.db:
            if error:
                self.db.execute(
                    "INSERT INTO enrichments (uid, fetched_at, patch, error) VALUES (?,?,NULL,?)"
                    " ON CONFLICT(uid) DO UPDATE SET fetched_at=excluded.fetched_at, error=excluded.error",
                    (uid, now, error),
                )
            else:
                self.db.execute(
                    "INSERT INTO enrichments (uid, fetched_at, patch, error) VALUES (?,?,?,NULL)"
                    " ON CONFLICT(uid) DO UPDATE SET fetched_at=excluded.fetched_at, patch=excluded.patch, error=NULL",
                    (uid, now, json.dumps(patch) if patch else None),
                )

    def enrichment_is_fresh(self, e: Enrichment | None, ttl: timedelta, now: datetime | None = None) -> bool:
        if e is None:
            return False
        age = (now or utcnow()) - e.fetched_at
        # failed lookups are retried sooner, but not on every sync
        return age < (min(ttl, timedelta(hours=1)) if e.error else ttl)

    # --- sync log ---------------------------------------------------------

    def start_run(self, source: Source) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO sync_runs (source, started_at) VALUES (?, ?)", (source.value, _iso(utcnow()))
            )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def finish_run(self, run_id: int, *, fetched: int, result: UpsertResult | None, error: str | None,
                   enriched: int = 0, enrich_errors: int = 0, delisted: int = 0,
                   coverage: Mapping[str, float] | None = None) -> None:
        """``coverage``: field -> share of listings that had it (see ``sync.coverage``)."""
        cov = coverage or {}
        with self.db:
            self.db.execute(
                "UPDATE sync_runs SET finished_at=?, fetched=?, created=?, updated=?, error=?,"
                " enriched=?, enrich_errors=?, delisted=?, cov_deadline=?, cov_location=?, cov_prize=? WHERE id=?",
                (_iso(utcnow()), fetched, result.created if result else 0, result.updated if result else 0,
                 error, enriched, enrich_errors, delisted,
                 cov.get("deadline"), cov.get("location"), cov.get("prize"), run_id),
            )

    # --- reads ------------------------------------------------------------

    def catalog_version(self) -> int:
        """A number that changes, in the same transaction, with every write that
        could change what ``all`` returns (triggers from migration 5; see
        ``logr.catalog``), whichever process or connection made it."""
        return int(self.db.execute("SELECT version FROM catalog_version WHERE id = 1").fetchone()[0])

    def all(self, sources: Iterable[Source] | None = None, *, include_delisted: bool = False) -> list[Hackathon]:
        """The public catalog: listings from enabled sources only (``is_enabled``),
        so a disabled source's listings vanish from lists, searches and merged
        groups at once, and a hackathon also listed on an enabled source shows
        only that copy. Never a listing someone added by hand (``owned``)."""
        clauses, args = ["owner IS NULL"], []
        if sources:
            srcs = [s.value for s in sources]
            clauses.append(f"source IN ({','.join('?' * len(srcs))})")
            args += srcs
        off = [s.value for s in self.disabled_sources()]
        if off:
            clauses.append(f"source NOT IN ({','.join('?' * len(off))})")
            args += off
        if not include_delisted:
            clauses.append("delisted_at IS NULL")
        sql = "SELECT data FROM hackathons" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        return [Hackathon.model_validate_json(r["data"]) for r in self.db.execute(sql, args)]

    def owned(self, owner: str, *, include_delisted: bool = False) -> list[Hackathon]:
        """Listings added by hand that ``owner`` ("u:<user_id>") may see, newest first."""
        return [h for h, _ in self.owned_with_first_seen(owner, include_delisted=include_delisted)]

    def owned_with_first_seen(self, owner: str, *,
                              include_delisted: bool = False) -> list[tuple[Hackathon, str]]:
        """``owned``, each with when it was added (``first_seen_at``), in the
        same query: ``first_seen`` holds public listings only, and "newest" and
        "new since your last visit" need these too."""
        sql = ("SELECT data, first_seen_at FROM hackathons WHERE owner = ?"
               + ("" if include_delisted else " AND delisted_at IS NULL"))
        return [(Hackathon.model_validate_json(r["data"]), r["first_seen_at"])
                for r in self.db.execute(sql + " ORDER BY first_seen_at DESC, uid", (owner,))]

    def get_for(self, uid: str, user_id: str | None) -> Hackathon | None:
        """A listing by uid as ``user_id`` may see it: one someone else added by
        hand is None, unless a workspace the user is a member of tracks it
        (``shared_with``). Doesn't check ``is_enabled`` (see ``source_enabled``)."""
        h = self.get(uid)
        if h is not None and h.owner is not None and (
                user_id is None or (h.owner != owner_key(user_id) and not self.shared_with(uid, user_id))):
            return None
        return h

    # Phase 9.2: a listing added by hand that a workspace tracks is seen by the
    # workspace's members (and by nobody else); membership is read every time.
    _SHARED = ("FROM workspace_members m JOIN tracked t ON t.scope_id = 'w:' || m.workspace_id"
               " JOIN hackathons h ON h.uid = t.uid WHERE m.user_id = ? AND h.owner IS NOT NULL AND h.owner != ?")

    def shared_with(self, uid: str, user_id: str) -> bool:
        """Does a workspace ``user_id`` is a member of track ``uid``?"""
        if not workspaces_enabled():
            return False
        return self.db.execute(f"SELECT 1 {self._SHARED} AND h.uid = ? LIMIT 1",
                               (user_id, owner_key(user_id), uid)).fetchone() is not None

    def shared_listings(self, user_id: str) -> list[Hackathon]:
        """Listings someone else added by hand that a workspace of ``user_id``
        tracks (one query)."""
        if not workspaces_enabled():
            return []
        return [Hackathon.model_validate_json(r[0]) for r in self.db.execute(
            f"SELECT DISTINCT h.data, h.uid {self._SHARED} ORDER BY h.uid", (user_id, owner_key(user_id)))]

    def hand_added(self, user_id: str) -> tuple[list[tuple[Hackathon, str]], list[Hackathon]]:
        """(``owned_with_first_seen`` of the user's own, delisted included;
        ``shared_listings``) in ONE statement: a workspace's board with a
        listing added by hand needs both, and has a statement budget (PLAN §6)."""
        key = owner_key(user_id)
        if not workspaces_enabled():
            return self.owned_with_first_seen(key, include_delisted=True), []
        rows = self.db.execute(f"SELECT data, first_seen_at, 1 AS mine, uid FROM hackathons WHERE owner = ?"
                               f" UNION SELECT h.data, h.first_seen_at, 0, h.uid {self._SHARED}",
                               (key, user_id, key)).fetchall()
        own = sorted(((r[3], r[0], r[1]) for r in rows if r[2]), key=lambda x: x[0])  # by uid, then newest first:
        own.sort(key=lambda x: x[2], reverse=True)  # owned_with_first_seen's order
        shared = sorted(((r[3], r[0]) for r in rows if not r[2]), key=lambda x: x[0])
        return ([(Hackathon.model_validate_json(data), seen) for _, data, seen in own],
                [Hackathon.model_validate_json(data) for _, data in shared])

    def get(self, uid: str) -> Hackathon | None:
        """Any listing by uid, private ones included: code that shows it to a
        user calls ``get_for`` (or checks ``owner`` and ``is_enabled`` itself)."""
        row = self.db.execute("SELECT data FROM hackathons WHERE uid = ?", (uid,)).fetchone()
        return Hackathon.model_validate_json(row["data"]) if row else None

    def meta(self, uid: str) -> Meta | None:
        r = self.db.execute("SELECT first_seen_at, last_seen_at, delisted_at FROM hackathons WHERE uid=?",
                            (uid,)).fetchone()
        return Meta(r["first_seen_at"], r["last_seen_at"], r["delisted_at"]) if r else None

    def first_seen(self) -> dict[str, str]:
        """uid -> ``first_seen_at`` of every public listing, for "newest" and
        "new since last visit" (Phase 8.3). One query; the listings cache keeps it."""
        return {r[0]: r[1] for r in self.db.execute("SELECT uid, first_seen_at FROM hackathons WHERE owner IS NULL")}

    def history(self, uid: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT field, old_value, new_value, changed_at FROM date_changes WHERE uid=? ORDER BY id", (uid,)
        ).fetchall()

    def last_runs(self) -> list[sqlite3.Row]:
        """The latest run of each enabled source (a disabled one isn't synced, so
        its last run would read as failing or stale for ever)."""
        return [r for r in self.db.execute(
            "SELECT r.* FROM sync_runs r JOIN (SELECT source, MAX(id) id FROM sync_runs GROUP BY source) m"
            " ON r.id = m.id ORDER BY r.source"
        ) if self.is_enabled(r["source"])]

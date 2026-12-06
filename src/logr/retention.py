"""Pruning data nobody needs any more, so the database doesn't grow forever.

- ``notify_sent`` rows older than ``SENT_DAYS``. Safe: a reminder is at most
  60 days before its deadline (``notify.MAX_OFFSET``), so its deadline has
  passed; moved alerts are only produced for changes since the last pass. Kept:
  ``health:error|empty|drift`` keys of a source's latest run, which a pass
  would otherwise send again if the source hasn't run since; and
  ``payout:<uid>`` keys while some board still tracks that uid, because the
  payout reminder fires once (Phase 9.4) and would fire again without its key.
- Detail-page cache (``enrichments``) of listings delisted ``ENRICH_DAYS`` ago.
- Listings delisted ``LISTING_DAYS`` ago that nobody tracks, with their date
  changes and cache.
- Sessions past their idle or absolute limit (``logr.accounts``); they no
  longer work, this only removes the rows.
- Listings from sources turned off by ``LOGR_SOURCES`` that nobody tracks,
  with their date changes and cache, at once: that's the takedown path when a
  source asks Logr to stop (docs/SOURCES.md). Tracked ones stay, so their
  users' reminders keep working.
- Tracked hackathons in the trash for ``TRASH_DAYS`` (Phase 9.4: untrack moves
  them there), with their notes, team, to-dos, history and mutes.
- The address an expired workspace invite was emailed to (Phase 9.2).
- Phase 10, at the ages in ``logr.limits``: extraction drafts (whatever their
  status), the ids of forwarded emails already read, cached extraction results,
  access tokens revoked or expired a while ago, and round checks of listings
  that no longer exist. LLM usage records first forget whose they were
  (``LLM_USAGE_USER_DAYS``), then go (``LLM_USAGE_DAYS``): until then the
  monthly budget and the admin's cost page count them.

Runs after every scheduled sync, and as ``logr prune``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from logr import accounts, limits, migrations, tracking
from logr.models import Source
from logr.store import enabled_sources, source_enabled
from logr.workspaces import forget_expired_emails

SENT_DAYS = 90
ENRICH_DAYS = 30
LISTING_DAYS = 365
TRASH_DAYS = tracking.TRASH_DAYS


@dataclass
class Pruned:
    notify_sent: int = 0
    enrichments: int = 0
    listings: int = 0
    date_changes: int = 0
    sessions: int = 0
    disabled_listings: int = 0  # from sources LOGR_SOURCES turns off (date changes counted above)
    trash: int = 0  # tracked hackathons emptied from the trash (Phase 9.4)
    invite_emails: int = 0  # Phase 9.2: addresses of expired workspace invites, cleared
    # Phase 10
    drafts: int = 0
    ingest_messages: int = 0
    llm_cache: int = 0
    llm_usage: int = 0  # deleted
    llm_usage_forgotten: int = 0  # kept, no longer saying whose they were
    api_tokens: int = 0
    round_checks: int = 0

    @property
    def total(self) -> int:
        return (self.notify_sent + self.enrichments + self.listings + self.date_changes + self.sessions
                + self.disabled_listings + self.trash + self.invite_emails + self.drafts + self.ingest_messages
                + self.llm_cache + self.llm_usage + self.llm_usage_forgotten + self.api_tokens + self.round_checks)


def _kept_outcome_key(key: str, tracked: set[str]) -> bool:
    """A ``payout:<uid>`` key of a hackathon still tracked somewhere: the
    reminder it stands for must stay sent (``notify.PAYOUT_AFTER``)."""
    return key.startswith("payout:") and key[len("payout:"):] in tracked


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _ts(col: str) -> str:
    """Timestamps are written both as ``...Z`` and ``...+00:00``; compare as text
    after normalizing to the ``Z`` form."""
    return f"replace({col}, '+00:00', 'Z')"


def prune(db: sqlite3.Connection, now: datetime, *, dry_run: bool = False,
          enabled: Collection[Source] | None = None) -> Pruned:
    """``enabled``: the enabled sources (default ``LOGR_SOURCES``)."""
    migrations.migrate(db)
    enabled = enabled_sources() if enabled is None else enabled
    off = [s.value for s in Source if not source_enabled(s, enabled)]
    out = Pruned()
    sent_before = _iso(now - timedelta(days=SENT_DAYS))
    enrich_before = _iso(now - timedelta(days=ENRICH_DAYS))
    listing_before = _iso(now - timedelta(days=LISTING_DAYS))
    latest_health = {f"health:{kind}:{src}:{rid}"
                     for src, rid in db.execute("SELECT source, MAX(id) FROM sync_runs GROUP BY source")
                     for kind in ("error", "empty", "drift")}

    trash_before = _iso(now - timedelta(days=TRASH_DAYS))

    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        tracked = {r[0] for r in db.execute("SELECT DISTINCT uid FROM tracked")}
        old_sent = [(r[0], r[1], r[2]) for r in db.execute(
            f"SELECT user_id, key, channel FROM notify_sent WHERE {_ts('sent_at')} < ?", (sent_before,))
            if r[1] not in latest_health and not _kept_outcome_key(r[1], tracked)]
        out.notify_sent = len(old_sent)
        db.executemany("DELETE FROM notify_sent WHERE user_id=? AND key=? AND channel=?", old_sent)

        gone = [r[0] for r in db.execute(
            f"SELECT uid FROM hackathons WHERE delisted_at IS NOT NULL AND {_ts('delisted_at')} < ?"
            " AND uid NOT IN (SELECT uid FROM tracked)", (listing_before,))]
        out.listings = len(gone)
        out.date_changes = sum(db.execute("DELETE FROM date_changes WHERE uid=?", (u,)).rowcount for u in gone)
        db.executemany("DELETE FROM enrichments WHERE uid=?", [(u,) for u in gone])
        db.executemany("DELETE FROM hackathons WHERE uid=?", [(u,) for u in gone])

        taken_down = [r[0] for r in db.execute(
            f"SELECT uid FROM hackathons WHERE source IN ({','.join('?' * len(off))})"
            " AND uid NOT IN (SELECT uid FROM tracked)", off)] if off else []
        out.disabled_listings = len(taken_down)
        out.date_changes += sum(db.execute("DELETE FROM date_changes WHERE uid=?", (u,)).rowcount
                                for u in taken_down)
        db.executemany("DELETE FROM enrichments WHERE uid=?", [(u,) for u in taken_down])
        db.executemany("DELETE FROM hackathons WHERE uid=?", [(u,) for u in taken_down])

        out.enrichments = db.execute(
            "DELETE FROM enrichments WHERE uid IN (SELECT uid FROM hackathons WHERE delisted_at IS NOT NULL"
            f" AND {_ts('delisted_at')} < ?)", (enrich_before,)).rowcount

        emptied = db.execute(f"SELECT scope_id, uid FROM tracked WHERE deleted_at IS NOT NULL"
                             f" AND {_ts('deleted_at')} < ?", (trash_before,)).fetchall()
        out.trash = sum(tracking.delete_rows(db, scope_id, uid) for scope_id, uid in emptied)

        dead = accounts.expired_sessions(db, now)
        out.sessions = len(dead)
        db.executemany("DELETE FROM sessions WHERE id=?", [(i,) for i in dead])

        # Phase 9.2: an expired email invite no longer needs its address
        out.invite_emails = forget_expired_emails(db, now)
        _prune_phase10(db, now, out)
        if dry_run:
            db.rollback()
        else:
            db.commit()
    except BaseException:
        db.rollback()
        raise
    return out


def _before(now: datetime, days: int) -> str:
    return _iso(now - timedelta(days=days))


def _prune_phase10(db: sqlite3.Connection, now: datetime, out: Pruned) -> None:
    """Phase 10's records, in the caller's transaction (ages in ``logr.limits``)."""
    out.drafts = db.execute(f"DELETE FROM ingest_drafts WHERE {_ts('created_at')} < ?",
                            (_before(now, limits.INGEST_DRAFT_DAYS),)).rowcount
    out.ingest_messages = db.execute(f"DELETE FROM ingest_messages WHERE {_ts('received_at')} < ?",
                                     (_before(now, limits.INGEST_MESSAGE_DAYS),)).rowcount
    out.llm_cache = db.execute(f"DELETE FROM llm_cache WHERE {_ts('created_at')} < ?",
                               (_before(now, limits.LLM_CACHE_DAYS),)).rowcount
    out.llm_usage = db.execute(f"DELETE FROM llm_usage WHERE {_ts('at')} < ?",
                               (_before(now, limits.LLM_USAGE_DAYS),)).rowcount
    out.llm_usage_forgotten = db.execute(
        f"UPDATE llm_usage SET user_id = NULL WHERE user_id IS NOT NULL AND {_ts('at')} < ?",
        (_before(now, limits.LLM_USAGE_USER_DAYS),)).rowcount
    gone = _before(now, limits.API_TOKEN_GONE_DAYS)
    out.api_tokens = db.execute(
        f"DELETE FROM api_tokens WHERE (revoked_at IS NOT NULL AND {_ts('revoked_at')} < ?)"
        f" OR (expires_at IS NOT NULL AND {_ts('expires_at')} < ?)", (gone, gone)).rowcount
    out.round_checks = db.execute("DELETE FROM round_checks WHERE uid NOT IN (SELECT uid FROM hackathons)").rowcount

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

Runs after every scheduled sync, and as ``logr prune``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from logr import accounts, migrations, tracking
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

    @property
    def total(self) -> int:
        return (self.notify_sent + self.enrichments + self.listings + self.date_changes + self.sessions
                + self.disabled_listings + self.trash + self.invite_emails)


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
        if dry_run:
            db.rollback()
        else:
            db.commit()
    except BaseException:
        db.rollback()
        raise
    return out

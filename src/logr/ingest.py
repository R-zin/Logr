"""Making a draft from text, for every input (Phase 10.1-10.2).

PHASE 10 (c) wrote this minimal version so forwarded email (``logr.mailingest``)
doesn't depend on Phase 10 (b), which builds ``POST /api/ingest`` and the
review page; the lead reconciles the two at merge. It keeps the rules every
input shares: the text goes to the extractor as the user (their timezone,
their daily number), and only ``input_sha256`` and the draft are stored, never
the text. Nothing becomes a listing until the user confirms the draft.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime
from typing import Literal

from logr import accounts, limits, migrations
from logr.extract import Draft, Extractor
from logr.searches import Preferences

SourceKind = Literal["text", "url", "email", "extension"]


def review_path(draft_id: int) -> str:
    """Where the dashboard shows a draft to check and save (Phase 10 (b)'s page)."""
    return f"/add/?draft={draft_id}"


def draft_from_text(db: sqlite3.Connection, user_id: str, text: str, *, source_kind: SourceKind,
                    source_url: str | None = None, extractor: Extractor,
                    now: datetime | None = None) -> tuple[int, Draft]:
    """Ask ``extractor`` for a draft from ``text`` (cut to ``INGEST_TEXT_CHARS``)
    on ``user_id``'s behalf and keep it for them: ``(draft id, draft)``. The
    user's oldest drafts go past ``INGEST_DRAFTS_MAX``. Raises what the
    extractor raises (``ExtractorUnavailable``, ``ExtractorError``), having
    stored nothing."""
    migrations.migrate(db)
    now = now or accounts.utcnow()
    text = text[:limits.INGEST_TEXT_CHARS]
    tz = Preferences(db, user_id).get("tz") or "UTC"
    draft = extractor.extract(text, source_url=source_url, user_tz=tz, now=now, purpose="ingest", user_id=user_id)
    blob = draft.model_dump_json()
    limits.check_text("a draft", blob, limits.INGEST_DRAFT_CHARS)
    with db:
        cur = db.execute(
            "INSERT INTO ingest_drafts (user_id, created_at, source_kind, source_url, input_sha256, draft)"
            " VALUES (?,?,?,?,?,?)",
            (user_id, accounts.iso(now), source_kind, source_url, hashlib.sha256(text.encode()).hexdigest(), blob))
        db.execute("DELETE FROM ingest_drafts WHERE user_id = ? AND id NOT IN (SELECT id FROM ingest_drafts"
                   " WHERE user_id = ? ORDER BY id DESC LIMIT ?)", (user_id, user_id, limits.INGEST_DRAFTS_MAX))
    return int(cur.lastrowid or 0), draft

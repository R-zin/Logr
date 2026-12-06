"""Hackathons read from text (Phase 10.1-10.2): pasted text, a page whose
address the user gives, a forwarded email or a page the browser extension
sends become a *draft*, and a draft becomes a listing only when its user
confirms it.

``create`` asks the extractor (``logr.extract``) for a draft and keeps it in
``ingest_drafts`` with a fingerprint of the input (``input_sha256``: the text
and where it came from, nothing else), never the input itself: what is kept
of the text is the quotes the draft shows as evidence. Only users with a
confirmed email address may (the local user of local mode is exempt). A
pending draft of the same user with the same fingerprint, read in the same
timezone (``Draft.read_tz``: the same words mean another instant in another
zone) and by the same extractor prompt (``Draft.prompt_version``), is returned
instead of asking again, so pressing the button twice costs one extraction.
A user keeps at most ``limits.INGEST_DRAFTS_MAX`` drafts
(the oldest go first); retention deletes them after ``INGEST_DRAFT_DAYS``.

``save`` is the confirmation: the draft's values with the user's edits on top
(``Draft.listing_fields``), saved exactly like ``logr add`` (``manual.add``,
the same checks and limits). A draft that says it isn't a hackathon needs
``override_not_hackathon``. Optionally the listing is also suggested for
everyone (8.4's rules) and tracked on a board. Everything that could refuse
is checked before the listing is saved, so a refusal leaves the draft pending
and nothing saved.

The API (``logr.api.ingest``), ``logr add --from`` and the email and
extension ways in all go through here.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from logr import emailconfirm, extract, limits, manual, pagetext, suggestions
from logr.extract import Draft, Extractor
from logr.models import Hackathon, utcnow
from logr.store import Store
from logr.tracking import Tracked, Tracker

SOURCE_KINDS = ("text", "url", "email", "extension")
PENDING, SAVED, DISCARDED = "pending", "saved", "discarded"
STATUSES = (PENDING, SAVED, DISCARDED)
PURPOSE = "ingest"  # what the extractor records the request as (llm_usage.purpose)
SHORTENED = ("The text was shortened to fit: Logr kept the beginning and the parts with dates first. "
             "Check for anything missing.")  # to_draft's sentence (it may add a count), so it's never said twice
SHORTENED_START = "The text was shortened to fit"
_COLS = "id, user_id, created_at, source_kind, source_url, status, saved_uid, draft"


class NotFound(LookupError):
    """No draft with that id that is this user's (it may be someone else's:
    callers answer 404 either way)."""


class NotPending(ValueError):
    """Already saved or discarded: a draft is confirmed once."""


class NotAHackathon(ValueError):
    """The draft says it isn't a hackathon, and the user didn't say to save it anyway."""


class NeedsVerifiedEmail(PermissionError):
    """Extraction costs money: only a user with a confirmed email address may ask for it."""

    def __init__(self) -> None:
        super().__init__("To read hackathons from text, first confirm an email address in Settings "
                         "(under Notifications).")


@dataclass(frozen=True)
class DraftRecord:
    id: int
    user_id: str
    created_at: datetime
    source_kind: str
    source_url: str | None
    status: str
    saved_uid: str | None  # the listing it became, once saved
    draft: Draft

    @classmethod
    def from_row(cls, r: tuple[Any, ...]) -> DraftRecord:
        did, user_id, created_at, kind, url, status, saved_uid, draft = r
        return cls(id=did, user_id=user_id, created_at=_dt(created_at), source_kind=kind, source_url=url,
                   status=status, saved_uid=saved_uid, draft=Draft.model_validate_json(draft))


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def may_extract(db: sqlite3.Connection, user_id: str) -> bool:
    """A confirmed email address that hasn't bounced (the local user of local
    mode runs the server and is exempt, as for reminders)."""
    if not emailconfirm.needs_confirmation(user_id):
        return True
    return db.execute("SELECT 1 FROM email_addresses WHERE user_id = ? AND confirmed_at IS NOT NULL"
                      " AND bounced_at IS NULL", (user_id,)).fetchone() is not None


def input_sha256(text: str, source_url: str | None) -> str:
    """The input's fingerprint, stored instead of the input: SHA-256 of where it
    came from and the text with its spacing normalized (the same text pasted
    twice with different line breaks is the same input)."""
    return hashlib.sha256(f"{source_url or ''}\n{' '.join(text.split())}".encode()).hexdigest()


def shorten(text: str, limit: int) -> tuple[str, bool]:
    """``text`` within ``limit`` characters, keeping what ``pagetext.cap_input``
    keeps (the beginning and every part that mentions dates); whether it was
    cut. For a fetched page or an email, which the user can't trim first."""
    if len(text) <= limit:
        return text, False
    tokens = max(pagetext.MIN_TOKENS, pagetext.estimate_tokens(text) * limit // len(text))
    while True:
        out = pagetext.cap_input(text, tokens).text
        if len(out) <= limit or tokens == pagetext.MIN_TOKENS:
            return out[:limit], True
        tokens = max(pagetext.MIN_TOKENS, tokens * 3 // 4)


def _said_shortened(draft: Draft) -> Draft:
    said = any(w.startswith(SHORTENED_START) for w in draft.warnings)
    warnings = draft.warnings if said else [*draft.warnings, SHORTENED]
    return draft.model_copy(update={"truncated": True, "warnings": warnings})


def create(db: sqlite3.Connection, user_id: str, text: str, *, source_kind: str, extractor: Extractor,
           user_tz: str, source_url: str | None = None, now: datetime | None = None) -> tuple[DraftRecord, bool]:
    """A draft read from ``text`` for ``user_id`` and whether it is new (False:
    their pending draft of the same input, and the extractor wasn't asked).
    ``source_kind`` says how the text came (``SOURCE_KINDS``); ``source_url``
    is the page it came from, if any (never fetched here). Text over
    ``limits.INGEST_TEXT_CHARS`` is shortened and the draft says so. Raises
    ``NeedsVerifiedEmail``, ``ValueError`` for empty text or an unknown kind,
    and whatever the extractor raises (``ExtractorUnavailable``,
    ``ExtractorError``)."""
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"source_kind must be one of {', '.join(SOURCE_KINDS)}")
    if not text.strip():
        raise ValueError("there's nothing to read: the text is empty")
    if not may_extract(db, user_id):
        raise NeedsVerifiedEmail()
    now = now or utcnow()
    text, cut = shorten(text, limits.INGEST_TEXT_CHARS)
    sha = input_sha256(text, source_url)
    prompt = getattr(extractor, "prompt_version", None)
    for row in db.execute(f"SELECT {_COLS} FROM ingest_drafts WHERE user_id = ? AND input_sha256 = ? AND status = ?"
                          " ORDER BY id DESC", (user_id, sha, PENDING)).fetchall():
        rec = DraftRecord.from_row(tuple(row))
        if rec.draft.read_tz == user_tz and (prompt is None or rec.draft.prompt_version == prompt):
            return rec, False
    draft = extractor.extract(text, source_url=source_url, user_tz=user_tz, now=now, purpose=PURPOSE,
                              user_id=user_id)
    draft = draft.model_copy(update={"read_tz": user_tz, "prompt_version": prompt})
    if cut:
        draft = _said_shortened(draft)
    blob = draft.model_dump_json()
    if len(blob) > limits.INGEST_DRAFT_CHARS:  # can't happen with to_draft's caps; never store more than this
        raise extract.ExtractorError("Logr read more from that text than it can keep. Paste only the part about "
                                     "the hackathon.")
    with db:
        cur = db.execute("INSERT INTO ingest_drafts (user_id, created_at, source_kind, source_url, input_sha256,"
                         " draft) VALUES (?,?,?,?,?,?)", (user_id, _iso(now), source_kind, source_url, sha, blob))
        db.execute("DELETE FROM ingest_drafts WHERE user_id = ? AND id NOT IN (SELECT id FROM ingest_drafts"
                   " WHERE user_id = ? ORDER BY id DESC LIMIT ?)", (user_id, user_id, limits.INGEST_DRAFTS_MAX))
    assert cur.lastrowid is not None
    return get(db, user_id, cur.lastrowid), True


def mine(db: sqlite3.Connection, user_id: str, status: str | None = None) -> list[DraftRecord]:
    """The user's drafts, newest first (only those with ``status``, if given)."""
    if status is None:
        found = db.execute(f"SELECT {_COLS} FROM ingest_drafts WHERE user_id = ? ORDER BY id DESC", (user_id,))
    else:
        found = db.execute(f"SELECT {_COLS} FROM ingest_drafts WHERE user_id = ? AND status = ? ORDER BY id DESC",
                           (user_id, status))
    return [DraftRecord.from_row(tuple(r)) for r in found]


def get(db: sqlite3.Connection, user_id: str, draft_id: int) -> DraftRecord:
    row = db.execute(f"SELECT {_COLS} FROM ingest_drafts WHERE id = ? AND user_id = ?",
                     (draft_id, user_id)).fetchone()
    if row is None:
        raise NotFound(draft_id)
    return DraftRecord.from_row(tuple(row))


def _not_pending(rec: DraftRecord) -> NotPending:
    if rec.status == SAVED:
        return NotPending(f"draft #{rec.id} was already saved (as {rec.saved_uid})")
    return NotPending(f"draft #{rec.id} was discarded")


def discard(db: sqlite3.Connection, user_id: str, draft_id: int) -> DraftRecord:
    """Mark a pending draft discarded (again: nothing changes). A saved one
    can't be (``NotPending``): its listing is deleted like any other."""
    rec = get(db, user_id, draft_id)
    if rec.status == SAVED:
        raise _not_pending(rec)
    with db:
        db.execute("UPDATE ingest_drafts SET status = ? WHERE id = ? AND user_id = ? AND status = ?",
                   (DISCARDED, draft_id, user_id, PENDING))
    return get(db, user_id, draft_id)


@dataclass(frozen=True)
class Saved:
    record: DraftRecord
    hackathon: Hackathon
    suggestion: suggestions.Suggestion | None
    tracked: Tracked | None


def not_a_hackathon_message(draft: Draft) -> str:
    return (f"This draft doesn't look like a hackathon ({draft.reason or 'no reason given'}). Save it only if "
            "you're sure it is one.")


def save(store: Store, user_id: str, draft_id: int, changes: Mapping[str, Any] | None = None, *,
         override_not_hackathon: bool = False, suggest: bool = False, credit: bool = False,
         tracker: Tracker | None = None, now: datetime | None = None) -> Saved:
    """Confirm the draft: save its values with ``changes`` on top as a hackathon
    added by hand (see the module docstring). ``suggest``: also suggest it for
    everyone (``credit``: with the user's GitHub login); ``tracker``: also
    track it on that board. Raises ``NotFound``, ``NotPending``,
    ``NotAHackathon``, pydantic's ``ValidationError`` (the listing as edited
    isn't one ``logr add`` takes), ``LimitReached`` and
    ``suggestions.NoPublicName``; then nothing is saved."""
    db = store.db
    now = now or utcnow()
    rec = get(db, user_id, draft_id)
    if rec.status != PENDING:
        raise _not_pending(rec)
    if not rec.draft.is_hackathon and not override_not_hackathon:
        raise NotAHackathon(not_a_hackathon_message(rec.draft))
    fields = rec.draft.listing_fields(**dict(changes or {}))
    # everything that can refuse, before anything is saved
    limits.check_count(manual.count(db, user_id), manual.MANUAL_MAX, "hackathons added by hand")
    if suggest:
        suggestions.check_can_suggest(db, user_id, credit=credit, now=now)
    if tracker is not None:
        limits.check_count(tracker._active_count(), limits.TRACKED_MAX, "tracked hackathons (untrack some first)")
    with db:  # claimed first: two confirmations at once save it once
        claimed = db.execute("UPDATE ingest_drafts SET status = ? WHERE id = ? AND user_id = ? AND status = ?",
                             (SAVED, draft_id, user_id, PENDING)).rowcount
    if claimed != 1:
        raise _not_pending(get(db, user_id, draft_id))
    try:
        h = manual.add(store, user_id, fields)
    except BaseException:
        with db:
            db.execute("UPDATE ingest_drafts SET status = ? WHERE id = ?", (PENDING, draft_id))
        raise
    with db:
        db.execute("UPDATE ingest_drafts SET saved_uid = ? WHERE id = ?", (h.uid, draft_id))
    suggestion = suggestions.suggest(db, user_id, fields, credit=credit, now=now) if suggest else None
    tracked = tracker.track(h.uid) if tracker is not None else None
    return Saved(get(db, user_id, draft_id), h, suggestion, tracked)



def review_path(draft_id: int) -> str:
    """Where the dashboard opens a draft to check and save: the Add page, which
    loads ``?draft=ID`` into the review panel."""
    return f"/add/?draft={draft_id}"

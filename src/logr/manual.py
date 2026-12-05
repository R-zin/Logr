"""Hackathons added by hand (Phase 8.4): private to the user who added them.

One is a ``Hackathon`` with ``source=manual`` and ``owner = owner_key(user_id)``,
stored with every other listing (``Store.upsert_many``) but never public:
``Store.all`` leaves it out, and code that shows one listing by uid goes through
``View.visible`` or ``Store.get_for``. Its ``source_id`` is a random token, so
the uid can't be guessed and says nothing about who added it.

``ListingFields`` is what a person may type in for a listing. ``logr add``, the
API, the dashboard and suggestions for everyone (``logr.suggestions``) all use
it, so they are checked the same way: an https link, short one-line text, dates
with a timezone, and a size limit per user.
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from logr.limits import MANUAL_MAX, URL_CHARS, check_count
from logr.models import DATE_FIELDS, SHORT_TEXT, Hackathon, Kind, Mode, Source, owner_key, to_utc
from logr.store import Store

THEMES_MAX = 10
THEME_CHARS = 50
TEAM_SIZE_MAX = 100
# Rows keyed by a listing's uid: removed with the listing.
UID_TABLES = ("date_changes", "enrichments", "tracked_status_history", "tracked_team", "tracked_checklist",
              "tracked_notes", "tracked_mutes",
              "tracked", "not_interested")


def check_url(v: str) -> str:
    """A link someone typed in: https only, with a real host name and no
    credentials or spaces. Logr never fetches it; people click it."""
    v = v.strip()
    if len(v) > URL_CHARS:
        raise ValueError(f"the link is too long: at most {URL_CHARS} characters")
    if any(c.isspace() or ord(c) < 32 for c in v):
        raise ValueError("the link can't contain spaces")
    try:
        p = urlsplit(v)
        host = p.hostname or ""
        has_credentials = p.username is not None or p.password is not None
    except ValueError:
        raise ValueError("not a link") from None
    if p.scheme.lower() != "https":
        raise ValueError("the link must start with https://")
    if "." not in host or host.startswith(".") or host.endswith("."):
        raise ValueError("the link needs a full host name, like https://example.org/...")
    if has_credentials:
        raise ValueError("the link can't contain a user name or password")
    return v


def _line(v: str | None, what: str, limit: int = SHORT_TEXT) -> str | None:
    """One line of text, spaces collapsed; empty means not given."""
    if v is None:
        return None
    v = " ".join(v.split())
    if len(v) > limit:
        raise ValueError(f"{what} is too long: at most {limit} characters")
    return v or None


class ListingFields(BaseModel):
    """A hackathon as a person describes it. Every date needs a timezone
    (stored as UTC); unknown keys are refused, so ``owner`` or ``source`` can't
    be set from outside."""

    model_config = ConfigDict(extra="forbid")

    title: str
    url: str
    organizer: str | None = None
    mode: Mode = Mode.UNKNOWN
    location: str | None = None
    prize: str | None = None
    themes: list[str] = Field(default_factory=list)
    team_size_min: int | None = Field(default=None, ge=1, le=TEAM_SIZE_MAX)
    team_size_max: int | None = Field(default=None, ge=1, le=TEAM_SIZE_MAX)
    kind: Kind | None = None
    registration_opens_at: datetime | None = None
    registration_closes_at: datetime | None = None
    submission_deadline: datetime | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        out = _line(v, "the title")
        if out is None:
            raise ValueError("the title is empty")
        return out

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return check_url(v)

    @field_validator("organizer", "location", "prize")
    @classmethod
    def _text(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _line(v, f"the {info.field_name}")

    @field_validator("themes")
    @classmethod
    def _themes(cls, v: list[str]) -> list[str]:
        out: dict[str, str] = {}
        for t in v:
            t2 = _line(t, "a theme", THEME_CHARS)
            if t2:
                out.setdefault(t2.casefold(), t2)
        if len(out) > THEMES_MAX:
            raise ValueError(f"at most {THEMES_MAX} themes")
        return list(out.values())

    @field_validator(*DATE_FIELDS)
    @classmethod
    def _aware(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        if v is None:
            return None
        if v.tzinfo is None:
            raise ValueError("give the time with its timezone, e.g. 2026-12-20T18:30:00+05:30 or ...Z")
        return to_utc(v, str(info.field_name).replace("_", " "))  # ValueError near either end of the calendar

    @model_validator(mode="after")
    def _in_order(self) -> ListingFields:
        if self.team_size_min and self.team_size_max and self.team_size_min > self.team_size_max:
            raise ValueError("the smallest team size is larger than the largest")
        if self.starts_at and self.ends_at and self.ends_at < self.starts_at:
            raise ValueError("it ends before it starts")
        if self.registration_opens_at and self.registration_closes_at \
                and self.registration_closes_at < self.registration_opens_at:
            raise ValueError("registration closes before it opens")
        return self

    def to_hackathon(self, source: Source, source_id: str, *, owner: str | None = None,
                     suggested_by: str | None = None) -> Hackathon:
        return Hackathon(source=source, source_id=source_id, owner=owner, suggested_by=suggested_by,
                         **self.model_dump())

    @classmethod
    def from_hackathon(cls, h: Hackathon) -> ListingFields:
        """The fields of a stored listing a person could have typed in (checked
        again: an export file can be edited)."""
        return cls.model_validate(h.model_dump(include=set(cls.model_fields)))


class NotYours(LookupError):
    """No listing with that uid that this user added by hand (it may exist and
    be someone else's: callers answer 404 either way)."""


def new_source_id() -> str:
    return secrets.token_urlsafe(16)


def count(db: sqlite3.Connection, user_id: str) -> int:
    return int(db.execute("SELECT COUNT(*) FROM hackathons WHERE owner = ?", (owner_key(user_id),)).fetchone()[0])


def get(store: Store, user_id: str, uid: str) -> Hackathon:
    """The user's own listing added by hand, or ``NotYours``."""
    h = store.get_for(uid, user_id)
    if h is None or h.source is not Source.MANUAL or h.owner != owner_key(user_id):
        raise NotYours(uid)
    return h


def add(store: Store, user_id: str, fields: ListingFields) -> Hackathon:
    """Store a new listing visible only to ``user_id`` (at most ``MANUAL_MAX``)."""
    check_count(count(store.db, user_id), MANUAL_MAX, "hackathons added by hand")
    h = fields.to_hackathon(Source.MANUAL, new_source_id(), owner=owner_key(user_id))
    store.upsert_many([h])
    return h


def edit(store: Store, user_id: str, uid: str, fields: ListingFields) -> Hackathon:
    """Replace the fields of the user's own listing. A moved date is recorded in
    ``date_changes`` like any listing's; only the owner can track this one, so
    only they are alerted (``notify`` checks it again)."""
    old = get(store, user_id, uid)
    h = fields.to_hackathon(Source.MANUAL, old.source_id, owner=old.owner)
    store.upsert_many([h])
    return h


def purge(db: sqlite3.Connection, uids: list[str]) -> int:
    """Delete these listings and every row keyed on them, in the caller's
    transaction. Tracking rows of anyone naming them go too: nobody else could
    see them anyway."""
    n = 0
    for uid in uids:
        for table in UID_TABLES:
            db.execute(f"DELETE FROM {table} WHERE uid = ?", (uid,))
        n += db.execute("DELETE FROM hackathons WHERE uid = ?", (uid,)).rowcount
    return n


def remove(store: Store, user_id: str, uid: str) -> Hackathon:
    """Delete the user's own listing, with its history and their tracking of it."""
    h = get(store, user_id, uid)
    with store.db:
        purge(store.db, [h.uid])
    return h


def owned_uids(db: sqlite3.Connection, user_id: str) -> list[str]:
    return [r[0] for r in db.execute("SELECT uid FROM hackathons WHERE owner = ? ORDER BY first_seen_at, uid",
                                     (owner_key(user_id),))]

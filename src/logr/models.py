"""Unified data model every source connector normalizes into."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

DATE_FIELDS = (
    "registration_opens_at",
    "registration_closes_at",
    "submission_deadline",
    "starts_at",
    "ends_at",
)


class Source(StrEnum):
    DEVPOST = "devpost"
    DEVFOLIO = "devfolio"
    UNSTOP = "unstop"
    HACK2SKILL = "hack2skill"
    LUMA = "luma"
    LINKEDIN = "linkedin"  # Phase 6: user-submitted posts, no scraping
    # Phase 8.5 connectors (off until their terms are reviewed; docs/SOURCES.md)
    HACKCLUB = "hackclub"
    HACKQUEST = "hackquest"
    MLH = "mlh"
    HACKEREARTH = "hackerearth"
    # Phase 8.4: added by hand. MANUAL is private to its owner (``Hackathon.owner``);
    # COMMUNITY is a suggestion an admin approved into the public catalog.
    MANUAL = "manual"
    COMMUNITY = "community"


def owner_key(user_id: str) -> str:
    """``Hackathon.owner`` for a listing one user added by hand."""
    return f"u:{user_id}"


# Listings people add rather than Logr syncing them: never subject to LOGR_SOURCES.
USER_SOURCES = frozenset({Source.LINKEDIN, Source.MANUAL, Source.COMMUNITY})


class Kind(StrEnum):
    """What sort of event (Unstop's ``subtype`` and similar). None = not stated."""

    HACKATHON = "hackathon"
    IDEATHON = "ideathon"
    QUIZ = "quiz"
    CASE_STUDY = "case_study"
    OTHER = "other"


class Level(StrEnum):
    """Who an event is open to, by stage of life."""

    HIGH_SCHOOL = "high_school"
    UNDERGRAD = "undergrad"
    GRAD = "grad"
    PROFESSIONAL = "professional"


# Facts only (docs/SOURCES.md): free text copied from a source is capped.
SHORT_TEXT = 200
# A link or a host name in text someone chose: scheme://..., www., or dotted names ending
# in a top-level domain (what GitHub and mail programs turn into links).
_URLISH = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S*|\bwww\.\S*|\b[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b\S*")


def defang(text: str) -> str:
    """Text one person chose that Logr shows someone else where a program may
    turn links into clickable ones (an invitation email and its HTML part, a
    portfolio on GitHub): anything that looks like a link or a host name gets
    look-alike dots and colons (Phase 9 review), so nothing becomes a link."""
    return _URLISH.sub(lambda m: m.group(0).replace(".", "\u2024").replace(":", "\u2236"), text)
_ISO2 = re.compile(r"[A-Z]{2}")
_ISO4217 = re.compile(r"[A-Z]{3}")


def _short(v: str | None) -> str | None:
    if v is None:
        return None
    v = " ".join(v.split())
    return (v[: SHORT_TEXT - 1] + "…") if len(v) > SHORT_TEXT else (v or None)


THEMES_KEPT = 20  # themes kept per listing: a list of labels, not a keyword dump
LINK_CHARS = 2_048  # longer than any real link; a longer one is dropped (or refused, for ``url``)
_HTTP_LINK = re.compile(r"https?://[^\s/]+(?:/\S*)?", re.I)
# A GitHub login: the only credit "Suggested by" may show (``Hackathon.suggested_by``)
_HANDLE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


def _http_link(v: str | None) -> str | None:
    """An absolute http(s) link of sane length, else None: the dashboard turns
    these into links, so nothing else (``javascript:``) may be stored."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v if len(v) <= LINK_CHARS and _HTTP_LINK.fullmatch(v) else None


def _country(v: str | None) -> str | None:
    if v is None:
        return None
    v = v.strip().upper()
    if not _ISO2.fullmatch(v):
        raise ValueError(f"not an ISO 3166-1 alpha-2 country code: {v!r}")
    return v


class Mode(StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"
    HYBRID = "hybrid"
    UNKNOWN = "unknown"


class RoundKind(StrEnum):
    REGISTRATION = "registration"
    SUBMISSION = "submission"  # anything you must hand in or attempt: ideas, PPTs, prototypes, quizzes
    JUDGING = "judging"
    RESULTS = "results"
    EVENT = "event"  # the hacking itself / finale / demo day
    OTHER = "other"


# Order matters: first match wins. Explicit hand-in words beat event words
# ("Prototype Submission – Finale" is a submission); event words beat the
# generic "round/phase/stage" ("On-Ground Final Round" is the event).
_ROUND_RULES: list[tuple[RoundKind, re.Pattern[str]]] = [
    (RoundKind.RESULTS, re.compile(r"winner|result|announce", re.I)),
    (RoundKind.JUDGING, re.compile(r"judg|evaluat|review|voting|jury", re.I)),
    (RoundKind.REGISTRATION, re.compile(r"regist|sign.?up|team formation", re.I)),
    (RoundKind.SUBMISSION, re.compile(
        r"submi|idea|ppt|proposal|prototype|screening|quiz|assessment|test|mvp|abstract", re.I)),
    (RoundKind.EVENT, re.compile(
        r"final|on.?ground|offline|on.?site|in.?person|demo|bootcamp|hack|sprint|build", re.I)),
    (RoundKind.SUBMISSION, re.compile(r"round|phase|stage", re.I)),
]


def classify_round(name: str) -> RoundKind:
    for kind, pat in _ROUND_RULES:
        if pat.search(name):
            return kind
    return RoundKind.OTHER


def utcnow() -> datetime:
    return datetime.now(UTC)


# A day in from either end of what datetime can hold: a time in this range can
# be shown in any timezone (offsets are under a day) without OverflowError.
EARLIEST = datetime.min.replace(tzinfo=UTC) + timedelta(days=1)
LATEST = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)


def to_utc(dt: datetime, what: str) -> datetime:
    """A timezone-aware ``dt`` in UTC. ValueError, not OverflowError, for a time
    off either end of the calendar (``0001-01-01T00:00+23:59`` is in year 0 in
    UTC) or within a day of one."""
    try:
        out = dt.astimezone(UTC)
    except OverflowError:
        raise ValueError(f"{what} is out of range") from None
    if not EARLIEST <= out <= LATEST:
        raise ValueError(f"{what} is out of range")
    return out


def _utc(v: datetime | None) -> datetime | None:
    """A listing's date in UTC. One at either end of the calendar (a source's
    placeholder like 9999-12-31, or a row stored before ``ListingFields``
    checked the range) becomes None, "not stated": kept, it would make showing
    it in a zone ahead of or behind UTC overflow."""
    if v is None:
        return None
    if v.tzinfo is None:
        raise ValueError("naive datetime; connectors must attach a timezone")
    try:
        return to_utc(v, "the date")
    except ValueError:
        return None


def in_zone(dt: datetime, tz: tzinfo | None) -> datetime:
    """``dt`` in ``tz`` (None: this machine's zone), or in UTC when that would
    fall off either end of the calendar, so one odd date can't stop a list."""
    try:
        return dt.astimezone(tz)
    except (OverflowError, ValueError):
        return dt.astimezone(UTC)


class Round(BaseModel):
    """One stage of a hackathon's timeline (Unstop rounds, Devpost periods).

    ``kind`` is always derived from the name, so improving the classifier
    re-labels rounds already stored in the database and enrichment cache."""

    name: str
    kind: RoundKind = RoundKind.OTHER
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    # Phase 10.3: a date read from prose without a time, or in a zone the page
    # doesn't state (``logr.rounds``). Every connector's rounds are exact.
    approximate: bool = False

    @model_serializer(mode="wrap")
    def _dump(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Left out when False, so a stored listing with exact rounds (every
        source's) reads and compares exactly as before the field existed."""
        out = handler(self)
        if not self.approximate:
            out.pop("approximate", None)
        return out

    @model_validator(mode="after")
    def _derive_kind(self) -> Round:
        self.kind = classify_round(self.name)
        return self

    @field_validator("starts_at", "ends_at")
    @classmethod
    def _to_utc(cls, v: datetime | None) -> datetime | None:
        return _utc(v)

    @field_validator("name")
    @classmethod
    def _cap(cls, v: str) -> str:
        return _short(v) or v


class Eligibility(BaseModel):
    """Who may take part. Every field is None/empty when the source doesn't say;
    sources are incomplete, so a mismatch is shown as a warning, never hidden."""

    invite_only: bool | None = None
    students_only: bool | None = None
    levels: list[Level] = Field(default_factory=list)
    min_age: int | None = None
    max_age: int | None = None
    countries: list[str] = Field(default_factory=list)  # ISO 3166-1 alpha-2; empty = anywhere / unknown
    raw_text: str | None = None  # the source's own short wording, at most SHORT_TEXT characters

    @field_validator("countries")
    @classmethod
    def _iso2(cls, v: list[str]) -> list[str]:
        return sorted({c for c in (_country(x) for x in v) if c})

    @field_validator("raw_text")
    @classmethod
    def _cap(cls, v: str | None) -> str | None:
        return _short(v)


class Money(BaseModel):
    amount: float = Field(ge=0)
    currency: str  # ISO 4217, e.g. "INR"

    @field_validator("currency")
    @classmethod
    def _iso4217(cls, v: str) -> str:
        v = v.strip().upper()
        if not _ISO4217.fullmatch(v):
            raise ValueError(f"not an ISO 4217 currency code: {v!r}")
        return v


class Place(BaseModel):
    """Where an in-person event happens; ``Hackathon.location`` stays the display string."""

    venue: str | None = None
    city: str | None = None
    region: str | None = None
    country_code: str | None = None  # ISO 3166-1 alpha-2
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)

    @field_validator("country_code")
    @classmethod
    def _iso2(cls, v: str | None) -> str | None:
        return _country(v)

    @field_validator("venue", "city", "region")
    @classmethod
    def _cap(cls, v: str | None) -> str | None:
        return _short(v)


class Prize(BaseModel):
    """One prize; ``Hackathon.prize`` stays the summary string."""

    rank: int | None = None  # 1 = first place; None = a special/sponsor prize
    title: str | None = None  # "Best use of AI", at most SHORT_TEXT characters
    amount: float | None = Field(default=None, ge=0)
    currency: str | None = None  # ISO 4217
    non_cash: str | None = None  # "Swag kit", "Internship interview"
    sponsor: str | None = None

    @field_validator("currency")
    @classmethod
    def _iso4217(cls, v: str | None) -> str | None:
        return None if v is None else Money._iso4217(v)

    @field_validator("title", "non_cash", "sponsor")
    @classmethod
    def _cap(cls, v: str | None) -> str | None:
        return _short(v)


class Links(BaseModel):
    """Links shown on the detail page: absolute http(s) only, else None."""

    submission: str | None = None
    gallery: str | None = None
    participants: str | None = None

    @field_validator("submission", "gallery", "participants")
    @classmethod
    def _http(cls, v: str | None) -> str | None:
        return _http_link(v)


# Old zone names some sources still send (Devfolio: "Asia/Calcutta",
# HackerEarth: "Canada/Pacific"). Newer tz databases ship them only in an
# optional package (tzdata-legacy), so Logr stores the current name.
ZONE_RENAMES = {
    "Asia/Calcutta": "Asia/Kolkata", "Asia/Saigon": "Asia/Ho_Chi_Minh", "Asia/Katmandu": "Asia/Kathmandu",
    "Asia/Rangoon": "Asia/Yangon", "Asia/Dacca": "Asia/Dhaka", "Asia/Thimbu": "Asia/Thimphu",
    "Asia/Ulan_Bator": "Asia/Ulaanbaatar", "Asia/Chongqing": "Asia/Shanghai", "Asia/Chungking": "Asia/Shanghai",
    "Asia/Harbin": "Asia/Shanghai", "Asia/Tel_Aviv": "Asia/Jerusalem", "Asia/Istanbul": "Europe/Istanbul",
    "Europe/Kiev": "Europe/Kyiv", "Europe/Belfast": "Europe/London",
    "America/Buenos_Aires": "America/Argentina/Buenos_Aires", "America/Indianapolis": "America/Indiana/Indianapolis",
    "America/Montreal": "America/Toronto", "America/Godthab": "America/Nuuk",
    "US/Pacific": "America/Los_Angeles", "US/Mountain": "America/Denver", "US/Central": "America/Chicago",
    "US/Eastern": "America/New_York", "US/Alaska": "America/Anchorage", "US/Hawaii": "Pacific/Honolulu",
    "US/Arizona": "America/Phoenix", "US/Michigan": "America/Detroit",
    "US/East-Indiana": "America/Indiana/Indianapolis",
    "Canada/Pacific": "America/Vancouver", "Canada/Mountain": "America/Edmonton",
    "Canada/Central": "America/Winnipeg", "Canada/Eastern": "America/Toronto", "Canada/Atlantic": "America/Halifax",
    "Canada/Newfoundland": "America/St_Johns", "Canada/Saskatchewan": "America/Regina",
    "Australia/ACT": "Australia/Sydney", "Australia/NSW": "Australia/Sydney", "Australia/Canberra": "Australia/Sydney",
    "Australia/Victoria": "Australia/Melbourne", "Australia/Queensland": "Australia/Brisbane",
    "Australia/West": "Australia/Perth", "Australia/South": "Australia/Adelaide", "Australia/North": "Australia/Darwin",
    "Australia/Tasmania": "Australia/Hobart", "Brazil/East": "America/Sao_Paulo",
    "Mexico/General": "America/Mexico_City", "Chile/Continental": "America/Santiago",
    "GB": "Europe/London", "Eire": "Europe/Dublin", "Japan": "Asia/Tokyo", "Singapore": "Asia/Singapore",
    "Hongkong": "Asia/Hong_Kong", "PRC": "Asia/Shanghai", "ROC": "Asia/Taipei", "ROK": "Asia/Seoul",
    "Israel": "Asia/Jerusalem", "Turkey": "Europe/Istanbul", "Egypt": "Africa/Cairo", "NZ": "Pacific/Auckland",
    "Iran": "Asia/Tehran", "Poland": "Europe/Warsaw", "Portugal": "Europe/Lisbon",
}


def known_zone(v: object) -> str | None:
    """The IANA time zone ``v`` names, by its current name, if this machine
    knows it; else None."""
    if not isinstance(v, str) or not v.strip() or len(v) > 64:
        return None
    name = v.strip()
    for candidate in dict.fromkeys((ZONE_RENAMES.get(name, name), name)):
        try:
            ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            continue
        return candidate
    return None


class Deadline(NamedTuple):
    label: str
    at: datetime
    approximate: bool


class Hackathon(BaseModel):
    """One hackathon listing, normalized across platforms.

    All datetimes are timezone-aware UTC. A field is None when the source does
    not publish it; we never invent a date. A date that is derived rather than
    published (Devpost's date-only ranges before enrichment, a Luma event's start
    used as its registration cutoff) is listed in ``approx_fields``.
    """

    source: Source
    source_id: str
    title: str
    url: str
    organizer: str | None = None
    mode: Mode = Mode.UNKNOWN
    location: str | None = None
    themes: list[str] = Field(default_factory=list)
    prize: str | None = None
    participants: int | None = None
    team_size_min: int | None = None
    team_size_max: int | None = None
    image_url: str | None = None

    registration_opens_at: datetime | None = None
    registration_closes_at: datetime | None = None
    submission_deadline: datetime | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    approx_fields: list[str] = Field(default_factory=list)
    rounds: list[Round] = Field(default_factory=list)

    # --- model v3 (Phase 8.1): all optional; None means the source doesn't say ---
    kind: Kind | None = None
    eligibility: Eligibility | None = None
    entry_fee: Money | None = None  # amount 0 = free; None = unknown
    place: Place | None = None
    event_tz: str | None = None  # IANA zone the organizer states times in
    prizes: list[Prize] = Field(default_factory=list)
    application_required: bool | None = None  # registration is an application that may be refused
    links: Links | None = None
    winners_announced: bool | None = None
    # Phase 8.4: who may see a listing added by hand ("u:<user_id>"; Phase 9 adds
    # "w:<workspace_id>"). None = the public catalog. Only Source.MANUAL has one.
    owner: str | None = None
    suggested_by: str | None = None  # Source.COMMUNITY: the login credited

    fetched_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="before")
    @classmethod
    def _migrate_v1(cls, data: Any) -> Any:
        # Phase 1 stored a single ``dates_approximate`` flag for the whole record.
        if isinstance(data, dict) and "dates_approximate" in data:
            data = dict(data)
            if data.pop("dates_approximate") and "approx_fields" not in data:
                data["approx_fields"] = [f for f in DATE_FIELDS if data.get(f)]
        return data

    @field_validator(*DATE_FIELDS)
    @classmethod
    def _to_utc(cls, v: datetime | None) -> datetime | None:
        return _utc(v)

    @field_validator("fetched_at")
    @classmethod
    def _fetched_utc(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("naive datetime; connectors must attach a timezone")
        return v.astimezone(UTC)

    # Facts only (docs/SOURCES.md): text copied from a source is one line of at
    # most SHORT_TEXT characters, whichever connector or path it came by.
    @field_validator("title")
    @classmethod
    def _cap_title(cls, v: str) -> str:
        return _short(v) or v

    @field_validator("organizer", "location", "prize")
    @classmethod
    def _cap(cls, v: str | None) -> str | None:
        return _short(v)

    @field_validator("themes")
    @classmethod
    def _cap_themes(cls, v: list[str]) -> list[str]:
        return [t for t in (_short(x) for x in v) if t][:THEMES_KEPT]

    @field_validator("url")
    @classmethod
    def _url_length(cls, v: str) -> str:
        if len(v) > LINK_CHARS:
            raise ValueError(f"the link is longer than {LINK_CHARS} characters")
        return v

    @field_validator("image_url")
    @classmethod
    def _image_length(cls, v: str | None) -> str | None:
        return v if v is None or len(v) <= LINK_CHARS else None

    @field_validator("suggested_by")
    @classmethod
    def _handle(cls, v: str | None) -> str | None:
        """Only a public user name (a GitHub login) is ever shown as the
        credit; anything else, an email address above all, is dropped."""
        return v if v is not None and _HANDLE.fullmatch(v) else None

    @field_validator("event_tz")
    @classmethod
    def _zone(cls, v: str | None) -> str | None:
        """By its current name. An unknown zone (a tz database without the
        legacy names, a hand edit) becomes None: losing a zone is harmless,
        but a stored listing that can't be read would lose the whole catalog."""
        return known_zone(v)

    @model_validator(mode="after")
    def _owner_only_for_manual(self) -> Hackathon:
        if (self.owner is not None) != (self.source is Source.MANUAL):
            raise ValueError("a listing has an owner exactly when its source is manual")
        return self

    @field_validator("approx_fields")
    @classmethod
    def _known_fields(cls, v: list[str]) -> list[str]:
        bad = set(v) - set(DATE_FIELDS)
        if bad:
            raise ValueError(f"unknown date fields: {sorted(bad)}")
        return sorted(set(v), key=DATE_FIELDS.index)

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.source_id}"

    @property
    def is_free(self) -> bool | None:
        """True/False when the entry fee is known, None when it isn't."""
        return None if self.entry_fee is None else self.entry_fee.amount == 0

    @property
    def invite_only(self) -> bool:
        return bool(self.eligibility and self.eligibility.invite_only)

    @property
    def country_code(self) -> str | None:
        return self.place.country_code if self.place else None

    @property
    def dates_approximate(self) -> bool:
        return bool(self.approx_fields)

    def is_approx(self, field: str) -> bool:
        return field in self.approx_fields

    def deadlines(self) -> list[Deadline]:
        """Actionable deadlines in time order: registration close, every
        submission-type round end, and the final submission deadline."""
        out: list[Deadline] = []
        if self.registration_closes_at:
            out.append(Deadline("registration closes", self.registration_closes_at,
                                self.is_approx("registration_closes_at")))
        if self.submission_deadline:
            out.append(Deadline("submission due", self.submission_deadline,
                                self.is_approx("submission_deadline")))
        for r in self.rounds:
            if r.kind is RoundKind.SUBMISSION and r.ends_at:
                out.append(Deadline(f"{r.name} ends", r.ends_at, r.approximate))
        out.sort(key=lambda d: d.at)  # stable: on a tie the generic label above wins
        # "submission due" and a submission round ending at the same instant are
        # one deadline; registration closing at that instant is a different one.
        deduped: list[Deadline] = []
        for d in out:
            if (deduped and deduped[-1].at == d.at
                    and "registration closes" not in (d.label, deduped[-1].label)):
                continue
            deduped.append(d)
        return deduped

    def milestones(self) -> list[Deadline]:
        """When the event itself begins: ``starts_at`` and the start of every
        event-kind round (finale, demo day), in time order, one entry per instant.
        A round starting exactly at ``starts_at`` names it ("On-Ground Final Round
        starts"); otherwise it's "event starts". Kept apart from ``deadlines()``,
        which is about registering and submitting and orders the listings."""
        by_at: dict[datetime, Deadline] = {}
        for r in self.rounds:
            if r.kind is RoundKind.EVENT and r.starts_at and r.starts_at not in by_at:
                by_at[r.starts_at] = Deadline(f"{r.name} starts", r.starts_at, r.approximate)
        if self.starts_at and self.starts_at not in by_at:
            by_at[self.starts_at] = Deadline("event starts", self.starts_at, self.is_approx("starts_at"))
        return sorted(by_at.values(), key=lambda d: d.at)

    def next_deadline(self, now: datetime | None = None) -> Deadline | None:
        now = now or utcnow()
        for d in self.deadlines():
            if d.at >= now:
                return d
        return None

    def is_open(self, now: datetime | None = None) -> bool:
        """Still possible to act on: a future deadline, or (lacking any) a future end."""
        now = now or utcnow()
        if self.deadlines():
            return self.next_deadline(now) is not None
        end = self.ends_at or self.starts_at
        return end is None or end >= now

    def with_patch(self, patch: dict[str, Any] | None) -> Hackathon:
        """Overlay enrichment data. Dates supplied by an enricher come from the
        platform's exact timeline, so they stop being approximate."""
        if not patch:
            return self
        data = self.model_dump(mode="json")
        data.update(patch)
        exact = {f for f in DATE_FIELDS if f in patch and patch[f] is not None}
        data["approx_fields"] = [f for f in data.get("approx_fields", []) if f not in exact]
        return Hackathon.model_validate(data)

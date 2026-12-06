"""The LLM extractor's interface (docs/PLAN.md 10.1 and §5): what the model
returns, what Logr makes of it, and how callers ask for an extraction.

- ``Extraction`` is the model's answer, validated with pydantic: an
  ``is_hackathon`` flag with a ``reason``, then flat fields that are all null
  unless the text states them. Each carries a ``confidence`` and a verbatim
  ``evidence`` quote; a date (``DateValue``) is the time *as the text gives it*
  (``local``, never converted), its zone and where the zone came from.
  ``strict_schema()`` is the JSON schema sent to the model.
- ``to_draft`` turns it into a ``Draft``, the proposal the user confirms. Logr,
  not the model, does what decides the result: it converts each date to UTC
  with ``zoneinfo`` (a date without a time, an inferred zone or a time a clock
  change skips or repeats is *approximate*; a zone the text doesn't state is
  the user's, and says so), checks every quote against the text (not found:
  confidence ``low`` and a warning), and maps the values onto
  ``manual.ListingFields``, cutting or dropping what ``logr add`` would refuse.
  So a confirmed draft (``Draft.listing_fields``) saves exactly like ``logr add``.
- ``Extractor`` is what callers use; ``get_extractor(db)`` returns the
  configured one (``LOGR_LLM_*``, logr.llmconfig) or raises
  ``ExtractorUnavailable``. ``FakeExtractor`` answers from canned extractions,
  for tests. Call it as ``extract.get_extractor(...)`` so tests can replace it.
- Phase 10.3: ``Extraction.rounds`` (optional, flat ``RoundValue`` items) is an
  event's timeline (Hack2skill's idea round, prototype round, finale). ``to_draft``
  converts each round's dates by the same rules and keeps them in
  ``Draft.rounds``; ``logr.rounds`` stores them on a tracked Hack2skill listing.
"""

from __future__ import annotations

import copy
import hashlib
import re
import sqlite3
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any, Generic, Literal, Protocol, TypeVar, runtime_checkable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from logr import llmconfig, manual, pagetext
from logr.manual import ListingFields
from logr.models import SHORT_TEXT, Kind, Mode, to_utc

# Change it whenever Extraction changes: cached results (llm_cache) are keyed by it. 2: rounds (Phase 10.3)
SCHEMA_VERSION = "2"
EVIDENCE_CHARS = 300  # of a quote kept in a draft (the whole quote is checked)
FAR_PAST = timedelta(days=366)  # a date further from today than these is probably the wrong year
FAR_FUTURE = timedelta(days=730)
ROUNDS_MAX = 12  # rounds kept from one text (Phase 10.3)

Confidence = Literal["high", "medium", "low"]
TzSource = Literal["stated", "inferred_from_location", "unknown"]
ModeName = Literal["online", "offline", "hybrid"]
KindName = Literal["hackathon", "ideathon", "quiz", "case_study", "other"]
T = TypeVar("T")


def _lower(v: Any) -> Any:
    return v.strip().lower() if isinstance(v, str) else v


# --- what the model returns ------------------------------------------------------------------------


class Value(BaseModel, Generic[T]):
    """One thing the text says, with how sure the model is and the words that say it."""

    model_config = ConfigDict(extra="ignore")
    value: T | None = Field(default=None, description="null unless the text states it")
    confidence: Confidence = "medium"
    evidence: str | None = Field(default=None, description="the words of the text that state it, copied exactly")

    @field_validator("confidence", mode="before")
    @classmethod
    def _confidence(cls, v: Any) -> Any:
        return _lower(v)


_LOCAL_OFFSET = re.compile(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?)\s*(?:(Z)|([+-])(\d{2}):?(\d{2})?)",
                          re.IGNORECASE)
_LOCAL = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?")


def parse_local(local: str) -> tuple[datetime, bool]:
    """``YYYY-MM-DD`` or ``YYYY-MM-DD HH:MM[:SS]`` (``T`` allowed) as a naive
    datetime and whether it had a time. No zone or offset: ValueError."""
    m = _LOCAL.fullmatch(local.strip())
    if not m:
        raise ValueError("give the date as YYYY-MM-DD or YYYY-MM-DD HH:MM in the event's own time, "
                         "without a timezone or offset")
    return datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4] or 0), int(m[5] or 0), int(m[6] or 0)), m[4] is not None


class DateValue(BaseModel):
    """A date as the text states it. Logr converts it to UTC (``to_draft``)."""

    model_config = ConfigDict(extra="ignore")
    local: str = Field(description="YYYY-MM-DD HH:MM, or YYYY-MM-DD without a time, as the text gives it; "
                                   "never converted to another zone")
    date_only: bool = Field(default=False, description="true when the text gives no time of day")
    tz: str | None = Field(default=None, description="IANA zone (e.g. Asia/Kolkata) or UTC offset (UTC+05:30)")
    tz_source: TzSource = Field(default="unknown", description="stated in the text, inferred from the location, "
                                                                 "or unknown")
    evidence: str | None = Field(default=None, description="the words of the text that state it, copied exactly")
    confidence: Confidence = "medium"

    @model_validator(mode="before")
    @classmethod
    def _offset_in_local(cls, data: Any) -> Any:
        """A model may write ``2026-12-20T18:30Z`` or ``...+05:30`` despite the schema's words: that is
        the zone the time was given in (``Z`` is UTC), taken as stated unless a zone is already."""
        if not isinstance(data, dict) or not isinstance(data.get("local"), str):
            return data
        m = _LOCAL_OFFSET.fullmatch(data["local"].strip())
        if not m:
            return data
        data = {**data, "local": m[1]}
        if zone(data.get("tz")) is None or data.get("tz_source") in ("unknown", None):
            data["tz"] = "UTC" if m[2] else f"UTC{m[3]}{m[4]}:{m[5] or '00'}"
            data["tz_source"] = "stated"
        return data

    @field_validator("local")
    @classmethod
    def _local(cls, v: str) -> str:
        parse_local(v)
        return v.strip()

    @field_validator("confidence", "tz_source", mode="before")
    @classmethod
    def _lowered(cls, v: Any) -> Any:
        return _lower(v)


class RoundValue(BaseModel):
    """One round or stage of the event (Phase 10.3), flat as the schema must be
    (a ``DateValue`` inside would be a fourth level): its dates as the text
    gives them, in one zone. A date Logr can't read is left empty by
    ``to_draft`` (with a warning) rather than failing the whole answer."""

    model_config = ConfigDict(extra="ignore")
    name: str = Field(description="the round's name as the text gives it, e.g. Idea Submission")
    starts: str | None = Field(default=None, description="when it starts: YYYY-MM-DD HH:MM, or YYYY-MM-DD without "
                                                         "a time, as the text gives it; never converted")
    ends: str | None = Field(default=None, description="when it ends or is due, the same way")
    tz: str | None = Field(default=None, description="IANA zone (e.g. Asia/Kolkata) or UTC offset of both dates")
    tz_source: TzSource = Field(default="unknown", description="stated in the text, inferred from the location, "
                                                                 "or unknown")
    evidence: str | None = Field(default=None, description="the words of the text that give this round's dates, "
                                                           "copied exactly")
    confidence: Confidence = "medium"

    @field_validator("confidence", "tz_source", mode="before")
    @classmethod
    def _lowered(cls, v: Any) -> Any:
        return _lower(v)


class Extraction(BaseModel):
    """What the model returns for one text: flat, every field null unless the
    text states it (at most about 40 fields, 3 levels deep: smaller models get
    worse with deeper schemas). Mapped to a listing by ``to_draft``."""

    model_config = ConfigDict(extra="ignore")
    is_hackathon: bool = Field(description="the text announces a hackathon or a similar competition")
    reason: str = Field(description="why, in a few words")
    title: Value[str] | None = None
    organizer: Value[str] | None = None
    url: Value[str] | None = Field(default=None, description="the event's own page or registration link")
    mode: Value[ModeName] | None = None
    location: Value[str] | None = Field(default=None, description="city or venue; null if online only")
    kind: Value[KindName] | None = None
    registration_opens: DateValue | None = None
    registration_closes: DateValue | None = None
    submission_deadline: DateValue | None = None
    starts: DateValue | None = None
    ends: DateValue | None = None
    prize: Value[str] | None = Field(default=None, description="the prize pool or top prize, briefly")
    team_size_min: Value[int] | None = None
    team_size_max: Value[int] | None = None
    themes: Value[list[str]] | None = None
    eligibility: Value[str] | None = Field(default=None, description="who may take part, briefly")
    entry_fee: Value[str] | None = None
    # Phase 10.3: the event's timeline (``logr.rounds`` reads it for Hack2skill)
    rounds: list[RoundValue] | None = Field(default=None, description="the event's rounds or stages with their "
                                                                       "dates, in order; null if the text lists none")

    @field_validator("mode", "kind", mode="before")
    @classmethod
    def _choice(cls, v: Any) -> Any:
        if isinstance(v, dict) and isinstance(v.get("value"), str):
            return {**v, "value": v["value"].strip().lower().replace(" ", "_")}
        return v


def strict_schema() -> dict[str, Any]:
    """``Extraction``'s JSON schema as strict structured output wants it: refs
    inlined, every property required (a missing value is null), no other
    properties, and no ``format``, bounds, patterns, defaults or titles, which
    some providers reject. The model's answer is validated with pydantic all
    the same (not every endpoint enforces the schema)."""
    raw = Extraction.model_json_schema()
    defs = raw.pop("$defs", {})
    dropped = {"title", "default", "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
               "pattern", "minLength", "maxLength", "minItems", "maxItems"}

    def fix(node: Any) -> Any:
        if isinstance(node, list):
            return [fix(x) for x in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return fix(copy.deepcopy(defs[node["$ref"].rsplit("/", 1)[-1]]))
        out = {k: fix(v) for k, v in node.items() if k not in dropped}
        if out.get("type") == "object" and "properties" in out:
            out["required"] = list(out["properties"])
            out["additionalProperties"] = False
        return out

    return fix(raw)


def cache_key(model: str, text: str) -> str:
    """The ``llm_cache`` key: SHA-256 of the model, ``SCHEMA_VERSION`` and
    the input with its spacing normalized. ``text`` is everything sent to the
    model that can change its answer."""
    normalized = " ".join(text.split())
    return hashlib.sha256(f"{model}\n{SCHEMA_VERSION}\n{normalized}".encode()).hexdigest()


# --- what the API returns ------------------------------------------------------------------------


class FieldInfo(BaseModel):
    """How far to trust one value of a draft."""

    confidence: Confidence
    evidence: str | None = None  # the model's quote (cut to EVIDENCE_CHARS), shown so the user can judge
    evidence_found: bool | None = None  # None: Logr's own value (the page's address), nothing to check
    approximate: bool = False  # a date without a time, or in a zone the text doesn't state
    tz: str | None = None  # a date: the zone it was read in


class DraftValues(BaseModel):
    """``manual.ListingFields`` with nothing required: what the draft proposes,
    already within what ``logr add`` accepts (dates in UTC)."""

    title: str | None = None
    url: str | None = None
    organizer: str | None = None
    mode: Mode = Mode.UNKNOWN
    location: str | None = None
    prize: str | None = None
    themes: list[str] = Field(default_factory=list)
    team_size_min: int | None = None
    team_size_max: int | None = None
    kind: Kind | None = None
    registration_opens_at: datetime | None = None
    registration_closes_at: datetime | None = None
    submission_deadline: datetime | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None


class DraftHints(BaseModel):
    """Read from the text and shown with the draft; a listing added by hand has no place for them."""

    eligibility: str | None = None
    entry_fee: str | None = None


class DraftRound(BaseModel):
    """One round of the event's timeline (Phase 10.3), dates in UTC.
    ``confidence`` is ``low`` when its name or its quote isn't in the text, or a
    date is far from today; ``logr.rounds`` keeps only the others."""

    name: str
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    approximate: bool = False  # a date without a time, or in a zone the text doesn't state
    confidence: Confidence = "medium"
    evidence: str | None = None
    evidence_found: bool = False


class Draft(BaseModel):
    """What an extraction proposes, for the user to confirm or edit. Nothing is
    saved until they do (``listing_fields``, then ``manual.add``).

    ``fields`` has a ``FieldInfo`` for each value given, keyed by its name in
    ``values`` (or ``eligibility``, ``entry_fee`` for the hints). ``warnings``
    are sentences for the user (a quote not found, a zone assumed, the text
    shortened...)."""

    is_hackathon: bool
    reason: str | None = None
    values: DraftValues = Field(default_factory=DraftValues)
    fields: dict[str, FieldInfo] = Field(default_factory=dict)
    hints: DraftHints = Field(default_factory=DraftHints)
    warnings: list[str] = Field(default_factory=list)
    source_url: str | None = None
    truncated: bool = False
    rounds: list[DraftRound] = Field(default_factory=list)  # Phase 10.3; a listing added by hand has none
    read_tz: str | None = None  # the timezone the dates were read in (the user's): part of what a draft answers
    prompt_version: str | None = None  # the extractor's prompt when it was read (None: not an LLM)

    def listing_fields(self, **changes: Any) -> ListingFields:
        """The listing to save: the draft's values with the user's ``changes``
        on top, checked as ``logr add`` checks them (``ValidationError`` if,
        say, the title or link is still missing)."""
        return ListingFields.model_validate(self.values.model_dump() | changes)


# --- from Extraction to Draft --------------------------------------------------------------------

# Extraction's date fields -> ListingFields'
DATES = {"registration_opens": "registration_opens_at", "registration_closes": "registration_closes_at",
         "submission_deadline": "submission_deadline", "starts": "starts_at", "ends": "ends_at"}
_END_OF_DAY = frozenset({"registration_closes_at", "submission_deadline", "ends_at"})  # a date alone means 23:59
_DEADLINES = frozenset({"registration_closes_at", "submission_deadline", "ends_at"})
LABELS = {"title": "title", "url": "link", "organizer": "organizer", "mode": "mode", "location": "location",
          "prize": "prize", "themes": "themes", "team_size_min": "smallest team size",
          "team_size_max": "largest team size", "kind": "kind of event",
          "registration_opens_at": "date registration opens", "registration_closes_at": "date registration closes",
          "submission_deadline": "submission deadline", "starts_at": "start", "ends_at": "end",
          "eligibility": "eligibility", "entry_fee": "entry fee"}

_TYPOGRAPHY = str.maketrans({"‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
                             "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
                             "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
                             "―": "-", "−": "-", "​": None, "‌": None, "‍": None,
                             "⁠": None, "﻿": None, "­": None})


def normalize(text: str) -> str:
    """For comparing a quote with the text: compatibility forms (styled
    letters and digits, the ellipsis character), curly quotes and dashes made
    plain, case and spacing ignored."""
    return " ".join(unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHY).casefold().split())


QUOTE_PART_CHARS = 8  # each part of a quote shortened with "..." (normalized)
# a quote in one piece: "2026", "25 Sep", "free" and "online" are evidence; "2" or "a" occur anywhere
QUOTE_MIN_CHARS = 4


def quote_found(quote: str | None, normalized_text: str) -> bool:
    """``quote`` occurs in the text (``normalized_text`` = ``normalize(text)``).
    A quote shortened with "..." matches when its parts occur in that order
    and each has at least ``QUOTE_PART_CHARS`` characters: fragments such as
    "2 ... 5" occur in almost any text, so they prove nothing; nor does a whole
    quote of fewer than ``QUOTE_MIN_CHARS`` characters, unless it is the whole
    text. Quotation marks around it don't count."""
    if quote is None:
        return False
    parts = [p.strip(" \"'") for p in normalize(quote).split("...")]
    parts = [p for p in parts if p]
    if not parts or (len(parts) > 1 and any(len(p) < QUOTE_PART_CHARS for p in parts)):
        return False
    if len(parts) == 1 and len(parts[0]) < QUOTE_MIN_CHARS and parts[0] != normalized_text:
        return False
    at = 0
    for part in parts:
        found = normalized_text.find(part, at)
        if found < 0:
            return False
        at = found + len(part)
    return True


_OFFSET = re.compile(r"(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", re.IGNORECASE)


def zone(name: str | None) -> tzinfo | None:
    """An IANA zone, ``UTC``, or a UTC offset (``UTC+05:30``, ``GMT-4``,
    ``+0530``); None for anything else (``IST`` is three different zones)."""
    if not name or not name.strip():
        return None
    name = name.strip()
    m = _OFFSET.fullmatch(name)
    if m:
        hours, minutes = int(m[2]), int(m[3] or 0)
        if hours > 14 or minutes >= 60:
            return None
        sign = 1 if m[1] == "+" else -1
        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    if name.upper() in ("UTC", "GMT", "Z"):
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _cut(text: str, limit: int) -> tuple[str, bool]:
    text = " ".join(text.split())
    return (text[: limit - 1] + "…", True) if len(text) > limit else (text, False)


class _Builder:
    """One ``to_draft`` call's state."""

    def __init__(self, input_text: str, user_tz: str, now: datetime, source_url: str | None) -> None:
        user_zone = zone(user_tz)
        if user_zone is None or not isinstance(user_zone, ZoneInfo | timezone):
            raise ValueError(f"unknown timezone {user_tz!r}")
        self.user_tz, self.user_zone = user_tz, user_zone
        self.now = now
        self.source_url = source_url
        self.haystack = normalize(input_text)
        self.values: dict[str, Any] = {}
        self.fields: dict[str, FieldInfo] = {}
        self.warnings: list[str] = []

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def lower(self, name: str) -> None:
        if name in self.fields:
            self.fields[name] = self.fields[name].model_copy(update={"confidence": "low"})

    def info(self, name: str, confidence: Confidence, evidence: str | None, **extra: Any) -> FieldInfo:
        """The field's FieldInfo, its quote checked against the text."""
        found = quote_found(evidence, self.haystack)
        if not found:
            confidence = "low"
            if (evidence or "").strip():
                self.warn(f"The quote given for the {LABELS[name]} isn't in the text: check it.")
            else:
                self.warn(f"There's no quote from the text for the {LABELS[name]}: check it.")
        kept = _cut(evidence, EVIDENCE_CHARS)[0] if evidence else None
        out = FieldInfo(confidence=confidence, evidence=kept, evidence_found=found, **extra)
        self.fields[name] = out
        return out

    # -- one kind of field each ---------------------------------------------------------------------
    def text(self, name: str, v: Value[str] | None, limit: int = SHORT_TEXT) -> str | None:
        if v is None or v.value is None or not v.value.strip():
            return None
        out, cut = _cut(v.value, limit)
        if cut:
            self.warn(f"The {LABELS[name]} was shortened to {limit} characters.")
        self.info(name, v.confidence, v.evidence)
        return out

    def url(self, v: Value[str] | None) -> None:
        if v is not None and v.value and v.value.strip():
            try:
                link = manual.check_url(v.value)
            except ValueError as exc:
                self.warn(f"The link was left empty: {exc}.")
            else:
                info = self.info("url", v.confidence, v.evidence)
                if link != self.source_url and normalize(link) not in self.haystack:
                    self.fields["url"] = info.model_copy(update={"confidence": "low"})
                    self.warn(f"The link ({link}) isn't in the text: check it.")
                self.values["url"] = link
                return
        if self.source_url:  # the page it came from is its link
            try:
                self.values["url"] = manual.check_url(self.source_url)
            except ValueError:
                return
            self.fields["url"] = FieldInfo(confidence="high", evidence_found=None)

    def team(self, name: str, v: Value[int] | None) -> None:
        if v is None or v.value is None:
            return
        if not 1 <= v.value <= manual.TEAM_SIZE_MAX:
            self.warn(f"The {LABELS[name]} ({v.value}) isn't one Logr can take (1 to {manual.TEAM_SIZE_MAX}); "
                      "it was left empty.")
            return
        self.info(name, v.confidence, v.evidence)
        self.values[name] = v.value

    def themes(self, v: Value[list[str]] | None) -> None:
        if v is None or not v.value:
            return
        out: dict[str, str] = {}
        for theme in v.value:
            t = _cut(theme, manual.THEME_CHARS)[0]
            if t:
                out.setdefault(t.casefold(), t)
        if not out:
            return
        if len(out) > manual.THEMES_MAX:
            self.warn(f"Only the first {manual.THEMES_MAX} themes were kept.")
        self.info("themes", v.confidence, v.evidence)
        self.values["themes"] = list(out.values())[: manual.THEMES_MAX]

    def utc(self, label: str, d: DateValue, *, end_of_day: bool) -> tuple[datetime, bool, str] | None:
        """``d`` in UTC by the rules in the module docstring: (when, approximate,
        the zone it was read in), with a warning for each assumption. None,
        warned, when it's out of range. ``end_of_day``: a date alone means 23:59."""
        naive, has_time = parse_local(d.local)
        date_only = d.date_only or not has_time
        if date_only:
            naive = naive.replace(hour=23, minute=59, second=0) if end_of_day else naive.replace(
                hour=0, minute=0, second=0)
        approximate = date_only
        stated = zone(d.tz) if d.tz_source != "unknown" else None
        if stated is None:
            where, tz_name = self.user_zone, self.user_tz
            approximate = True
            known = "" if not d.tz or d.tz_source == "unknown" else f" as a timezone Logr knows ({d.tz})"
            self.warn(f"The text doesn't state the {label}'s timezone{known}: it was read in your timezone "
                      f"({self.user_tz}). Check it.")
        else:
            where, tz_name = stated, (d.tz or "").strip()
            if d.tz_source == "inferred_from_location":
                approximate = True
                self.warn(f"The {label}'s timezone ({tz_name}) was inferred from the location, not stated. Check it.")
        local = naive.replace(tzinfo=where)
        if not date_only and isinstance(where, ZoneInfo) and local.utcoffset() != local.replace(fold=1).utcoffset():
            approximate = True
            if local.astimezone(UTC).astimezone(where).replace(tzinfo=None) != naive:
                self.warn(f"The {label} ({d.local}) doesn't exist in {tz_name}: the clocks change that night. "
                          "Check it.")
            else:
                self.warn(f"The {label} ({d.local}) happens twice in {tz_name}: the clocks go back that night. "
                          "Check it.")
        try:
            return to_utc(local, label), approximate, tz_name
        except ValueError:
            self.warn(f"The {label} ({d.local}) is out of range; it was left empty.")
            return None

    def far(self, at: datetime) -> bool:
        """Further from today than a real event's date is likely to be: probably the wrong year."""
        return not self.now - FAR_PAST <= at <= self.now + FAR_FUTURE

    def date(self, name: str, d: DateValue | None) -> None:
        if d is None:
            return
        label = LABELS[name]
        got = self.utc(label, d, end_of_day=name in _END_OF_DAY)
        if got is None:
            return
        at, approximate, tz_name = got
        info = self.info(name, d.confidence, d.evidence, approximate=approximate, tz=tz_name)
        if self.far(at):
            self.fields[name] = info.model_copy(update={"confidence": "low"})
            self.warn(f"The {label} ({d.local}) is far from today: check the year.")
        elif name in _DEADLINES and at < self.now:
            self.warn(f"The {label} ({d.local} {tz_name}) has already passed.")
        self.values[name] = at

    def round_(self, r: RoundValue) -> DraftRound | None:
        """One round (Phase 10.3): its dates converted like the listing's (a
        start alone is the start of that day, an end alone its end), its name
        and quote checked against the text. A round that has passed is no
        warning: a timeline has past rounds. None if it has no usable date."""
        name = _cut(r.name, SHORT_TEXT)[0] if r.name and r.name.strip() else None
        if name is None:
            return None
        dates: dict[str, datetime] = {}
        approximate = far = False
        for which, local in (("start", r.starts), ("end", r.ends)):
            if local is None or not local.strip():
                continue
            label = f"“{name}” {which}"
            try:
                d = DateValue(local=local, tz=r.tz, tz_source=r.tz_source)
            except ValueError:
                self.warn(f"The {label} ({_cut(local, 40)[0]}) isn't a date Logr can read; it was left empty.")
                continue
            got = self.utc(label, d, end_of_day=which == "end")
            if got is None:
                continue
            dates[which] = got[0]
            approximate = approximate or got[1]
            if self.far(got[0]):
                far = True
                self.warn(f"The {label} ({local.strip()}) is far from today: check the year.")
        if not dates:
            return None
        found = quote_found(r.evidence, self.haystack)
        named = quote_found(name, self.haystack)
        confidence: Confidence = r.confidence if found and named and not far else "low"
        if not named:
            self.warn(f"The round “{name}” isn't named in the text: check it.")
        elif not found:
            self.warn(f"The quote given for the round “{name}” isn't in the text: check it.")
        if "start" in dates and "end" in dates and dates["end"] < dates["start"]:
            confidence = "low"
            self.warn(f"The round “{name}” ends before it starts: check its dates.")
        return DraftRound(name=name, starts_at=dates.get("start"), ends_at=dates.get("end"), approximate=approximate,
                          confidence=confidence, evidence=_cut(r.evidence, EVIDENCE_CHARS)[0] if r.evidence else None,
                          evidence_found=found)

    def order(self) -> None:
        v = self.values
        for first, then, message in (
                ("registration_opens_at", "registration_closes_at", "Registration closes before it opens: check "
                                                                    "these dates."),
                ("starts_at", "ends_at", "The event ends before it starts: check these dates."),
                ("team_size_min", "team_size_max", "The smallest team size is larger than the largest team size: "
                                                   "check them.")):
            if v.get(first) is not None and v.get(then) is not None and v[then] < v[first]:
                self.lower(first)
                self.lower(then)
                self.warn(message)


def to_draft(extraction: Extraction, input_text: str, user_tz: str, now: datetime, *,
             source_url: str | None = None, truncated: bool = False,
             dropped_dated: int = 0) -> Draft:
    """The draft Logr proposes from ``extraction`` (see the module docstring).
    ``input_text`` is exactly what the model read (after ``cap_input``):
    quotes are checked against it. ``user_tz`` (IANA) is used for a date whose
    zone the text doesn't state; ``now`` for dates far from today or passed.
    ``source_url`` is the page it came from, if any: the link when the text
    names none. ``truncated``: the text was shortened (``cap_input``);
    ``dropped_dated``: how many lines with a date it had to leave out."""
    b = _Builder(input_text, user_tz, now, source_url)
    e = extraction
    b.values["title"] = b.text("title", e.title)
    b.url(e.url)
    for name in ("organizer", "location", "prize"):
        b.values[name] = b.text(name, getattr(e, name))
    if e.mode is not None and e.mode.value is not None:
        b.info("mode", e.mode.confidence, e.mode.evidence)
        b.values["mode"] = Mode(e.mode.value)
    if e.kind is not None and e.kind.value is not None:
        b.info("kind", e.kind.confidence, e.kind.evidence)
        b.values["kind"] = Kind(e.kind.value)
    b.team("team_size_min", e.team_size_min)
    b.team("team_size_max", e.team_size_max)
    b.themes(e.themes)
    for field, name in DATES.items():
        b.date(name, getattr(e, field))
    b.order()
    hints = DraftHints(eligibility=b.text("eligibility", e.eligibility), entry_fee=b.text("entry_fee", e.entry_fee))
    reason = _cut(e.reason, SHORT_TEXT)[0] if e.reason and e.reason.strip() else None
    if not e.is_hackathon:
        b.warn(f"This doesn't look like a hackathon: {reason or 'no reason given'}.")
    if truncated:
        b.warn("The text was shortened to fit: Logr kept the beginning and the parts with dates first. "
               + (f"{dropped_dated} line{'s' if dropped_dated != 1 else ''} with a date did not fit. "
                  if dropped_dated else "") + "Check for anything missing.")
    rounds = [r for r in (b.round_(x) for x in (e.rounds or [])[:ROUNDS_MAX]) if r is not None]
    if len(e.rounds or []) > ROUNDS_MAX:
        b.warn(f"Only the first {ROUNDS_MAX} rounds were kept.")
    values = DraftValues.model_validate({k: v for k, v in b.values.items() if v is not None})
    return Draft(is_hackathon=e.is_hackathon, reason=reason, values=values, fields=b.fields, hints=hints,
                 warnings=b.warnings, source_url=source_url, truncated=truncated, rounds=rounds)


# --- asking for an extraction --------------------------------------------------------------------


UnavailableReason = Literal["not_configured", "budget", "user_cap", "unverified"]
_UNAVAILABLE = {
    "not_configured": "Reading hackathons from text isn't set up on this server.",
    "budget": "Reading hackathons from text is paused: this month's budget is used up. It starts again next month.",
    "user_cap": "You've used all of today's extractions. Try again tomorrow, or add the hackathon by hand.",
    "unverified": "Confirm an email address in Settings first: only accounts with a confirmed email can have text "
                  "read for them.",
}


class ExtractorUnavailable(Exception):
    """No extraction now: ``reason`` is ``not_configured`` (no ``LOGR_LLM_*``),
    ``budget`` (the month's budget is spent), ``user_cap`` (the user's daily
    number is used up) or ``unverified`` (the user has no confirmed email:
    ``email_verified``). The message is for the user."""

    def __init__(self, reason: UnavailableReason, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message or _UNAVAILABLE[reason])


class ExtractorError(Exception):
    """The extraction failed: the provider couldn't be reached or answered
    with something that didn't validate, even after a repair. The message is
    for the user and holds no secret."""


@runtime_checkable
class Extractor(Protocol):
    def extract(self, text: str, *, source_url: str | None, user_tz: str, now: datetime, purpose: str,
                user_id: str | None) -> Draft:
        """A draft from ``text`` (plain text: a page goes through
        ``pagetext.page_text`` first). The extractor caps the input
        (``cap_input``), counts the request against the budget and the user's
        daily number, and checks the model's answer (``to_draft``).
        ``purpose`` is what the request is for (``ingest``, ``round_check``),
        recorded in ``llm_usage``; ``user_id`` None is Logr's own request.
        Raises ``ExtractorUnavailable`` or ``ExtractorError``."""
        ...


class FakeExtractor:
    """An ``Extractor`` for tests: answers with the canned ``Extraction`` whose
    key occurs in the (capped) text, as the real one would, through
    ``to_draft``. ``unavailable`` makes every call raise
    ``ExtractorUnavailable`` with that reason. ``calls`` records what was asked
    (never the text)."""

    def __init__(self, canned: Mapping[str, Extraction], *, unavailable: UnavailableReason | None = None,
                 max_input_tokens: int = llmconfig.MAX_INPUT_TOKENS) -> None:
        self.canned = dict(canned)
        self.unavailable: UnavailableReason | None = unavailable
        self.max_input_tokens = max_input_tokens
        self.calls: list[dict[str, Any]] = []

    def extract(self, text: str, *, source_url: str | None, user_tz: str, now: datetime, purpose: str,
                user_id: str | None) -> Draft:
        self.calls.append({"purpose": purpose, "user_id": user_id, "source_url": source_url, "chars": len(text)})
        if self.unavailable is not None:
            raise ExtractorUnavailable(self.unavailable)
        capped, dropped = pagetext.cap_input_counted(text, self.max_input_tokens)
        for key, extraction in self.canned.items():
            if key in capped.text:
                return to_draft(extraction, capped.text, user_tz, now, source_url=source_url,
                                truncated=capped.truncated, dropped_dated=dropped)
        raise ExtractorError("Logr couldn't read a hackathon from that text.")


def available(config: llmconfig.LLMConfig | None) -> bool:
    """Whether extraction is set up (``GET /api/site`` says only this)."""
    return config is not None


def email_verified(db: sqlite3.Connection, user_id: str) -> bool:
    """Whether ``user_id`` may have text read by the AI provider: they have a
    confirmed email address that doesn't bounce (the local user always may).
    The real extractor refuses the others (``ExtractorUnavailable("unverified")``);
    callers check first to say so before doing any work."""
    from logr import emailconfirm

    return emailconfirm.has_confirmed(db, user_id)


def get_extractor(db: sqlite3.Connection, config: llmconfig.LLMConfig | None = None) -> Extractor:
    """The configured extractor (``logr.llmextract``: the OpenAI-compatible
    client), keeping its usage, cache and formats in ``db``; ``config``
    defaults to the environment (``llmconfig.load``).
    ``ExtractorUnavailable("not_configured")`` when ``LOGR_LLM_*`` isn't set."""
    config = config if config is not None else llmconfig.load()
    if config is None or not available(config):
        raise ExtractorUnavailable("not_configured")
    from logr import llmextract  # it builds on this module

    return llmextract.LLMExtractor(db, config)

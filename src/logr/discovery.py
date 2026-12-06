"""Discovery (Phase 8.2-8.3): the profile and its "may not be eligible"
warnings, the list orders, "new since last visit" and "not interested".

All of this is per user or per request. The listings cache (``logr.catalog``)
holds only what is the same for everyone; the API and the CLI apply these on
top of it, so a user's profile, hidden listings or last visit never end up in
another user's answer.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from logr import limits, migrations
from logr.dedupe import Listing
from logr.models import Eligibility, Level, Money, to_utc
from logr.searches import LOCAL_USER, Preferences, norm_country, prize_usd

# --- the profile ------------------------------------------------------------------

PROFILE_KEYS = ("profile_student", "profile_country", "profile_age", "skills")
SEEN_KEY = "discover_seen_at"  # when the user last looked at Discover
PREF_KEYS = (*PROFILE_KEYS, SEEN_KEY)  # the preferences ``validate_pref`` checks
AGE_MIN, AGE_MAX = 10, 100
_YES = {"yes", "y", "true"}
_NO = {"no", "n", "false"}


@dataclass(frozen=True)
class Profile:
    """What a user said about themselves; None (or empty) where they didn't."""

    student: bool | None = None
    country: str | None = None
    age: int | None = None
    skills: tuple[str, ...] = ()

    @classmethod
    def from_prefs(cls, prefs: Mapping[str, str]) -> Profile:
        """From stored preferences. A value that doesn't pass ``validate_pref``
        (an old import, a hand edit) is ignored rather than failing a request."""
        def ok(key: str) -> str | None:
            raw = prefs.get(key)
            try:
                return validate_pref(key, raw) if raw is not None else None
            except ValueError:
                return None

        student, country, age, skills = (ok(k) for k in PROFILE_KEYS)
        return cls(student=None if student is None else student == "true", country=country,
                   age=int(age) if age is not None else None,
                   skills=tuple(skills.split(", ")) if skills else ())


def parse_when(value: str) -> datetime:
    """An ISO-8601 time with a zone ("…Z" or "+05:30") as UTC; ValueError otherwise."""
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is None:
        raise ValueError(f"{value!r} has no timezone; use e.g. 2026-12-01T10:00:00Z")
    return to_utc(dt, repr(value))  # ValueError, not OverflowError, near either end of the calendar


def iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def validate_pref(key: str, value: str) -> str:
    """The value to store for a profile key or ``discover_seen_at``; ValueError
    with a message for people otherwise. Shared by ``logr prefs set`` and
    ``PUT /api/prefs/{key}``."""
    v = value.strip()
    if key == "profile_student":
        if v.lower() in _YES:
            return "true"
        if v.lower() in _NO:
            return "false"
        raise ValueError("profile_student must be yes or no")
    if key == "profile_country":
        return norm_country(v)
    if key == "profile_age":
        if not re.fullmatch(r"\d{1,3}", v) or not AGE_MIN <= int(v) <= AGE_MAX:
            raise ValueError(f"profile_age must be a whole number of years from {AGE_MIN} to {AGE_MAX}")
        return str(int(v))
    if key == "skills":
        skills: dict[str, str] = {}  # lower-case -> as first typed
        for s in (" ".join(x.split()) for x in v.split(",")):
            if not s:
                continue
            limits.check_text("a skill", s, limits.SKILL_CHARS)
            skills.setdefault(s.lower(), s)
        if not skills:
            raise ValueError("skills needs at least one skill, e.g. python, design")
        if len(skills) > limits.SKILLS_MAX:
            raise limits.LimitReached(f"at most {limits.SKILLS_MAX} skills")
        return ", ".join(skills.values())
    if key == SEEN_KEY:
        try:
            return iso_z(parse_when(v))
        except ValueError:
            raise ValueError(f"{SEEN_KEY} must be a time like 2026-12-01T10:00:00Z") from None
    raise KeyError(key)


# --- "may not be eligible" --------------------------------------------------------

_STUDENT_LEVELS = frozenset({Level.HIGH_SCHOOL, Level.UNDERGRAD, Level.GRAD})
_SHOW_COUNTRIES = 3


def eligibility_warnings(e: Eligibility | None, p: Profile) -> list[str]:
    """Why ``p`` may not be able to take part, from what the source says. Shown
    as a badge, never used to hide a listing: sources are incomplete and
    organizers make exceptions. A rule the profile doesn't answer gives no
    warning, except invite-only, which applies to everyone."""
    if e is None:
        return []
    out: list[str] = []
    if e.invite_only:
        out.append("Invite only")
    levels = set(e.levels)
    if p.student is False and (e.students_only or (levels and Level.PROFESSIONAL not in levels)):
        out.append("For high school students" if levels == {Level.HIGH_SCHOOL} else "For students")
    elif p.student is True and levels and not levels & _STUDENT_LEVELS:
        out.append("For professionals")
    if p.age is not None and ((e.min_age is not None and p.age < e.min_age)
                              or (e.max_age is not None and p.age > e.max_age)):
        if e.min_age is not None and e.max_age is not None:
            out.append(f"Ages {e.min_age}–{e.max_age}")
        elif e.min_age is not None:
            out.append(f"Ages {e.min_age}+")
        else:
            out.append(f"Up to age {e.max_age}")
    if p.country is not None and e.countries and p.country not in e.countries:
        shown = e.countries[:_SHOW_COUNTRIES]
        more = len(e.countries) - len(shown)
        names = ", ".join(shown) + (f" and {more} more" if more else "")
        out.append(f"Open to {names} only")
    return out


def describe_fee(fee: Money | None) -> str | None:
    """"Free", "INR 199", or None when the source doesn't say."""
    if fee is None:
        return None
    return "Free" if fee.amount == 0 else f"{fee.currency} {fee.amount:,.0f}"


def describe_eligibility(e: Eligibility | None) -> str | None:
    """One line of what the source says about who may take part, or None."""
    if e is None:
        return None
    parts: list[str] = []
    if e.invite_only:
        parts.append("invite only")
    if e.students_only:
        parts.append("students only")
    if e.levels:
        parts.append(", ".join(lv.value.replace("_", " ") for lv in e.levels))
    if e.min_age is not None or e.max_age is not None:
        lo, hi = ("?" if a is None else a for a in (e.min_age, e.max_age))
        parts.append(f"ages {lo}–{hi}")
    if e.countries:
        parts.append("from " + ", ".join(e.countries))
    return "; ".join(parts) or e.raw_text


# --- sorting ------------------------------------------------------------------------

Sort = Literal["deadline", "prize", "newest", "starts", "participants", "for_you"]
# for_you (Phase 10.4) needs the user: ``recommend.rank``, not ``sort_listings``
SORTS: tuple[str, ...] = ("deadline", "prize", "newest", "starts", "participants", "for_you")


def _when(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


def first_seen_of(lst: Listing, first_seen: Mapping[str, str]) -> datetime | None:
    """When Logr first saw any copy of this hackathon (``hackathons.first_seen_at``):
    it isn't new because a second site started listing it."""
    times = [t for t in (_when(first_seen.get(h.uid)) for h in lst.all) if t is not None]
    return min(times) if times else None


def sort_listings(rows: list[Listing], sort: str, now: datetime,
                  first_seen: Mapping[str, str]) -> list[Listing]:
    """``rows`` in deadline order (``cli.select_listings``, whose ties go by
    uid), as a new list in ``sort``'s order. Unknown values go last and ties
    keep the deadline order (a stable sort), so pages never shuffle:
    - prize: highest approximate USD value first;
    - newest: most recently first seen by Logr first;
    - starts: not started yet, soonest first; then under way, most recently
      started first; then no start date;
    - participants: most registered first."""
    if sort == "deadline":
        return list(rows)
    if sort == "prize":
        def key(lst: Listing) -> tuple:
            usd = prize_usd(lst.primary.prize)
            return (usd is None, -(usd or 0.0))
    elif sort == "newest":
        def key(lst: Listing) -> tuple:
            seen = first_seen_of(lst, first_seen)
            return (seen is None, -seen.timestamp() if seen else 0.0)
    elif sort == "starts":
        def key(lst: Listing) -> tuple:
            s = lst.primary.starts_at
            if s is None:
                return (2, 0.0)
            return (0, s.timestamp()) if s >= now else (1, -s.timestamp())
    elif sort == "participants":
        def key(lst: Listing) -> tuple:
            n = lst.primary.participants
            return (n is None, -(n or 0))
    else:
        raise ValueError(f"sort must be one of {', '.join(SORTS)}")
    return sorted(rows, key=key)


# --- new since last visit --------------------------------------------------------------


def last_visit(prefs: Mapping[str, str]) -> datetime | None:
    """The ``discover_seen_at`` preference; None if unset or unreadable."""
    raw = prefs.get(SEEN_KEY)
    try:
        return parse_when(raw) if raw else None
    except ValueError:
        return None


def mark_seen(prefs: Preferences, now: datetime) -> datetime | None:
    """Record ``now`` as the user's last look at Discover; returns the previous one.
    Only an explicit call does this (``POST /api/discover/seen``,
    ``logr list --mark-seen``), never reading the list."""
    previous = last_visit({SEEN_KEY: prefs.get(SEEN_KEY) or ""})
    prefs.set(SEEN_KEY, iso_z(now))
    return previous


def is_new(lst: Listing, first_seen: Mapping[str, str], since: datetime | None) -> bool:
    """First seen after ``since``. Without a last visit nothing is new: on a
    first visit every listing would be."""
    if since is None:
        return False
    seen = first_seen_of(lst, first_seen)
    return seen is not None and seen > since


# --- not interested --------------------------------------------------------------------


def without_hidden(rows: Iterable[Listing], hidden: set[str] | frozenset[str]) -> list[Listing]:
    """``rows`` minus every group with a hidden copy, so hiding a hackathon
    holds when a sync makes another of its copies the primary."""
    if not hidden:
        return list(rows)
    return [lst for lst in rows if not any(h.uid in hidden for h in lst.all)]


class NotInterested:
    """Listings one user marked "Not interested" (table ``not_interested``):
    left out of their lists unless they ask to see them, until they undo it."""

    def __init__(self, db: sqlite3.Connection, user_id: str = LOCAL_USER, *, migrate: bool = True) -> None:
        self.db = db
        self.user_id = user_id
        if migrate:
            migrations.migrate(db)

    def add(self, uid: str, at: datetime | None = None) -> bool:
        """Hide ``uid``; False if it already was. ``LimitReached`` past
        ``limits.NOT_INTERESTED_MAX``."""
        if uid in self.uids():
            return False
        n = self.db.execute("SELECT COUNT(*) FROM not_interested WHERE user_id = ?", (self.user_id,)).fetchone()[0]
        limits.check_count(n, limits.NOT_INTERESTED_MAX, "hidden listings (undo some first)")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO not_interested (user_id, uid, at) VALUES (?,?,?)",
                            (self.user_id, uid, iso_z(at or datetime.now(UTC))))
        return True

    def remove(self, uid: str) -> bool:
        """Undo; False if ``uid`` wasn't hidden."""
        with self.db:
            cur = self.db.execute("DELETE FROM not_interested WHERE user_id = ? AND uid = ?", (self.user_id, uid))
        return cur.rowcount > 0

    def uids(self) -> frozenset[str]:
        return frozenset(r[0] for r in self.db.execute(
            "SELECT uid FROM not_interested WHERE user_id = ?", (self.user_id,)))

    def all(self) -> list[tuple[str, datetime]]:
        """(uid, when), most recent first."""
        return [(r[0], datetime.fromisoformat(r[1])) for r in self.db.execute(
            "SELECT uid, at FROM not_interested WHERE user_id = ? ORDER BY at DESC, uid", (self.user_id,))]

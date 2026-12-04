from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from logr.http import Http
from logr.models import Hackathon, Kind, Round, Source


class Connector(ABC):
    """A source connector fetches listings and, optionally, per-listing detail.

    ``fetch`` handles pagination/network; ``parse`` is a pure function over one
    raw payload so it can be unit-tested against recorded fixtures.

    Connectors that can do better than the listing implement ``enrich``: one
    request for one hackathon, returning a *patch* (a dict of Hackathon fields,
    JSON-serializable) that is cached and overlaid on later listings.
    """

    source: Source
    can_enrich: bool = False
    # Banner and thumbnail images are hotlinked from the source's servers, and a
    # source's terms may not allow that. The API serves ``image_url`` only for a
    # source whose owner has said yes (docs/SOURCES.md); the link is stored anyway.
    images_allowed: bool = False
    # What this connector searched, as a stable key ("" = the whole source).
    # Listings only count as missing when the same scope was searched again
    # (Luma searches chosen cities; one searched elsewhere isn't a miss).
    scope: str = ""

    def __init__(self, http: Http, *, max_pages: int = 30, **_: Any) -> None:
        self.http = http
        self.max_pages = max_pages

    @abstractmethod
    def fetch(self) -> Iterator[Hackathon]: ...

    def enrich(self, h: Hackathon) -> dict[str, Any] | None:
        return None


def parse_dt(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (with offset or Z). Returns None if absent/bad."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else None


def clean(s: Any) -> str | None:
    if not isinstance(s, str):
        return None
    s = " ".join(s.split())
    return s or None


def http_url(value: Any) -> str | None:
    """An absolute http(s) link, or None. A "website" field is whatever the
    organiser typed: a bare domain gets https://, anything else (``javascript:``,
    ``mailto:``) is refused, because the dashboard turns ``url`` into a link."""
    v = clean(value)
    if not v or " " in v:
        return None
    if "://" not in v and ":" not in v.split("/", 1)[0]:
        v = "https://" + v
    scheme, _, rest = v.partition("://")
    return v if scheme.lower() in ("http", "https") and rest and not rest.startswith("/") else None


def zone(value: Any) -> str | None:
    """An IANA time zone the system knows (``Hackathon.event_tz``), by its
    current name, or None (``iana_zone``)."""
    return iana_zone(clean(value))


def rounds_json(rounds: list[Round]) -> list[dict[str, Any]]:
    return [r.model_dump(mode="json") for r in rounds]


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


# --- model v3 helpers (Phase 8.1) ---------------------------------------------
# The model refuses a malformed code or zone (ValueError), which would lose the
# whole listing; these turn an odd value from a source into None instead.

def number(v: Any) -> float | None:
    """An int or float from JSON (not a bool, which is an int in Python)."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def whole(v: Any, lo: int, hi: int) -> int | None:
    """An integer in ``lo..hi``, else None."""
    n = number(v)
    return int(n) if n is not None and n == int(n) and lo <= n <= hi else None


def link(v: Any) -> str | None:
    """An absolute http(s) URL ("//host/x" becomes https), else None."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    if v.startswith("//"):
        v = "https:" + v
    return v if re.fullmatch(r"https?://[^\s/]+\S*", v) else None


def currency_code(v: Any) -> str | None:
    """An ISO 4217 code ("inr" -> "INR"), else None."""
    if not isinstance(v, str):
        return None
    v = v.strip().upper()
    return v if re.fullmatch(r"[A-Z]{3}", v) else None


# Old names some sources still send (Devfolio: "Asia/Calcutta"). Newer tz
# databases ship them only in an optional package, so store the current name.
_ZONE_RENAMES = {
    "Asia/Calcutta": "Asia/Kolkata", "Asia/Saigon": "Asia/Ho_Chi_Minh", "Asia/Katmandu": "Asia/Kathmandu",
    "Asia/Rangoon": "Asia/Yangon", "Asia/Dacca": "Asia/Dhaka", "Europe/Kiev": "Europe/Kyiv",
    "America/Buenos_Aires": "America/Argentina/Buenos_Aires", "US/Pacific": "America/Los_Angeles",
    "US/Mountain": "America/Denver", "US/Central": "America/Chicago", "US/Eastern": "America/New_York",
}


def iana_zone(v: Any) -> str | None:
    """The IANA time zone a source states, by its current name; None if unknown here."""
    if not isinstance(v, str) or not v.strip() or len(v) > 64:
        return None
    name = v.strip()
    for candidate in (_ZONE_RENAMES.get(name, name), name):
        try:
            ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            continue
        return candidate
    return None


_KINDS = {
    "hackathon": Kind.HACKATHON, "hackathons": Kind.HACKATHON,
    # Unstop files every listing in its hackathons category under this subtype,
    # in-person ones included (recorded fixture unstop_v3.json)
    "online_coding_challenge": Kind.HACKATHON,
    "ideathon": Kind.IDEATHON, "ideathons": Kind.IDEATHON,
    "quiz": Kind.QUIZ, "quizzes": Kind.QUIZ,
    "case_study": Kind.CASE_STUDY, "case_studies": Kind.CASE_STUDY,
}


def kind_of(v: Any) -> Kind | None:
    """A source's own word for the sort of event; one Logr doesn't know is OTHER."""
    if not isinstance(v, str) or not v.strip():
        return None
    return _KINDS.get(re.sub(r"[\s-]+", "_", v.strip().lower()), Kind.OTHER)

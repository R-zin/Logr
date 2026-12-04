from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from logr.http import Http
from logr.models import Hackathon, Round, Source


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
    """An IANA time zone the system knows (``Hackathon.event_tz``), or None."""
    name = clean(value)
    if not name:
        return None
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return name


def rounds_json(rounds: list[Round]) -> list[dict[str, Any]]:
    return [r.model_dump(mode="json") for r in rounds]


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None

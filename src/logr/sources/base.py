from __future__ import annotations

import logging
import math
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from logr.http import Http
from logr.models import Hackathon, Kind, Round, Source, known_zone

log = logging.getLogger(__name__)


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
    # True when the source's feed can hold no hackathon on a normal day
    # (HackerEarth: mostly hiring challenges), so fetching none isn't reported
    # as a broken source; ``fetch`` raises instead when the feed itself is
    # empty or unreadable.
    may_be_empty: bool = False

    def __init__(self, http: Http, *, max_pages: int = 30, **_: Any) -> None:
        self.http = http
        self.max_pages = max_pages

    @abstractmethod
    def fetch(self) -> Iterator[Hackathon]: ...

    def enrich(self, h: Hackathon) -> dict[str, Any] | None:
        return None


# --- one event at a time --------------------------------------------------------
# What reading one malformed event raises: a type the connector didn't expect
# (TypeError, AttributeError, KeyError, IndexError), a value the model refuses
# (ValueError, pydantic's ValidationError) or a number out of range.
EVENT_ERRORS = (ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError)
_skipped: ContextVar[list[str] | None] = ContextVar("logr_skipped_events", default=None)


def _event_id(e: Any, key: str | tuple[str, ...]) -> str:
    for k in key if isinstance(key, tuple) else (key,):
        e = e.get(k) if isinstance(e, dict) else None
    return str(e)[:64] if isinstance(e, str | int) and not isinstance(e, bool) else "?"


def each_event(source: Source, events: Any, build: Callable[[Any], Hackathon | None], *,
               id_key: str | tuple[str, ...] = "id") -> Iterator[Hackathon]:
    """``build(e)`` for each raw event of a list (anything else holds none),
    yielding the listings made (None: not a hackathon). An event that can't be
    read is skipped: logged at warning with its source and id only, and
    counted (``count_skipped``), so one odd value never fails the whole
    source. If every event fails, the sync fetched nothing and says so."""
    for e in events if isinstance(events, list) else []:
        try:
            h = build(e)
        except EVENT_ERRORS as exc:
            sid = _event_id(e, id_key)
            log.warning("%s: skipped event %r that couldn't be read (%s)", source.value, sid, type(exc).__name__)
            tally = _skipped.get()
            if tally is not None:
                tally.append(sid)
            continue
        if h is not None:
            yield h


@contextmanager
def count_skipped() -> Iterator[list[str]]:
    """The ids of the events ``each_event`` skips inside the block."""
    tally: list[str] = []
    token = _skipped.set(tally)
    try:
        yield tally
    finally:
        _skipped.reset(token)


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
    """A finite int or float from JSON (not a bool, which is an int in Python;
    not an integer too large for a float, nor NaN or infinity)."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return None
    try:
        n = float(v)
    except OverflowError:
        return None
    return n if math.isfinite(n) else None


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
    # the host, then optionally /anything: two overlapping ``\S`` runs would
    # backtrack quadratically on a long link with a space in it
    return v if re.fullmatch(r"https?://[^\s/]+(?:/\S*)?", v) else None


def currency_code(v: Any) -> str | None:
    """An ISO 4217 code ("inr" -> "INR"), else None."""
    if not isinstance(v, str):
        return None
    v = v.strip().upper()
    return v if re.fullmatch(r"[A-Z]{3}", v) else None


def iana_zone(v: Any) -> str | None:
    """The IANA time zone a source states, by its current name (old names such
    as "Asia/Calcutta" or "Canada/Pacific": ``models.ZONE_RENAMES``); None if
    unknown here."""
    return known_zone(v)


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

"""MLH (Major League Hacking) — the season schedule at mlh.com/seasons/<year>/events.

Page: GET https://www.mlh.com/seasons/<season>/events?region=AMER|EMEA|APAC
[&upcoming_page=N]. The site is an Inertia app: the server renders the page
with its data as JSON in ``<script data-page="app">``; ``props.upcomingEvents``
is the listing and ``scrollProps.upcomingEvents`` says which page this is and
whether there is a next one (24 per page). robots.txt allows /seasons/.

Dates: ``startsAt``/``endsAt`` are exact UTC, except that MLH writes a start of
``01:11:11Z`` or an end of ``23:59:59Z`` when the organiser gave only the day.
Those are stored as 00:00 UTC on that day (never later than the real time) and
flagged approximate. MLH publishes no registration cutoff, so the start stands
in for it, flagged approximate.

Who may enter: only what MLH states. An ``underserved_types`` label ending in
"Only" is a restriction ("High School Students Only", "Women Only"): its
wording is kept in ``eligibility.raw_text``, and a "Students Only" label sets
``students_only`` and the level it names. Focus labels ("Beginner",
"Underrepresented genders in tech") restrict nobody and are ignored.

MLH's terms forbid commercial use: this connector is off unless LOGR_SOURCES
names it (docs/SOURCES.md).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urljoin

from logr.models import Eligibility, Hackathon, Kind, Level, Mode, Place, Source
from logr.sources.base import Connector, clean, http_url, parse_dt

SITE = "https://www.mlh.com"
REGIONS = ("AMER", "EMEA", "APAC")
_DATA = re.compile(r'<script\b[^>]*\bdata-page="app"[^>]*>(.*?)</script>', re.S)
# MLH's stand-ins for "no time given" (seen on 3 Dec 2026 across all regions).
_DATE_ONLY = ("01:11:11", "23:59:59")
_MODES = {"physical": Mode.OFFLINE, "digital": Mode.ONLINE}
_LEVELS = ((re.compile(r"high school", re.I), Level.HIGH_SCHOOL),
           (re.compile(r"college|university|undergrad", re.I), Level.UNDERGRAD),
           (re.compile(r"graduate|post-?grad", re.I), Level.GRAD))


def season_for(day: date) -> int:
    """MLH seasons run from August to July and are named after the year they end in."""
    return day.year + 1 if day.month >= 8 else day.year


def mlh_time(value: Any) -> tuple[datetime | None, bool]:
    """(instant, date only?) for one of MLH's UTC timestamps."""
    dt = parse_dt(value)
    if dt is None:
        return None, False
    if dt.utcoffset() == timedelta(0) and dt.strftime("%H:%M:%S") in _DATE_ONLY:
        return datetime(dt.year, dt.month, dt.day, tzinfo=UTC), True
    return dt, False


def page_data(page: str) -> dict[str, Any]:
    m = _DATA.search(page)
    if not m:
        raise ValueError("MLH page has no data-page JSON (did the page layout change?)")
    data = json.loads(m.group(1))
    if not isinstance(data, dict) or not isinstance(data.get("props"), dict):
        raise ValueError("MLH page data has no props (did the page layout change?)")
    return data


def _eligibility(fields: dict[str, Any]) -> Eligibility | None:
    labels = [s for s in (clean(x) for x in fields.get("underserved_types") or []) if s]
    only = [s for s in labels if re.search(r"\bonly\b", s, re.I)]
    if not only:
        return None
    students = [s for s in only if re.search(r"\bstudents?\b", s, re.I)]
    levels = [lv for s in students for pat, lv in _LEVELS if pat.search(s)]
    return Eligibility(students_only=True if students else None, levels=list(dict.fromkeys(levels)),
                       raw_text="; ".join(only))


def _place(addr: Any) -> Place | None:
    if not isinstance(addr, dict):
        return None
    code = clean(addr.get("country"))
    place = Place(city=clean(addr.get("city")), region=clean(addr.get("state")),
                  country_code=code if code and len(code) == 2 and code.isalpha() else None)
    return place if place != Place() else None


class MLHConnector(Connector):
    source = Source.MLH

    def __init__(self, http: Any, *, season: int | None = None, **kw: Any) -> None:
        super().__init__(http, **kw)
        self.season = season or season_for(datetime.now(UTC).date())

    def fetch(self) -> Iterator[Hackathon]:
        seen: set[str] = set()
        url = f"{SITE}/seasons/{self.season}/events"
        for region in REGIONS:
            page_no = 1
            for _ in range(self.max_pages):
                params: dict[str, Any] = {"region": region}
                if page_no > 1:
                    params["upcoming_page"] = page_no
                data = page_data(self.http.get_text(url, params=params))
                for h in self._parse(data):
                    if h.source_id not in seen:
                        seen.add(h.source_id)
                        yield h
                scroll = (data.get("scrollProps") or {}).get("upcomingEvents") or {}
                nxt = scroll.get("nextPage")
                # Only ever forward: a server that ignores ``upcoming_page`` keeps
                # answering page 1 ("next: 2"), which must not loop until max_pages.
                if not isinstance(nxt, int) or nxt <= page_no:
                    break
                page_no = nxt

    @classmethod
    def parse(cls, page: str) -> Iterator[Hackathon]:
        return cls._parse(page_data(page))

    @staticmethod
    def _parse(data: dict[str, Any]) -> Iterator[Hackathon]:
        for e in data["props"].get("upcomingEvents") or []:
            if not isinstance(e, dict):
                continue
            name, sid = clean(e.get("name")), clean(e.get("id"))
            if not name or not sid:
                continue
            fmt = (e.get("formatType") or "").lower()
            mode = Mode.HYBRID if fmt.startswith("hybrid") else _MODES.get(fmt, Mode.UNKNOWN)
            start, start_day = mlh_time(e.get("startsAt"))
            end, end_day = mlh_time(e.get("endsAt"))
            approx = (["registration_closes_at"] if start else []) + (["starts_at"] if start_day else []) + (
                ["ends_at"] if end_day else [])
            fields = e.get("customFields") or {}
            link = clean(e.get("url"))
            yield Hackathon(
                source=Source.MLH,
                source_id=sid,
                title=name,
                url=(http_url(urljoin(SITE, link)) if link else None) or f"{SITE}/seasons",
                organizer=clean(e.get("organizationName")),
                kind=Kind.HACKATHON,
                eligibility=_eligibility(fields),
                mode=mode,
                location=None if mode is Mode.ONLINE else clean(e.get("location")),
                place=None if mode is Mode.ONLINE else _place(e.get("venueAddress")),
                themes=[t for t in (clean(x) for x in fields.get("hackathon_focus") or []) if t],
                image_url=http_url(e.get("backgroundUrl")) or http_url(e.get("logoUrl")),
                registration_closes_at=start,
                starts_at=start,
                ends_at=end,
                approx_fields=approx,
            )

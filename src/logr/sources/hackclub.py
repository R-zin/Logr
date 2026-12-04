"""Hack Club — the open-source high-school hackathon list behind hackathons.hackclub.com.

Endpoint: GET https://hackathons.hackclub.com/api/events/upcoming/
One JSON list of every upcoming event (no paging): exact UTC ``start`` and
``end``, ``virtual``/``hybrid`` flags, and for in-person events the city,
state, country, ISO country code and coordinates. The project is open source
(github.com/hackclub/hackathons) and the host has no robots.txt.

Who may enter: the site lists "upcoming online and in-person high school
hackathons around the world" (its own description, read 2026-12-04), so every
listing gets ``levels=[high_school]``. It doesn't say more (ages, students
only), so nothing more is set.

Hack Club publishes no registration cutoff. As with Luma, the event start
stands in for it, flagged approximate.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from logr.models import Eligibility, Hackathon, Kind, Level, Mode, Place, Source
from logr.sources.base import Connector, clean, http_url, parse_dt

API = "https://hackathons.hackclub.com/api/events/upcoming/"
HOME = "https://hackathons.hackclub.com/"


def _place(e: dict[str, Any]) -> Place | None:
    code = clean(e.get("countryCode"))
    lat, lng = e.get("latitude"), e.get("longitude")
    place = Place(
        city=clean(e.get("city")),
        region=clean(e.get("state")),
        country_code=code if code and len(code) == 2 and code.isalpha() else None,
        lat=lat if isinstance(lat, int | float) and -90 <= lat <= 90 else None,
        lng=lng if isinstance(lng, int | float) and -180 <= lng <= 180 else None,
    )
    return place if place != Place() else None


class HackClubConnector(Connector):
    source = Source.HACKCLUB

    def fetch(self) -> Iterator[Hackathon]:
        yield from self.parse(self.http.get_json(API))

    @staticmethod
    def parse(data: Any) -> Iterator[Hackathon]:
        for e in data if isinstance(data, list) else []:
            if not isinstance(e, dict):
                continue
            name, sid = clean(e.get("name")), clean(e.get("id"))
            if not name or not sid:
                continue
            mode = Mode.HYBRID if e.get("hybrid") else Mode.ONLINE if e.get("virtual") else Mode.OFFLINE
            place = None if mode is Mode.ONLINE else _place(e)
            where = ", ".join(p for p in (clean(e.get(k)) for k in ("city", "state", "country")) if p)
            start = parse_dt(e.get("start"))
            yield Hackathon(
                source=Source.HACKCLUB,
                source_id=sid,
                title=name,
                url=http_url(e.get("website")) or HOME,
                organizer="Hack Club" if e.get("hack_club_event") else None,
                kind=Kind.HACKATHON,
                eligibility=Eligibility(levels=[Level.HIGH_SCHOOL]),
                mode=mode,
                location=None if mode is Mode.ONLINE else (where or None),
                place=place,
                image_url=http_url(e.get("banner")) or http_url(e.get("logo")),
                registration_closes_at=start,
                starts_at=start,
                ends_at=parse_dt(e.get("end")),
                approx_fields=["registration_closes_at"] if start else [],
            )

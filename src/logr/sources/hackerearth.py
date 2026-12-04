"""HackerEarth — the event list its browser extension reads.

Endpoint: GET https://www.hackerearth.com/chrome-extension/events/
One JSON object, ``{"response": [...]}``, of ongoing and upcoming challenges
(no paging; robots.txt allows the path). Most are hiring and coding
challenges; only those under ``/challenges/hackathon/`` are hackathons, usually
one or two at a time, so only those are kept.

Dates: ``start_utc_tz``/``end_utc_tz`` are exact ("2026-11-07 13:30:00+00:00").
The organiser's time zone is named in ``time`` ("05:30 AM PST (Canada/Pacific)").
A HackerEarth hackathon takes submissions until it ends, so ``ends_at`` doubles
as the submission deadline, flagged approximate. Registration has no separate
close and the listing doesn't say online or in person.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from logr.models import Hackathon, Kind, Source
from logr.sources.base import Connector, clean, http_url, parse_dt, zone

API = "https://www.hackerearth.com/chrome-extension/events/"
_HACKATHON = re.compile(r"https://www\.hackerearth\.com/challenges/hackathon/([A-Za-z0-9_-]+)/?")
_ZONE = re.compile(r"\(([A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)+)\)\s*$")


class HackerEarthConnector(Connector):
    source = Source.HACKEREARTH

    def fetch(self) -> Iterator[Hackathon]:
        yield from self.parse(self.http.get_json(API))

    @staticmethod
    def parse(data: Any) -> Iterator[Hackathon]:
        events = data.get("response") if isinstance(data, dict) else None
        for e in events if isinstance(events, list) else []:
            if not isinstance(e, dict):
                continue
            url = http_url(e.get("url"))
            m = _HACKATHON.fullmatch(url or "")
            title = clean(e.get("title"))
            if not url or not m or not title:
                continue  # a hiring or coding challenge, not a hackathon
            tz = _ZONE.search(clean(e.get("time")) or "")
            end = parse_dt(e.get("end_utc_tz"))
            yield Hackathon(
                source=Source.HACKEREARTH,
                source_id=m.group(1),
                title=title,
                url=url,
                kind=Kind.HACKATHON,
                image_url=http_url(e.get("cover_image")) or http_url(e.get("thumbnail")),
                event_tz=zone(tz.group(1)) if tz else None,
                starts_at=parse_dt(e.get("start_utc_tz")),
                ends_at=end,
                submission_deadline=end,
                approx_fields=["submission_deadline"] if end else [],
            )

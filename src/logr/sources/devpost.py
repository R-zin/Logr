"""Devpost — public JSON listing used by devpost.com/hackathons.

Endpoint: GET https://devpost.com/api/hackathons?status[]=open&status[]=upcoming&page=N
Gives 9 per page and ``meta.total_count``. Dates are only a human string,
``submission_period_dates`` ("Oct 30 - Dec 04, 2026"), with no time of day, so
the listing uses 00:00 UTC on the final day (never later than the real
deadline) and flags it approximate.

Enrichment: ``<hackathon>/details/dates`` is a server-rendered table —
Period | Begins | Ends — whose cells carry exact ``data-iso-date`` attributes
(Submissions, Judging, Public Voting, Winners Announced...).

Model v3: invite-only events are kept and flagged (``eligibility.invite_only``;
Logr hides them by default, PLAN.md 8.2) with Devpost's short statement of who
is invited; ``winners_announced``; the submission and project-gallery links.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from typing import Any
from urllib.parse import urljoin

from logr.models import Eligibility, Hackathon, Kind, Links, Mode, Round, RoundKind, Source, classify_round
from logr.sources.base import Connector, clean, each_event, iso, link, parse_dt, rounds_json

API = "https://devpost.com/api/hackathons"

_MON: list[str] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
# Opening tags; ``[^<>]`` keeps each try within one tag. Closing tags are found
# with str.find (``_elements``): a lazy ``<tr[^>]*>(.*?)</tr>`` rescans to the
# end of the page from every opening tag, quadratic on a page of them.
_ROW = re.compile(r"<tr\b[^<>]*>")
_CELL = re.compile(r"<td\b([^<>]*)>")
_TAG = re.compile(r"<[^<>]+>")
_ISO = re.compile(r'data-iso-date="([^"]+)"')
_PART = re.compile(r"^(?:(?P<mon>[A-Za-z]{3})\s+)?(?P<day>\d{1,2})(?:,\s*(?P<year>\d{4}))?$")


def parse_period(text: str | None) -> tuple[date, date] | None:
    """Parse Devpost's period strings. Handles:

    "Dec 05, 2026" · "Nov 11 - 30, 2026" · "Oct 30 - Dec 04, 2026" ·
    "Dec 19, 2026 - Jan 06, 2027"
    """
    if not text:
        return None
    pieces = [p.strip() for p in text.split(" - ")]
    if len(pieces) == 1:
        pieces = pieces * 2
    if len(pieces) != 2:
        return None
    m1, m2 = (_PART.match(p) for p in pieces)
    if not (m1 and m2) or not m2["year"]:
        return None
    end_mon = m2["mon"] or m1["mon"]
    start_mon = m1["mon"]
    if not start_mon or start_mon[:3].title() not in _MON or end_mon[:3].title() not in _MON:
        return None
    try:  # "Feb 30, 2026" or year 0000 is no date at all
        end = date(int(m2["year"]), _MON.index(end_mon[:3].title()) + 1, int(m2["day"]))
        start_year = int(m1["year"]) if m1["year"] else end.year
        start = date(start_year, _MON.index(start_mon[:3].title()) + 1, int(m1["day"]))
        if start > end and not m1["year"]:
            start = start.replace(year=end.year - 1)
    except ValueError:
        return None
    return start, end


def _elements(text: str, opening: re.Pattern[str], closing: str) -> Iterator[tuple[re.Match[str], str]]:
    """(opening tag, inner text) of each element, in order, in linear time."""
    pos = 0
    while m := opening.search(text, pos):
        end = text.find(closing, m.end())
        if end < 0:
            return
        yield m, text[m.end():end]
        pos = end + len(closing)


def parse_dates_page(page: str) -> list[Round]:
    """Rows of the /details/dates table → rounds. Rows without dates are skipped."""
    rounds = []
    for _, row in _elements(page, _ROW, "</tr>"):
        cells = [(m.group(1), inner) for m, inner in _elements(row, _CELL, "</td>")]
        if len(cells) < 2:
            continue
        name = clean(html.unescape(_TAG.sub("", cells[0][1])))
        dates = [parse_dt(m.group(1)) if (m := _ISO.search(attrs)) else None for attrs, _ in cells[1:3]]
        begins, ends = (dates + [None])[:2]
        if not name or not (begins or ends):
            continue
        rounds.append(Round(name=name, kind=classify_round(name), starts_at=begins, ends_at=ends))
    return rounds


def dates_patch(rounds: list[Round]) -> dict[str, Any]:
    patch: dict[str, Any] = {"rounds": rounds_json(rounds)}
    subs = [r for r in rounds if r.kind is RoundKind.SUBMISSION]
    if subs:
        if subs[0].starts_at:
            patch["starts_at"] = iso(subs[0].starts_at)
        if subs[-1].ends_at:
            patch["submission_deadline"] = iso(subs[-1].ends_at)
    regs = [r for r in rounds if r.kind is RoundKind.REGISTRATION and r.ends_at]
    if regs:
        patch["registration_closes_at"] = iso(regs[-1].ends_at)
    return patch


def _prize(raw: Any) -> str | None:
    if not raw:
        return None
    text = html.unescape(_TAG.sub("", str(raw)))
    return clean(text) if text.strip("$0 ,") else None


def _url(u: str | None) -> str | None:
    if not u:
        return None
    return "https:" + u if u.startswith("//") else u


def parse_eligibility(h: dict[str, Any]) -> Eligibility | None:
    """``invite_only`` as sent. The text field is Devpost's statement of who is
    invited, so it is read only for an invite-only event (the model caps it)."""
    invite = h.get("invite_only")
    if not isinstance(invite, bool):
        return None
    text = clean(h.get("eligibility_requirement_invite_only_description")) if invite else None
    return Eligibility(invite_only=invite, raw_text=text)


def parse_links(h: dict[str, Any]) -> Links | None:
    submission, gallery = link(h.get("start_a_submission_url")), link(h.get("submission_gallery_url"))
    return Links(submission=submission, gallery=gallery) if submission or gallery else None


class DevpostConnector(Connector):
    source = Source.DEVPOST
    can_enrich = True

    def enrich(self, h: Hackathon) -> dict[str, Any] | None:
        page = self.http.get_text(urljoin(h.url if h.url.endswith("/") else h.url + "/", "details/dates"))
        rounds = parse_dates_page(page)
        return dates_patch(rounds) if rounds else None

    def fetch(self) -> Iterator[Hackathon]:
        page = 1
        seen = 0
        while page <= self.max_pages:
            data = self.http.get_json(
                API, params=[("status[]", "open"), ("status[]", "upcoming"), ("page", page)]
            )
            items = list(self.parse(data))
            yield from items
            seen += len(data.get("hackathons", []))
            total = (data.get("meta") or {}).get("total_count") or 0
            if not data.get("hackathons") or seen >= total:
                return
            page += 1

    @staticmethod
    def parse(data: dict[str, Any]) -> Iterator[Hackathon]:
        return each_event(Source.DEVPOST, data.get("hackathons"), _event)


def _event(h: dict[str, Any]) -> Hackathon | None:
    period = parse_period(h.get("submission_period_dates"))
    start = end = None
    if period:
        start = datetime.combine(period[0], time.min, UTC)
        end = datetime.combine(period[1], time.min, UTC)
    loc = (h.get("displayed_location") or {}).get("location")
    mode = Mode.ONLINE if (loc or "").lower() == "online" else Mode.OFFLINE if loc else Mode.UNKNOWN
    return Hackathon(
        source=Source.DEVPOST,
        source_id=str(h["id"]),
        title=clean(h.get("title")) or "Untitled",
        url=h.get("url") or "https://devpost.com/hackathons",
        organizer=clean(h.get("organization_name")),
        mode=mode,
        location=None if mode is Mode.ONLINE else clean(loc),
        themes=[t["name"] for t in h.get("themes") or [] if t.get("name")],
        prize=_prize(h.get("prize_amount")),
        participants=h.get("registrations_count"),
        image_url=_url(h.get("thumbnail_url")),
        starts_at=start,
        submission_deadline=end,
        approx_fields=["starts_at", "submission_deadline"],
        kind=Kind.HACKATHON,
        eligibility=parse_eligibility(h),
        links=parse_links(h),
        winners_announced=w if isinstance(w := h.get("winners_announced"), bool) else None,
    )

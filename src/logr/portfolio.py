"""Your hackathon portfolio (Phase 9.5): the finished hackathons you took part
in, with the outcome, links and team. ``logr portfolio -f md|json`` prints it
and ``GET /api/portfolio`` serves it (the dashboard's Stats page reads it).

Which hackathons: on the board (archived ones too, never the trash), finished
(``tracking.finished``: an outcome status, or the event is over), and taken
part in: submitted, shortlisted, won or lost, or anything recorded that shows
a project (a placement, a prize, a repo or a submission link). Withdrawn and
rejected ones are left out.

The Markdown is a table meant to be pasted into a README, so everything in it
that came from a person or a source is escaped: a title can't break out of
its cell, add a link, an image, HTML or an @mention, and only http(s) links are
linked (their parentheses, spaces and pipes percent-encoded).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

from logr.models import Hackathon, defang
from logr.tracking import PARTICIPATED, Status, Tracked, Tracker, ended_at, finished

LINKS = (("repo", "repo_url", "Repo"), ("demo", "demo_url", "Demo"), ("deck", "deck_url", "Deck"),
         ("submission", "submission_url", "Submission"))
_NOT_TAKEN_PART = frozenset({Status.WITHDRAWN, Status.REJECTED})


@dataclass
class Entry:
    uid: str
    title: str  # the listing's title, or the uid if the listing is gone
    url: str | None  # the listing's page
    organizer: str | None
    source: str
    date: datetime | None  # when it ended (``tracking.ended_at``), else the results date
    status: str
    placement: str | None
    prize_won: str | None
    payout_status: str | None
    results_at: datetime | None
    links: dict[str, str] = field(default_factory=dict)  # repo, demo, deck, submission: the ones set
    team: list[str] = field(default_factory=list)
    archived: bool = False


def took_part(t: Tracked) -> bool:
    if t.status in _NOT_TAKEN_PART:
        return False
    return t.status in PARTICIPATED or any(
        (t.placement, t.prize_won, t.repo_url, t.demo_url, t.deck_url, t.submission_url))


def build(tracker: Tracker, listing_of: Callable[[str], Hackathon | None], now: datetime) -> list[Entry]:
    """The board's portfolio, most recent first (ones without a date last).
    ``listing_of`` gives the record to show and judge by (the merged group's best)."""
    out: list[Entry] = []
    for t in tracker.all(include_archived=True):
        h = listing_of(t.uid)
        if not (took_part(t) and finished(h, t, now)):
            continue
        out.append(Entry(
            uid=t.uid, title=h.title if h else t.uid, url=h.url if h else None,
            organizer=h.organizer if h else None, source=h.source.value if h else t.uid.split(":", 1)[0],
            date=ended_at(h) or t.results_at, status=t.status.value, placement=t.placement,
            prize_won=t.prize_won, payout_status=t.payout_status, results_at=t.results_at,
            links={key: v for key, attr, _ in LINKS if (v := getattr(t, attr))},
            team=list(t.team), archived=t.archived_at is not None))
    out.sort(key=lambda e: (e.date is None, -e.date.timestamp() if e.date else 0.0))
    return out


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z") if dt else None


def to_json(entries: list[Entry]) -> list[dict[str, Any]]:
    return [{"uid": e.uid, "title": e.title, "url": e.url, "organizer": e.organizer, "source": e.source,
             "date": _iso(e.date), "status": e.status, "placement": e.placement, "prize_won": e.prize_won,
             "payout_status": e.payout_status, "results_at": _iso(e.results_at), "links": dict(e.links),
             "team": list(e.team), "archived": e.archived} for e in entries]


# --- Markdown -------------------------------------------------------------------------------

# Backslash-escaped: what makes emphasis, code, links, images, strikethrough,
# math ($…$ on GitHub), @mentions and table cells. & < > become entities, so
# no HTML gets through.
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()|~$@])")
_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}


def md_text(text: str) -> str:
    """Text as Markdown shows it literally, on one line. A bare address
    (``https://…``, ``www.…``, ``evil.example``) is defanged too
    (``models.defang``): GitHub would link it otherwise (Phase 9 review)."""
    text = defang(" ".join(str(text).split()))
    text = _MD_SPECIAL.sub(r"\\\1", text)
    return re.sub(r"[&<>]", lambda m: _ENTITIES[m[0]], text)


def md_url(url: str | None) -> str | None:
    """An http(s) link safe inside ``[text](…)`` and a table cell; None for anything else."""
    if not url:
        return None
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return None
    return quote(url.strip(), safe=";/?:@&=+,-_.!~*#%$")


def _link(text: str, url: str | None) -> str:
    safe = md_url(url)
    return f"[{text}]({safe})" if safe else text


def _result(e: Entry) -> str:
    return md_text(e.placement) if e.placement else e.status.replace("_", " ").capitalize()


def to_markdown(entries: list[Entry], heading: str = "Hackathons") -> str:
    lines = [f"# {md_text(heading)}", ""]
    if not entries:
        return "\n".join([*lines, "No finished hackathons yet.", ""])
    lines += ["| Hackathon | When | Result | Prize | Team | Links |",
              "| --- | --- | --- | --- | --- | --- |"]
    for e in entries:
        cells = [
            _link(md_text(e.title), e.url),
            f"{e.date:%b %Y}" if e.date else "",
            _result(e),
            md_text(e.prize_won) if e.prize_won else "",
            ", ".join(md_text(n) for n in e.team),
            " · ".join(_link(label, e.links.get(key)) for key, _, label in LINKS if e.links.get(key)),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join([*lines, ""])

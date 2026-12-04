"""HackQuest (BuidlBox merged into it) — the server-rendered page hackquest.io/hackathons.

Page: GET https://www.hackquest.io/hackathons. HackQuest's robots.txt
disallows /api/, so Logr never calls the JSON API the page's scripts use; it
reads only what the server renders. The page is a Next.js App Router page: its
data is a React Server Components stream, split across
``self.__next_f.push([1, "..."])`` scripts. Each stream row is ``<id>:<json>``
ending in a newline, or ``<id>:T<hex length>,<text>`` with no line end (the
length counts UTF-8 bytes). The "All Hackathon" list is the element whose
``hackathonPromise`` comes with ``page``/``limit`` props (9 per page, open
ones only); the "Past Hackathon" list has neither and is skipped. Later pages
come from the API, so only the first page is read.

Each hackathon has exact registration and submission windows, the results
date and an IANA ``timeZone`` (kept as ``event_tz``). The listing has no venue,
so in-person events get a mode but no place.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

from logr.models import Hackathon, Kind, Mode, Round, Source
from logr.sources.base import Connector, clean, each_event, http_url, number, parse_dt, zone

SITE = "https://www.hackquest.io"
PAGE = f"{SITE}/hackathons"
# The stream's scripts: ``self.__next_f.push(`` ... ``)</script>``, found with
# str.find. A lazy regex (``(\[.*?\])\)</script>``) rescans to the end of the
# page from every opening, quadratic on a page of them.
_PUSH_OPEN, _PUSH_CLOSE = "self.__next_f.push(", ")</script>"
_ROW = re.compile(rb"([0-9a-f]+):")
_TEXT = re.compile(rb"T([0-9a-f]+),")
_MODES = {"ONLINE": Mode.ONLINE, "OFFLINE": Mode.OFFLINE, "HYBRID": Mode.HYBRID}
_TICKER = re.compile(r"[A-Z0-9]{2,6}")


def _pushes(page: str) -> Iterator[str]:
    """The argument of every ``self.__next_f.push([...])</script>``, in order."""
    pos = 0
    while (start := page.find(_PUSH_OPEN, pos)) >= 0:
        start += len(_PUSH_OPEN)
        end = page.find(_PUSH_CLOSE, start)
        if end < 0:
            return
        chunk = page[start:end]
        if chunk.startswith("[") and chunk.endswith("]"):
            yield chunk
        pos = end + len(_PUSH_CLOSE)


def rsc_stream(page: str) -> str:
    """The React Server Components stream a Next.js page carries in its scripts."""
    out = []
    for chunk in _pushes(page):
        try:
            arr = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(arr, list) and len(arr) > 1 and arr[0] == 1 and isinstance(arr[1], str):
            out.append(arr[1])
    return "".join(out)


def rsc_rows(stream: str) -> dict[str, str]:
    """Row id → row content (JSON text, or the text of a ``T`` row)."""
    b = stream.encode()
    rows: dict[str, str] = {}
    i = 0
    while i < len(b):
        m = _ROW.match(b, i)
        if not m:  # not a row start: resynchronise at the next line
            j = b.find(b"\n", i)
            if j < 0:
                break
            i = j + 1
            continue
        rid, i = m.group(1).decode(), m.end()
        t = _TEXT.match(b, i)
        if t:
            start = t.end()
            end = start + int(t.group(1), 16)
            rows[rid] = b[start:end].decode(errors="replace")
            i = end
        else:
            j = b.find(b"\n", i)
            j = len(b) if j < 0 else j
            rows[rid] = b[i:j].decode(errors="replace")
            i = j + 1
    return rows


def _paged_lists(node: Any, out: list[str]) -> None:
    """Row ids of hackathon lists rendered with paging props (the open list)."""
    if isinstance(node, dict):
        ref = node.get("hackathonPromise")
        if isinstance(ref, str) and ref.startswith("$@") and "page" in node:
            out.append(ref[2:])
        for v in node.values():
            _paged_lists(v, out)
    elif isinstance(node, list):
        for v in node:
            _paged_lists(v, out)


def open_hackathons(page: str) -> list[dict[str, Any]]:
    rows = rsc_rows(rsc_stream(page))
    refs: list[str] = []
    for v in rows.values():
        if '"hackathonPromise"' in v:
            try:
                _paged_lists(json.loads(v), refs)
            except ValueError:
                continue
    if not refs:
        raise ValueError("HackQuest page has no hackathon list (did the page layout change?)")
    items: list[dict[str, Any]] = []
    for ref in dict.fromkeys(refs):
        try:
            data = json.loads(rows[ref])
        except (KeyError, ValueError):
            raise ValueError(f"HackQuest hackathon list {ref!r} isn't in the page") from None
        items += [h for h in (data.get("data") if isinstance(data, dict) else None) or [] if isinstance(h, dict)]
    return items


def _prize(rewards: Any) -> str | None:
    """Prize pools summed per currency: "$17,000", "100,000 USDG", "$500 + 1,000 other"."""
    totals: dict[str, float] = {}
    for r in rewards if isinstance(rewards, list) else []:
        amount = number(r.get("totalRewards")) if isinstance(r, dict) else None
        if amount is None or amount <= 0:
            continue
        cur = clean(r.get("currency")) or ""
        label = "USD" if cur.upper() == "USD" else cur if _TICKER.fullmatch(cur) else "other"
        totals[label] = totals.get(label, 0) + amount
    parts = [f"${n:,.0f}" if cur == "USD" else f"{n:,.0f} {cur}" for cur, n in totals.items()]
    return " + ".join(parts) or None


def _rounds(tl: dict[str, Any]) -> list[Round]:
    reg = parse_dt(tl.get("registrationOpen")), parse_dt(tl.get("registrationClose"))
    sub = parse_dt(tl.get("submissionOpen")), parse_dt(tl.get("submissionClose"))
    reward = parse_dt(tl.get("rewardTime"))
    rounds = []
    if any(reg):
        rounds.append(Round(name="Registration", starts_at=reg[0], ends_at=reg[1]))
    if any(sub):
        rounds.append(Round(name="Submission", starts_at=sub[0], ends_at=sub[1]))
    if reward:
        rounds.append(Round(name="Winners announced", starts_at=reward))
    return rounds


class HackQuestConnector(Connector):
    source = Source.HACKQUEST

    def fetch(self) -> Iterator[Hackathon]:
        yield from self.parse(self.http.get_text(PAGE))

    @staticmethod
    def parse(page: str) -> Iterator[Hackathon]:
        seen: set[str] = set()

        def once(h: Any) -> Hackathon | None:
            out = _event(h)
            if out is None or out.source_id in seen:
                return None
            seen.add(out.source_id)
            return out

        return each_event(Source.HACKQUEST, open_hackathons(page), once)


def _event(h: Any) -> Hackathon | None:
    if not isinstance(h, dict):
        return None
    sid, name = clean(h.get("id")), clean(h.get("name"))
    if not sid or not name:
        return None
    raw_info, raw_tl = h.get("info"), h.get("timeline")
    info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
    tl: dict[str, Any] = raw_tl if isinstance(raw_tl, dict) else {}
    alias = clean(h.get("alias"))
    participants = h.get("participants")
    stack = info.get("teachStack")
    return Hackathon(
        source=Source.HACKQUEST,
        source_id=sid,
        title=name,
        url=f"{PAGE}/{quote(alias, safe='-_.~')}" if alias else PAGE,
        organizer=clean(info.get("host")),
        kind=Kind.HACKATHON,
        mode=_MODES.get(str(info.get("mode") or "").upper(), Mode.UNKNOWN),
        themes=[t for t in (clean(x) for x in stack) if t and t.lower() != "all"] if isinstance(stack, list) else [],
        prize=_prize(h.get("rewards")),
        participants=participants if type(participants) is int and 0 <= participants <= 10**9 else None,
        image_url=http_url(info.get("image")),
        event_tz=zone(tl.get("timeZone")),
        registration_opens_at=parse_dt(tl.get("registrationOpen")),
        registration_closes_at=parse_dt(tl.get("registrationClose")),
        # building starts when submissions open
        starts_at=parse_dt(tl.get("submissionOpen")),
        submission_deadline=parse_dt(tl.get("submissionClose")),
        rounds=_rounds(tl),
    )

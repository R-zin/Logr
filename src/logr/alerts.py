"""Saved-search alerts (Phase 9.1): new listings that match a saved search, sent
as ONE digest per user per period.

Each saved search has an ``alert`` (``searches.ALERTS``): ``off``, ``instant``,
``daily`` or ``weekly``, and ``alert_sent_at``, where its window starts. A
listing is new for a search when Logr first saw it (``hackathons.first_seen_at``;
for a hackathon listed on several sites, the earliest copy) after the window
start, and it matches the search's filter. Only the public catalog counts
(``Store.all``: sources the operator turned off are left out, and so is every
listing someone added by hand), minus what the user marked "Not interested".

When a search is due:
- ``instant``: on every notification pass (the scheduler runs one right after
  each sync), so a sync that adds matches is followed by a digest;
- ``daily``: at the first pass after ``DIGEST_HOUR`` in the user's timezone
  (pref ``tz``, else UTC) since its window started;
- ``weekly``: the same, on Mondays.

``notify.run_pass`` collects every due search of a user into one message
(``build``), and in one transaction moves their windows to the pass time and
queues the message for the user's channels (``notify_retry``), so a pass that
dies after this neither loses the digest nor builds it again, and a second
pass finds nothing due. Nothing matched: no message, but the window still
moves, so the period is used up. A search whose window hasn't started (an
import, which doesn't carry it) starts at its first pass and sends nothing then.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from urllib.parse import quote

from logr import limits
from logr.catalog import Listings
from logr.dedupe import Listing
from logr.discovery import first_seen_of
from logr.models import in_zone
from logr.searches import Filter

DIGEST_HOUR = 8  # local time at which daily and weekly digests go out
DIGEST_ITEMS = limits.DIGEST_ITEMS  # listings shown per search; the rest are counted


@dataclass(frozen=True)
class AlertSearch:
    name: str
    filter: Filter
    alert: str
    sent_at: datetime | None  # where the window starts; None: not started yet
    sent_raw: str | None = None  # alert_sent_at as stored, for move_windows' check


def users_with_alerts(db: sqlite3.Connection) -> set[str]:
    """Users with at least one search whose alert is on: the notification pass
    visits them even if they track nothing."""
    return {r[0] for r in db.execute("SELECT DISTINCT user_id FROM saved_searches WHERE alert != 'off'")}


def alert_searches(db: sqlite3.Connection, user_id: str) -> list[AlertSearch]:
    """The user's searches with an alert on, by name. One whose stored filter no
    longer reads (an old version wrote it) is skipped, not fatal."""
    out = []
    for name, blob, alert, sent in db.execute(
            "SELECT name, filter, alert, alert_sent_at FROM saved_searches WHERE user_id = ? AND alert != 'off'"
            " ORDER BY name", (user_id,)):
        try:
            f = Filter.from_dict(json.loads(blob))
        except (ValueError, TypeError):
            continue
        out.append(AlertSearch(name, f, alert, _parse(sent), sent))
    return out


def period_start(alert: str, now: datetime, tz: tzinfo) -> datetime:
    """The latest daily (or, for ``weekly``, Monday) ``DIGEST_HOUR`` in ``tz`` at or before ``now``."""
    local = now.astimezone(tz)
    day = local.date()
    if alert == "weekly":
        day -= timedelta(days=day.weekday())
    step = timedelta(days=7 if alert == "weekly" else 1)
    while True:
        boundary = datetime.combine(day, time(DIGEST_HOUR), tzinfo=tz)
        if boundary <= now:
            return boundary.astimezone(UTC)
        day -= step


def due(searches: list[AlertSearch], now: datetime, tz: tzinfo) -> tuple[list[AlertSearch], list[AlertSearch]]:
    """(searches due now, searches whose window hasn't started)."""
    ready, unstarted = [], []
    for s in searches:
        if s.sent_at is None:
            unstarted.append(s)
        elif s.alert == "instant" or period_start(s.alert, now, tz) > s.sent_at:
            ready.append(s)
    return ready, unstarted


def new_matches(s: AlertSearch, listings: Listings, hidden: frozenset[str], now: datetime) -> list[Listing]:
    """``s``'s new matches: first seen in (window start, now], soonest deadline first."""
    since = s.sent_at
    out = []
    for lst in listings.groups:
        seen = first_seen_of(lst, listings.first_seen)
        if seen is None or since is None or not since < seen <= now:
            continue
        if any(h.uid in hidden for h in lst.all) or not s.filter.matches(lst.primary, now):
            continue
        out.append(lst)
    far = datetime.max.replace(tzinfo=UTC)

    def key(lst: Listing) -> tuple[datetime, str]:
        nd = lst.primary.next_deadline(now)
        return (nd.at if nd else far, lst.primary.uid)
    return sorted(out, key=key)


def build(searches: list[AlertSearch], listings: Listings, hidden: frozenset[str], now: datetime, tz: tzinfo,
          base_url: str | None) -> tuple[str, str] | None:
    """(subject, text) of the digest for ``searches`` (the due ones), or None
    when none of them has anything new. A listing several searches match is
    listed once, under the first."""
    shown: set[str] = set()
    sections: list[tuple[AlertSearch, list[Listing]]] = []
    for s in searches:
        items = [lst for lst in new_matches(s, listings, hidden, now) if lst.primary.uid not in shown]
        shown.update(lst.primary.uid for lst in items)
        if items:
            sections.append((s, items))
    if not sections:
        return None
    total = sum(len(items) for _, items in sections)
    noun = "hackathon" if total == 1 else "hackathons"
    subject = (f"🔎 {total} new {noun} for your saved search “{sections[0][0].name}”" if len(sections) == 1
               else f"🔎 {total} new {noun} for your saved searches")
    base = base_url.rstrip("/") if base_url else None
    lines: list[str] = []
    for s, items in sections:
        if lines:
            lines.append("")
        lines.append(f"“{s.name}” ({s.filter.describe()}): {len(items)} new")
        if base:
            lines.append(f"Open in Logr: {base}/?saved={quote(s.name, safe='')}")
        for lst in items[:DIGEST_ITEMS]:
            h = lst.primary
            nd = h.next_deadline(now)
            when = f": {nd.label} {_fmt(nd.at, tz)}{' (approximate)' if nd.approximate else ''}" if nd else ""
            lines.append(f"- {' '.join(h.title.split())}{when}")
            lines.append(f"  {h.url}")
            if base:
                lines.append(f"  In Logr: {base}/hackathon/?uid={quote(h.uid, safe='')}")
        if len(items) > DIGEST_ITEMS:
            lines.append(f"- …and {len(items) - DIGEST_ITEMS} more")
    lines += ["", "Change or turn off these alerts: "
              + (f"{base}/searches/" if base else "`logr search alert NAME off`")]
    return subject, "\n".join(lines)


def move_windows(db: sqlite3.Connection, user_id: str, searches: list[AlertSearch], now: datetime) -> bool:
    """Start every search's next window at ``now``, in the caller's transaction,
    only if it is still where it was read (a concurrent pass, or the user
    turning the alert off, wins). False if any had moved: the caller rolls back."""
    at = _iso(now)
    for s in searches:
        cur = db.execute("UPDATE saved_searches SET alert_sent_at = ? WHERE user_id = ? AND name = ?"
                         " AND alert = ? AND alert_sent_at IS ?",
                         (at, user_id, s.name, s.alert, s.sent_raw))
        if cur.rowcount != 1:
            return False
    return True


def _fmt(dt: datetime, tz: tzinfo) -> str:
    d = in_zone(dt, tz)
    return f"{d:%a} {d.day} {d:%b %Y}, {d:%H:%M} {d.tzname() or 'UTC'}"


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)

"""Your record as a hackathon-goer (Phase 9.5): what you entered, submitted and
finished and when, how often you submit, what you won, and the sources and
themes you enter most. Read by ``GET /api/stats``, the Stats page and ``logr stats``.

Counted over one scope (``logr.scopes``): a user's own board or a workspace,
chosen and authorized before (``scopes.scope_for``). Every query is filtered by
that scope's ``scope_id``, so another user's tracking never counts. A
hackathon in the trash (``deleted_at``, Phase 9.4) doesn't count either.

Two statements however much is tracked: the tracked rows joined with their
listings, and the status history.

What counts, by status (text, so statuses added later are placed here on
purpose; ``tests/test_stats.py`` checks every ``Status`` is):

- **entered**: the hackathon's status is one past "interested" (registered,
  applied, ..., won, lost), or it was withdrawn after reaching one. A status
  moved back to "interested" was a mistake, so it doesn't count.
- **submitted**: likewise for submitted, shortlisted, won or lost.
- **finished**: won, lost, withdrawn or rejected.

Each is dated by the first status change into its group (falling back to the
last update when the history has none), and the per-month counts use the
user's timezone. Outcomes (placement, prize won, payout) are the step-7 columns
of ``tracked``; they are NULL until someone records one.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Annotated, Literal

from pydantic import BaseModel, PlainSerializer

from logr.models import owner_key, utcnow
from logr.scopes import Scope
from logr.searches import RATES_TO_USD, parse_prize, prize_usd
from logr.tracking import Status

__all__ = ["RATES_TO_USD", "Stats", "compute"]

ENTERED: frozenset[str] = frozenset({
    "applied", "registered", "team_formed", "submitted", "shortlisted", "accepted", "waitlisted", "rejected",
    "won", "lost",
})
SUBMITTED: frozenset[str] = frozenset({"submitted", "shortlisted", "won", "lost"})
FINISHED: frozenset[str] = frozenset({"won", "lost", "withdrawn", "rejected"})
WITHDRAWN = "withdrawn"
WON = "won"

MONTHS_DEFAULT = 12
MONTHS_MAX = 60
TOP = 10  # sources and themes shown


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


UTCDateTime = Annotated[datetime, PlainSerializer(_iso_z, return_type=str, when_used="json")]


# The answer, as ``GET /api/stats`` sends it and ``logr stats --json`` prints it
# (pydantic, not the API's schemas, so the CLI needs no web extra).


class Month(BaseModel):
    month: str  # "YYYY-MM" in the user's timezone
    entered: int = 0
    submitted: int = 0
    finished: int = 0


class Placement(BaseModel):
    uid: str
    title: str | None  # None when the listing is gone (or not one this user may see)
    status: str
    placement: str | None
    prize_won: str | None
    payout_status: str | None  # 'pending' | 'paid'
    results_at: UTCDateTime | None


class MoneyTotal(BaseModel):
    currency: str  # ISO 4217
    amount: float


class Prizes(BaseModel):
    totals: list[MoneyTotal] = []  # per currency, read from the prize text
    approx_usd: float | None = None  # in USD (searches.RATES_TO_USD), when any of it converts
    unparsed: int = 0  # prizes with no amount in them ("Swag", "an internship")
    pending: int = 0  # payouts still to arrive
    paid: int = 0


class Count(BaseModel):
    name: str
    count: int


class StatusCount(BaseModel):
    status: str
    count: int


class Stats(BaseModel):
    scope: Literal["user", "workspace"]
    workspace_id: int | None
    tz: str
    total: int
    by_status: list[StatusCount]  # every status in pipeline order (zeros too), then any other stored
    entered: int
    submitted: int
    finished: int
    submission_rate: float | None  # submitted / entered; None when nothing was entered
    wins: int
    months: list[Month]  # oldest first, ending with this month
    placements: list[Placement]  # wins and recorded outcomes, latest results first
    prizes: Prizes
    sources: list[Count]  # of hackathons entered, most first
    themes: list[Count]


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)


def _months(now: datetime, tz: tzinfo | None, n: int) -> list[str]:
    """The last ``n`` calendar months in ``tz``, oldest first, ending with now's."""
    local = now.astimezone(tz)
    y, m = local.year, local.month
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def _month_of(dt: datetime, tz: tzinfo | None) -> str:
    return dt.astimezone(tz).strftime("%Y-%m")


@dataclass
class _Row:
    uid: str
    status: str
    updated_at: datetime | None
    placement: str | None
    prize_won: str | None
    payout_status: str | None
    results_at: datetime | None
    source: str
    title: str | None
    themes: list[str]


def _rows(db: sqlite3.Connection, scope: Scope, viewer_id: str) -> list[_Row]:
    """The scope's tracked hackathons (not in the trash) with what their
    listings say, in one statement. A listing someone else added by hand shows
    neither its title nor its themes."""
    visible_owners = {owner_key(viewer_id), scope.key}
    out = []
    for (uid, status, updated_at, placement, prize_won, payout, results_at, source, owner, title,
         themes) in db.execute(
            "SELECT t.uid, t.status, t.updated_at, t.placement, t.prize_won, t.payout_status, t.results_at,"
            " h.source, h.owner, json_extract(h.data, '$.title'), json_extract(h.data, '$.themes')"
            " FROM tracked t LEFT JOIN hackathons h ON h.uid = t.uid"
            " WHERE t.scope_id = ? AND t.deleted_at IS NULL ORDER BY t.added_at, t.rowid", (scope.key,)):
        hidden = owner is not None and owner not in visible_owners
        try:
            theme_list = [] if hidden else [str(t) for t in json.loads(themes or "[]") if str(t).strip()]
        except ValueError:
            theme_list = []
        out.append(_Row(uid=uid, status=status, updated_at=_dt(updated_at), placement=placement,
                        prize_won=prize_won, payout_status=payout, results_at=_dt(results_at),
                        source=source or uid.split(":", 1)[0], title=None if hidden else title,
                        themes=theme_list))
    return out


def _first_into(db: sqlite3.Connection, scope: Scope) -> dict[str, dict[str, datetime]]:
    """uid -> {"entered" | "submitted" | "finished": the first change into that
    group}, from the scope's status history in one statement."""
    out: dict[str, dict[str, datetime]] = {}
    groups = (("entered", ENTERED), ("submitted", SUBMITTED), ("finished", FINISHED))
    for uid, new, changed_at in db.execute(
            "SELECT uid, new_status, changed_at FROM tracked_status_history WHERE scope_id = ? ORDER BY id",
            (scope.key,)):
        when = _dt(changed_at)
        if when is None:
            continue
        firsts = out.setdefault(uid, {})
        for name, statuses in groups:
            if new in statuses and name not in firsts:
                firsts[name] = when
    return out


def _counted(row: _Row, firsts: dict[str, datetime], name: str, statuses: frozenset[str]) -> bool:
    """Is the hackathon in this group now? Its status is, or it was withdrawn
    after reaching it (a status moved back to an earlier one was a mistake)."""
    if row.status in statuses:
        return True
    return row.status == WITHDRAWN and name in firsts


def _top(counter: Counter[str], labels: dict[str, Counter[str]]) -> list[Count]:
    """The most common names, each shown in its most used spelling."""
    def label(key: str) -> str:
        spellings = labels[key]
        best = max(spellings.values())
        return min(s for s, n in spellings.items() if n == best)

    items = sorted(((label(k), n) for k, n in counter.items()), key=lambda x: (-x[1], x[0].casefold(), x[0]))
    return [Count(name=name, count=n) for name, n in items[:TOP]]


def _prizes(rows: Iterable[_Row]) -> Prizes:
    totals: dict[str, float] = {}
    usd: float | None = None
    p = Prizes()
    for r in rows:
        if r.payout_status == "pending":
            p.pending += 1
        elif r.payout_status == "paid":
            p.paid += 1
        text = (r.prize_won or "").strip()
        if not text:
            continue
        parts = parse_prize(text)
        if not parts:
            p.unparsed += 1
            continue
        for currency, amount in parts:
            totals[currency] = totals.get(currency, 0.0) + amount
        in_usd = prize_usd(text)
        if in_usd is not None:
            usd = (usd or 0.0) + in_usd
    p.totals = [MoneyTotal(currency=c, amount=a) for c, a in sorted(totals.items())]
    p.approx_usd = usd
    return p


def compute(db: sqlite3.Connection, scope: Scope, *, viewer_id: str, tz: tzinfo | None, tz_name: str,
            months: int = MONTHS_DEFAULT, now: datetime | None = None) -> Stats:
    """The stats of ``scope`` as ``viewer_id`` sees them (authorize first).
    ``tz``: for the months (None: this machine's local time, for the CLI)."""
    now = now or utcnow()
    rows = _rows(db, scope, viewer_id)
    firsts = _first_into(db, scope)
    window = _months(now, tz, months)
    by_month = {m: Month(month=m) for m in window}
    tally = {"entered": 0, "submitted": 0, "finished": 0}
    sources: Counter[str] = Counter()
    themes: Counter[str] = Counter()
    spellings: dict[str, Counter[str]] = {}
    source_labels: dict[str, Counter[str]] = {}
    for r in rows:
        f = firsts.get(r.uid, {})
        for name, statuses in (("entered", ENTERED), ("submitted", SUBMITTED), ("finished", FINISHED)):
            if not _counted(r, f, name, statuses):
                continue
            tally[name] += 1
            when = f.get(name) or r.updated_at
            bucket = by_month.get(_month_of(when, tz)) if when is not None else None
            if bucket is not None:
                setattr(bucket, name, getattr(bucket, name) + 1)
        if _counted(r, f, "entered", ENTERED):
            sources[r.source] += 1
            source_labels.setdefault(r.source, Counter())[r.source] += 1
            for t in {t.strip().casefold(): t.strip() for t in r.themes}.items():
                themes[t[0]] += 1
                spellings.setdefault(t[0], Counter())[t[1]] += 1
    known = [s.value for s in Status]
    status_counts = Counter(r.status for r in rows)
    by_status = [StatusCount(status=s, count=status_counts.get(s, 0)) for s in known]
    by_status += [StatusCount(status=s, count=n) for s, n in sorted(status_counts.items()) if s not in known]
    far = datetime.min.replace(tzinfo=UTC)
    shown = [r for r in rows if r.status == WON or r.placement or r.prize_won]
    shown.sort(key=lambda r: (r.results_at or far, r.updated_at or far), reverse=True)
    return Stats(
        scope=scope.kind, workspace_id=scope.workspace_id if scope.is_workspace else None, tz=tz_name,
        total=len(rows), by_status=by_status,
        entered=tally["entered"], submitted=tally["submitted"], finished=tally["finished"],
        submission_rate=tally["submitted"] / tally["entered"] if tally["entered"] else None,
        wins=status_counts.get(WON, 0), months=[by_month[m] for m in window],
        placements=[Placement(uid=r.uid, title=r.title, status=r.status, placement=r.placement,
                              prize_won=r.prize_won, payout_status=r.payout_status, results_at=r.results_at)
                    for r in shown],
        prizes=_prizes(rows), sources=_top(sources, source_labels), themes=_top(themes, spellings),
    )

"""Hack2skill rounds read from a tracked event's public page (docs/PLAN.md 10.3).

Hack2skill's list (``logr.sources.hack2skill``) gives only the registration
window; the rounds (an idea round, a prototype round, the finale) are on each
event's page, as prose. For a Hack2skill listing someone tracks, Logr reads
that page through ``ingest_policy.fetch_text`` (the SSRF guard, robots.txt, bot
walls, size and time caps), asks the extractor for its rounds
(``purpose="round_check"``, ``user_id=None``: Logr's own request, paid from the
monthly budget like any extraction), and stores them as the listing's
``rounds``. Deadlines, reminders, the calendar and "deadline moved" alerts then
use them as they use any source's rounds.

Rules:
- **Which listings:** Hack2skill ones tracked on some board (yours or a
  workspace's), neither in the trash nor archived, while Hack2skill is enabled
  (``LOGR_SOURCES``), until the event is over (``tracking.ended_at`` more than
  ``FINISHED_AFTER`` ago). Untracked, its ``round_checks`` row goes and its page
  is never read again.
- **When:** at once when first tracked, then every ``CHECK_EVERY`` (a week).
  A failure backs off: ``RETRY_FIRST`` after an error (a week after a refusal:
  robots.txt, a bot wall, a sign-in page, which Logr never works around),
  doubling each time up to ``RETRY_MAX``; a success goes back to weekly.
- **How many:** at most ``limits.ROUND_CHECKS_PER_RUN`` pages per run, never
  checked ones first, then the longest overdue. The extractor unavailable (not
  set up, the month's budget spent) stops the run; nothing is marked, so the
  next run starts where this one stopped.
- **What's kept:** only a round whose name is in the page and whose quote is
  too (``extract.DraftRound.confidence`` not low): Logr's code, not the model,
  decides. Dates follow ``to_draft``'s rules, read in the listing's zone if it
  has one, else ``DEFAULT_TZ`` (Hack2skill's events are Indian), approximate
  unless the page states the zone and the time. Never the page's text.
- **How it's stored:** the rounds are the listing's cached details
  (``enrichments``), which every sync lays over the listing as it does Devpost's
  and Unstop's, and the listing is written through ``Store.upsert_many``: a
  round that moves gets a ``date_changes`` row and so a "deadline moved" alert;
  rounds appearing for the first time don't. A round renamed with the same
  dates keeps its old name, and one the page no longer shows is kept: a model
  missing a round, or wording it differently, isn't the organizer changing it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from logr import extract, ingest_policy, limits, locks
from logr.extract import Extractor, ExtractorError, ExtractorUnavailable, normalize
from logr.models import Hackathon, Round, Source
from logr.netguard import Resolver
from logr.store import Store
from logr.tracking import ended_at

log = logging.getLogger(__name__)

CHECK_EVERY = timedelta(days=7)
RETRY_FIRST = timedelta(hours=6)
RETRY_MAX = timedelta(days=28)
FINISHED_AFTER = timedelta(days=7)
DEFAULT_TZ = "Asia/Kolkata"
PURPOSE = "round_check"
FAILED = ("error", "refused")
LOCK, LOCK_TTL = "rounds", timedelta(hours=1)  # one run at a time: `logr rounds check` and the scheduler


@dataclass
class Check:
    """What one listing's check found. ``outcome``: ``ok`` (rounds read),
    ``no_rounds`` (the page was read, no round it backs), ``error`` or
    ``refused`` (``message`` says why; the next try backs off)."""

    uid: str
    outcome: str
    rounds: int = 0  # rounds the listing has now
    changes: list[tuple[str, str, str | None, str | None]] = field(default_factory=list)  # date_changes written
    message: str | None = None
    next_check_at: datetime | None = None


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    paused: str | None = None  # why the run stopped early: ExtractorUnavailable's reason
    message: str | None = None  # ... and its message
    waiting: int = 0  # due, but over this run's page limit
    busy: bool = False  # another run holds the lock


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _when(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


# --- which listings ----------------------------------------------------------------------------


def _tracked(store: Store) -> set[str]:
    """Hack2skill listings on some board, neither in the trash nor archived."""
    return {r[0] for r in store.db.execute(
        "SELECT DISTINCT t.uid FROM tracked t JOIN hackathons h ON h.uid = t.uid"
        " WHERE h.source = ? AND t.deleted_at IS NULL AND t.archived_at IS NULL", (Source.HACK2SKILL.value,))}


def checkable(store: Store, uid: str) -> Hackathon:
    """The listing ``uid`` if its rounds may be read now; ValueError saying why not."""
    h = store.get(uid)
    if h is None or h.source is not Source.HACK2SKILL:
        raise ValueError(f"{uid} isn't a Hack2skill listing: only Hack2skill's rounds are read from event pages")
    if not store.is_enabled(Source.HACK2SKILL):
        raise ValueError("Hack2skill is turned off (LOGR_SOURCES): Logr reads none of its pages")
    if uid not in _tracked(store):
        raise ValueError(f"nobody tracks {uid} (archived and trashed ones don't count): its rounds aren't read")
    return h


def _finished(h: Hackathon, now: datetime) -> bool:
    end = ended_at(h)
    return end is not None and end < now - FINISHED_AFTER


def _schedule(store: Store, now: datetime) -> dict[str, Any]:
    """Bring ``round_checks`` in line with what's tracked (new ones due now,
    untracked ones gone); returns the rows left, by uid."""
    tracked = _tracked(store)
    rows = {r[0]: r for r in store.db.execute(
        "SELECT uid, last_checked_at, next_check_at, last_outcome FROM round_checks")}
    with store.db:
        store.db.executemany("DELETE FROM round_checks WHERE uid = ?", [(u,) for u in rows if u not in tracked])
        store.db.executemany("INSERT INTO round_checks (uid, next_check_at) VALUES (?, ?)",
                             [(u, _iso(now)) for u in sorted(tracked - rows.keys())])
    return {r[0]: r for r in store.db.execute(
        "SELECT uid, last_checked_at, next_check_at, last_outcome FROM round_checks")}


# --- one check ---------------------------------------------------------------------------------


def _key(name: str) -> str:
    return " ".join(normalize(name).replace(":", " ").split())


_GENERIC = frozenset({"round", "rounds", "stage", "phase", "final", "finals", "deadline", "submission",
                      "submissions", "the", "of", "and", "for", "to", "a", "an", "last", "date"})


def _tokens(name: str) -> set[str]:
    """The words of a round's name that say which round it is."""
    return {t for t in re.findall(r"\w+", normalize(name)) if t not in _GENERIC and not t.isdigit()}


def _distance(a: Round, b: Round) -> float:
    x, y = a.ends_at or a.starts_at, b.ends_at or b.starts_at
    return abs((x - y).total_seconds()) if x and y else float("inf")


def merge(old: list[Round], new: list[Round]) -> list[Round]:
    """The listing's rounds after a reading: each round read, under its old
    name when the name matches (case and spacing aside) or, failing that, when
    one old round has exactly its dates (a rename), or when it is the same round
    reworded and moved: it shares a telling word with an old round (the closest
    in date if several), or it is the only round on each side that didn't
    match, so a moved round doesn't leave its old date beside the new one (and
    "deadline moved" fires once); plus the old rounds this reading didn't find.
    In date order."""
    reads: list[Round] = []
    for r in new:
        if _key(r.name) not in {_key(x.name) for x in reads}:  # the same round twice in one reading
            reads.append(r)
    by_key = {_key(o.name): o for o in old}
    read_keys = {_key(r.name) for r in reads}
    kept_name: dict[int, str] = {i: by_key[_key(r.name)].name for i, r in enumerate(reads) if _key(r.name) in by_key}
    free_old = [o for o in old if _key(o.name) not in read_keys]
    for i, r in enumerate(reads):  # a rename: the dates are exactly one old round's
        same = [o for o in free_old if (o.starts_at, o.ends_at) == (r.starts_at, r.ends_at)]
        if i not in kept_name and len(same) == 1:
            kept_name[i] = same[0].name
            free_old.remove(same[0])
    for i, r in enumerate(reads):  # reworded and moved: a telling word in common, the nearest date
        near = sorted((o for o in free_old if _tokens(o.name) & _tokens(r.name)), key=lambda o: _distance(o, r))
        if i not in kept_name and near:
            kept_name[i] = near[0].name
            free_old.remove(near[0])
    left = [i for i in range(len(reads)) if i not in kept_name]
    if len(left) == 1 and len(free_old) == 1:  # one unexplained round each side: the same one
        kept_name[left[0]] = free_old.pop().name
    out = [Round(name=kept_name.get(i, r.name), starts_at=r.starts_at, ends_at=r.ends_at, approximate=r.approximate)
           for i, r in enumerate(reads)]
    out += free_old
    far = datetime.max.replace(tzinfo=UTC)
    return sorted(out, key=lambda r: r.starts_at or r.ends_at or far)


def _read(h: Hackathon, extractor: Extractor, now: datetime, transport: httpx.BaseTransport | None,
          resolver: Resolver | None) -> list[Round]:
    """The rounds the event page backs. Raises ``CantFetch``/``PasteInstead``,
    ``ExtractorError`` or ``ExtractorUnavailable``."""
    kw: dict[str, Any] = {k: v for k, v in (("transport", transport), ("resolver", resolver)) if v is not None}
    final_url, text = ingest_policy.fetch_text(h.url, **kw)
    draft = extractor.extract(text, source_url=final_url, user_tz=h.event_tz or DEFAULT_TZ, now=now,
                              purpose=PURPOSE, user_id=None)
    if not draft.is_hackathon:
        return []
    return [Round(name=r.name, starts_at=r.starts_at, ends_at=r.ends_at, approximate=r.approximate)
            for r in draft.rounds if r.confidence != "low"]


def _backoff(row: Any, outcome: str, now: datetime) -> datetime:
    """When to try again after a failure: twice the last wait if the last try
    failed too, else ``RETRY_FIRST`` (a week after a refusal); at most ``RETRY_MAX``."""
    first = CHECK_EVERY if outcome == "refused" else RETRY_FIRST
    last, nxt, before = _when(row[1]), _when(row[2]), (row[3] or "").split(":", 1)[0]
    wait = first
    if before in FAILED and last is not None and nxt is not None:
        wait = max(first, (nxt - last) * 2)
    return now + min(wait, RETRY_MAX)


def _record(store: Store, uid: str, now: datetime, nxt: datetime, outcome: str) -> None:
    with store.db:
        store.db.execute("UPDATE round_checks SET last_checked_at = ?, next_check_at = ?, last_outcome = ?"
                         " WHERE uid = ?", (_iso(now), _iso(nxt), outcome[:300], uid))


def _check(store: Store, h: Hackathon, row: Any, extractor: Extractor, now: datetime,
           transport: httpx.BaseTransport | None, resolver: Resolver | None) -> Check:
    """Read one listing's page and store what it backs. ``ExtractorUnavailable`` propagates."""
    try:
        found = _read(h, extractor, now, transport, resolver)
    except (ingest_policy.CantFetch, ExtractorError) as exc:
        outcome = "refused" if isinstance(exc, ingest_policy.PasteInstead) else "error"
        nxt = _backoff(row, outcome, now)
        _record(store, h.uid, now, nxt, f"{outcome}: {exc}")
        return Check(h.uid, outcome, len(h.rounds), message=str(exc), next_check_at=nxt)
    rounds = merge(h.rounds, found)
    changes: list[tuple[str, str, str | None, str | None]] = []
    if [r.model_dump(mode="json") for r in rounds] != [r.model_dump(mode="json") for r in h.rounds]:
        cached = store.get_enrichment(h.uid)
        patch = dict(cached.patch or {}) if cached is not None else {}
        patch["rounds"] = [r.model_dump(mode="json") for r in rounds]
        store.save_enrichment(h.uid, patch)  # what every later sync lays over the listing
        changes = store.upsert_many([h.model_copy(update={"rounds": rounds})]).date_changes
    outcome = "ok" if found else "no_rounds"
    nxt = now + CHECK_EVERY
    _record(store, h.uid, now, nxt, outcome)
    return Check(h.uid, outcome, len(rounds), changes, next_check_at=nxt)


# --- a run ---------------------------------------------------------------------------------------


def run(store: Store, now: datetime, extractor: Extractor, *, uids: list[str] | None = None,
        transport: httpx.BaseTransport | None = None, resolver: Resolver | None = None) -> Report:
    """Check what's due (the module docstring's rules), or with ``uids`` those
    listings now, due or not (each must pass ``checkable``). ``transport`` and
    ``resolver`` are for tests."""
    rep = Report()
    if not store.is_enabled(Source.HACK2SKILL):
        return rep
    with locks.held(store.db, LOCK, "rounds", LOCK_TTL) as lease:
        if lease is None:
            rep.busy = True
            return rep
        rows = _schedule(store, now)
        if uids is not None:
            todo = [(checkable(store, u), rows[u]) for u in uids]
        else:
            due = sorted((r for r in rows.values() if (_when(r[2]) or now) <= now),
                         key=lambda r: (r[1] is not None, r[2], r[0]))
            todo = []
            for r in due:
                h = store.get(r[0])
                if h is not None and not _finished(h, now):
                    todo.append((h, r))
            limit = limits.ROUND_CHECKS_PER_RUN
            rep.waiting = max(0, len(todo) - limit)
            todo = todo[:limit]
        for h, r in todo:
            try:
                rep.checks.append(_check(store, h, r, extractor, now, transport, resolver))
            except ExtractorUnavailable as exc:
                rep.paused, rep.message = exc.reason, str(exc)
                rep.waiting += len(todo) - len(rep.checks)
                break
    for c in rep.checks:
        log.info("round check %s: %s (%d rounds)", c.uid, c.outcome, c.rounds)
    return rep


def run_scheduled(store: Store, now: datetime) -> Report | None:
    """The scheduler's job: a run with the configured extractor; None (nothing
    done) when extraction isn't set up."""
    try:
        extractor = extract.get_extractor(store.db)
    except ExtractorUnavailable:
        return None
    return run(store, now, extractor)

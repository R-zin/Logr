"""Command-line interface.

Discovery: ``logr sync``, ``logr list``, ``logr show``, ``logr status`` (sync status),
``logr not-interested`` (hide a listing; ``--undo``). ``logr list`` filters on
kind, country, who it's open to and entry fee, sorts five ways, and with
``--mark-seen`` / ``--new`` tracks what's new since you last looked.
Tracking: ``logr track/untrack/mark/mine/note/repo/team/todo``; Phase 9.4:
``logr links``, ``logr outcome``, ``logr archive``, ``logr trash``, ``logr restore``,
and ``logr portfolio`` (9.5).
Hackathons added by hand: ``logr add``, ``logr edit``, ``logr remove``; Phase
10.1: ``logr add --from URL|-`` reads one from a page or text, ``logr drafts``.
Saved searches and preferences: ``logr search ...``, ``logr prefs ...``.
Reminders and calendar: ``logr notify``, ``logr daemon``, ``logr ics``, ``logr feed-url``.
"""

from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import logging
import os
import shlex
import signal
import sqlite3
import sys
import threading
from collections import ChainMap
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta, tzinfo
from functools import cached_property
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from logr import (
    accounts,
    alerts,
    apitokens,
    discovery,
    error_reporting,
    extract,
    ics,
    ingest,
    ingest_policy,
    limits,
    llmcli,
    llmconfig,
    locks,
    logging_config,
    mailingest,
    manual,
    migrations,
    notify,
    portfolio,
    recommend,
    retention,
    scopes,
    stats,
    tracking,
    userdata,
    workspaces,
)
from logr.dedupe import Listing, group
from logr.models import Hackathon, Kind, Links, Mode, Prize, Source, in_zone, owner_key, to_utc, utcnow
from logr.scheduler import Scheduler, default_rounds_fn, luma_scope, resolve_admins
from logr.scopes import Role, Scope
from logr.searches import (
    ALERTS,
    LOCAL_USER,
    OPEN_TO,
    PREF_KEYS,
    SECRET_PREF_KEYS,
    Filter,
    Preferences,
    SavedSearches,
    norm_country,
)
from logr.sources import CONNECTORS, DEFAULT_OFF
from logr.sources.luma import resolve_place
from logr.store import Store, enabled_sources
from logr.sync import SyncOptions, sync
from logr.tracking import TERMINAL, Status, Tracked, Tracker, next_action

DEFAULT_DB = Path(os.environ.get("LOGR_DB", Path.home() / ".local" / "share" / "logr" / "logr.db"))


class CliError(Exception):
    """Printed as ``error: <msg>`` on stderr; ``main`` returns ``code``."""

    def __init__(self, msg: str, code: int = 1) -> None:
        super().__init__(msg)
        self.code = code


def _tz(name: str | None) -> tzinfo | None:
    return ZoneInfo(name) if name else None  # None → system local time


def _fmt_dt(dt: datetime | None, tz: tzinfo | None, approx: bool = False) -> str:
    if dt is None:
        return "—"
    s = in_zone(dt, tz).strftime("%d %b %Y %H:%M")
    return f"~{s}" if approx else s


def _fmt_delta(dt: datetime, now: datetime) -> str:
    secs = int((dt - now).total_seconds())
    if secs < 0:
        return "passed"
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    return f"{d}d {h}h" if d else f"{h}h {rem // 60}m"


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 3] + "..."


def _sort_key(h: Hackathon, now: datetime) -> tuple[int, datetime, str]:
    """Soonest deadline first; ties by uid, so the order never depends on the
    order rows came out of the database (pages don't shuffle)."""
    nd = h.next_deadline(now)
    if nd:
        return (0, nd.at, h.uid)
    return (1, h.starts_at or h.ends_at or datetime.max.replace(tzinfo=now.tzinfo), h.uid)


def select(
    items: list[Hackathon],
    *,
    now: datetime,
    include_closed: bool = False,
    within_days: float | None = None,
    modes: list[Mode] | None = None,
    search: str | None = None,
    merge: bool = True,
    filter: Filter | None = None,
) -> list[Listing]:
    """Filter, merge cross-source duplicates, and sort by next deadline.

    The keyword criteria are layered over ``filter`` (they win where set).
    Merging happens before filtering so a hackathon is judged on its best record
    (e.g. Devfolio's exact dates rather than Luma's approximation)."""
    f = Filter(include_closed=include_closed, within_days=within_days, modes=modes or None, search=search or None)
    if filter is not None:
        f = filter.merged(f)
    listings = group(items) if merge else [Listing(h) for h in items]
    return select_listings(listings, now=now, filter=f)


def select_listings(listings: Iterable[Listing], *, now: datetime, filter: Filter) -> list[Listing]:
    """``select`` for listings already merged (or not): the ones ``filter``
    matches, soonest deadline first, as a new list. The API's listings cache
    (``logr.catalog``) keeps the merge, so only this runs per request."""
    out = [lst for lst in listings if filter.matches(lst.primary, now)]
    return sorted(out, key=lambda lst: _sort_key(lst.primary, now))


def _src_label(lst: Listing) -> str:
    if len(lst.sources) <= 2:
        return "+".join(s.value for s in lst.sources)
    return f"{lst.sources[0]}+{len(lst.sources) - 1}"


# --- context ----------------------------------------------------------------


class Ctx:
    """What every command gets: the store plus the Phase 3 stores on the same
    SQLite connection (built on first use, once per invocation) and the
    resolved display timezone."""

    def __init__(self, args: argparse.Namespace, store: Store) -> None:
        self.args = args
        self.store = store

    @cached_property
    def _best_by_uid(self) -> dict[str, Hackathon]:
        """uid → best record of its cross-source group (the merged primary)."""
        out: dict[str, Hackathon] = {}
        for lst in group(self.store.all(include_delisted=True)):
            for h in lst.all:
                out[h.uid] = lst.primary
        return out

    def best(self, uid: str) -> Hackathon | None:
        """The record to take deadlines from for ``uid``: if you tracked the Luma
        copy of a hackathon also on Devfolio, Devfolio's exact dates win."""
        return self._best_by_uid.get(uid) or self.listing(uid)

    def listing(self, uid: str) -> Hackathon | None:
        """A listing by uid as the local user may see it: never one someone
        else added by hand (``Store.get_for``)."""
        return self.store.get_for(uid, LOCAL_USER)

    @cached_property
    def scope(self) -> Scope:
        """Your own board, or with ``--ws NAME`` that workspace's (Phase 9.2),
        with the role the command needs (``ws_need``: editor unless it only reads)."""
        name = getattr(self.args, "ws", None)
        if name is None:
            return Scope.user(LOCAL_USER)
        return _ws_scope(self.store.db, name, getattr(self.args, "ws_need", Role.EDITOR))

    @property
    def ws_flag(self) -> str:
        """`` --ws NAME`` to repeat in a hint, or nothing."""
        name = getattr(self.args, "ws", None)
        return f" --ws {shlex.quote(name)}" if name else ""

    @cached_property
    def tracker(self) -> Tracker:
        return Tracker(self.store.db, self.scope, actor_id=LOCAL_USER)

    @cached_property
    def searches(self) -> SavedSearches:
        return SavedSearches(self.store.db)

    @cached_property
    def prefs(self) -> Preferences:
        return Preferences(self.store.db)

    @cached_property
    def tz_name(self) -> str | None:
        """``--tz`` > ``$LOGR_TZ`` > pref ``tz`` > None (system local)."""
        return self.args.tz or os.environ.get("LOGR_TZ") or self.prefs.get("tz") or None

    @cached_property
    def tz(self) -> tzinfo | None:
        try:
            return _tz(self.tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            raise CliError(f"unknown timezone {self.tz_name!r}", 2) from None

    @property
    def tz_label(self) -> str:
        return self.tz_name or "local time"

    def tracked_map(self) -> dict[str, Tracked]:
        return {t.uid: t for t in self.tracker.all(include_archived=True)}  # archived is still tracked

    def require_tracked(self, uid: str) -> Tracked:
        t = self.tracker.get(uid)
        if t is None:
            raise CliError(f"not tracking {uid}; start with `logr track {uid}{self.ws_flag}`")
        return t


def _parse_due(text: str, tz: tzinfo | None, flag: str = "--due") -> datetime:
    """``YYYY-MM-DD`` (23:59 that day) or ``YYYY-MM-DD HH:MM``, in ``tz``
    (None = system local), returned as UTC."""
    text = text.strip()
    for fmt, end_of_day in (("%Y-%m-%d", True), ("%Y-%m-%d %H:%M", False), ("%Y-%m-%dT%H:%M", False)):
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if end_of_day:
            dt = dt.replace(hour=23, minute=59)
        try:
            local = dt.replace(tzinfo=tz) if tz is not None else dt.astimezone()
            return to_utc(local, f"{flag} {text!r}")
        except (OverflowError, ValueError):  # dt.astimezone() can overflow near year 1 too
            raise CliError(f"{flag} {text!r} is out of range", 2) from None
    raise CliError(f"bad {flag} {text!r}; use YYYY-MM-DD or 'YYYY-MM-DD HH:MM'", 2)


def _norm_name(name: str) -> str:
    return name.strip().lower()


# --- discovery ----------------------------------------------------------------


def _only_enabled(sources: list[Source] | None, ctx: Ctx, verb: str) -> list[Source]:
    """The sources a command may contact: those asked for (default: all), minus
    the ones LOGR_SOURCES turns off. Naming only disabled ones is an error."""
    wanted = sources or list(CONNECTORS)
    off = [s.value for s in wanted if not ctx.store.is_enabled(s)]
    left = [s for s in wanted if ctx.store.is_enabled(s)]
    if off and sources:
        msg = f"{', '.join(off)} {'is' if len(off) == 1 else 'are'} turned off (LOGR_SOURCES)"
        if any(Source(s) in DEFAULT_OFF for s in off):  # nobody turned these off: they start off
            msg += ("; sources awaiting their owners' permission stay off until LOGR_SOURCES names them "
                    "(see docs/SOURCES.md)")
        if not left:
            raise CliError(f"{msg}; not {verb}", 2)
        print(f"note: {msg}; skipped", file=sys.stderr)
    if not left:
        raise CliError(f"every source is turned off (LOGR_SOURCES); nothing {verb}", 2)
    return left


def cmd_sync(args: argparse.Namespace, ctx: Ctx) -> int:
    sources = _only_enabled([Source(s) for s in args.source] if args.source else None, ctx, "synced")
    places = list(args.luma_near or [])
    try:
        for p in places:
            resolve_place(p)
    except ValueError as exc:
        raise CliError(str(exc), 2) from None
    if not places:  # the same scope as every other sync (see scheduler.luma_scope)
        places = luma_scope(ctx.store.db)
    opts = SyncOptions(
        enrich=not args.no_enrich,
        enrich_ttl=timedelta(hours=args.enrich_ttl),
        enrich_limit=args.enrich_limit,
        connector_opts={Source.LUMA: {"places": places}},
    )
    with locks.held(ctx.store.db, locks.SYNC, "cli", locks.SYNC_TTL) as lease:
        if lease is None:
            current = locks.holder(ctx.store.db, locks.SYNC)
            raise CliError(locks.busy_message(current) if current else "a sync is already running", 1)
        reports = sync(ctx.store, sources, options=opts)
    failed = 0
    for r in reports:
        if r.error:
            failed += 1
            print(f"  ✗ {r.source:<11} {r.error}")
            continue
        res = r.result
        assert res is not None  # set whenever there's no error
        extra = ""
        if r.enriched or r.enrich_errors:
            extra += f" · {r.enriched} detail pages" + (f" ({r.enrich_errors} failed)" if r.enrich_errors else "")
        if r.delisted:
            extra += f" · {r.delisted} delisted"
        if r.skipped:
            extra += f" · {r.skipped} unreadable (skipped)"
        print(f"  ✓ {r.source:<11} {r.fetched:>4} fetched · {res.created} new · {res.updated} updated{extra}")
        for uid, f, old, new in res.date_changes:
            print(f"      ↳ {uid}: {f} {old or '—'} → {new or '—'}")
    return 1 if failed == len(reports) else 0


def _filter_from_args(args: argparse.Namespace) -> Filter:
    try:
        country = norm_country(args.country) if args.country else None
    except ValueError as exc:
        raise CliError(str(exc), 2) from None
    return Filter(
        sources=[Source(s) for s in args.source] if args.source else None,
        modes=[Mode(m) for m in args.mode] if args.mode else None,
        within_days=args.within,
        search=args.search or None,
        include_closed=args.all,
        themes=list(args.theme) if args.theme else None,
        region=args.region or None,
        min_prize_usd=args.min_prize,
        team_size=args.team_size,
        free=args.free,
        kinds=[Kind(k) for k in args.kind] if args.kind else None,
        country=country,
        open_to=args.open_to,
        include_invite_only=args.include_invite_only,
    )


def _base_filter(args: argparse.Namespace, ctx: Ctx) -> tuple[str | None, Filter | None]:
    """The saved search ``list`` starts from: ``--saved``, else the
    ``default_search`` pref unless ``--no-prefs``."""
    name = args.saved
    if name is None and not args.no_prefs:
        name = ctx.prefs.get("default_search")
    if name is None:
        return None, None
    name = _norm_name(name)
    f = ctx.searches.get(name)
    if f is None:
        hint = " (set by pref default_search; `logr prefs unset default_search`)" if args.saved is None else ""
        raise CliError(f"no saved search {name!r}{hint}", 2)
    return name, f


def _taste(ctx: Ctx, own: list[tuple[Hackathon, str]], prefs: dict[str, str]) -> recommend.Taste:
    """Phase 10.4: the local user's taste (``recommend.taste_of``)."""
    records = {h.uid: h for h in ctx.store.all(include_delisted=True)} | {h.uid: h for h, _ in own}
    return recommend.taste_of(ctx.tracked_map().values(), records.get,
                              discovery.NotInterested(ctx.store.db).uids(), prefs)


def cmd_list(args: argparse.Namespace, ctx: Ctx) -> int:
    now = utcnow()
    saved_name, base = _base_filter(args, ctx)
    f = _filter_from_args(args)
    if base is not None:
        f = base.merged(f)
    rows = select(ctx.store.all(f.sources, include_delisted=f.include_closed), now=now,
                  merge=not args.no_merge, filter=f)
    # Phase 8.4: plus the ones you added by hand, each by itself
    own = ctx.store.owned_with_first_seen(owner_key(LOCAL_USER))
    rows += select_listings([Listing(h) for h, _ in own], now=now, filter=f)
    rows.sort(key=lambda lst: _sort_key(lst.primary, now))
    # Phase 8.2-8.3: hidden listings, the order, new since the last visit, the profile
    prefs = ctx.prefs.all()
    if not args.include_hidden:
        rows = discovery.without_hidden(rows, discovery.NotInterested(ctx.store.db).uids())
    first_seen = ChainMap({h.uid: seen for h, seen in own}, ctx.store.first_seen())  # your own count too
    reasons: dict[str, list[str]] = {}
    sort_note = None
    if args.sort in ("for-you", "for_you"):  # Phase 10.4
        ranked = recommend.rank(rows, _taste(ctx, own, prefs), now)
        rows, reasons, sort_note = ranked.rows, ranked.reasons, ranked.note
    else:
        rows = discovery.sort_listings(rows, args.sort, now, first_seen)
    since = discovery.last_visit(prefs)
    new = {id(lst) for lst in rows if discovery.is_new(lst, first_seen, since)}
    if args.new:
        rows = [lst for lst in rows if id(lst) in new]
    profile = discovery.Profile.from_prefs(prefs)

    def warnings_of(lst: Listing) -> list[str]:
        return discovery.eligibility_warnings(lst.primary.eligibility, profile)

    if args.limit:
        rows = rows[: args.limit]
    tracked = ctx.tracked_map()

    def tracked_of(lst: Listing) -> Tracked | None:
        return next((tracked[h.uid] for h in lst.all if h.uid in tracked), None)

    if args.mark_seen:  # after reading the last visit above, so this listing still shows what was new
        discovery.mark_seen(ctx.prefs, now)

    if args.format == "json":
        out = []
        for lst in rows:
            h = lst.primary
            nd = h.next_deadline(now)
            t = tracked_of(lst)
            out.append(h.model_dump(mode="json") | {
                "uid": h.uid,
                "next_deadline": nd._asdict() | {"at": nd.at.isoformat()} if nd else None,
                "also_listed": [{"uid": o.uid, "url": o.url} for o in lst.others],
                "tracked_status": t.status.value if t else None,
                "eligibility_warnings": warnings_of(lst),
                "new": id(lst) in new,
                "reasons": reasons.get(h.uid, []),
            })
        json.dump(out, sys.stdout, indent=2)
        print()
        return 0
    if args.format == "csv":
        w = csv.writer(sys.stdout)
        w.writerow(["uid", "title", "sources", "mode", "location", "next_deadline_type", "next_deadline",
                    "next_deadline_approx", "registration_closes_at", "submission_deadline", "starts_at",
                    "ends_at", "url", "also_listed_urls", "tracked_status"])
        for lst in rows:
            h = lst.primary
            nd = h.next_deadline(now)
            t = tracked_of(lst)
            w.writerow([h.uid, h.title, "+".join(lst.sources), h.mode, h.location or "",
                        nd.label if nd else "", nd.at.isoformat() if nd else "", nd.approximate if nd else "",
                        *[(getattr(h, f).isoformat() if getattr(h, f) else "")
                          for f in ("registration_closes_at", "submission_deadline", "starts_at", "ends_at")],
                        h.url, " ".join(o.url for o in lst.others), t.status.value if t else ""])
        return 0

    tz = ctx.tz
    if sort_note:
        print(sort_note)
    using = f"Saved search '{saved_name}': {base.describe()}." if saved_name and base is not None else ""
    if not rows:
        print("No hackathons match. Run `logr sync` first, or widen the filters.")
        if using:
            print(using + (" Use --no-prefs to ignore it." if args.saved is None else ""))
        if args.mark_seen:
            print("Marked as seen: listings added from now on will show as new.")
        return 0
    print(f"{'NEXT DEADLINE':<22} {'IN':>8}  {'SOURCE':<16} {'MODE':<7} TITLE")
    for lst in rows:
        h = lst.primary
        nd = h.next_deadline(now)
        when, left = (_fmt_dt(nd.at, tz, nd.approximate), _fmt_delta(nd.at, now)) if nd else ("—", "")
        marks = [m for m, on in (("★", tracked_of(lst)), ("•", id(lst) in new), ("!", warnings_of(lst))) if on]
        title = "".join(f"{m} " for m in marks) + h.title
        print(f"{when:<22} {left:>8}  {_src_label(lst):<16} {h.mode:<7} {_clip(title, 60)}")
        if reasons.get(h.uid):
            print(f"{'':<50}for you: {' · '.join(reasons[h.uid])}")
        if args.verbose:
            kind = nd.label if nd else "no deadline published"
            print(f"{'':<50}{kind} · {h.uid} · {h.url}")
            for o in lst.others:
                print(f"{'':<50}also on {o.source}: {o.url}")
            if warnings_of(lst):
                print(f"{'':<50}may not be eligible: {' · '.join(warnings_of(lst))}")
    merged = sum(len(lst.others) for lst in rows)
    note = f" ({merged} duplicate listing(s) merged)" if merged else ""
    star = " '★' = tracked." if any(tracked_of(lst) for lst in rows) else ""
    if any(id(lst) in new for lst in rows) and since is not None:
        star += f" '•' = new since you last looked ({_fmt_dt(since, tz)})."
    if any(warnings_of(lst) for lst in rows):
        star += " '!' = may not be eligible (-v says why)."
    print(f"\n{len(rows)} hackathon(s){note}. '~' = approximate.{star} Times in {ctx.tz_label}.")
    if using:
        print(using + (" Use --no-prefs to ignore it." if args.saved is None else ""))
    if args.mark_seen:
        print("Marked as seen: listings added from now on will show as new.")
    return 0


def _print_tracking(t: Tracked, h: Hackathon | None, ctx: Ctx) -> None:
    tz, now = ctx.tz, utcnow()
    print("  Tracking:")
    print(f"    {'Status':<18} {t.status}  (tracking since {_fmt_dt(t.added_at, tz)})")
    if t.archived_at:  # Phase 9.4
        print(f"    {'Archived':<18} {_fmt_dt(t.archived_at, tz)}  (`logr archive --undo {t.uid}` brings it back)")
    na = None if t.archived_at else next_action(ctx.best(t.uid) if h is not None else None, t, now)
    if na:
        print(f"    {'Next action':<18} {na.label}, {_fmt_dt(na.at, tz, na.approximate)} (in {_fmt_delta(na.at, now)})")
    if t.team:
        print(f"    {'Team':<18} {', '.join(t.team)}")
    if t.repo_url:
        print(f"    {'Repo':<18} {t.repo_url}")
    for label, value in (("Demo", t.demo_url), ("Deck", t.deck_url), ("Submission", t.submission_url),
                         ("Placement", t.placement), ("Prize won", t.prize_won), ("Payout", t.payout_status),
                         ("Results", t.results_at and _fmt_dt(t.results_at, tz))):
        if value:
            print(f"    {label:<18} {value}")
    if t.checklist:
        print("    Checklist:")
        for it in t.checklist:
            due = f"  (due {_fmt_dt(it.due_at, tz)})" if it.due_at else ""
            print(f"      #{it.id:<4} [{'x' if it.done else ' '}] {it.text}{due}")
    if t.note_entries:
        print("    Notes:")
        for n in t.note_entries:  # each note once, with its id (`logr note UID --edit ID`), its lines indented
            edited = " (edited)" if n.edited_at else ""
            first, *rest = n.text.splitlines() or [""]
            print(f"      #{n.id:<4} {_fmt_dt(n.created_at, tz)}{edited}  {first}")
            for line in rest:
                print(f"            {line}")
    hist = ctx.tracker.history(t.uid)
    if hist:
        print("    Status history:")
        for c in hist:
            note = f"  ({c.note})" if c.note else ""
            print(f"      {_fmt_dt(c.changed_at, tz)}  {c.old or '—'} → {c.new}{note}")


def _prize_line(p: Prize) -> str:
    what = f"#{p.rank}" if p.rank else (p.title or "prize")
    parts = ([f"{p.amount:,.0f} {p.currency or ''}".strip()] if p.amount is not None else []) + [
        x for x in (p.non_cash,) if x]
    return f"{what}: {', '.join(parts)}" if parts else what


def _v3_facts(h: Hackathon) -> list[tuple[str, str | None]]:
    """Model v3 facts for ``logr show`` (Phase 8.1-8.3), each once; one the source
    doesn't give is left out. Fees read as everywhere else (``discovery.describe_fee``)."""
    e, links = h.eligibility, h.links or Links()
    open_to: list[str] = []
    if e:
        open_to += [w for w, on in (("invite only", e.invite_only), ("students only", e.students_only)) if on]
        open_to += [lv.value.replace("_", " ") for lv in e.levels]
        if e.min_age or e.max_age:
            open_to.append(f"ages {e.min_age or '?'}–{e.max_age or '?'}")
        open_to += e.countries
    prizes = [_prize_line(p) for p in h.prizes[:5]] + ([f"{len(h.prizes) - 5} more"] if len(h.prizes) > 5 else [])
    return [
        ("Kind", h.kind.value.replace("_", " ") if h.kind else None),
        ("Entry fee", discovery.describe_fee(h.entry_fee)),
        ("Open to", ", ".join(open_to) or None),
        ("Eligibility", e.raw_text if e else None),
        ("Organizer's zone", h.event_tz),
        ("Prizes", "; ".join(prizes) or None),
        ("Applications", "reviewed by the organizer" if h.application_required else None),
        ("Submit at", links.submission), ("Gallery", links.gallery), ("Participants page", links.participants),
        ("Winners", "announced" if h.winners_announced else None),
    ]


def cmd_show(args: argparse.Namespace, ctx: Ctx) -> int:
    store = ctx.store
    h = ctx.listing(args.uid)
    t = ctx.tracker.get(args.uid)
    if h and t is None and not store.is_enabled(h.source):
        print(f"{args.uid}: {h.source} is turned off (LOGR_SOURCES), so its listings aren't shown",
              file=sys.stderr)
        return 1
    if not h:
        if t is None:
            print(f"Not found: {args.uid}", file=sys.stderr)
            return 1
        print(f"{args.uid}  [listing no longer in the database]")
        _print_tracking(t, None, ctx)
        return 0
    tz = ctx.tz
    meta = store.meta(h.uid)
    print(("★ " if t else "") + h.title + ("  [delisted]" if meta and meta.delisted_at else ""))
    print(f"  {h.url}")

    def d(f: str) -> str:
        return _fmt_dt(getattr(h, f), tz, h.is_approx(f))

    for label, val in [
        ("Source", h.source), ("Organizer", h.organizer), ("Mode", h.mode), ("Location", h.location),
        ("Themes", ", ".join(h.themes) or None), ("Prize", h.prize), ("Participants", h.participants),
        ("Team size", f"{h.team_size_min or '?'}–{h.team_size_max or '?'}" if h.team_size_max else None),
        ("Registration opens", d("registration_opens_at")),
        ("Registration closes", d("registration_closes_at")),
        ("Submission due", d("submission_deadline")),
        ("Starts", d("starts_at")), ("Ends", d("ends_at")),
        *_v3_facts(h),
    ]:
        if val not in (None, "—"):
            print(f"  {label:<20} {val}")
    # Phase 8.2-8.3: who may take part, checked against your profile
    warnings = discovery.eligibility_warnings(h.eligibility, discovery.Profile.from_prefs(ctx.prefs.all()))
    if warnings:
        print(f"  {'May not be eligible':<20} {' · '.join(warnings)}")
    nd = h.next_deadline()
    if nd:
        when = _fmt_dt(nd.at, tz, nd.approximate)
        theirs = ""  # the organizer's own clock, when it reads differently from yours
        if h.event_tz and _fmt_dt(nd.at, ZoneInfo(h.event_tz)) != _fmt_dt(nd.at, tz):
            theirs = f"; {_fmt_dt(nd.at, ZoneInfo(h.event_tz), nd.approximate)} organizer's time"
        print(f"  {'Next deadline':<20} {nd.label}, {when} (in {_fmt_delta(nd.at, utcnow())}){theirs}")
    if h.rounds:
        print("  Timeline:")
        for r in h.rounds:
            print(f"    {r.name:<28.28} {r.kind:<12} {_fmt_dt(r.starts_at, tz):>17} → {_fmt_dt(r.ends_at, tz)}")
    twins = next((lst for lst in group(store.all()) if h.uid in {x.uid for x in lst.all}), None)
    if twins and len(twins.all) > 1:
        print("  Also listed on:")
        for o in twins.all:
            if o.uid != h.uid:
                print(f"    {o.source:<11} {o.url}  ({o.uid})")
    hist = store.history(h.uid)
    if hist:
        print("  Changes (dates, prize, mode, location, team size):")
        for r in hist:
            print(f"    {r['changed_at'][:16]}  {r['field']}: {r['old_value'] or '—'} → {r['new_value'] or '—'}")
    if t:
        _print_tracking(t, h, ctx)
    return 0


DEFAULT_WEB_DIR = Path(__file__).resolve().parents[2] / "web" / "out"


def cmd_serve(args: argparse.Namespace, ctx: Ctx) -> int:
    try:
        from logr.api import run  # needs the [web] extra
        from logr.api.site import SiteConfig
    except ImportError as exc:
        raise CliError(f"the web server needs extra packages: pip install -e '.[web]' ({exc.name} missing)") from None
    try:
        SiteConfig.from_env()  # operator details printed on the privacy and contact pages
    except ValueError as exc:
        raise CliError(f"bad site settings: {exc}", 2) from None
    _check_log_format()
    auth_mode = (os.environ.get("LOGR_AUTH") or "local").strip().lower()
    if auth_mode == "local" and not _is_loopback(args.host) and not args.allow_remote:
        raise CliError(f"refusing to serve local mode on {args.host}: local mode has no sign-in, so anyone who "
                       "can reach this port can read and change your data. Use LOGR_AUTH=oauth for a shared "
                       "server, or pass --allow-remote if the network is yours alone.", 2)
    _setup_logging()
    static = args.static or (DEFAULT_WEB_DIR if DEFAULT_WEB_DIR.is_dir() else None)
    if static is None:
        _say("no built dashboard found (web/out); serving the API only. "
             "Build it with: cd web && npm install && npm run build", logging.WARNING, text_prefix="note: ")
    ctx.store.close()  # the server opens its own connection per request
    error_reporting.init("web")
    sched = _make_scheduler(args) if args.schedule else None
    if sched is not None:
        sched.start()
    try:
        run(args.db, host=args.host, port=args.port, static_dir=static)
    finally:
        if sched is not None:
            sched.stop(timeout=10)
    return 0


# --- scheduler, notifications, calendar ---------------------------------------


def _is_loopback(host: str) -> bool:
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _check_log_format() -> None:
    """Settings a long-running command reads later: refuse a bad one at start."""
    try:
        logging_config.log_format()
        scopes.workspaces_enabled()  # LOGR_WORKSPACES
        limits.workspaces_per_user()  # LOGR_WORKSPACES_PER_USER (Phase 9.2)
        limits.workspace_members()  # LOGR_WORKSPACE_MEMBERS
        llmconfig.load()  # LOGR_LLM_* (Phase 10): the message never holds the API key
        mailingest.MailConfig.from_env()  # LOGR_INGEST_* (Phase 10.2): never shows the IMAP password
    except ValueError as exc:
        raise CliError(str(exc), 2) from None


def _setup_logging() -> None:
    """Log ``logr.*`` to stderr at ``$LOGR_LOG_LEVEL`` (default INFO), as text
    or JSON lines (``$LOGR_LOG_FORMAT``), for the long-running commands (serve, daemon)."""
    logging_config.setup()


def _say(msg: str, level: int = logging.INFO, text_prefix: str = "") -> None:
    """A status line from serve or daemon: plain text on stderr, or a log
    record when logging JSON, so that every line is one JSON object."""
    if logging_config.log_format() == "json":
        logging.getLogger("logr.cli").log(level, msg)
    else:
        print(text_prefix + msg, file=sys.stderr)


def _notifier_config() -> notify.NotifierConfig:
    try:
        return notify.NotifierConfig.from_env()
    except ValueError as exc:
        raise CliError(f"bad notification settings: {exc}", 2) from None


def _admins() -> list[str]:
    try:
        return resolve_admins()
    except ValueError as exc:
        raise CliError(f"bad auth settings: {exc}", 2) from None


def _make_scheduler(args: argparse.Namespace) -> Scheduler:
    _notifier_config()  # fail fast on a bad LOGR_SMTP_PORT etc.
    _admins()
    return Scheduler(args.db, sync_every=timedelta(hours=args.sync_every),
                     notify_every=timedelta(minutes=args.notify_every),
                     rounds_fn=default_rounds_fn(args.db))  # Phase 10.3: does nothing until LOGR_LLM_* is set


def _wait_for_shutdown() -> None:
    """Block until SIGINT/SIGTERM (or Ctrl-C)."""
    done = threading.Event()
    old: dict[signal.Signals, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            old[sig] = signal.signal(sig, lambda *_: done.set())
    try:
        while not done.wait(1.0):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)


def cmd_daemon(args: argparse.Namespace, ctx: Ctx) -> int:
    _check_log_format()
    ctx.store.close()  # each job opens its own Store
    sched = _make_scheduler(args)
    _setup_logging()
    error_reporting.init("scheduler")
    sched.start()
    _say(f"logr daemon: syncing every {args.sync_every:g}h, notifying every {args.notify_every:g}min "
         f"(db {args.db}). Ctrl-C to stop.")
    try:
        _wait_for_shutdown()
    finally:
        _say("logr daemon: shutting down...")
        if not sched.stop(timeout=30):
            _say("logr daemon: a job is still running; exiting anyway", logging.WARNING)
    return 0


def cmd_notify(args: argparse.Namespace, ctx: Ctx) -> int:
    config = _notifier_config()
    if args.test:
        if args.dry_run:
            raise CliError("--test and --dry-run can't be combined", 2)
        results = notify.send_test(ctx.prefs.all(), config)
        if not results:
            raise CliError("no notification channels configured; set one with "
                           "`logr prefs set notify_email you@example.com` (or notify_telegram_chat, "
                           "notify_discord_webhook)")
        failed = 0
        for channel, res in results.items():
            if res == "ok":
                print(f"  ✓ {channel:<9} sent")
            else:
                failed += 1
                print(f"  ✗ {channel:<9} {res}")
        return 1 if failed else 0

    rep = notify.run_pass(ctx.store, utcnow(), config, admins=_admins(), dry_run=args.dry_run)
    if args.dry_run:
        print(f"Dry run: {len(rep.would_send)} message(s) would be sent to {rep.users} user(s).")
        for user, channel, msg in rep.would_send:
            print(f"  {user:<20} {channel:<9} {msg.subject}")
    elif rep.busy:
        print("Another notification pass is running; it will send anything due.")
    else:
        print(f"Notification pass: {rep.users} user(s), {rep.sent} sent, {len(rep.failed)} failed.")
    for f in rep.failed:
        print(f"  ✗ {f}")
    for s in rep.skipped_unconfigured:
        print(f"  - skipped: {s}")
    for b in rep.bounced:
        print(f"  ✗ email to {b} bounced, stopped until the address is confirmed again")
    for u in rep.capped:
        print(f"  - {u}: reached {notify.DAILY_CAP} messages in 24 hours; the rest waits")
    return 1 if rep.failed else 0


def cmd_ics(args: argparse.Namespace, ctx: Ctx) -> int:
    events = ics.tracked_events(ctx.store, LOCAL_USER, utcnow())
    text = ics.build_calendar(events)
    if args.output:
        try:
            args.output.write_bytes(text.encode("utf-8"))
        except OSError as exc:
            raise CliError(f"can't write {args.output}: {exc.strerror or exc}") from None
        print(f"Wrote {len(events)} event(s) to {args.output}")
    else:
        sys.stdout.write(text)
        sys.stdout.flush()
    return 0


def cmd_backup(args: argparse.Namespace, ctx: Ctx) -> int:
    dest = args.dest or userdata.default_backup_path(Path(args.db))
    try:
        path = userdata.backup(ctx.store.db, dest)
    except FileExistsError:
        raise CliError(f"{dest} already exists; choose another file", 2) from None
    except (OSError, sqlite3.Error) as exc:
        raise CliError(f"backup failed: {exc}") from None
    size = path.stat().st_size
    print(f"Backed up to {path} ({size / 1024:.0f} KB, schema v{migrations.version(ctx.store.db)}, integrity ok).")
    print(f"To restore: stop Logr, then copy it over {args.db}.")
    return 0


def cmd_export(args: argparse.Namespace, ctx: Ctx) -> int:
    data = userdata.export_user(ctx.store.db, args.user)
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    counts = ", ".join(f"{len(rows)} {t}" for t, rows in data["tables"].items() if rows) or "no data"
    if args.output:
        try:
            args.output.write_text(text, encoding="utf-8")
        except OSError as exc:
            raise CliError(f"can't write {args.output}: {exc.strerror or exc}") from None
        print(f"Exported {args.user} ({counts}) to {args.output}")
    else:
        sys.stdout.write(text)
        sys.stdout.flush()
    return 0


def cmd_import(args: argparse.Namespace, ctx: Ctx) -> int:
    try:
        data = json.loads(args.file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError(f"can't read {args.file}: {exc.strerror or exc}", 2) from None
    except ValueError as exc:
        raise CliError(f"{args.file} isn't JSON: {exc}", 2) from None
    try:
        counts = userdata.import_user(ctx.store.db, data, args.user, replace=args.replace)
    except userdata.BadExport as exc:
        raise CliError(str(exc), 2) from None
    summary = ", ".join(f"{n} {t}" for t, n in counts.items() if n) or "nothing"
    print(f"Imported into {args.user}: {summary}.")
    return 0


def check_sources(sources: list[Source], http: Any = None) -> list[dict[str, Any]]:
    """One page from each source, parsed, nothing stored: does each still work
    and still yield the fields Logr needs? (Run weekly by CI against the live
    sites; see .github/workflows/live-sources.yml.)"""
    from logr.http import Http
    from logr.sync import coverage

    own = http is None
    http = http or Http()
    out = []
    try:
        for src in sources:
            row: dict[str, Any] = {"source": src.value, "listings": 0, "coverage": None, "error": None}
            try:
                items = list(CONNECTORS[src](http, max_pages=1).fetch())
                row["listings"], row["coverage"] = len(items), coverage(items)
                if not items:
                    row["error"] = "no listings parsed (endpoint or page layout changed?)"
            except Exception as exc:  # noqa: BLE001 — report every source
                row["error"] = f"{type(exc).__name__}: {exc}"[:300]
            out.append(row)
    finally:
        if own:
            http.close()
    return out


def cmd_check_sources(args: argparse.Namespace, ctx: Ctx) -> int:
    sources = _only_enabled([Source(s) for s in args.source] if args.source else None, ctx, "checked")
    rows = check_sources(sources)

    def pct(row: dict[str, Any], f: str) -> str:
        return f"{row['coverage'][f]:.0%}" if row["coverage"] else "—"

    if args.format == "markdown":
        print("| Source | Listings | Deadline | Location | Prize | Result |\n|---|---:|---:|---:|---:|---|")
        for r in rows:
            result = f"❌ {r['error']}" if r["error"] else "✅"
            print(f"| {r['source']} | {r['listings']} | {pct(r, 'deadline')} | {pct(r, 'location')} "
                  f"| {pct(r, 'prize')} | {result.replace('|', '/')} |")
    else:
        for r in rows:
            mark = "✗" if r["error"] else "✓"
            detail = r["error"] or (f"deadline {pct(r, 'deadline')}, location {pct(r, 'location')}, "
                                    f"prize {pct(r, 'prize')}")
            print(f"  {mark} {r['source']:<11} {r['listings']:>4} listings · {detail}")
    return 1 if any(r["error"] for r in rows) else 0


# --- accounts (oauth mode): invites and users ----------------------------------


def _day(d: datetime | None) -> str:
    return d.strftime("%Y-%m-%d %H:%M") if d else "—"


def cmd_invite_create(args: argparse.Namespace, ctx: Ctx) -> int:
    try:
        invite, code = accounts.create_invite(ctx.store.db, "cli", note=args.note, days=args.days)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    base = (os.environ.get("LOGR_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    print(f"Invite #{invite.id}, single use, valid until {_day(invite.expires_at)} UTC:")
    print(f"  {base}/?invite={code}")
    print("The code is shown only now.", file=sys.stderr)
    return 0


def cmd_invite_ls(args: argparse.Namespace, ctx: Ctx) -> int:
    rows = accounts.invites(ctx.store.db)
    if not rows:
        print("No invites. Create one with `logr invite create`.")
        return 0
    now = accounts.utcnow()
    for i in rows:
        who = f"used by {i.used_by} {_day(i.used_at)}" if i.used_by else f"expires {_day(i.expires_at)}"
        note = f"  {i.note}" if i.note else ""
        print(f"  #{i.id:<4} {i.status(now):<8} {who}  (by {i.created_by}){note}")
    return 0


def cmd_invite_rm(args: argparse.Namespace, ctx: Ctx) -> int:
    if not accounts.delete_invite(ctx.store.db, args.id):
        print(f"error: no invite #{args.id}", file=sys.stderr)
        return 1
    print(f"Deleted invite #{args.id}.")
    return 0


def cmd_users_ls(args: argparse.Namespace, ctx: Ctx) -> int:
    rows = accounts.list_users(ctx.store.db)
    if not rows:
        print("No accounts yet (local mode has none; in oauth mode they appear at first sign-in).")
        return 0
    width = max(len(u.id) for u in rows)
    for u in rows:
        state = f"disabled {_day(u.disabled_at)}" if u.disabled_at else f"last sign-in {_day(u.last_login_at)}"
        print(f"  {u.id:<{width}}  @{u.login:<16} {u.tracked:>3} tracked  {u.sessions:>2} sessions  {state}")
    return 0


def cmd_users_disable(args: argparse.Namespace, ctx: Ctx) -> int:
    if not accounts.set_disabled(ctx.store.db, args.user_id, args.disable):
        print(f"error: no user {args.user_id}", file=sys.stderr)
        return 1
    print(f"Disabled {args.user_id} and ended all their sessions." if args.disable else f"Enabled {args.user_id}.")
    return 0


# --- Phase 10.2 (c): personal access tokens and forwarded email ---------------------


def cmd_tokens_create(args: argparse.Namespace, ctx: Ctx) -> int:
    info, token = apitokens.create(ctx.store.db, args.user, args.name, days=args.days)
    until = f"until {_day(info.expires_at)} UTC" if info.expires_at else "until you revoke it"
    print(f"Access token #{info.id} \"{info.name}\" for {args.user}, {until}:")
    print(f"  {token}")
    print("The token is shown only now: paste it into the Logr extension's options (or your script).",
          file=sys.stderr)
    return 0


def cmd_tokens_ls(args: argparse.Namespace, ctx: Ctx) -> int:
    rows = apitokens.tokens_of(ctx.store.db, args.user)
    if not rows:
        print(f"No access tokens for {args.user}. Make one with `logr tokens create NAME`.")
        return 0
    now = accounts.utcnow()
    for t in rows:
        state = "expired" if t.expired(now) else (f"expires {_day(t.expires_at)}" if t.expires_at else "no expiry")
        print(f"  #{t.id:<4} {t.prefix}…  {t.name:<24.24} made {_day(t.created_at)}, "
              f"last used {_day(t.last_used_at)}, {state}")
    return 0


def cmd_tokens_revoke(args: argparse.Namespace, ctx: Ctx) -> int:
    if not apitokens.revoke(ctx.store.db, args.user, args.id):
        raise CliError(f"no access token #{args.id} for {args.user} (or it's revoked already)")
    print(f"Revoked access token #{args.id}: it stopped working.")
    return 0


def cmd_ingest_mail(args: argparse.Namespace, ctx: Ctx) -> int:
    """Read the forwarding mailbox once (the scheduler does it every few minutes)."""
    try:
        config = mailingest.MailConfig.from_env()
    except ValueError as exc:
        raise CliError(str(exc), 2) from None
    if config is None:
        raise CliError("forwarded email isn't set up: set LOGR_INGEST_DOMAIN and LOGR_INGEST_IMAP_HOST, "
                       "LOGR_INGEST_IMAP_USER and LOGR_INGEST_IMAP_PASSWORD (docs/DEPLOY.md)", 2)
    notifier = _notifier_config()
    try:
        extractor = extract.get_extractor(ctx.store.db)
    except extract.ExtractorUnavailable as exc:
        raise CliError(f"reading forwarded email needs the extractor (LOGR_LLM_*): {exc}", 2) from None
    try:
        rep = mailingest.poll(ctx.store.db, config, extractor, notifier)
    except (OSError, mailingest.imaplib.IMAP4.error) as exc:
        raise CliError(f"couldn't read the mailbox on {config.imap_host}: {str(exc)[:200]}") from None
    if rep.busy:
        print("Another poll is reading the mailbox; it reads what has arrived.")
        return 0
    print(f"Read {rep.seen} message(s): {rep.drafts} draft(s), {rep.duplicates} already read, "
          f"{rep.unknown_address} to no address that's on, {rep.wrong_sender} not from a confirmed address, "
          f"{rep.too_big} too big, {rep.unreadable} that couldn't be read (their users were told), "
          f"{rep.failed} failed (marked read and left in the mailbox).")
    return 1 if rep.failed else 0


def cmd_prune(args: argparse.Namespace, ctx: Ctx) -> int:
    p = retention.prune(ctx.store.db, utcnow(), dry_run=args.dry_run)
    verb = "Would remove" if args.dry_run else "Removed"
    print(f"{verb} {p.notify_sent} sent-notification records (> {retention.SENT_DAYS} days), "
          f"{p.enrichments} cached detail pages (delisted > {retention.ENRICH_DAYS} days), "
          f"{p.listings} listings delisted > {retention.LISTING_DAYS} days and untracked "
          f"(+{p.date_changes} date changes), {p.sessions} expired sessions, "
          f"{p.disabled_listings} listings from sources turned off (LOGR_SOURCES) that nobody tracks, "
          f"{p.trash} untracked hackathons in the trash > {retention.TRASH_DAYS} days, "
          f"{p.invite_emails} addresses of expired workspace invites, "
          f"{p.drafts} drafts (> {limits.INGEST_DRAFT_DAYS} days), "
          f"{p.ingest_messages} ids of forwarded emails (> {limits.INGEST_MESSAGE_DAYS} days), "
          f"{p.llm_cache} cached extractions (> {limits.LLM_CACHE_DAYS} days), "
          f"{p.llm_usage} extraction usage records (> {limits.LLM_USAGE_DAYS} days; "
          f"{p.llm_usage_forgotten} more no longer say whose, > {limits.LLM_USAGE_USER_DAYS} days), "
          f"{p.api_tokens} access tokens revoked or expired > {limits.API_TOKEN_GONE_DAYS} days ago, "
          f"{p.round_checks} round checks of listings that are gone.")
    return 0


# --- Phase 10.3: Hack2skill rounds --------------------------------------------------------------


def cmd_rounds_check(args: argparse.Namespace, ctx: Ctx) -> int:
    """Read the rounds of tracked Hack2skill events now: those due, or UID."""
    from logr import extract, rounds

    if args.uid is not None:
        try:
            rounds.checkable(ctx.store, args.uid)
        except ValueError as exc:
            raise CliError(str(exc), 2) from None
    try:
        extractor = extract.get_extractor(ctx.store.db)
    except extract.ExtractorUnavailable as exc:
        raise CliError(f"{exc} Rounds are read by the LLM extractor: set LOGR_LLM_PROVIDER, LOGR_LLM_MODEL and "
                       "the others in docs/DEPLOY.md.", 1) from None
    now = utcnow()
    rep = rounds.run(ctx.store, now, extractor, uids=[args.uid] if args.uid else None)
    if rep.busy:
        raise CliError("another round check is running; try again in a minute", 1)
    for c in rep.checks:
        mark = "✗" if c.outcome in rounds.FAILED else "✓"
        what = {"ok": f"{c.rounds} round(s)", "no_rounds": f"no rounds on the page ({c.rounds} kept)"}.get(
            c.outcome, f"{c.outcome}: {c.message}")
        when = f" · next {_fmt_dt(c.next_check_at, ctx.tz)}" if c.next_check_at else ""
        print(f"  {mark} {c.uid}  {what}{when}")
        for _, field, old, new in c.changes:
            print(f"      ↳ {field}: {old or '—'} → {new or '—'}")
    if not rep.checks and not rep.paused:
        print("Nothing to check: no tracked Hack2skill event is due.")
    if rep.waiting:
        print(f"{rep.waiting} more due: the next run reads them (at most {limits.ROUND_CHECKS_PER_RUN} pages a run).")
    if rep.paused:
        print(f"Stopped: {rep.message}", file=sys.stderr)
        return 1
    return 1 if rep.checks and all(c.outcome in rounds.FAILED for c in rep.checks) else 0


def cmd_feed_url(args: argparse.Namespace, ctx: Ctx) -> int:
    base = (args.base or os.environ.get("LOGR_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise CliError(f"--base must start with http:// or https:// (got {base!r})", 2)
    tokens = ics.FeedTokens(ctx.store.db)
    token = tokens.rotate(LOCAL_USER) if args.rotate else tokens.get_or_create(LOCAL_USER)
    url = f"{base}/api/calendar.ics?token={token}"
    print(url)
    print("webcal://" + url.split("://", 1)[1])
    if args.rotate:
        print("New URL; the old one no longer works.", file=sys.stderr)
    print("Google Calendar: Settings → Other calendars → From URL, paste the https:// URL. "
          "Apple/Outlook: open the webcal:// URL. Keep it secret; `logr feed-url --rotate` replaces it.")
    return 0


def cmd_status(args: argparse.Namespace, ctx: Ctx) -> int:
    runs = ctx.store.last_runs()
    if not runs:
        print("No syncs yet. Run `logr sync`.")
        return 0
    for r in runs:
        if r["error"]:
            state = f"✗ {r['error']}"
        else:
            state = f"✓ {r['fetched']} fetched, {r['created']} new, {r['updated']} updated"
            if r["enriched"] or r["enrich_errors"]:
                state += f", {r['enriched']} detail pages ({r['enrich_errors']} failed)"
            if r["delisted"]:
                state += f", {r['delisted']} delisted"
        print(f"  {r['source']:<11} {r['started_at'][:19]}Z  {state}")
    return 0


# --- tracking -----------------------------------------------------------------


def _label(uid: str, h: Hackathon | None) -> str:
    return f"{h.title} ({uid})" if h else uid


def cmd_track(args: argparse.Namespace, ctx: Ctx) -> int:
    h = ctx.listing(args.uid)
    existing = ctx.tracker.get(args.uid)
    if h is not None and existing is None and not ctx.store.is_enabled(h.source):
        raise CliError(f"{args.uid}: {h.source} is turned off (LOGR_SOURCES), so its listings can't be tracked")
    if h is not None and existing is None and h.owner is not None and h.owner != owner_key(LOCAL_USER):
        h = None  # added by hand by someone else: it stays on the board that shares it (Phase 9.2)
    if h is None:
        raise CliError(f"no hackathon {args.uid!r} in the database (see `logr list -v` for uids)")
    if existing:
        print(f"Already tracking {_label(args.uid, h)} — status: {existing.status}")
        if args.status and Status(args.status) != existing.status:
            print(f"Use `logr mark {args.uid} {args.status}` to change it.")
        return 0
    if ctx.tracker.in_trash(args.uid):  # Phase 9.4: back as it was, notes and all
        t = _tracker_call(ctx.tracker.restore, args.uid)
        print(f"★ Restored {_label(args.uid, h)} from the trash — status: {t.status}")
        return 0
    t = ctx.tracker.track(args.uid, Status(args.status or Status.INTERESTED))
    print(f"★ Tracking {_label(args.uid, h)} — status: {t.status}")
    return 0


def cmd_untrack(args: argparse.Namespace, ctx: Ctx) -> int:
    label = _label(args.uid, ctx.listing(args.uid))
    if args.forever:
        try:
            done = ctx.tracker.purge(args.uid)
        except scopes.Forbidden as exc:
            raise CliError(str(exc)) from None
        if not done:
            raise CliError(f"not tracking {args.uid}")
        print(f"Deleted {label} with its notes, team and checklist")
        return 0
    if not ctx.tracker.untrack(args.uid):
        raise CliError(f"not tracking {args.uid}")
    print(f"Moved {label} to the trash; it's deleted after {tracking.TRASH_DAYS} days. "
          f"Undo: `logr restore {args.uid}`")
    return 0


# --- Phase 9.4: trash, archive, links and outcome -----------------------------


def cmd_restore(args: argparse.Namespace, ctx: Ctx) -> int:
    try:
        t = _tracker_call(ctx.tracker.restore, args.uid)
    except CliError as exc:
        if "not found" in str(exc):
            raise CliError(f"{args.uid} isn't in the trash (see `logr trash`)") from None
        raise
    print(f"★ Restored {_label(args.uid, ctx.listing(args.uid))} — status: {t.status}")
    return 0


def cmd_trash(args: argparse.Namespace, ctx: Ctx) -> int:
    items = ctx.tracker.trash()
    if not items:
        print("The trash is empty.")
        return 0
    print(f"{'UNTRACKED':<22} {'STATUS':<12} TITLE")
    for t in items:
        assert t.deleted_at is not None
        h = ctx.listing(t.uid)
        print(f"{_fmt_dt(t.deleted_at, ctx.tz):<22} {t.status:<12} {_clip(_label(t.uid, h), 70)}")
    print(f"\n{len(items)} in the trash; each is deleted {tracking.TRASH_DAYS} days after it was untracked. "
          f"`logr restore UID{ctx.ws_flag}` brings one back; `logr untrack --forever UID{ctx.ws_flag}` deletes it now.")
    return 0


def cmd_archive(args: argparse.Namespace, ctx: Ctx) -> int:
    if args.finished == bool(args.uid):
        raise CliError("give a UID, or --finished to archive every finished hackathon", 2)
    if args.finished:
        if args.undo:
            raise CliError("--undo takes a UID", 2)
        done = ctx.tracker.archive_finished(ctx.best, utcnow())
        print(f"Archived {len(done)} finished hackathon(s)" + (": " + ", ".join(done) if done else "."))
        return 0
    ctx.require_tracked(args.uid)
    fn = ctx.tracker.unarchive if args.undo else ctx.tracker.archive
    _tracker_call(fn, args.uid)
    label = _label(args.uid, ctx.listing(args.uid))
    print(f"Unarchived {label}" if args.undo else f"Archived {label}; `logr mine --archived` lists it")
    return 0


def _cleared(value: str | None) -> Any:
    return None if value is not None and value.strip().lower() == _CLEAR else value


def cmd_links(args: argparse.Namespace, ctx: Ctx) -> int:
    changes = {f: _cleared(getattr(args, flag)) for flag, f in (("demo", "demo_url"), ("deck", "deck_url"),
                                                                 ("submission", "submission_url"))
               if getattr(args, flag) is not None}
    if not changes:
        raise CliError("give --demo, --deck or --submission (`none` clears one)", 2)
    ctx.require_tracked(args.uid)
    _tracker_call(ctx.tracker.update, args.uid, changes)
    print(f"Links for {args.uid} saved")
    return 0


def cmd_outcome(args: argparse.Namespace, ctx: Ctx) -> int:
    changes: dict[str, Any] = {f: _cleared(getattr(args, flag)) for flag, f in (
        ("placement", "placement"), ("prize", "prize_won"), ("payout", "payout_status"))
        if getattr(args, flag) is not None}
    if args.results is not None:
        r = _cleared(args.results)
        changes["results_at"] = None if r is None else _parse_due(r, ctx.tz, "--results")
    if not changes:
        raise CliError("give --placement, --prize, --payout or --results (`none` clears one)", 2)
    ctx.require_tracked(args.uid)
    _tracker_call(ctx.tracker.update, args.uid, changes)
    print(f"Outcome for {args.uid} saved")
    return 0


def cmd_portfolio(args: argparse.Namespace, ctx: Ctx) -> int:
    entries = portfolio.build(ctx.tracker, ctx.best, utcnow())
    if args.format == "json":
        text = json.dumps(portfolio.to_json(entries), ensure_ascii=False, indent=2) + "\n"
    else:
        text = portfolio.to_markdown(entries)
    if args.output:
        try:
            Path(args.output).write_text(text, encoding="utf-8")
        except OSError as exc:
            raise CliError(f"can't write {args.output}: {exc.strerror or exc}") from None
        print(f"Wrote {len(entries)} hackathon(s) to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def cmd_mark(args: argparse.Namespace, ctx: Ctx) -> int:
    old = ctx.require_tracked(args.uid).status
    new = Status(args.status)
    if old == new:
        print(f"{args.uid} is already {new}")
        return 0
    ctx.tracker.set_status(args.uid, new, args.note)
    print(f"{_label(args.uid, ctx.listing(args.uid))}: {old} → {new}")
    return 0


def cmd_mine(args: argparse.Namespace, ctx: Ctx) -> int:
    now = utcnow()
    statuses = [Status(s) for s in args.status] if args.status else None
    items = ctx.tracker.all(statuses, include_archived=args.archived)
    hidden = 0
    if not args.all and not statuses:
        hidden = sum(1 for t in items if t.status in TERMINAL)
        items = [t for t in items if t.status not in TERMINAL]
    board = f"Workspace “{_ws_name(ctx)}”: " if ctx.scope.is_workspace else ""
    if not items:
        if board and not hidden and not statuses:
            print(f"{board}nothing tracked yet. Add one with `logr track UID{ctx.ws_flag}`.")
            return 0
        if hidden:
            print(f"Nothing active. {hidden} finished hackathon(s) hidden; use --all to show them.")
        elif statuses:
            print(f"Nothing tracked with status {', '.join(statuses)}.")
        else:
            print("You're not tracking any hackathons yet. Find one with `logr list -v`, then `logr track UID`.")
        return 0
    tz = ctx.tz
    rows = []
    for t in items:
        h = ctx.listing(t.uid)
        na = None if t.archived_at else next_action(ctx.best(t.uid) if h else None, t, now)
        rows.append((t, h, na))
    far = datetime.max.replace(tzinfo=UTC)
    rows.sort(key=lambda r: (r[2] is None, r[2].at if r[2] else far))
    print(f"{'STATUS':<12} {'NEXT ACTION':<28} {'WHEN':<22} {'IN':>8}  TITLE")
    for t, h, na in rows:
        if na:
            label, when, left = na.label, _fmt_dt(na.at, tz, na.approximate), _fmt_delta(na.at, now)
        else:
            label, when, left = "—", "—", ""
        title = (h.title if h else t.uid) + (" (archived)" if t.archived_at else "")
        print(f"{t.status:<12} {_clip(label, 28):<28} {when:<22} {left:>8}  {_clip(title, 60)}")
    extra = f" ({hidden} finished hidden; --all to show)" if hidden else ""
    print(f"\n{board}{len(rows)} tracked{extra}. Times in {ctx.tz_label}.")
    return 0


def _amount(x: float) -> str:
    return f"{x:,.0f}" if x == int(x) else f"{x:,.2f}"


def cmd_stats(args: argparse.Namespace, ctx: Ctx) -> int:
    """The Stats page in the terminal (``logr.stats``): your own board, or with
    ``--ws`` a workspace's (any member)."""
    tz = ctx.tz
    s = stats.compute(ctx.store.db, ctx.scope, viewer_id=LOCAL_USER, tz=tz, tz_name=ctx.tz_label,
                      months=args.months)
    if args.json:
        print(s.model_dump_json(indent=2))
        return 0
    if not s.total:
        print("Nothing tracked yet. Find a hackathon with `logr list -v`, then `logr track UID`.")
        return 0
    counts = ", ".join(f"{c.count} {c.status}" for c in s.by_status if c.count)
    print(f"{s.total} tracked: {counts}")
    rate = f"{s.submission_rate:.0%} ({s.submitted} of {s.entered})" if s.submission_rate is not None else "—"
    print(f"Entered {s.entered} · submitted {s.submitted} · finished {s.finished} · submission rate {rate}")
    print(f"\n{'MONTH':<8} {'ENTERED':>8} {'SUBMITTED':>10} {'FINISHED':>9}")
    for m in s.months:
        print(f"{m.month:<8} {m.entered:>8} {m.submitted:>10} {m.finished:>9}")
    if s.placements:
        print(f"\nWins and placements ({s.wins} won)")
        for p in s.placements:
            prize = f"  {p.prize_won}" if p.prize_won else ""
            payout = f" · payout {p.payout_status}" if p.payout_status else ""
            print(f"  {_clip(p.placement or p.status, 14):<14} {_clip(p.title or p.uid, 50)}{prize}{payout}")
    if s.prizes.totals:
        money = "; ".join(f"{t.currency} {_amount(t.amount)}" for t in s.prizes.totals)
        about = (f" (about USD {_amount(round(s.prizes.approx_usd))})"
                 if s.prizes.approx_usd is not None and [t.currency for t in s.prizes.totals] != ["USD"] else "")
        print(f"Prize money: {money}{about}")
    if s.prizes.unparsed:
        print(f"Prizes without an amount: {s.prizes.unparsed}")
    if s.sources:
        print("\nSources you enter most: " + ", ".join(f"{c.name} {c.count}" for c in s.sources))
    if s.themes:
        print("Themes you enter most: " + ", ".join(f"{c.name} {c.count}" for c in s.themes))
    print(f"\nMonths in {ctx.tz_label}.")
    return 0


def _tracker_call(fn, *a, **kw):
    """Run a Tracker mutation, turning its KeyError/ValueError into a CLI error."""
    try:
        return fn(*a, **kw)
    except ValueError as exc:
        raise CliError(str(exc)) from None
    except KeyError as exc:
        raise CliError(f"not found: {exc.args[0] if exc.args else exc}") from None


def cmd_note(args: argparse.Namespace, ctx: Ctx) -> int:
    edit: list[str] | None = args.edit  # Phase 9.4: [ID, word, ...]
    text = " ".join([*(edit or [])[1:], *args.text])
    if args.rm is not None and (edit is not None or text):
        raise CliError("--rm takes no text and no --edit", 2)
    if args.rm is None and not text.strip():
        raise CliError("give the note's text", 2)
    if edit is not None and not edit[0].isdigit():
        raise CliError(f"--edit takes the note's id first (got {edit[0]!r}); `logr show UID` lists them", 2)
    ctx.require_tracked(args.uid)
    if edit is not None or args.rm is not None:
        nid: int = int(edit[0]) if edit is not None else vars(args)["rm"]
        # on your own board every note is yours; on a workspace's, an owner may change anyone's
        scope = ctx.scope
        others = not scope.is_workspace or scopes.role_of(ctx.store.db, LOCAL_USER, scope.workspace_id) is Role.OWNER
        try:
            if args.rm is not None:
                ctx.tracker.delete_note(args.uid, nid, others=others)
            else:
                ctx.tracker.edit_note(args.uid, nid, text, others=others)
        except scopes.Forbidden as exc:
            raise CliError(str(exc)) from None
        except KeyError:
            raise CliError(f"no note #{nid} on {args.uid} (`logr show {args.uid}` lists them)") from None
        except ValueError as exc:
            raise CliError(str(exc)) from None
        print(f"Note #{nid} {'deleted' if args.rm is not None else 'saved'}")
        return 0
    _tracker_call(ctx.tracker.append_note, args.uid, text)
    print(f"Note added to {args.uid}")
    return 0


def cmd_repo(args: argparse.Namespace, ctx: Ctx) -> int:
    if args.clear == bool(args.url):
        raise CliError("give a URL, or --clear to remove it", 2)
    ctx.require_tracked(args.uid)
    t = _tracker_call(ctx.tracker.set_repo, args.uid, None if args.clear else args.url)
    print(f"Repo for {args.uid}: {t.repo_url}" if t.repo_url else f"Repo for {args.uid} cleared")
    return 0


def cmd_team(args: argparse.Namespace, ctx: Ctx) -> int:
    ctx.require_tracked(args.uid)
    name = " ".join(args.name)
    fn = ctx.tracker.add_member if args.action == "add" else ctx.tracker.remove_member
    t = _tracker_call(fn, args.uid, name)
    print(f"Team for {args.uid}: {', '.join(t.team) or '(nobody yet)'}")
    return 0


def cmd_todo(args: argparse.Namespace, ctx: Ctx) -> int:
    ctx.require_tracked(args.uid)
    tr = ctx.tracker
    if args.action == "add":
        due = _parse_due(args.due, ctx.tz) if args.due else None
        it = _tracker_call(tr.add_todo, args.uid, " ".join(args.text), due)
        when = f" (due {_fmt_dt(it.due_at, ctx.tz)})" if it.due_at else ""
        print(f"Added #{it.id}: {it.text}{when}")
        return 0
    if args.action == "edit":  # Phase 9.4: new text and/or due date
        edits: dict[str, Any] = {}
        if args.text:
            edits["text"] = " ".join(args.text)
        if args.due is not None:
            due = _cleared(args.due)
            edits["due_at"] = None if due is None else _parse_due(due, ctx.tz)
        if not edits:
            raise CliError("give the new text and/or --due (`none` clears the date)", 2)
        try:
            tr.edit_todo(args.uid, args.id, **edits)
        except KeyError:
            raise CliError(f"no todo #{args.id} on {args.uid}") from None
        except ValueError as exc:
            raise CliError(str(exc)) from None
        print(f"Saved #{args.id}")
        return 0
    try:
        if args.action == "rm":
            tr.remove_todo(args.uid, args.id)
        else:
            tr.set_todo_done(args.uid, args.id, args.action == "done")
    except KeyError:
        raise CliError(f"no todo #{args.id} on {args.uid}") from None
    verb = {"rm": "Removed", "done": "Done:", "undo": "Reopened"}[args.action]
    print(f"{verb} #{args.id}")
    return 0


# --- shared workspaces (Phase 9.2) ----------------------------------------------

WS_OFF = ("workspaces are off. They're for a Logr server with accounts (LOGR_AUTH=oauth), where they're on "
          "by default; to use them with this database anyway, set LOGR_WORKSPACES=on")


def _require_workspaces() -> None:
    try:
        on = scopes.workspaces_enabled()
    except ValueError as exc:
        raise CliError(str(exc), 2) from None
    if not on:
        raise CliError(WS_OFF)


def _ws_call(fn, *a, **kw):
    """Run a workspaces/scopes call as the local user, its refusals as CLI errors."""
    try:
        return fn(*a, **kw)
    except limits.LimitReached:
        raise
    except (scopes.NotFound, scopes.Forbidden, workspaces.NoSuchMember, workspaces.NoSuchInvite, ValueError) as exc:
        raise CliError(str(exc)) from None
    except workspaces.InvalidInvite:
        raise CliError("this invite link is unknown, used up, expired or revoked") from None


def _find_ws(db: sqlite3.Connection, name: str) -> scopes.Membership:
    _require_workspaces()
    return _ws_call(workspaces.find, db, LOCAL_USER, name)


def _ws_scope(db: sqlite3.Connection, name: str, need: Role) -> Scope:
    m = _find_ws(db, name)
    return _ws_call(scopes.scope_for, db, LOCAL_USER, m.workspace_id, need)


def _ws_name(ctx: Ctx) -> str:
    return _find_ws(ctx.store.db, ctx.args.ws).name


def cmd_ws_ls(args: argparse.Namespace, ctx: Ctx) -> int:
    _require_workspaces()
    mine = workspaces.mine(ctx.store.db, LOCAL_USER)
    if not mine:
        print("You're not in any workspace. Make one with `logr ws create NAME`, or join one with "
              "`logr ws join LINK`.")
        return 0
    print(f"{'ID':>4}  {'ROLE':<7} {'MEMBERS':>7}  NAME")
    for w in mine:
        print(f"{w.id:>4}  {w.role.value:<7} {w.members:>7}  {w.name}")
    return 0


def cmd_ws_create(args: argparse.Namespace, ctx: Ctx) -> int:
    _require_workspaces()
    w = _ws_call(workspaces.create, ctx.store.db, LOCAL_USER, " ".join(args.name))
    print(f"Created workspace “{w.name}” (id {w.id}). Invite people with `logr ws invite {shlex.quote(w.name)}`; "
          f"track on its board with `logr track UID --ws {shlex.quote(w.name)}`.")
    return 0


def cmd_ws_rename(args: argparse.Namespace, ctx: Ctx) -> int:
    m = _find_ws(ctx.store.db, args.workspace)
    w = _ws_call(workspaces.rename, ctx.store.db, LOCAL_USER, m.workspace_id, " ".join(args.new_name))
    print(f"Renamed “{m.name}” to “{w.name}”.")
    return 0


def cmd_ws_members(args: argparse.Namespace, ctx: Ctx) -> int:
    m = _find_ws(ctx.store.db, args.workspace)
    people = _ws_call(workspaces.members, ctx.store.db, LOCAL_USER, m.workspace_id)
    print(f"“{m.name}”: {len(people)} member(s)")
    for p in people:
        who = f"@{p.login}" if p.login else (p.name or p.user_id)
        name = f" ({p.name})" if p.login and p.name else ""
        print(f"  {p.role.value:<7} {who}{name}  joined {_day(p.joined_at)}")
    return 0


def cmd_ws_invite(args: argparse.Namespace, ctx: Ctx) -> int:
    m = _find_ws(ctx.store.db, args.workspace)
    base = (args.base or os.environ.get("LOGR_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise CliError(f"--base must start with http:// or https:// (got {base!r})", 2)
    inv, token = _ws_call(workspaces.create_invite, ctx.store.db, LOCAL_USER, m.workspace_id, role=args.role,
                          max_uses=None if args.multi else 1)
    days = int(workspaces.INVITE_TTL.total_seconds() // 86400)
    uses = "anyone with the link" if inv.max_uses is None else "one person"
    print(f"Invite to “{m.name}” as {inv.role.value}, for {uses}, working for {days} days:")
    print(f"{base}/join/#{token}")
    print("It's shown only now. They open it and sign in; on this machine: logr ws join LINK", file=sys.stderr)
    return 0


def cmd_ws_join(args: argparse.Namespace, ctx: Ctx) -> int:
    _require_workspaces()
    token = args.link.rsplit("#", 1)[-1].strip()
    w = _ws_call(workspaces.accept, ctx.store.db, LOCAL_USER, token)
    print(f"Joined “{w.name}” as {w.role.value}. Its board: `logr mine --ws {shlex.quote(w.name)}`.")
    return 0


def cmd_ws_leave(args: argparse.Namespace, ctx: Ctx) -> int:
    m = _find_ws(ctx.store.db, args.workspace)
    _ws_call(workspaces.leave, ctx.store.db, LOCAL_USER, m.workspace_id)
    print(f"You left “{m.name}”.")
    return 0


# --- hackathons added by hand (Phase 8.4) -------------------------------------

_DATE_FLAGS = {"opens": "registration_opens_at", "closes": "registration_closes_at", "due": "submission_deadline",
               "starts": "starts_at", "ends": "ends_at"}
_TEXT_FLAGS = ("title", "url", "organizer", "location", "prize")
_CLEAR = "none"  # `logr edit UID --location none` clears a field


def _listing_changes(args: argparse.Namespace, ctx: Ctx) -> dict[str, Any]:
    """The fields given on the command line (``none`` clears one)."""
    out: dict[str, Any] = {}
    for flag in _TEXT_FLAGS:
        v = getattr(args, flag, None)
        if v is not None:
            out[flag] = None if v.strip().lower() == _CLEAR and flag not in ("title", "url") else v
    for flag, name in _DATE_FLAGS.items():
        v = getattr(args, flag)
        if v is not None:
            out[name] = None if v.strip().lower() == _CLEAR else _parse_due(v, ctx.tz, f"--{flag}")
    if args.mode is not None:
        out["mode"] = Mode(args.mode)
    if args.kind is not None:
        out["kind"] = None if args.kind == _CLEAR else Kind(args.kind)
    if args.theme is not None:
        out["themes"] = [] if args.theme == [_CLEAR] else list(args.theme)
    for flag, name in (("team_min", "team_size_min"), ("team_max", "team_size_max")):
        v = getattr(args, flag)
        if v is not None:
            out[name] = v or None  # 0 clears it
    return out


def _problems(exc: ValidationError) -> str:
    return "; ".join((f"{'.'.join(map(str, e['loc']))}: " if e["loc"] else "") + e["msg"].removeprefix(
        "Value error, ") for e in exc.errors())


def _fields(data: dict[str, Any]) -> manual.ListingFields:
    try:
        return manual.ListingFields.model_validate(data)
    except ValidationError as exc:
        raise CliError(_problems(exc), 2) from None


def _own(ctx: Ctx, uid: str) -> Hackathon:
    try:
        return manual.get(ctx.store, LOCAL_USER, uid)
    except manual.NotYours:
        raise CliError(f"no hackathon {uid!r} that you added (see `logr list -v`)") from None


def cmd_add(args: argparse.Namespace, ctx: Ctx) -> int:
    if args.source is not None:
        return _add_from(args, ctx)
    if args.title is None or args.url is None:
        raise CliError("give the hackathon's TITLE and URL, or --from URL (or --from - for text on stdin) to read "
                       "them from a page", 2)
    if args.yes or args.anyway:
        raise CliError("--yes and --anyway go with --from", 2)
    h = manual.add(ctx.store, LOCAL_USER, _fields(_listing_changes(args, ctx)))
    print(f"Added {h.title} ({h.uid}). Only you see it; `logr track {h.uid}` for reminders.")
    return 0


# --- Phase 10.1: hackathons read from a page or text --------------------------

_DRAFT_FIELDS = (("title", "Title"), ("url", "Link"), ("organizer", "Organizer"), ("mode", "Mode"),
                 ("location", "Location"), ("kind", "Kind"), ("prize", "Prize"), ("themes", "Themes"),
                 ("team_size_min", "Smallest team"), ("team_size_max", "Largest team"),
                 ("registration_opens_at", "Registration opens"), ("registration_closes_at", "Registration closes"),
                 ("submission_deadline", "Submission deadline"), ("starts_at", "Starts"), ("ends_at", "Ends"),
                 ("eligibility", "Eligibility (not saved)"), ("entry_fee", "Entry fee (not saved)"))
_FROM = {"text": "pasted text", "email": "a forwarded email", "extension": "the browser extension"}


def _ask(question: str, *, from_tty: bool) -> str:
    """The user's answer to ``question``. When stdin was the text (``--from
    -``), it is read from the terminal itself; without one, ``CliError``."""
    if not from_tty:
        try:
            return input(question)
        except EOFError:
            return ""
    try:
        with open("/dev/tty", encoding="utf-8") as tty:
            print(question, end="", flush=True)
            return tty.readline()
    except OSError:
        raise CliError("the text came on stdin and there's no terminal to ask on: add --yes to save the draft, "
                       "or see it with `logr drafts`", 2) from None


def _machine_zone() -> str | None:
    """The IANA name of this machine's timezone, if it can be told."""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            candidates.append(link.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    for name in candidates:
        if name and name != "UTC" and extract.zone(name) is not None and "/" in name:
            return name
    return None


def _zone_for_dates(ctx: Ctx) -> str:
    """Dates the text gives without a timezone are read in the display
    timezone (an IANA name), else in this machine's own zone by name (``TZ``,
    or what /etc/localtime points to: so a date in July is read with July's
    offset), else at its current UTC offset."""
    if ctx.tz is not None and ctx.tz_name:
        return ctx.tz_name
    if (name := _machine_zone()) is not None:
        return name
    minutes = int((datetime.now().astimezone().utcoffset() or timedelta(0)).total_seconds() // 60)
    return f"UTC{'+' if minutes >= 0 else '-'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def _read_from(source: str) -> tuple[str, str, str | None]:
    """(text, source kind, the page's address) for ``--from``."""
    if source == "-":
        text = sys.stdin.read(limits.INGEST_TEXT_CHARS + 1)
        if len(text) > limits.INGEST_TEXT_CHARS:
            raise CliError(f"the text is too long: at most {limits.INGEST_TEXT_CHARS} characters. Keep only the "
                           "part about the hackathon.", 2)
        if not text.strip():
            raise CliError("there's nothing to read: the text on stdin is empty", 2)
        return text, "text", None
    if not source.lower().startswith(("http://", "https://")):
        raise CliError("--from takes a page's address (https://...) or - for text on stdin", 2)
    try:
        url, text = ingest_policy.fetch_text(source)
    except ingest_policy.PasteInstead as exc:
        raise CliError(f"{exc}\n  Copy the text into a file, then: logr add --from - < FILE") from None
    except ingest_policy.CantFetch as exc:
        raise CliError(str(exc)) from None
    if not text.strip():
        raise CliError("Logr found no text on that page. Copy its text into a file, then: logr add --from - < FILE")
    return text, "url", url


def _where(rec: ingest.DraftRecord) -> str:
    return (rec.source_url or "a page") if rec.source_kind == "url" else _FROM.get(rec.source_kind, rec.source_kind)


def _draft_value(value: Any, ctx: Ctx, approximate: bool) -> str:
    if isinstance(value, datetime):
        return f"{_fmt_dt(value, ctx.tz, approximate)} ({ctx.tz_label})"
    if isinstance(value, list):
        return ", ".join(map(str, value))
    return str(value.value if isinstance(value, Mode | Kind) else value)


def _print_draft(rec: ingest.DraftRecord, ctx: Ctx, *, reused: bool = False) -> None:
    """The draft with each field's confidence and the words it was read from."""
    d = rec.draft
    state = "not saved yet" if rec.status == ingest.PENDING else rec.status
    print(f"Draft #{rec.id} from {_where(rec)} ({state})"
          + (": you already had this one, so it wasn't read again." if reused else ":"))
    shown = d.values.model_dump() | d.hints.model_dump()
    for name, label in _DRAFT_FIELDS:
        value, info = shown.get(name), d.fields.get(name)
        if value is None or value == [] or value is Mode.UNKNOWN:
            continue
        tags = [info.confidence] if info else []
        if info and info.approximate:
            tags.append("approximate")
        if info and info.evidence_found is False:
            tags.append("quote not found in the text")
        print(f"  {label}: {_draft_value(value, ctx, bool(info and info.approximate))}"
              + (f"  [{', '.join(tags)}]" if tags else ""))
        if info and info.evidence:
            print(f"      “{info.evidence}”")
    if d.warnings:
        print("Check:")
        for w in d.warnings:
            print(f"  ! {w}")


def _save_draft(args: argparse.Namespace, ctx: Ctx, rec: ingest.DraftRecord, *, from_tty: bool) -> int:
    """Ask (unless --yes), then save the draft with the options' changes on top."""
    if rec.status != ingest.PENDING:
        raise CliError(f"draft #{rec.id} was " + ("already saved" if rec.status == ingest.SAVED else rec.status))
    changes = _listing_changes(args, ctx)
    odd = not rec.draft.is_hackathon
    if odd and args.yes and not args.anyway:
        raise CliError("this draft doesn't look like a hackathon: to save it all the same, add --anyway", 2)
    if not args.yes:
        question = ("Save it anyway, although it doesn't look like a hackathon? [y/N] " if odd and not args.anyway
                    else "Save it? [y/N] ")
        if _ask(question, from_tty=from_tty).strip().lower() not in ("y", "yes"):
            print(f"Not saved. The draft is kept for {limits.INGEST_DRAFT_DAYS} days: `logr drafts save {rec.id}` "
                  f"saves it (with logr add's options to change it), `logr drafts discard {rec.id}` drops it.")
            return 0
    try:
        done = ingest.save(ctx.store, LOCAL_USER, rec.id, changes, override_not_hackathon=odd)
    except ingest.NotPending as exc:
        raise CliError(str(exc)) from None
    except ValidationError as exc:
        raise CliError(f"{_problems(exc)} (give it with logr add's options: `logr drafts save {rec.id} ...`)",
                       2) from None
    h = done.hackathon
    print(f"Added {h.title} ({h.uid}). Only you see it; `logr track {h.uid}` for reminders.")
    return 0


def _add_from(args: argparse.Namespace, ctx: Ctx) -> int:
    zone = _zone_for_dates(ctx)  # a bad --tz stops here, before anything is read
    try:
        extractor = extract.get_extractor(ctx.store.db)
    except extract.ExtractorUnavailable as exc:
        raise CliError(str(exc)) from None
    text, kind, source_url = _read_from(args.source)
    try:
        rec, created = ingest.create(ctx.store.db, LOCAL_USER, text, source_kind=kind, source_url=source_url,
                                     extractor=extractor, user_tz=zone)
    except (extract.ExtractorUnavailable, extract.ExtractorError) as exc:
        raise CliError(str(exc)) from None
    _print_draft(rec, ctx, reused=not created)
    return _save_draft(args, ctx, rec, from_tty=args.source == "-")


def _draft(ctx: Ctx, draft_id: int) -> ingest.DraftRecord:
    try:
        return ingest.get(ctx.store.db, LOCAL_USER, draft_id)
    except ingest.NotFound:
        raise CliError(f"no draft #{draft_id} (see `logr drafts`)") from None


def cmd_drafts(args: argparse.Namespace, ctx: Ctx) -> int:
    drafts = ingest.mine(ctx.store.db, LOCAL_USER)
    if not drafts:
        print("No drafts. `logr add --from URL` (or --from - for text on stdin) reads a hackathon into one.")
        return 0
    for r in drafts:
        odd = "" if r.draft.is_hackathon else "  (not a hackathon)"
        status = f"{r.status} as {r.saved_uid}" if r.saved_uid else r.status
        print(f"  #{r.id}  {status:<9}  {_day(r.created_at)}  {r.draft.values.title or '(no title)'}{odd}"
              f"  from {_where(r)}")
    print(f"Drafts are deleted after {limits.INGEST_DRAFT_DAYS} days. `logr drafts show|save|discard ID`.")
    return 0


def cmd_drafts_show(args: argparse.Namespace, ctx: Ctx) -> int:
    _print_draft(_draft(ctx, args.id), ctx)
    return 0


def cmd_drafts_save(args: argparse.Namespace, ctx: Ctx) -> int:
    return _save_draft(args, ctx, _draft(ctx, args.id), from_tty=False)


def cmd_drafts_discard(args: argparse.Namespace, ctx: Ctx) -> int:
    try:
        ingest.discard(ctx.store.db, LOCAL_USER, _draft(ctx, args.id).id)
    except ingest.NotPending as exc:
        raise CliError(f"{exc}: delete the hackathon instead (`logr remove UID`)") from None
    print(f"Discarded draft #{args.id}.")
    return 0


def cmd_edit(args: argparse.Namespace, ctx: Ctx) -> int:
    old = _own(ctx, args.uid)
    changes = _listing_changes(args, ctx)
    if not changes:
        raise CliError("nothing to change; give at least one option (see `logr edit -h`)", 2)
    fields = _fields(manual.ListingFields.from_hackathon(old).model_dump() | changes)
    h = manual.edit(ctx.store, LOCAL_USER, args.uid, fields)
    print(f"Updated {h.title} ({h.uid})")
    return 0


def cmd_remove(args: argparse.Namespace, ctx: Ctx) -> int:
    _own(ctx, args.uid)
    h = manual.remove(ctx.store, LOCAL_USER, args.uid)
    print(f"Removed {h.title} ({h.uid}), with its history and your tracking of it")
    return 0


# --- saved searches & preferences ---------------------------------------------


def cmd_search_save(args: argparse.Namespace, ctx: Ctx) -> int:
    f = _filter_from_args(args)
    if f.is_empty():
        raise CliError("nothing to save; give at least one filter (e.g. -m online, --theme ai, -w 14)", 2)
    try:
        ctx.searches.save(args.name, f, alert=args.alert)
    except ValueError as exc:
        raise CliError(str(exc), 2) from None
    alert = ctx.searches.alerts().get(_norm_name(args.name), "off")
    print(f"Saved search '{_norm_name(args.name)}': {f.describe()}"
          + (f" (alert: {alert})" if alert != "off" else ""))
    return 0


def cmd_search_alert(args: argparse.Namespace, ctx: Ctx) -> int:
    """Phase 9.1: digests of new matches for a saved search."""
    name = _norm_name(args.name)
    if not ctx.searches.set_alert(name, args.level):
        raise CliError(f"no saved search {name!r}")
    if args.level == "off":
        print(f"Alerts for '{name}' are off.")
    else:
        when = {"instant": "after each sync that finds new matches",
                "daily": f"once a day at {alerts.DIGEST_HOUR:02d}:00 your time",
                "weekly": f"on Mondays at {alerts.DIGEST_HOUR:02d}:00 your time"}[args.level]
        print(f"New matches for '{name}' will come as a digest {when}, to your notification channels.")
    return 0


def cmd_search_ls(args: argparse.Namespace, ctx: Ctx) -> int:
    rows = ctx.searches.all()
    if not rows:
        print("No saved searches. Create one with `logr search save NAME [filters]`.")
        return 0
    default = ctx.prefs.get("default_search")
    alert_of = ctx.searches.alerts()
    width = max(len(n) for n, _ in rows)
    for name, f in rows:
        mark = "  (default)" if default and _norm_name(default) == name else ""
        alert = alert_of.get(name, "off")
        mark += f"  [alert: {alert}]" if alert != "off" else ""
        print(f"  {name:<{width}}  {f.describe()}{mark}")
    return 0


def cmd_search_rm(args: argparse.Namespace, ctx: Ctx) -> int:
    name = _norm_name(args.name)
    if not ctx.searches.delete(name):
        raise CliError(f"no saved search {name!r}")
    print(f"Deleted saved search '{name}'")
    default = ctx.prefs.get("default_search")
    if default and _norm_name(default) == name:
        ctx.prefs.unset("default_search")
        print("It was your default_search; that preference is now unset.")
    return 0


def cmd_not_interested(args: argparse.Namespace, ctx: Ctx) -> int:
    """Hide a listing from your lists, undo that, or (no uid) list what's hidden."""
    ni = discovery.NotInterested(ctx.store.db)
    if args.uid is None:
        if args.undo:
            raise CliError("which listing? `logr not-interested --undo UID`", 2)
        rows = ni.all()
        if not rows:
            print("Nothing hidden. Hide a listing with `logr not-interested UID`.")
            return 0
        for uid, at in rows:
            h = ctx.store.get_for(uid, LOCAL_USER)
            print(f"  {_fmt_dt(at, ctx.tz)}  {uid:<40} {h.title if h else '(no longer listed)'}")
        print(f"\n{len(rows)} hidden. `logr list --include-hidden` shows them; "
              "`logr not-interested --undo UID` brings one back.")
        return 0
    if args.undo:
        if not ni.remove(args.uid):
            raise CliError(f"{args.uid} is not hidden")
        print(f"Showing {args.uid} again.")
        return 0
    h = ctx.store.get_for(args.uid, LOCAL_USER)
    if h is None:
        raise CliError(f"no hackathon {args.uid}")
    ni.add(args.uid)
    print(f"Hidden: {h.title} ({args.uid}). Undo with `logr not-interested --undo {args.uid}`.")
    return 0


NOTIFY_PREF_KEYS = notify.VALIDATED_PREF_KEYS


def cmd_mute(args: argparse.Namespace, ctx: Ctx) -> int:
    """Phase 9.3: no reminders, moved alerts or calendar alarms about one
    tracked hackathon (--undo to hear about it again; no UID: list them)."""
    db, scope = ctx.store.db, ctx.scope  # with --ws, your own mute on that workspace's board
    if args.uid is None:
        if args.undo:
            raise CliError("which hackathon? `logr mute --undo UID`", 2)
        rows = sorted(uid for sid, uid in notify.mutes_of(db, LOCAL_USER) if sid == scope.key)
        if not rows:
            print("Nothing muted. Mute a tracked hackathon with `logr mute UID`.")
            return 0
        for uid in rows:
            h = ctx.store.get_for(uid, LOCAL_USER)
            print(f"  {uid:<40} {h.title if h else '(no longer listed)'}")
        return 0
    if args.undo:
        if not notify.set_muted(db, LOCAL_USER, scope, args.uid, False):
            raise CliError(f"{args.uid} is not muted")
        print(f"Reminders about {args.uid} are back on.")
        return 0
    if Tracker(db, scope, migrate=False).get(args.uid) is None:
        raise CliError(f"not tracking {args.uid}")
    try:
        notify.set_muted(db, LOCAL_USER, scope, args.uid, True)
    except limits.LimitReached as exc:
        raise CliError(str(exc)) from None
    print(f"Muted {args.uid}: no reminders, moved alerts or calendar alarms about it. "
          f"Undo with `logr mute --undo {args.uid}{ctx.ws_flag}`.")
    return 0


def _display_pref(key: str, value: str) -> str:
    return notify.mask_secret(value) if key in SECRET_PREF_KEYS else value


def cmd_prefs(args: argparse.Namespace, ctx: Ctx) -> int:
    values = ctx.prefs.all()
    width = max(len(k) for k in PREF_KEYS)
    for key, desc in PREF_KEYS.items():
        val = values.get(key)
        print(f"  {key:<{width}} {_display_pref(key, val) if val is not None else '(unset)'}")
        print(f"  {'':<{width}} {desc}")
    return 0


def _validate_pref(key: str, value: str, ctx: Ctx) -> str:
    if key == "tz":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise CliError(f"unknown timezone {value!r} (use an IANA name like Asia/Kolkata)", 2) from None
    elif key == "default_search":
        value = _norm_name(value)
        if ctx.searches.get(value) is None:
            raise CliError(f"no saved search {value!r}; create it with `logr search save {value} ...`", 2)
    elif key == "luma_near":
        places = [p.strip() for p in value.split(";") if p.strip()]
        if not places:
            raise CliError("luma_near needs at least one place", 2)
        for p in places:
            try:
                resolve_place(p)
            except ValueError as exc:
                raise CliError(str(exc), 2) from None
        value = ";".join(places)
    elif key in NOTIFY_PREF_KEYS:
        try:
            value = notify.validate_pref(key, value)
        except ValueError as exc:
            raise CliError(f"{key}: {exc}", 2) from None
    elif key in discovery.PREF_KEYS:  # the profile and the last look at Discover
        try:
            value = discovery.validate_pref(key, value)
        except ValueError as exc:
            raise CliError(f"{key}: {exc}", 2) from None
    elif key == workspaces.FEED_PREF:  # Phase 9.2
        try:
            value = workspaces.validate_feed_pref(value)
        except ValueError as exc:
            raise CliError(f"{key}: {exc}", 2) from None
    return value


def cmd_prefs_set(args: argparse.Namespace, ctx: Ctx) -> int:
    value = _validate_pref(args.key, " ".join(args.value).strip(), ctx)
    ctx.prefs.set(args.key, value)
    print(f"{args.key} = {_display_pref(args.key, value)}")
    return 0


def cmd_prefs_unset(args: argparse.Namespace, ctx: Ctx) -> int:
    print(f"{args.key} unset" if ctx.prefs.unset(args.key) else f"{args.key} was not set")
    return 0


# --- parser -------------------------------------------------------------------


def _positive_int(s: str) -> int:
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _months_arg(s: str) -> int:
    n = _positive_int(s)
    if n > stats.MONTHS_MAX:
        raise argparse.ArgumentTypeError(f"at most {stats.MONTHS_MAX}")
    return n


def _positive_float(s: str) -> float:
    try:
        n = float(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {s!r}") from None
    if not n > 0 or n == float("inf"):
        raise argparse.ArgumentTypeError("must be a positive number")
    return n


def _add_schedule_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--sync-every", type=_positive_float, default=6, metavar="HOURS",
                   help="sync all sources this often (default 6)")
    p.add_argument("--notify-every", type=_positive_float, default=15, metavar="MINUTES",
                   help="check for reminders to send this often (default 15)")


def _add_filter_args(p: argparse.ArgumentParser, src_choices: list[str]) -> None:
    p.add_argument("--source", "-s", action="append", choices=src_choices)
    p.add_argument("--mode", "-m", action="append", choices=[m.value for m in Mode])
    p.add_argument("--within", "-w", type=float, metavar="DAYS", help="only deadlines within N days")
    p.add_argument("--search", "-q", help="text match on title/organizer/location/themes")
    p.add_argument("--all", "-a", action="store_true", help="include closed, past and delisted listings")
    p.add_argument("--theme", action="append", metavar="T", help="match any of these themes (repeatable)")
    p.add_argument("--region", metavar="R", help="city or region (e.g. bengaluru) or a country code (us)")
    p.add_argument("--min-prize", type=float, metavar="USD", help="prize worth at least this many USD (approx.)")
    p.add_argument("--team-size", type=_positive_int, metavar="N", help="hackathons that allow a team of N")
    # Phase 8.2
    p.add_argument("--free", action="store_true", help="only events whose entry fee is known to be zero")
    p.add_argument("--kind", action="append", choices=[k.value for k in Kind],
                   help="hackathon, ideathon, quiz, case_study or other (repeatable)")
    p.add_argument("--country", metavar="CC",
                   help="two-letter country code: held there, or open only to people from a list including it")
    p.add_argument("--open-to", choices=list(OPEN_TO),
                   help="leave out events that say they don't admit you (unknown eligibility stays in)")
    p.add_argument("--include-invite-only", action="store_true", help="also show invite-only events")


def _add_ws_arg(p: argparse.ArgumentParser, need: Role = Role.EDITOR, inherited: bool = False) -> None:
    """``--ws NAME``: act on that workspace's board (Phase 9.2). ``inherited``:
    a subcommand's copy, which mustn't reset what its parent parsed."""
    p.add_argument("--ws", metavar="NAME", default=argparse.SUPPRESS if inherited else None,
                   help="a workspace's board instead of your own (its name or id)")
    if not inherited:
        p.set_defaults(ws_need=need)


def _add_listing_args(p: argparse.ArgumentParser) -> None:
    when = "YYYY-MM-DD (end of day) or 'YYYY-MM-DD HH:MM', display timezone"
    p.add_argument("--opens", metavar="WHEN", help=f"registration opens: {when}")
    p.add_argument("--closes", metavar="WHEN", help="registration closes")
    p.add_argument("--due", metavar="WHEN", help="submission deadline")
    p.add_argument("--starts", metavar="WHEN", help="the event starts")
    p.add_argument("--ends", metavar="WHEN", help="the event ends")
    p.add_argument("--mode", "-m", choices=[m.value for m in Mode])
    p.add_argument("--kind", choices=[k.value for k in Kind] + [_CLEAR])
    p.add_argument("--location", metavar="TEXT")
    p.add_argument("--organizer", metavar="TEXT")
    p.add_argument("--prize", metavar="TEXT", help='e.g. "$5,000" or "₹50,000"')
    p.add_argument("--theme", action="append", metavar="T", help="repeatable")
    p.add_argument("--team-min", type=int, metavar="N")
    p.add_argument("--team-max", type=int, metavar="N")


def _add_draft_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--yes", "-y", action="store_true", help="save the draft without asking")
    p.add_argument("--anyway", action="store_true", help="save it even though the draft says it isn't a hackathon")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="logr", description="Find hackathons and track their deadlines.")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"SQLite file (default {DEFAULT_DB}, or $LOGR_DB)")
    p.add_argument("--tz", default=None,
                   help="IANA timezone for display, e.g. Asia/Kolkata (default $LOGR_TZ, then pref tz, then local)")
    sub = p.add_subparsers(dest="cmd", required=True)
    src_choices = [s.value for s in CONNECTORS]
    status_choices = [s.value for s in Status]

    s = sub.add_parser("sync", help="fetch listings (and detail pages) from sources")
    s.add_argument("--source", "-s", action="append", choices=src_choices)
    s.add_argument("--no-enrich", action="store_true", help="listings only; skip detail-page requests")
    s.add_argument("--enrich-ttl", type=float, default=12, metavar="HOURS",
                   help="re-fetch a detail page after this long (default 12)")
    s.add_argument("--enrich-limit", type=int, default=150, metavar="N",
                   help="max detail requests per source per sync (default 150)")
    s.add_argument("--luma-near", action="append", metavar="PLACE",
                   help="also search Luma near a city (bengaluru, delhi, london...) or 'lat,lng'; "
                        "repeatable; default from $LOGR_LUMA_NEAR (';'-separated), then pref luma_near")
    s.set_defaults(fn=cmd_sync)

    ls = sub.add_parser("list", help="list hackathons by next deadline")
    _add_filter_args(ls, src_choices)
    ls.add_argument("--saved", metavar="NAME", help="start from a saved search; other flags override it")
    ls.add_argument("--no-prefs", action="store_true", help="ignore the default_search preference")
    ls.add_argument("--no-merge", action="store_true", help="don't merge the same hackathon across sources")
    ls.add_argument("--limit", "-n", type=int)
    ls.add_argument("--format", "-f", choices=["table", "json", "csv"], default="table")
    ls.add_argument("--verbose", "-v", action="store_true", help="show uid, url and other listings")
    # Phase 8.3
    ls.add_argument("--sort", choices=[x.replace("_", "-") for x in discovery.SORTS], default="deadline",
                    help="deadline (default), prize, newest (first seen), starts (soonest), participants, or "
                         "for-you (your skills, what you track and hide; with reasons)")
    ls.add_argument("--include-hidden", action="store_true", help="also show listings marked not interested")
    ls.add_argument("--new", action="store_true", help="only listings new since you last looked (--mark-seen)")
    ls.add_argument("--mark-seen", action="store_true",
                    help="afterwards, record this as your last look (what's new is measured from it)")
    ls.set_defaults(fn=cmd_list)

    ni = sub.add_parser("not-interested", help="hide a hackathon from your lists (--undo; no UID: list them)")
    ni.add_argument("uid", nargs="?", help="the listing's uid (`logr list -v` shows it); none: list hidden ones")
    ni.add_argument("--undo", action="store_true", help="show it in your lists again")
    ni.set_defaults(fn=cmd_not_interested)

    mu = sub.add_parser("mute", help="no reminders about a tracked hackathon (--undo; no UID: list them)")
    mu.add_argument("uid", nargs="?", help="a tracked hackathon's uid; none: list muted ones")
    mu.add_argument("--undo", action="store_true", help="get reminders about it again")
    _add_ws_arg(mu, need=Role.VIEWER)  # a mute is each member's own: viewers too
    mu.set_defaults(fn=cmd_mute)

    sh = sub.add_parser("show", help="details, timeline, date changes and your tracking for one hackathon")
    sh.add_argument("uid", help="e.g. devfolio:931ca9149c46417bb0526ce1eb44b920")
    _add_ws_arg(sh, need=Role.VIEWER)
    sh.set_defaults(fn=cmd_show)

    st = sub.add_parser("status", help="last sync result per source")
    st.set_defaults(fn=cmd_status)

    sv = sub.add_parser("serve", help="run the web dashboard and JSON API")
    sv.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--allow-remote", action="store_true",
                    help="allow a non-loopback --host in local auth mode (no sign-in: only on a network you trust)")
    sv.add_argument("--static", type=Path, metavar="DIR",
                    help="built dashboard to serve at / (default web/out if present)")
    sv.add_argument("--schedule", action="store_true",
                    help="also run scheduled syncs and reminders in this process (see `logr daemon`)")
    _add_schedule_args(sv)
    sv.set_defaults(fn=cmd_serve)

    dm = sub.add_parser("daemon", help="run scheduled syncs and reminders in the foreground (Ctrl-C to stop)")
    _add_schedule_args(dm)
    dm.set_defaults(fn=cmd_daemon)

    nt = sub.add_parser("notify", help="send due deadline reminders now (one pass)")
    nt.add_argument("--dry-run", action="store_true", help="show what would be sent; send and record nothing")
    nt.add_argument("--test", action="store_true", help="send a test message through your channels")
    nt.set_defaults(fn=cmd_notify)

    ic = sub.add_parser("ics", help="your tracked deadlines as an iCalendar (.ics) file")
    ic.add_argument("--output", "-o", type=Path, metavar="FILE", help="write to FILE instead of stdout")
    ic.set_defaults(fn=cmd_ics)

    bk = sub.add_parser("backup", help="copy the whole database to a file (safe while Logr is running)")
    bk.add_argument("dest", nargs="?", type=Path, metavar="FILE",
                    help="where to write it (default: backups/<db name>-<UTC time>.db next to the database)")
    bk.set_defaults(fn=cmd_backup)

    ex = sub.add_parser("export", help="one user's tracking, searches and preferences as JSON")
    ex.add_argument("--output", "-o", type=Path, metavar="FILE", help="write to FILE instead of stdout")
    ex.add_argument("--user", default=LOCAL_USER, metavar="ID", help="user id (default: local; e.g. github:123)")
    ex.set_defaults(fn=cmd_export)

    im = sub.add_parser("import", help="load a `logr export` file into a user")
    im.add_argument("file", type=Path, metavar="FILE")
    im.add_argument("--user", default=LOCAL_USER, metavar="ID", help="user id (default: local)")
    im.add_argument("--replace", action="store_true", help="delete the user's existing data first")
    im.set_defaults(fn=cmd_import)

    cs = sub.add_parser("check-sources", help="fetch one page from each source and check it still parses")
    cs.add_argument("--source", "-s", action="append", choices=src_choices)
    cs.add_argument("--format", choices=["text", "markdown"], default="text")
    cs.set_defaults(fn=cmd_check_sources)

    iv = sub.add_parser("invite", help="invite codes for new accounts (LOGR_SIGNUP=invite)")
    ivs = iv.add_subparsers(dest="invite_cmd", required=True)
    ic = ivs.add_parser("create", help="make a single-use invite link")
    ic.add_argument("--note", default="", help="who it's for (shown to admins)")
    ic.add_argument("--days", type=int, default=accounts.INVITE_DAYS, help="valid for (default 14, max 90)")
    ic.set_defaults(fn=cmd_invite_create)
    ivs.add_parser("ls", help="list invites").set_defaults(fn=cmd_invite_ls)
    ir = ivs.add_parser("rm", help="delete an invite")
    ir.add_argument("id", type=int)
    ir.set_defaults(fn=cmd_invite_rm)

    us = sub.add_parser("users", help="accounts (oauth mode): ls, disable, enable")
    uss = us.add_subparsers(dest="users_cmd", required=True)
    uss.add_parser("ls", help="list accounts").set_defaults(fn=cmd_users_ls)
    for name, disable, help_ in (("disable", True, "sign a user out everywhere and refuse their sign-ins"),
                                 ("enable", False, "let a disabled user sign in again")):
        p_ = uss.add_parser(name, help=help_)
        p_.add_argument("user_id", help="e.g. github:12345 (see `logr users ls`)")
        p_.set_defaults(fn=cmd_users_disable, disable=disable)

    pn = sub.add_parser("prune", help="delete old data (also runs after every scheduled sync)")
    pn.add_argument("--dry-run", action="store_true", help="only say what would be removed")
    pn.set_defaults(fn=cmd_prune)

    # Phase 10.3
    rd = sub.add_parser("rounds", help="Hack2skill rounds, read from tracked events' pages by the LLM extractor")
    rds = rd.add_subparsers(dest="rounds_cmd", required=True)
    rc = rds.add_parser("check", help="read the rounds of tracked Hack2skill events now (those due, or UID)")
    rc.add_argument("uid", nargs="?", help="one tracked Hack2skill listing, read even if it isn't due")
    rc.set_defaults(fn=cmd_rounds_check)

    fu = sub.add_parser("feed-url", help="calendar subscription URL (Google/Apple/Outlook)")
    fu.add_argument("--rotate", action="store_true", help="replace the secret token; the old URL stops working")
    fu.add_argument("--base", metavar="URL", help="server URL (default $LOGR_BASE_URL, then http://127.0.0.1:8000)")
    fu.set_defaults(fn=cmd_feed_url)

    # Phase 10.2 (c): personal access tokens (the browser extension's) and forwarded email
    tk = sub.add_parser("tokens", help="personal access tokens for the browser extension: create, ls, revoke")
    tks = tk.add_subparsers(dest="tokens_cmd", required=True)
    tkc = tks.add_parser("create", help="make a token (shown once)")
    tkc.add_argument("name", help="what it's for, e.g. \"Firefox on my laptop\"")
    tkc.add_argument("--days", type=_positive_int, default=None, metavar="N",
                     help=f"stop working after N days (at most {apitokens.MAX_DAYS}; default: until revoked)")
    tkl = tks.add_parser("ls", help="list tokens (never the tokens themselves)")
    tkr = tks.add_parser("revoke", help="stop a token at once")
    tkr.add_argument("id", type=int)
    for p_, fn in ((tkc, cmd_tokens_create), (tkl, cmd_tokens_ls), (tkr, cmd_tokens_revoke)):
        p_.add_argument("--user", default=LOCAL_USER, metavar="ID", help="whose (default: local; e.g. github:123)")
        p_.set_defaults(fn=fn)

    im_ = sub.add_parser("ingest-mail", help="read the forwarding mailbox once: forwarded emails become drafts")
    im_.set_defaults(fn=cmd_ingest_mail)

    # tracking
    tr = sub.add_parser("track", help="start tracking a hackathon")
    tr.add_argument("uid")
    tr.add_argument("--status", choices=status_choices, help="initial status (default interested)")
    _add_ws_arg(tr)
    tr.set_defaults(fn=cmd_track)

    ut = sub.add_parser("untrack", help=f"stop tracking: to the trash for {tracking.TRASH_DAYS} days (`logr restore`)")
    ut.add_argument("uid")
    ut.add_argument("--forever", action="store_true", help="delete it now, with its notes, team and checklist")
    _add_ws_arg(ut)
    ut.set_defaults(fn=cmd_untrack)

    # Phase 9.4: trash, archive, links and outcome; 9.5: portfolio
    rs = sub.add_parser("restore", help="bring an untracked hackathon back from the trash")
    rs.add_argument("uid")
    _add_ws_arg(rs)
    rs.set_defaults(fn=cmd_restore)
    tsh = sub.add_parser("trash", help="what you untracked, until it's deleted")
    _add_ws_arg(tsh, need=Role.VIEWER)
    tsh.set_defaults(fn=cmd_trash)
    ar = sub.add_parser("archive", help="put a tracked hackathon away (out of mine, reminders and the feed)")
    ar.add_argument("uid", nargs="?")
    ar.add_argument("--finished", action="store_true", help="archive every finished one (over, or won/lost/...)")
    ar.add_argument("--undo", action="store_true", help="unarchive UID")
    _add_ws_arg(ar)
    ar.set_defaults(fn=cmd_archive)
    lk = sub.add_parser("links", help="your demo, deck and submission links (https://; `none` clears one)")
    lk.add_argument("uid")
    lk.add_argument("--demo", metavar="URL")
    lk.add_argument("--deck", metavar="URL")
    lk.add_argument("--submission", metavar="URL")
    _add_ws_arg(lk)
    lk.set_defaults(fn=cmd_links)
    oc = sub.add_parser("outcome", help="placement, prize won, payout and results date (`none` clears one)")
    oc.add_argument("uid")
    oc.add_argument("--placement", metavar="TEXT", help='e.g. "2nd place" or "Best use of AI"')
    oc.add_argument("--prize", metavar="TEXT", help='what you won, e.g. "$500"')
    oc.add_argument("--payout", choices=[*tracking.PAYOUT_STATES, _CLEAR],
                    help="pending: you're reminded if it hasn't come 30 days after the results")
    oc.add_argument("--results", metavar="WHEN", help="when results came out: YYYY-MM-DD or 'YYYY-MM-DD HH:MM'")
    _add_ws_arg(oc)
    oc.set_defaults(fn=cmd_outcome)
    pf = sub.add_parser("portfolio", help="finished hackathons with outcome, links and team (Markdown or JSON)")
    pf.add_argument("-f", "--format", choices=["md", "json"], default="md")
    pf.add_argument("-o", "--output", metavar="FILE", help="write to FILE instead of stdout")
    _add_ws_arg(pf, need=Role.VIEWER)
    pf.set_defaults(fn=cmd_portfolio)

    mk = sub.add_parser("mark", help="set your status for a tracked hackathon")
    mk.add_argument("uid")
    mk.add_argument("status", choices=status_choices)
    mk.add_argument("--note", metavar="TEXT", help="why (kept in the status history)")
    _add_ws_arg(mk)
    mk.set_defaults(fn=cmd_mark)

    mi = sub.add_parser("mine", help="your tracked hackathons by next action")
    mi.add_argument("--status", action="append", choices=status_choices, help="only these statuses (repeatable)")
    mi.add_argument("--all", "-a", action="store_true", help="include won/lost/rejected/withdrawn")
    mi.add_argument("--archived", action="store_true", help="include archived ones")
    _add_ws_arg(mi, need=Role.VIEWER)
    mi.set_defaults(fn=cmd_mine)

    sa = sub.add_parser("stats", help="your record: entered, submitted and finished per month; wins and prizes")
    sa.add_argument("--months", type=_months_arg, default=stats.MONTHS_DEFAULT, metavar="N",
                    help=f"months to show, ending with this one (default {stats.MONTHS_DEFAULT}, "
                         f"at most {stats.MONTHS_MAX})")
    sa.add_argument("--json", action="store_true", help="print what GET /api/stats returns")
    _add_ws_arg(sa, need=Role.VIEWER)
    sa.set_defaults(fn=cmd_stats)

    no = sub.add_parser("note", help="append a timestamped note (--edit ID / --rm ID change one)")
    no.add_argument("uid")
    no.add_argument("text", nargs="*")
    # nargs="+": `--edit ID new text` (the text after the option; argparse before 3.12 won't
    # give it to the ``text`` positional)
    no.add_argument("--edit", nargs="+", metavar="ID TEXT", help="replace note ID's text (ids: `logr show UID`)")
    no.add_argument("--rm", type=int, metavar="ID", help="delete note ID")
    _add_ws_arg(no)
    no.set_defaults(fn=cmd_note)

    rp = sub.add_parser("repo", help="set (or --clear) the project repo URL")
    rp.add_argument("uid")
    rp.add_argument("url", nargs="?")
    rp.add_argument("--clear", action="store_true")
    _add_ws_arg(rp)
    rp.set_defaults(fn=cmd_repo)

    tm = sub.add_parser("team", help="add or remove a teammate")
    tm.add_argument("uid")
    tm.add_argument("action", choices=["add", "rm"])
    tm.add_argument("name", nargs="+")
    _add_ws_arg(tm)
    tm.set_defaults(fn=cmd_team)

    td = sub.add_parser("todo", help="checklist: add, edit, done, undo, rm")
    td.add_argument("uid")
    tds = td.add_subparsers(dest="action", required=True)
    tda = tds.add_parser("add", help="add an item")
    tda.add_argument("text", nargs="+")
    tda.add_argument("--due", metavar="WHEN", help="YYYY-MM-DD (end of day) or 'YYYY-MM-DD HH:MM', display timezone")
    _add_ws_arg(tda, inherited=True)
    for action, help_ in (("done", "mark done"), ("undo", "mark not done"), ("rm", "delete")):
        x = tds.add_parser(action, help=help_)
        x.add_argument("id", type=int)
        _add_ws_arg(x, inherited=True)
    tde = tds.add_parser("edit", help="change an item's text and/or due date")  # Phase 9.4
    tde.add_argument("id", type=int)
    tde.add_argument("text", nargs="*")
    tde.add_argument("--due", metavar="WHEN", help="YYYY-MM-DD or 'YYYY-MM-DD HH:MM'; `none` clears it")
    _add_ws_arg(tde, inherited=True)
    _add_ws_arg(td)
    td.set_defaults(fn=cmd_todo)

    # shared workspaces (Phase 9.2)
    ws = sub.add_parser("ws", help="shared workspaces: ls, create, rename, invite, join, leave, members")
    wss = ws.add_subparsers(dest="ws_cmd", required=True)
    wss.add_parser("ls", help="your workspaces").set_defaults(fn=cmd_ws_ls)
    wc = wss.add_parser("create", help="make a workspace (you're its owner)")
    wc.add_argument("name", nargs="+")
    wc.set_defaults(fn=cmd_ws_create)
    wr = wss.add_parser("rename", help="rename a workspace you own")
    wr.add_argument("workspace", help="its name or id")
    wr.add_argument("new_name", nargs="+")
    wr.set_defaults(fn=cmd_ws_rename)
    wi = wss.add_parser("invite", help="make an invite link (shown once; works for 7 days)")
    wi.add_argument("workspace", help="its name or id")
    wi.add_argument("--role", choices=["editor", "viewer"], default="editor", help="what they join as (default editor)")
    wi.add_argument("--multi", action="store_true", help="anyone with the link may join (default: one person)")
    wi.add_argument("--base", metavar="URL", help="server URL (default $LOGR_BASE_URL, then http://127.0.0.1:8000)")
    wi.set_defaults(fn=cmd_ws_invite)
    wj = wss.add_parser("join", help="join with an invite link (or, after --, its token)")
    wj.add_argument("link")
    wj.set_defaults(fn=cmd_ws_join)
    wl = wss.add_parser("leave", help="leave a workspace (its owner hands it over first)")
    wl.add_argument("workspace", help="its name or id")
    wl.set_defaults(fn=cmd_ws_leave)
    wm = wss.add_parser("members", help="who's in a workspace, and their roles")
    wm.add_argument("workspace", help="its name or id")
    wm.set_defaults(fn=cmd_ws_members)

    # hackathons added by hand
    ad = sub.add_parser("add", help="add a hackathon by hand (only you see it), or read one from a page or text")
    ad.add_argument("title", nargs="?", help="its name (with --from: replaces the draft's)")
    ad.add_argument("url", nargs="?", help="its page, https:// only (with --from: replaces the draft's)")
    _add_listing_args(ad)
    ad.add_argument("--from", dest="source", metavar="URL|-",
                    help="read it from a page, or from text on stdin (-), with the AI provider set in LOGR_LLM_*: "
                         "shows a draft to confirm. For LinkedIn, paste the text")
    _add_draft_args(ad)
    ad.set_defaults(fn=cmd_add)
    # Phase 10.1: drafts read from a page or text, waiting to be confirmed
    dr = sub.add_parser("drafts", help="hackathons read from a page or text: ls, show, save, discard")
    dr.set_defaults(fn=cmd_drafts)
    drs = dr.add_subparsers(dest="drafts_cmd")
    drs.add_parser("ls", help="your drafts, newest first").set_defaults(fn=cmd_drafts)
    dsh = drs.add_parser("show", help="a draft's fields, with confidence and the words they were read from")
    dsh.add_argument("id", type=int)
    dsh.set_defaults(fn=cmd_drafts_show)
    dsv = drs.add_parser("save", help="save a draft as a hackathon added by hand (logr add's options change it)")
    dsv.add_argument("id", type=int)
    dsv.add_argument("--title")
    dsv.add_argument("--url")
    _add_listing_args(dsv)
    _add_draft_args(dsv)
    dsv.set_defaults(fn=cmd_drafts_save)
    ddi = drs.add_parser("discard", help="drop a draft")
    ddi.add_argument("id", type=int)
    ddi.set_defaults(fn=cmd_drafts_discard)
    ed = sub.add_parser("edit", help="change a hackathon you added (`none` clears a field)")
    ed.add_argument("uid")
    ed.add_argument("--title")
    ed.add_argument("--url")
    _add_listing_args(ed)
    ed.set_defaults(fn=cmd_edit)
    rm = sub.add_parser("remove", help="delete a hackathon you added, with your tracking of it")
    rm.add_argument("uid")
    rm.set_defaults(fn=cmd_remove)

    # saved searches
    se = sub.add_parser("search", help="saved searches: save, ls, rm, alert")
    ses = se.add_subparsers(dest="search_cmd", required=True)
    sv = ses.add_parser("save", help="save filters under a name (same flags as list)")
    sv.add_argument("name")
    _add_filter_args(sv, src_choices)
    sv.add_argument("--alert", choices=ALERTS, default=None,
                    help="send new matches as a digest: after each sync, daily or weekly (default: as it was; off)")
    sv.set_defaults(fn=cmd_search_save)
    sa = ses.add_parser("alert", help="digests of new matches for a saved search: off, instant, daily, weekly")
    sa.add_argument("name")
    sa.add_argument("level", choices=ALERTS)
    sa.set_defaults(fn=cmd_search_alert)
    ses.add_parser("ls", help="list saved searches").set_defaults(fn=cmd_search_ls)
    sr = ses.add_parser("rm", help="delete a saved search")
    sr.add_argument("name")
    sr.set_defaults(fn=cmd_search_rm)

    # preferences
    pr = sub.add_parser("prefs", help="show or change preferences")
    pr.set_defaults(fn=cmd_prefs)
    prs = pr.add_subparsers(dest="prefs_cmd")
    ps = prs.add_parser("set", help="set a preference")
    ps.add_argument("key", choices=list(PREF_KEYS))
    ps.add_argument("value", nargs="+")
    ps.set_defaults(fn=cmd_prefs_set)
    pu = prs.add_parser("unset", help="clear a preference")
    pu.add_argument("key", choices=list(PREF_KEYS))
    pu.set_defaults(fn=cmd_prefs_unset)

    llmcli.add_commands(sub)  # Phase 10.1: logr llm status / test
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        enabled_sources()  # a typo in LOGR_SOURCES stops every command, before anything is shown
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    store = Store(args.db)
    try:
        return args.fn(args, Ctx(args, store))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except limits.LimitReached as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())

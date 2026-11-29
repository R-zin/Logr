"""Command-line interface.

Discovery: ``logr sync``, ``logr list``, ``logr show``, ``logr status`` (sync status).
Tracking: ``logr track/untrack/mark/mine/note/repo/team/todo``.
Saved searches and preferences: ``logr search ...``, ``logr prefs ...``.
Reminders and calendar: ``logr notify``, ``logr daemon``, ``logr ics``, ``logr feed-url``.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import signal
import sys
import threading
from datetime import datetime, timedelta, timezone, tzinfo
from functools import cached_property
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from logr import ics, notify
from logr.dedupe import Listing, group
from logr.models import Hackathon, Mode, Source, utcnow
from logr.scheduler import Scheduler, resolve_admins
from logr.searches import LOCAL_USER, PREF_KEYS, SECRET_PREF_KEYS, Filter, Preferences, SavedSearches
from logr.sources import CONNECTORS
from logr.sources.luma import resolve_place
from logr.store import Store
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
    s = dt.astimezone(tz).strftime("%d %b %Y %H:%M")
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


def _sort_key(h: Hackathon, now: datetime) -> tuple[int, datetime]:
    nd = h.next_deadline(now)
    if nd:
        return (0, nd.at)
    return (1, h.starts_at or h.ends_at or datetime.max.replace(tzinfo=now.tzinfo))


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
    out = [lst for lst in listings if f.matches(lst.primary, now)]
    return sorted(out, key=lambda lst: _sort_key(lst.primary, now))


def _src_label(lst: Listing) -> str:
    return "+".join(s.value for s in lst.sources) if len(lst.sources) <= 2 else f"{lst.sources[0]}+{len(lst.sources) - 1}"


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
        return self._best_by_uid.get(uid) or self.store.get(uid)

    @cached_property
    def tracker(self) -> Tracker:
        return Tracker(self.store.db)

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
        return {t.uid: t for t in self.tracker.all()}

    def require_tracked(self, uid: str) -> Tracked:
        t = self.tracker.get(uid)
        if t is None:
            raise CliError(f"not tracking {uid}; start with `logr track {uid}`")
        return t


def _parse_due(text: str, tz: tzinfo | None) -> datetime:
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
        local = dt.replace(tzinfo=tz) if tz is not None else dt.astimezone()
        return local.astimezone(timezone.utc)
    raise CliError(f"bad --due {text!r}; use YYYY-MM-DD or 'YYYY-MM-DD HH:MM'", 2)


def _norm_name(name: str) -> str:
    return name.strip().lower()


# --- discovery ----------------------------------------------------------------


def cmd_sync(args: argparse.Namespace, ctx: Ctx) -> int:
    sources = [Source(s) for s in args.source] if args.source else None
    places = list(args.luma_near or [])
    if not places:
        raw = os.environ.get("LOGR_LUMA_NEAR") or ctx.prefs.get("luma_near") or ""
        places = [p for p in raw.split(";") if p.strip()]
    try:
        for p in places:
            resolve_place(p)
    except ValueError as exc:
        raise CliError(str(exc), 2) from None
    opts = SyncOptions(
        enrich=not args.no_enrich,
        enrich_ttl=timedelta(hours=args.enrich_ttl),
        enrich_limit=args.enrich_limit,
        connector_opts={Source.LUMA: {"places": places}},
    )
    reports = sync(ctx.store, sources, options=opts)
    failed = 0
    for r in reports:
        if r.error:
            failed += 1
            print(f"  ✗ {r.source:<11} {r.error}")
            continue
        res = r.result
        extra = ""
        if r.enriched or r.enrich_errors:
            extra += f" · {r.enriched} detail pages" + (f" ({r.enrich_errors} failed)" if r.enrich_errors else "")
        if r.delisted:
            extra += f" · {r.delisted} delisted"
        print(f"  ✓ {r.source:<11} {r.fetched:>4} fetched · {res.created} new · {res.updated} updated{extra}")
        for uid, f, old, new in res.date_changes:
            print(f"      ↳ {uid}: {f} {old or '—'} → {new or '—'}")
    return 1 if failed == len(reports) else 0


def _filter_from_args(args: argparse.Namespace) -> Filter:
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


def cmd_list(args: argparse.Namespace, ctx: Ctx) -> int:
    now = utcnow()
    saved_name, base = _base_filter(args, ctx)
    f = _filter_from_args(args)
    if base is not None:
        f = base.merged(f)
    rows = select(ctx.store.all(f.sources, include_delisted=f.include_closed), now=now,
                  merge=not args.no_merge, filter=f)
    if args.limit:
        rows = rows[: args.limit]
    tracked = ctx.tracked_map()

    def tracked_of(lst: Listing) -> Tracked | None:
        return next((tracked[h.uid] for h in lst.all if h.uid in tracked), None)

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
    using = f"Saved search '{saved_name}': {base.describe()}." if saved_name and base is not None else ""
    if not rows:
        print("No hackathons match. Run `logr sync` first, or widen the filters.")
        if using:
            print(using + (" Use --no-prefs to ignore it." if args.saved is None else ""))
        return 0
    print(f"{'NEXT DEADLINE':<22} {'IN':>8}  {'SOURCE':<16} {'MODE':<7} TITLE")
    for lst in rows:
        h = lst.primary
        nd = h.next_deadline(now)
        when, left = (_fmt_dt(nd.at, tz, nd.approximate), _fmt_delta(nd.at, now)) if nd else ("—", "")
        title = ("★ " if tracked_of(lst) else "") + h.title
        print(f"{when:<22} {left:>8}  {_src_label(lst):<16} {h.mode:<7} {_clip(title, 60)}")
        if args.verbose:
            kind = nd.label if nd else "no deadline published"
            print(f"{'':<50}{kind} · {h.uid} · {h.url}")
            for o in lst.others:
                print(f"{'':<50}also on {o.source}: {o.url}")
    merged = sum(len(lst.others) for lst in rows)
    note = f" ({merged} duplicate listing(s) merged)" if merged else ""
    star = " '★' = tracked." if any(tracked_of(lst) for lst in rows) else ""
    print(f"\n{len(rows)} hackathon(s){note}. '~' = approximate.{star} Times in {ctx.tz_label}.")
    if using:
        print(using + (" Use --no-prefs to ignore it." if args.saved is None else ""))
    return 0


def _print_tracking(t: Tracked, h: Hackathon | None, ctx: Ctx) -> None:
    tz, now = ctx.tz, utcnow()
    print("  Tracking:")
    print(f"    {'Status':<18} {t.status}  (tracking since {_fmt_dt(t.added_at, tz)})")
    na = next_action(ctx.best(t.uid) if h is not None else None, t, now)
    if na:
        print(f"    {'Next action':<18} {na.label}, {_fmt_dt(na.at, tz, na.approximate)} (in {_fmt_delta(na.at, now)})")
    if t.team:
        print(f"    {'Team':<18} {', '.join(t.team)}")
    if t.repo_url:
        print(f"    {'Repo':<18} {t.repo_url}")
    if t.checklist:
        print("    Checklist:")
        for it in t.checklist:
            due = f"  (due {_fmt_dt(it.due_at, tz)})" if it.due_at else ""
            print(f"      #{it.id:<4} [{'x' if it.done else ' '}] {it.text}{due}")
    if t.notes:
        print("    Notes:")
        for line in t.notes.splitlines():
            print(f"      {line}")
    hist = ctx.tracker.history(t.uid)
    if hist:
        print("    Status history:")
        for c in hist:
            note = f"  ({c.note})" if c.note else ""
            print(f"      {_fmt_dt(c.changed_at, tz)}  {c.old or '—'} → {c.new}{note}")


def cmd_show(args: argparse.Namespace, ctx: Ctx) -> int:
    store = ctx.store
    h = store.get(args.uid)
    t = ctx.tracker.get(args.uid)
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
    ]:
        if val not in (None, "—"):
            print(f"  {label:<20} {val}")
    nd = h.next_deadline()
    if nd:
        print(f"  {'Next deadline':<20} {nd.label}, {_fmt_dt(nd.at, tz, nd.approximate)} (in {_fmt_delta(nd.at, utcnow())})")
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
        print("  Date changes:")
        for r in hist:
            print(f"    {r['changed_at'][:16]}  {r['field']}: {r['old_value'] or '—'} → {r['new_value'] or '—'}")
    if t:
        _print_tracking(t, h, ctx)
    return 0


DEFAULT_WEB_DIR = Path(__file__).resolve().parents[2] / "web" / "out"


def cmd_serve(args: argparse.Namespace, ctx: Ctx) -> int:
    try:
        from logr.api import run  # needs the [web] extra
    except ImportError as exc:
        raise CliError(f"the web server needs extra packages: pip install -e '.[web]' ({exc.name} missing)") from None
    static = args.static or (DEFAULT_WEB_DIR if DEFAULT_WEB_DIR.is_dir() else None)
    if static is None:
        print("note: no built dashboard found (web/out); serving the API only. "
              "Build it with: cd web && npm install && npm run build", file=sys.stderr)
    ctx.store.close()  # the server opens its own connection per request
    sched = _make_scheduler(args) if args.schedule else None
    if sched is not None:
        _setup_logging()
        sched.start()
    try:
        run(args.db, host=args.host, port=args.port, static_dir=static)
    finally:
        if sched is not None:
            sched.stop(timeout=10)
    return 0


# --- scheduler, notifications, calendar ---------------------------------------


def _setup_logging() -> None:
    root = logging.getLogger("logr")
    if not root.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(h)
        root.setLevel(logging.INFO)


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
                     notify_every=timedelta(minutes=args.notify_every))


def _wait_for_shutdown() -> None:
    """Block until SIGINT/SIGTERM (or Ctrl-C)."""
    done = threading.Event()
    old: dict[int, object] = {}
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
    ctx.store.close()  # each job opens its own Store
    sched = _make_scheduler(args)
    _setup_logging()
    sched.start()
    print(f"logr daemon: syncing every {args.sync_every:g}h, notifying every {args.notify_every:g}min "
          f"(db {args.db}). Ctrl-C to stop.", file=sys.stderr)
    try:
        _wait_for_shutdown()
    finally:
        print("logr daemon: shutting down...", file=sys.stderr)
        if not sched.stop(timeout=30):
            print("logr daemon: a job is still running; exiting anyway", file=sys.stderr)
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
    else:
        print(f"Notification pass: {rep.users} user(s), {rep.sent} sent, {len(rep.failed)} failed.")
    for f in rep.failed:
        print(f"  ✗ {f}")
    for s in rep.skipped_unconfigured:
        print(f"  - not configured on this server: {s}")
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


# --- Phase 6: adding hackathons by hand (pasted posts, links) ----------------

_FIELD_LABEL = {
    "registration_opens_at": "Registration opens", "registration_closes_at": "Registration closes",
    "submission_deadline": "Submission due", "starts_at": "Starts", "ends_at": "Ends",
}


def _print_candidate(imp_id: int | None, cand, ctx: Ctx) -> None:
    h, tz = cand.hackathon, ctx.tz
    head = f"{h.title}  (confidence: {cand.confidence})"
    print(head if imp_id is None else f"#{imp_id}  {head}")
    for label, val in [("Link", h.url or None), ("Organizer", h.organizer),
                       ("Mode", f"{h.mode}" + (f" · {h.location}" if h.location else "")),
                       ("Prize", h.prize), ("Themes", ", ".join(h.themes) or None),
                       ("Team size", f"{h.team_size_min or '?'}–{h.team_size_max or '?'}"
                        if (h.team_size_min or h.team_size_max) else None)]:
        if val:
            print(f"  {label:<20} {val}")
    for f, label in _FIELD_LABEL.items():
        at = getattr(h, f)
        if at:
            quote = cand.evidence.get(f)
            print(f"  {label:<20} {_fmt_dt(at, tz, h.is_approx(f)):<20}" + (f'  ← "{_clip(quote, 60)}"' if quote else ""))
    for r in h.rounds:
        print(f"  Round                {r.name}: {_fmt_dt(r.starts_at, tz)} → {_fmt_dt(r.ends_at, tz)}")
    if cand.notes:
        print(f"  Note: {cand.notes}")
    for w in cand.warnings:
        print(f"  ⚠ {w}")


def _imports(ctx: Ctx):
    from logr.imports import Imports
    return Imports(ctx.store.db)


def cmd_add(args: argparse.Namespace, ctx: Ctx) -> int:
    from logr import extract
    from logr.imports import HOURLY_LIMIT

    now = utcnow()
    imps = _imports(ctx)
    try:
        if args.title:
            if args.text or args.file or args.stdin:
                raise CliError("use either --title/--deadline (typed in) or pasted text, not both", 2)
            cand = extract.manual_candidate(title=args.title, url=args.url, deadline=args.deadline,
                                            tz_name=args.deadline_tz or ctx.tz_name,
                                            field_name=args.deadline_field, now=now)
            used_ai = False
        else:
            if args.file:
                text = args.file.read_text(encoding="utf-8")
            elif args.stdin:
                text = sys.stdin.read()
            else:
                text = args.text
            if text:
                st = extract.prepare_text(text, url=args.url)
            elif args.url:
                from logr.http import Http
                http = Http()
                try:
                    st = extract.fetch_page(args.url, http)
                finally:
                    http.close()
            else:
                raise CliError("give a link, --text, --file or --stdin (or --title for a manual entry)", 2)
            if imps.ai_calls_last_hour(now) >= HOURLY_LIMIT:
                raise CliError(f"reached {HOURLY_LIMIT} AI reads in the last hour; try again later")
            cand = extract.Extractor().extract(st, now=now, default_tz=ctx.tz_name)
            used_ai = True
    except extract.ExtractionError as exc:
        raise CliError(str(exc)) from None
    except ImportError as exc:  # the anthropic package isn't installed
        raise CliError(f"reading posts needs the AI extra: pip install -e '.[ai]' ({exc.name} missing)") from None

    imp = imps.add(cand, used_ai=used_ai, now=now)
    _print_candidate(None, cand, ctx)
    if not args.yes:
        if not sys.stdin.isatty() or args.stdin:
            print(f"\nNot saved yet. Review and save with `logr imports confirm {imp.id}` "
                  f"(or discard with `logr imports discard {imp.id}`).")
            return 0
        answer = input("\nSave this hackathon? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print(f"Kept as import #{imp.id}; `logr imports confirm {imp.id}` saves it later.")
            return 0
    return _confirm(imps, imp.id, ctx, edits={}, track=args.track, attach=args.attach)


def _confirm(imps, imp_id: int, ctx: Ctx, *, edits: dict, track: str | None, attach: str | None) -> int:
    from logr.imports import ImportProblem

    try:
        uid = imps.confirm(ctx.store, imp_id, edits=edits, track=Status(track) if track else None, attach_to=attach)
    except KeyError:
        raise CliError(f"no import #{imp_id}") from None
    except ImportProblem as exc:
        raise CliError(str(exc)) from None
    verb = "Added the dates to" if attach else "Saved"
    print(f"{verb} {_label(uid, ctx.store.get(uid))}" + (f" — tracking as {track}" if track else ""))
    return 0


def _parse_sets(pairs: list[str] | None, ctx: Ctx) -> dict:
    """--set field=value; dates are read in the display timezone like `todo --due`."""
    out: dict = {}
    for pair in pairs or []:
        key, sep, val = pair.partition("=")
        key, val = key.strip(), val.strip()
        if not sep:
            raise CliError(f"--set needs field=value, got {pair!r}", 2)
        if key in _FIELD_LABEL:
            out[key] = _parse_due(val, ctx.tz).isoformat() if val else None
        elif key == "themes":
            out[key] = [t.strip() for t in val.split(",") if t.strip()]
        elif key in ("team_size_min", "team_size_max"):
            out[key] = int(val) if val else None
        else:
            out[key] = val or None
    return out


def cmd_imports_ls(args: argparse.Namespace, ctx: Ctx) -> int:
    items = _imports(ctx).list(None if args.all else "pending")
    if not items:
        print("No imports waiting for review. Add one with `logr add <link>` or `logr add --text ...`.")
        return 0
    for imp in items:
        state = "" if imp.status == "pending" else f"  [{imp.status}" + (f" → {imp.saved_uid}" if imp.saved_uid else "") + "]"
        _print_candidate(imp.id, imp.candidate, ctx)
        if state:
            print(state)
        print()
    return 0


def cmd_imports_confirm(args: argparse.Namespace, ctx: Ctx) -> int:
    return _confirm(_imports(ctx), args.id, ctx, edits=_parse_sets(args.set, ctx), track=args.track, attach=args.attach)


def cmd_imports_discard(args: argparse.Namespace, ctx: Ctx) -> int:
    if not _imports(ctx).discard(args.id):
        raise CliError(f"no pending import #{args.id}")
    print(f"Discarded import #{args.id}")
    return 0


def cmd_recommend(args: argparse.Namespace, ctx: Ctx) -> int:
    from logr.dedupe import best_records
    from logr.recommend import recommend

    now = utcnow()
    every = ctx.store.all(include_delisted=True)
    suggestions, profile = recommend(
        ctx.store.all(), ctx.tracker.all(), now=now, skills=ctx.prefs.get("skills"),
        limit=args.limit, best_records=best_records(every))
    if args.format == "json":
        json.dump([{"uid": sg.hackathon.uid, "title": sg.hackathon.title, "url": sg.hackathon.url,
                    "score": sg.score, "reasons": sg.reasons,
                    "next_deadline": (lambda d: d and {"label": d.label, "at": d.at.isoformat(),
                                                       "approximate": d.approximate})(sg.hackathon.next_deadline(now))}
                   for sg in suggestions], sys.stdout, indent=2)
        print()
        return 0
    if profile.empty:
        print("Tip: tell Logr what you like to build so suggestions fit you:\n"
              "  logr prefs set skills \"AI, web3, healthcare\"\n"
              "Until then these are simply the best-prized hackathons you can still make.\n")
    if not suggestions:
        print("Nothing to suggest right now. Run `logr sync` to fetch hackathons.")
        return 0
    for i, sg in enumerate(suggestions, 1):
        h = sg.hackathon
        nd = h.next_deadline(now)
        when = f"{nd.label} {_fmt_dt(nd.at, ctx.tz, nd.approximate)} (in {_fmt_delta(nd.at, now)})" if nd else ""
        print(f"{i:>2}. {h.title}  [{_src_label(sg.listing)}, {h.mode}]")
        print(f"    {when}")
        if sg.reasons:
            print(f"    why: {'; '.join(sg.reasons)}")
        if args.verbose:
            print(f"    {h.uid} · {h.url}")
    basis = (f"your skills ({', '.join(profile.skills)})" if profile.skills else "") + \
            (" and " if profile.skills and profile.history else "") + \
            (f"{profile.history} hackathon(s) you track" if profile.history else "")
    if basis:
        print(f"\nBased on {basis}. Track one with `logr track UID` (see -v for uids).")
    return 0


def cmd_track(args: argparse.Namespace, ctx: Ctx) -> int:
    h = ctx.store.get(args.uid)
    if h is None:
        raise CliError(f"no hackathon {args.uid!r} in the database (see `logr list -v` for uids)")
    existing = ctx.tracker.get(args.uid)
    if existing:
        print(f"Already tracking {_label(args.uid, h)} — status: {existing.status}")
        if args.status and Status(args.status) != existing.status:
            print(f"Use `logr mark {args.uid} {args.status}` to change it.")
        return 0
    t = ctx.tracker.track(args.uid, Status(args.status or Status.INTERESTED))
    print(f"★ Tracking {_label(args.uid, h)} — status: {t.status}")
    return 0


def cmd_untrack(args: argparse.Namespace, ctx: Ctx) -> int:
    if not ctx.tracker.untrack(args.uid):
        raise CliError(f"not tracking {args.uid}")
    print(f"Stopped tracking {_label(args.uid, ctx.store.get(args.uid))}")
    return 0


def cmd_mark(args: argparse.Namespace, ctx: Ctx) -> int:
    old = ctx.require_tracked(args.uid).status
    new = Status(args.status)
    if old == new:
        print(f"{args.uid} is already {new}")
        return 0
    ctx.tracker.set_status(args.uid, new, args.note)
    print(f"{_label(args.uid, ctx.store.get(args.uid))}: {old} → {new}")
    return 0


def cmd_mine(args: argparse.Namespace, ctx: Ctx) -> int:
    now = utcnow()
    statuses = [Status(s) for s in args.status] if args.status else None
    items = ctx.tracker.all(statuses)
    hidden = 0
    if not args.all and not statuses:
        hidden = sum(1 for t in items if t.status in TERMINAL)
        items = [t for t in items if t.status not in TERMINAL]
    if not items:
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
        h = ctx.store.get(t.uid)
        rows.append((t, h, next_action(ctx.best(t.uid) if h else None, t, now)))
    far = datetime.max.replace(tzinfo=timezone.utc)
    rows.sort(key=lambda r: (r[2] is None, r[2].at if r[2] else far))
    print(f"{'STATUS':<12} {'NEXT ACTION':<28} {'WHEN':<22} {'IN':>8}  TITLE")
    for t, h, na in rows:
        label, when, left = (na.label, _fmt_dt(na.at, tz, na.approximate), _fmt_delta(na.at, now)) if na else ("—", "—", "")
        print(f"{t.status:<12} {_clip(label, 28):<28} {when:<22} {left:>8}  {_clip(h.title if h else t.uid, 60)}")
    extra = f" ({hidden} finished hidden; --all to show)" if hidden else ""
    print(f"\n{len(rows)} tracked{extra}. Times in {ctx.tz_label}.")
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
    ctx.require_tracked(args.uid)
    _tracker_call(ctx.tracker.append_note, args.uid, " ".join(args.text))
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


# --- saved searches & preferences ---------------------------------------------


def cmd_search_save(args: argparse.Namespace, ctx: Ctx) -> int:
    f = _filter_from_args(args)
    if f.is_empty():
        raise CliError("nothing to save; give at least one filter (e.g. -m online, --theme ai, -w 14)", 2)
    try:
        ctx.searches.save(args.name, f)
    except ValueError as exc:
        raise CliError(str(exc), 2) from None
    print(f"Saved search '{_norm_name(args.name)}': {f.describe()}")
    return 0


def cmd_search_ls(args: argparse.Namespace, ctx: Ctx) -> int:
    rows = ctx.searches.all()
    if not rows:
        print("No saved searches. Create one with `logr search save NAME [filters]`.")
        return 0
    default = ctx.prefs.get("default_search")
    width = max(len(n) for n, _ in rows)
    for name, f in rows:
        mark = "  (default)" if default and _norm_name(default) == name else ""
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


NOTIFY_PREF_KEYS = frozenset({"notify_email", "notify_telegram_chat", "notify_discord_webhook", "remind_offsets"})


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
    elif key == "skills":
        from logr.recommend import normalize_skills
        try:
            value = normalize_skills(value)
        except ValueError as exc:
            raise CliError(f"skills: {exc}", 2) from None
    elif key in NOTIFY_PREF_KEYS:
        try:
            value = notify.validate_pref(key, value)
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
    p.add_argument("--region", metavar="R", help="city/region in the location, e.g. bengaluru")
    p.add_argument("--min-prize", type=float, metavar="USD", help="prize worth at least this many USD (approx.)")
    p.add_argument("--team-size", type=_positive_int, metavar="N", help="hackathons that allow a team of N")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="logr", description="Find hackathons and track their deadlines.")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"SQLite file (default {DEFAULT_DB}, or $LOGR_DB)")
    p.add_argument("--tz", default=None,
                   help="IANA timezone for display, e.g. Asia/Kolkata (default $LOGR_TZ, then pref tz, then local)")
    sub = p.add_subparsers(dest="cmd", required=True)
    src_choices = [s.value for s in CONNECTORS]
    filter_src_choices = [s.value for s in Source]  # list/search also cover hand-added hackathons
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
    _add_filter_args(ls, filter_src_choices)
    ls.add_argument("--saved", metavar="NAME", help="start from a saved search; other flags override it")
    ls.add_argument("--no-prefs", action="store_true", help="ignore the default_search preference")
    ls.add_argument("--no-merge", action="store_true", help="don't merge the same hackathon across sources")
    ls.add_argument("--limit", "-n", type=int)
    ls.add_argument("--format", "-f", choices=["table", "json", "csv"], default="table")
    ls.add_argument("--verbose", "-v", action="store_true", help="show uid, url and other listings")
    ls.set_defaults(fn=cmd_list)

    sh = sub.add_parser("show", help="details, timeline, date changes and your tracking for one hackathon")
    sh.add_argument("uid", help="e.g. devfolio:931ca9149c46417bb0526ce1eb44b920")
    sh.set_defaults(fn=cmd_show)

    st = sub.add_parser("status", help="last sync result per source")
    st.set_defaults(fn=cmd_status)

    sv = sub.add_parser("serve", help="run the web dashboard and JSON API")
    sv.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    sv.add_argument("--port", type=int, default=8000)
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

    fu = sub.add_parser("feed-url", help="calendar subscription URL (Google/Apple/Outlook)")
    fu.add_argument("--rotate", action="store_true", help="replace the secret token; the old URL stops working")
    fu.add_argument("--base", metavar="URL", help="server URL (default $LOGR_BASE_URL, then http://127.0.0.1:8000)")
    fu.set_defaults(fn=cmd_feed_url)

    rc = sub.add_parser("recommend", help="open hackathons that fit what you track and your skills")
    rc.add_argument("--limit", "-n", type=int, default=10)
    rc.add_argument("--format", "-f", choices=["table", "json"], default="table")
    rc.add_argument("--verbose", "-v", action="store_true", help="show uid and url")
    rc.set_defaults(fn=cmd_recommend)

    # Phase 6: add by hand
    ad = sub.add_parser("add", help="add a hackathon from a pasted post (e.g. LinkedIn) or a link, read by AI")
    ad.add_argument("url", nargs="?", help="link to the post or page (LinkedIn links: paste the text with --text too)")
    src = ad.add_mutually_exclusive_group()
    src.add_argument("--text", help="the post's text")
    src.add_argument("--file", type=Path, help="read the post's text from a file")
    src.add_argument("--stdin", action="store_true", help="read the post's text from standard input")
    ad.add_argument("--title", help="skip the AI: add by hand with this title (plus --deadline)")
    ad.add_argument("--deadline", help="with --title: 'YYYY-MM-DD' (end of day) or 'YYYY-MM-DD HH:MM'")
    ad.add_argument("--deadline-tz", metavar="ZONE", help="timezone of --deadline (default: display timezone)")
    ad.add_argument("--deadline-field", default="registration_closes_at",
                    choices=["registration_closes_at", "submission_deadline", "starts_at"])
    ad.add_argument("--track", nargs="?", const="interested", choices=status_choices, metavar="STATUS",
                    help="also start tracking it (default status interested)")
    ad.add_argument("--attach", metavar="UID", help="add the dates to an existing listing instead (e.g. a Hack2skill event)")
    ad.add_argument("--yes", "-y", action="store_true", help="save without asking")
    ad.set_defaults(fn=cmd_add)

    im = sub.add_parser("imports", help="hackathons added by hand that are waiting for review")
    im_sub = im.add_subparsers(dest="imports_cmd")
    im_ls = im_sub.add_parser("ls", help="list imports waiting for review")
    im_ls.add_argument("--all", "-a", action="store_true", help="include saved and discarded ones")
    im_ls.set_defaults(fn=cmd_imports_ls)
    im_c = im_sub.add_parser("confirm", help="save an import (optionally fixing fields first)")
    im_c.add_argument("id", type=int)
    im_c.add_argument("--set", action="append", metavar="FIELD=VALUE",
                      help="fix a field before saving, e.g. --set 'submission_deadline=2026-12-15 18:00'")
    im_c.add_argument("--track", nargs="?", const="interested", choices=status_choices, metavar="STATUS")
    im_c.add_argument("--attach", metavar="UID", help="add the dates to an existing listing instead")
    im_c.set_defaults(fn=cmd_imports_confirm)
    im_d = im_sub.add_parser("discard", help="drop an import")
    im_d.add_argument("id", type=int)
    im_d.set_defaults(fn=cmd_imports_discard)
    im.set_defaults(fn=cmd_imports_ls, all=False)

    # tracking
    tr = sub.add_parser("track", help="start tracking a hackathon")
    tr.add_argument("uid")
    tr.add_argument("--status", choices=status_choices, help="initial status (default interested)")
    tr.set_defaults(fn=cmd_track)

    ut = sub.add_parser("untrack", help="stop tracking (deletes notes, team, checklist)")
    ut.add_argument("uid")
    ut.set_defaults(fn=cmd_untrack)

    mk = sub.add_parser("mark", help="set your status for a tracked hackathon")
    mk.add_argument("uid")
    mk.add_argument("status", choices=status_choices)
    mk.add_argument("--note", metavar="TEXT", help="why (kept in the status history)")
    mk.set_defaults(fn=cmd_mark)

    mi = sub.add_parser("mine", help="your tracked hackathons by next action")
    mi.add_argument("--status", action="append", choices=status_choices, help="only these statuses (repeatable)")
    mi.add_argument("--all", "-a", action="store_true", help="include won/lost/withdrawn")
    mi.set_defaults(fn=cmd_mine)

    no = sub.add_parser("note", help="append a timestamped note")
    no.add_argument("uid")
    no.add_argument("text", nargs="+")
    no.set_defaults(fn=cmd_note)

    rp = sub.add_parser("repo", help="set (or --clear) the project repo URL")
    rp.add_argument("uid")
    rp.add_argument("url", nargs="?")
    rp.add_argument("--clear", action="store_true")
    rp.set_defaults(fn=cmd_repo)

    tm = sub.add_parser("team", help="add or remove a teammate")
    tm.add_argument("uid")
    tm.add_argument("action", choices=["add", "rm"])
    tm.add_argument("name", nargs="+")
    tm.set_defaults(fn=cmd_team)

    td = sub.add_parser("todo", help="checklist: add, done, undo, rm")
    td.add_argument("uid")
    tds = td.add_subparsers(dest="action", required=True)
    tda = tds.add_parser("add", help="add an item")
    tda.add_argument("text", nargs="+")
    tda.add_argument("--due", metavar="WHEN", help="YYYY-MM-DD (end of day) or 'YYYY-MM-DD HH:MM', display timezone")
    for action, help_ in (("done", "mark done"), ("undo", "mark not done"), ("rm", "delete")):
        x = tds.add_parser(action, help=help_)
        x.add_argument("id", type=int)
    td.set_defaults(fn=cmd_todo)

    # saved searches
    se = sub.add_parser("search", help="saved searches: save, ls, rm")
    ses = se.add_subparsers(dest="search_cmd", required=True)
    sv = ses.add_parser("save", help="save filters under a name (same flags as list)")
    sv.add_argument("name")
    _add_filter_args(sv, filter_src_choices)
    sv.set_defaults(fn=cmd_search_save)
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
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = Store(args.db)
    try:
        return args.fn(args, Ctx(args, store))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())

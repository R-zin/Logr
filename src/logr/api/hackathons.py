"""Public browsing: GET /api/hackathons, /api/hackathons/{uid}, /api/calendar."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

from logr import discovery, recommend
from logr.cli import select_listings
from logr.dedupe import Listing
from logr.models import Hackathon, Kind, Mode, Source, to_utc
from logr.searches import MAX_WITHIN_DAYS, Filter, norm_country
from logr.tracking import upcoming

from . import etag
from .deps import TrackingScope, ViewDep, bad_request, dt, dt_or_none, not_found
from .schemas import (
    CalendarEvent,
    CalendarOut,
    DateChangeOut,
    EventKind,
    HackathonDetail,
    HackathonList,
    RoundOut,
)

router = APIRouter(prefix="/api")

MAX_CALENDAR_DAYS = 100
OpenTo = Literal["student", "professional", "high_school"]  # the keys of searches.OPEN_TO
DEADLINE_LABELS = ("registration closes", "submission due")


def _norm_name(name: str) -> str:
    return name.strip().lower()


@router.get("/hackathons", response_model=HackathonList, dependencies=[TrackingScope])  # 9.2: tracked_status of a board
def list_hackathons(
    request: Request,
    view: ViewDep,
    source: Annotated[list[Source] | None, Query()] = None,
    mode: Annotated[list[Mode] | None, Query()] = None,
    theme: Annotated[list[str] | None, Query()] = None,
    within: Annotated[float | None, Query(ge=0, le=MAX_WITHIN_DAYS)] = None,
    q: str | None = None,
    region: str | None = None,
    min_prize: float | None = None,
    team_size: Annotated[int | None, Query(ge=1)] = None,
    include_closed: bool | None = None,
    # Phase 8.2
    free: bool | None = None,
    kind: Annotated[list[Kind] | None, Query()] = None,
    country: str | None = None,
    open_to: OpenTo | None = None,
    include_invite_only: bool | None = None,
    # Phase 8.3
    include_hidden: bool = False,
    new_since: str | None = None,
    new_only: bool = False,
    merge: bool = True,
    saved: str | None = None,
    no_prefs: bool = False,
    sort: discovery.Sort = "deadline",
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    try:
        params = Filter(
            sources=list(source) if source else None,
            modes=list(mode) if mode else None,
            within_days=within,
            search=q or None,
            include_closed=bool(include_closed),
            themes=[t for t in theme if t.strip()] or None if theme else None,
            region=region or None,
            min_prize_usd=min_prize,
            team_size=team_size,
            free=bool(free),
            kinds=list(kind) if kind else None,
            country=norm_country(country) if country else None,
            open_to=open_to,
            include_invite_only=bool(include_invite_only),
        )
        since = discovery.parse_when(new_since) if new_since else None
    except ValueError as exc:
        raise bad_request(str(exc)) from None
    has_filter_params = any(v is not None for v in (
        source, mode, theme, within, q, region, min_prize, team_size, include_closed,
        free, kind, country, open_to, include_invite_only))

    # Saved-search precedence (same as `logr list`): ?saved=, else the
    # default_search pref when the request carries no filter params at all.
    saved_name: str | None = None
    f = params
    if saved is not None:
        if view.user is None:
            raise HTTPException(status_code=401, detail="login required")
        saved_name = _norm_name(saved)
        base = view.searches.get(saved_name)
        if base is None:
            raise not_found(f"no saved search {saved_name!r}")
        f = base.merged(params)
    elif view.user is not None and not no_prefs and not has_filter_params:
        default = view.pref_values.get("default_search")
        key = _norm_name(default) if default else None
        base = view.searches.get(key) if key else None
        if base is not None:  # a dangling default_search is ignored
            saved_name = key
            f = base.merged(params)

    merged = view.listings(f.sources, f.include_closed)
    listed = merged.groups if merge else [Listing(h) for h in merged.records]
    rows = select_listings([*listed, *view.own_groups()], now=view.now, filter=f)  # 8.4: plus your own
    # Per user, on top of the shared set (never cached): hidden listings, the
    # order, and what's new since the user's last look at Discover.
    hidden = view.hidden
    if not include_hidden:
        rows = discovery.without_hidden(rows, hidden)
    # 8.4: your own listings count too (a copy of the shared map only for a user who has some)
    own_seen = view.own_first_seen
    first_seen = {**merged.first_seen, **own_seen} if own_seen else merged.first_seen
    reasons: dict[str, list[str]] = {}
    sort_note = None
    if sort == "for_you":  # Phase 10.4: per user, computed here and never cached
        ranked = recommend.rank(rows, _taste(view), view.now)
        rows, reasons, sort_note = ranked.rows, ranked.reasons, ranked.note
    else:
        rows = discovery.sort_listings(rows, sort, view.now, first_seen)
    if since is None:
        since = discovery.last_visit(view.pref_values)
    new = {id(lst) for lst in rows if discovery.is_new(lst, first_seen, since)}
    if new_only:
        rows = [lst for lst in rows if id(lst) in new]
    page = rows[offset: offset + limit]
    out = HackathonList(
        items=[view.listing_out(lst.primary, lst.others).model_copy(update={
            "new": id(lst) in new, "hidden": any(h.uid in hidden for h in lst.all),
            "reasons": reasons.get(lst.primary.uid, [])}) for lst in page],
        total=len(rows),
        filter=f.to_dict(),
        saved=saved_name,
        now=view.now,
        new_since=since,
        new_count=len(new),
        sort_note=sort_note,
    )
    # ``now`` differs on every request; the rest says whether anything changed
    return etag.model_response(request, out, private=view.user is not None, volatile={"now"})


def _taste(view: ViewDep) -> recommend.Taste | None:
    """The user's taste from what this request has read already: the tracked
    board, hidden listings and preferences, and listings from the cached set
    (delisted ones too: a past hackathon still says what you like). No query
    of its own once the cache is warm."""
    if view.user is None:
        return None
    by_uid = view.listings(include_delisted=True).by_uid
    own = {**view.shared_listings, **view.own_listings}

    def record_of(uid: str) -> Hackathon | None:
        lst = by_uid.get(uid)
        return next((h for h in lst.all if h.uid == uid), None) if lst is not None else own.get(uid)

    return recommend.taste_of(view.tracked_map.values(), record_of, view.hidden, view.pref_values)


@router.get("/hackathons/{uid}", response_model=HackathonDetail, dependencies=[TrackingScope])
def get_hackathon(uid: str, request: Request, view: ViewDep) -> Response:
    h = view.store.get(uid)
    if h is None or not view.visible(h):
        raise not_found(f"no hackathon {uid!r}")
    base = view.listing_out(h, view.others_of(h))
    meta = view.store.meta(uid)
    tracking = None
    if view.user is not None:
        lst = view.group_of(uid)
        members = [h, *(x for x in (lst.all if lst else []) if x.uid != uid)]
        t = view.tracked_of(members)  # this uid first, then the rest of its group
        tracking = view.tracked_out(t) if t else None
    out = HackathonDetail(
        **dict(base),
        rounds=[RoundOut(name=r.name, kind=r.kind.value, starts_at=r.starts_at, ends_at=r.ends_at,
                         approximate=r.approximate) for r in h.rounds],
        date_changes=[DateChangeOut(field=r["field"], old_value=r["old_value"], new_value=r["new_value"],
                                    changed_at=dt(r["changed_at"])) for r in view.store.history(uid)],
        first_seen_at=dt_or_none(meta.first_seen_at) if meta else None,
        last_seen_at=dt_or_none(meta.last_seen_at) if meta else None,
        delisted_at=dt_or_none(meta.delisted_at) if meta else None,
        tracking=tracking,
    )
    return etag.model_response(request, out, private=view.user is not None)


# --- calendar -----------------------------------------------------------------


def _parse_when(name: str, value: str | None) -> datetime:
    if not value:
        raise bad_request(f"'{name}' is required (ISO-8601, e.g. 2026-12-01T00:00:00Z)")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise bad_request(f"bad '{name}' {value!r}; use ISO-8601 like 2026-12-01T00:00:00Z") from None
    try:
        return to_utc(dt if dt.tzinfo else dt.replace(tzinfo=UTC), f"'{name}'")
    except ValueError as exc:
        raise bad_request(str(exc)) from None


def _deadline_kind(label: str) -> EventKind:
    if label.startswith("todo: "):
        return "todo"
    if label.endswith(" starts"):  # Hackathon.milestones(): "event starts", "<round> starts"
        return "start"
    return "deadline" if label in DEADLINE_LABELS else "round_end"


@router.get("/calendar", response_model=CalendarOut, dependencies=[TrackingScope])
def calendar(
    view: ViewDep,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    scope: str | None = None,
) -> CalendarOut:
    start, end = _parse_when("from", from_), _parse_when("to", to)
    if start >= end:
        raise bad_request("'from' must be before 'to'")
    if end - start > timedelta(days=MAX_CALENDAR_DAYS):
        raise bad_request(f"the range can be at most {MAX_CALENDAR_DAYS} days")
    if scope is None:
        scope = "tracked" if view.user is not None else "all"
    if scope not in ("tracked", "all"):
        raise bad_request("scope must be 'tracked' or 'all'")
    if scope == "tracked" and view.user is None:
        raise HTTPException(status_code=401, detail="login required")

    events: list[CalendarEvent] = []

    def add(uid: str, title: str, label: str, at: datetime | None, approx: bool, kind: EventKind, status) -> None:
        if at is not None and start <= at < end:
            events.append(CalendarEvent(uid=uid, title=title, label=label, at=at, approximate=approx,
                                        kind=kind, tracked_status=status))

    if scope == "tracked":
        for t in view.tracker.all():
            own = view.record(t.uid)
            best = view.best(t.uid) if own else None
            title = own.title if own else t.uid
            # status-aware, as of the start of the range (todos included)
            for d in upcoming(best, t, start):
                add(t.uid, title, d.label, d.at, d.approximate, _deadline_kind(d.label), t.status)
    else:
        open_now = select_listings([*view.listings().groups, *view.own_groups()], now=start, filter=Filter())
        for lst in discovery.without_hidden(open_now, view.hidden):  # "not interested" too
            h: Hackathon = lst.primary
            t = view.tracked_of(lst.all)
            status = t.status if t else None
            for d in h.deadlines():
                add(h.uid, h.title, d.label, d.at, d.approximate, _deadline_kind(d.label), status)
            add(h.uid, h.title, "starts", h.starts_at, h.is_approx("starts_at"), "start", status)
            add(h.uid, h.title, "ends", h.ends_at, h.is_approx("ends_at"), "end", status)
    events.sort(key=lambda e: e.at)
    return CalendarOut(events=events)

"""Per-request dependencies and the helpers that turn store records into API shapes."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from functools import cached_property
from typing import Annotated

from fastapi import Depends, HTTPException, Path, Query, Request

from logr import auth, catalog, discovery, scopes
from logr.auth import User
from logr.catalog import Listings, ListingsCache
from logr.dedupe import Listing
from logr.models import Deadline, Hackathon, Source, owner_key, utcnow
from logr.scopes import Role, Scope, access
from logr.searches import Preferences, SavedSearches, prize_usd
from logr.sources import images_allowed
from logr.store import Store
from logr.tracking import Note, Status, StatusChange, Tracked, Tracker, next_action

from .schemas import (
    AlsoListed,
    ChecklistItemOut,
    DeadlineOut,
    ListingOut,
    NoteOut,
    StatusChangeOut,
    TrackedOut,
)

SAFE_METHODS = frozenset({"GET", "HEAD"})


# Phase 9.3: mail programs POST one-click unsubscribes (RFC 8058) without the
# header. Safe: that route reads no cookie; the signed token in its URL is the proof.
CSRF_EXEMPT = frozenset({"/api/unsubscribe"})


def csrf(request: Request) -> None:
    """App-wide dependency: every non-GET request needs ``X-Requested-With: logr``
    (except the paths in ``CSRF_EXEMPT``). Phase 10.2: a request signed in with
    an access token (``Authorization: Bearer``) needs none, but only reaches
    the routes a token may call (``auth.check_token``: 401 or 403 otherwise)."""
    if auth.check_token(request):
        return
    if request.method not in SAFE_METHODS and request.url.path not in CSRF_EXEMPT:
        auth.require_csrf(request)


def get_store(request: Request) -> Iterator[Store]:
    store = Store(request.app.state.db_path)
    try:
        yield store
    finally:
        store.close()


StoreDep = Annotated[Store, Depends(get_store)]
MaybeUser = Annotated[User | None, Depends(auth.current_user)]
UserDep = Annotated[User, Depends(auth.require_user)]
AdminDep = Annotated[User, Depends(auth.require_admin)]


def not_found(msg: str) -> HTTPException:
    return HTTPException(status_code=404, detail=msg)


def bad_request(msg: str) -> HTTPException:
    return HTTPException(status_code=400, detail=msg)


def deadline_out(d: Deadline | None) -> DeadlineOut | None:
    return DeadlineOut(label=d.label, at=d.at, approximate=d.approximate) if d else None


def dt_or_none(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def dt(s: str) -> datetime:
    """A NOT NULL timestamp column."""
    return datetime.fromisoformat(s)


class View:
    """Everything one request needs: the store, the (optional) user and lazily
    built per-user stores and cross-source groups — the API's ``cli.Ctx``.

    Listings come from ``cache`` (the app's ``ListingsCache``, shared by every
    request) when there is one, else they're loaded for this request alone.
    Everything per user is applied on top here and never cached."""

    def __init__(self, store: Store, user: User | None, now: datetime | None = None,
                 cache: ListingsCache | None = None, scope: Scope | None = None,
                 role: Role | None = None) -> None:
        self.store = store
        self.user = user
        self.now = now or utcnow()
        self.cache = cache
        # Phase 9.2: whose board tracking reads and writes (None: the user's own),
        # already authorized by ``tracking_scope``
        self.scope = scope
        self._role = role  # the caller's role there, when ``tracking_scope`` looked it up
        self._sets: dict[catalog.Key, Listings] = {}

    # --- per-user stores (only when signed in) ---

    @property
    def user_id(self) -> str:
        """The signed-in user's id (routes using ``UserViewDep`` always have one)."""
        assert self.user is not None
        return self.user.id

    # migrate=False: ``get_store``'s Store has just migrated this connection

    @cached_property
    def tracker(self) -> Tracker:
        assert self.user is not None
        return Tracker(self.store.db, self.scope or Scope.user(self.user.id), actor_id=self.user.id, migrate=False)

    @cached_property
    def searches(self) -> SavedSearches:
        assert self.user is not None
        return SavedSearches(self.store.db, self.user.id, migrate=False)

    @cached_property
    def prefs(self) -> Preferences:
        assert self.user is not None
        return Preferences(self.store.db, self.user.id, migrate=False)

    @cached_property
    def tracked_map(self) -> dict[str, Tracked]:
        """What the user tracks, archived ones too (still tracked); never the trash."""
        return {t.uid: t for t in self.tracker.all(include_archived=True)} if self.user is not None else {}

    def tracked_of(self, hs: list[Hackathon]) -> Tracked | None:
        tm = self.tracked_map
        return next((tm[h.uid] for h in hs if h.uid in tm), None)

    # --- cross-source groups ---

    @cached_property
    def catalog_version(self) -> int:
        """Read once per request: every listing set this request uses is at
        least this new (``logr.catalog``)."""
        return self.store.catalog_version()

    def listings(self, sources: list[Source] | None = None, include_delisted: bool = False) -> Listings:
        """The merged listing set for these sources (None: all). The same set
        for the rest of the request, so its parts agree with each other."""
        k = catalog.key(sources, include_delisted)
        got = self._sets.get(k)
        if got is None:
            got = (self.cache.get(self.store, k, self.catalog_version) if self.cache is not None
                   else catalog.load_listings(self.store, *k))
            self._sets[k] = got
        return got

    def group_of(self, uid: str) -> Listing | None:
        """The uid's cross-source group, delisted listings included. Every
        stored listing is in one, so None means it isn't in the database."""
        return self.listings(include_delisted=True).by_uid.get(uid)

    def record(self, uid: str) -> Hackathon | None:
        """The uid's own record."""
        lst = self.group_of(uid)
        if lst is not None:
            return next((h for h in lst.all if h.uid == uid), None)
        return self._outside_cache(uid)

    def best(self, uid: str) -> Hackathon | None:
        """Record to take deadlines from: the merged primary (see ``cli.Ctx.best``)."""
        lst = self.group_of(uid)
        return lst.primary if lst is not None else self._outside_cache(uid)

    def visible(self, h: Hackathon) -> bool:
        """THE rule for showing one listing by uid: one added by hand only to its
        owner; one of a source LOGR_SOURCES turned off only to users who track
        it; any other to everyone."""
        if h.owner is not None:  # Phase 9.2: or a workspace of theirs tracks it
            return self.owns(h) or h.uid in self.shared_listings
        return self.store.is_enabled(h.source) or self.tracked_of([h]) is not None

    @cached_property
    def _hand_added(self) -> tuple[list[tuple[Hackathon, str]], list[Hackathon]]:
        """The listings added by hand this user may see: their own (with when)
        and those a workspace of theirs shares (Phase 9.2), in one query, when needed."""
        return self.store.hand_added(self.user.id) if self.user is not None else ([], [])

    @cached_property
    def shared_listings(self) -> dict[str, Hackathon]:
        """Listings someone else added by hand that a workspace of this user
        tracks, by uid (Phase 9.2)."""
        return {h.uid: h for h in self._hand_added[1]}

    @cached_property
    def _own_rows(self) -> list[tuple[Hackathon, str]]:
        """The listings this user added by hand, with when."""
        return self._hand_added[0]

    @cached_property
    def own_listings(self) -> dict[str, Hackathon]:
        """The listings this user added by hand, by uid."""
        return {h.uid: h for h, _ in self._own_rows}

    @cached_property
    def own_first_seen(self) -> dict[str, str]:
        """uid -> when each of them was added, for "newest" and "new since"
        (the cached ``Listings.first_seen`` holds public listings only)."""
        return {h.uid: seen for h, seen in self._own_rows}

    # Phase 8.4: the signed-in user's own listings join their lists, each by itself
    def owns(self, h: Hackathon) -> bool:
        return h.owner is not None and self.user is not None and h.owner == owner_key(self.user.id)

    def own_groups(self) -> list[Listing]:
        """The user's listings added by hand, each its own group: never merged
        with a public twin, so the shared cached groups stay the same for all."""
        return [Listing(h) for h in self.own_listings.values()]

    def _outside_cache(self, uid: str) -> Hackathon | None:
        """Listings the (public) cached set leaves out but this user may still
        see: the ones they added by hand, and ones of a source LOGR_SOURCES
        turned off that they track, read by itself once per request. A uid of an
        enabled source that isn't in the set isn't in the database, so that
        costs no query."""
        src = uid.split(":", 1)[0]
        if src == Source.MANUAL.value:
            return self.own_listings.get(uid) or self.shared_listings.get(uid)
        if self.store.is_enabled(src):
            return None
        memo: dict[str, Hackathon | None] = self.__dict__.setdefault("_off_records", {})
        if uid not in memo:
            memo[uid] = self.store.get(uid)
        return memo[uid]

    # --- discovery (Phase 8.2-8.3): per user, applied on top of the shared listings ---

    @cached_property
    def pref_values(self) -> dict[str, str]:
        """The user's preferences, read once per request: default search,
        profile and last visit all come from here. Empty when signed out."""
        return self.prefs.all() if self.user is not None else {}

    @cached_property
    def profile(self) -> discovery.Profile:
        return discovery.Profile.from_prefs(self.pref_values)

    @cached_property
    def not_interested(self) -> discovery.NotInterested:
        assert self.user is not None
        return discovery.NotInterested(self.store.db, self.user.id, migrate=False)

    @cached_property
    def hidden(self) -> frozenset[str]:
        """uids this user marked "not interested" (one query, when asked)."""
        return self.not_interested.uids() if self.user is not None else frozenset()

    def eligibility_warnings(self, h: Hackathon) -> list[str]:
        """``discovery.eligibility_warnings`` for this user. The profile is read
        only for a listing whose rules depend on it, so a page without any
        (and the tracked list's statement budget) costs nothing extra."""
        e = h.eligibility
        if e is None:
            return []
        asks = e.students_only or e.levels or e.min_age is not None or e.max_age is not None or e.countries
        return discovery.eligibility_warnings(e, self.profile if asks else discovery.Profile())

    # --- shapes ---

    def listing_out(self, h: Hackathon, others: list[Hackathon]) -> ListingOut:
        t = self.tracked_of([h, *others])
        return ListingOut(
            uid=h.uid, title=h.title, url=h.url, organizer=h.organizer, mode=h.mode.value,
            location=h.location, themes=list(h.themes), prize=h.prize, prize_usd=prize_usd(h.prize),
            participants=h.participants, team_size_min=h.team_size_min, team_size_max=h.team_size_max,
            image_url=h.image_url if images_allowed(h.source) else None,  # hotlinks only where allowed
            source=h.source.value, sources=[x.source.value for x in (h, *others)],
            also_listed=[AlsoListed(uid=o.uid, source=o.source.value, url=o.url) for o in others],
            registration_opens_at=h.registration_opens_at, registration_closes_at=h.registration_closes_at,
            submission_deadline=h.submission_deadline, starts_at=h.starts_at, ends_at=h.ends_at,
            approx_fields=list(h.approx_fields), next_deadline=deadline_out(h.next_deadline(self.now)),
            tracked_status=t.status if t else None,
            owned=self.owns(h),
            kind=h.kind.value if h.kind else None, eligibility=h.eligibility, entry_fee=h.entry_fee,
            is_free=h.is_free, place=h.place, event_tz=h.event_tz, prizes=list(h.prizes),
            application_required=h.application_required, links=h.links, winners_announced=h.winners_announced,
            suggested_by=h.suggested_by,
            eligibility_warnings=self.eligibility_warnings(h),
        )

    def others_of(self, h: Hackathon) -> list[Hackathon]:
        lst = self.group_of(h.uid)
        return [x for x in lst.all if x.uid != h.uid] if lst else []

    def listing_for(self, uid: str) -> ListingOut | None:
        """The uid's own record, with the rest of its merged group as ``also_listed``."""
        h = self.record(uid)
        return self.listing_out(h, self.others_of(h)) if h else None

    def next_action_of(self, t: Tracked) -> Deadline | None:
        h = self.record(t.uid)
        return next_action(self.best(t.uid) if h else None, t, self.now)

    def tracked_out(self, t: Tracked) -> TrackedOut:
        """One tracked hackathon, just changed or looked up by itself."""
        self.__dict__.pop("tracked_map", None)  # may have changed during this request
        return self._tracked_out(t, self.tracker.history(t.uid))

    def tracked_list(self, statuses: list[Status] | None = None, *, archived: bool = False,
                     trash: bool = False) -> list[TrackedOut]:
        """Every tracked hackathon (optionally only these statuses), in a fixed
        number of queries however many there are. Archived ones only with
        ``archived``; ``trash``: what's in the trash instead (Phase 9.4)."""
        if trash:
            everything = self.tracker.trash()
        else:
            everything = self.tracker.all(include_archived=True)
            self.__dict__["tracked_map"] = {t.uid: t for t in everything}
        wanted = set(statuses) if statuses else None
        ts = [t for t in everything if (wanted is None or t.status in wanted)
              and (archived or trash or t.archived_at is None)]
        hist = self.tracker.histories([t.uid for t in ts])
        return [self._tracked_out(t, hist[t.uid]) for t in ts]

    # Phase 9.4: who may edit or delete a note (``Tracker.edit_note``)

    @cached_property
    def board_role(self) -> Role:
        """The caller's role on this board: owner of their own; on a workspace's,
        their membership (one query, for a workspace only; ``scope_for`` let
        them in already, so they are a member)."""
        scope = self.tracker.scope
        if not scope.is_workspace:
            return Role.OWNER
        if self._role is not None:
            return self._role
        return scopes.role_of(self.store.db, self.user_id, scope.workspace_id) or Role.VIEWER

    @property
    def owns_board(self) -> bool:
        """The caller may change anyone's note on this board: it's their own,
        or they own the workspace."""
        return self.board_role is Role.OWNER

    def can_edit_note(self, n: Note) -> bool:
        """What the routes allow (Phase 9.2 + 9.4): a viewer changes nothing;
        an editor their own notes; an owner anyone's."""
        return self.owns_board or (self.board_role is Role.EDITOR and n.author_id == self.user_id)

    def _tracked_out(self, t: Tracked, history: list[StatusChange]) -> TrackedOut:
        put_away = t.archived_at is not None or t.deleted_at is not None  # nothing to act on
        return TrackedOut(
            uid=t.uid, status=t.status, added_at=t.added_at, updated_at=t.updated_at, notes=t.notes,
            repo_url=t.repo_url, team=list(t.team),
            checklist=[ChecklistItemOut(id=i.id, text=i.text, done=i.done, due_at=i.due_at, assignee_id=i.assignee_id)
                       for i in t.checklist],
            next_action=None if put_away else deadline_out(self.next_action_of(t)),
            history=[StatusChangeOut(old=c.old, new=c.new, changed_at=c.changed_at, note=c.note)
                     for c in history],
            hackathon=self.listing_for(t.uid),
            demo_url=t.demo_url, deck_url=t.deck_url, submission_url=t.submission_url, placement=t.placement,
            prize_won=t.prize_won, payout_status=t.payout_status,  # type: ignore[arg-type]  # the column CHECKs it
            results_at=t.results_at, archived_at=t.archived_at, deleted_at=t.deleted_at,
            note_entries=[NoteOut(id=n.id, text=n.text, created_at=n.created_at, edited_at=n.edited_at,
                                  author_id=n.author_id, can_edit=self.can_edit_note(n)) for n in t.note_entries],
            # Phase 9.2: whose board this is (None: the caller's own)
            workspace_id=self.scope.workspace_id if self.scope is not None else None,
        )


def get_view(request: Request, store: StoreDep, user: MaybeUser) -> View:
    return View(store, user, cache=getattr(request.app.state, "listings", None),
                scope=getattr(request.state, "scope", None), role=getattr(request.state, "role", None))


def get_user_view(request: Request, store: StoreDep, user: UserDep) -> View:
    return View(store, user, cache=getattr(request.app.state, "listings", None),
                scope=getattr(request.state, "scope", None), role=getattr(request.state, "role", None))


# --- Phase 9.2: which board a tracking request is about -----------------------------

MAX_ID = 2**53  # ids beyond this are refused (422) before they reach SQLite
# A database id in a URL. Without the bound, an id past SQLite's 64-bit range raised OverflowError and
# answered 500; tests/test_api_ids.py fails for any route that forgets it.
RowId = Annotated[int, Path(ge=1, le=MAX_ID)]
NO_WORKSPACE = "no such workspace"  # the one 404 body, for a non-member and a made-up id alike


def tracking_scope(request: Request, store: StoreDep, user: MaybeUser,
                   workspace_id: Annotated[int | None, Query(
                       ge=1, le=MAX_ID, description="a workspace's board instead of your own (Phase 9.2)")] = None,
                   ) -> None:
    """Dependency of every tracking route: ``?workspace_id=`` names a
    workspace's board, authorized here by ``scopes.scope_for`` before anything
    else runs (reading needs a viewer, any other method an editor); the View
    then reads and writes that board. A non-member, or a server with
    workspaces off, gets 404 (``NotFound``, answered by the app); too low a
    role 403."""
    if workspace_id is None:
        return
    if user is None:
        raise HTTPException(401, "login required")
    need = Role.VIEWER if request.method in SAFE_METHODS else Role.EDITOR
    request.state.scope, request.state.role = access(store.db, user.id, workspace_id, need)


TrackingScope = Depends(tracking_scope)


ViewDep = Annotated[View, Depends(get_view)]
UserViewDep = Annotated[View, Depends(get_user_view)]

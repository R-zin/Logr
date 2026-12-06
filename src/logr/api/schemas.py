"""Pydantic models mirroring docs/API.md exactly (responses and request bodies)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, field_validator, model_validator

from logr.manual import ListingFields
from logr.models import Eligibility, Links, Money, Place, Prize
from logr.tracking import Status


def iso_z(dt: datetime) -> str:
    """ISO-8601 UTC with a ``Z`` suffix (naive values are taken as UTC)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


UTCDateTime = Annotated[datetime, PlainSerializer(iso_z, return_type=str, when_used="json")]


# --- hackathons ---------------------------------------------------------------



EventKind = Literal["deadline", "round_end", "start", "end", "todo"]

class DeadlineOut(BaseModel):
    label: str
    at: UTCDateTime
    approximate: bool


class AlsoListed(BaseModel):
    uid: str
    source: str
    url: str


class ListingOut(BaseModel):
    uid: str
    title: str
    url: str
    organizer: str | None
    mode: Literal["online", "offline", "hybrid", "unknown"]
    location: str | None
    themes: list[str]
    prize: str | None
    prize_usd: float | None
    participants: int | None
    team_size_min: int | None
    team_size_max: int | None
    image_url: str | None
    source: str
    sources: list[str]
    also_listed: list[AlsoListed]
    registration_opens_at: UTCDateTime | None
    registration_closes_at: UTCDateTime | None
    submission_deadline: UTCDateTime | None
    starts_at: UTCDateTime | None
    ends_at: UTCDateTime | None
    approx_fields: list[str]
    next_deadline: DeadlineOut | None
    tracked_status: Status | None
    # model v3 (Phase 8.1): None/empty when the source doesn't say
    kind: str | None = None
    eligibility: Eligibility | None = None
    entry_fee: Money | None = None
    is_free: bool | None = None
    place: Place | None = None
    event_tz: str | None = None
    prizes: list[Prize] = []
    application_required: bool | None = None
    links: Links | None = None
    winners_announced: bool | None = None
    # Phase 8.2: reasons the signed-in user may not be eligible (their profile
    # against ``eligibility``); shown as a badge, never used to hide a listing
    eligibility_warnings: list[str] = []
    # Phase 8.4: true for a listing the signed-in user added by hand (only its
    # owner ever sees one); the login credited for a community listing
    owned: bool = False
    suggested_by: str | None = None
    # Phase 8.3, set by GET /api/hackathons only: first seen by Logr after the
    # user's last look at Discover; marked "not interested" (with include_hidden)
    new: bool = False
    hidden: bool = False
    # Phase 10.4, with ?sort=for_you only: 1 to 3 short reasons for its place
    reasons: list[str] = []


class HackathonList(BaseModel):
    items: list[ListingOut]
    total: int
    filter: dict[str, Any]
    saved: str | None
    now: UTCDateTime
    # Phase 8.3: the last visit ``new`` is measured from (null: nothing is new),
    # and how many of ``total`` are new
    new_since: UTCDateTime | None = None
    new_count: int = 0
    # Phase 10.4: why ?sort=for_you kept the deadline order (no history yet, signed out)
    sort_note: str | None = None


class RoundOut(BaseModel):
    name: str
    kind: str
    starts_at: UTCDateTime | None
    ends_at: UTCDateTime | None
    approximate: bool = False  # Phase 10.3: read from an event page without a time or a stated zone


class DateChangeOut(BaseModel):
    field: str
    old_value: str | None
    new_value: str | None
    changed_at: UTCDateTime


# --- tracking -------------------------------------------------------------------


class ChecklistItemOut(BaseModel):
    id: int
    text: str
    done: bool
    due_at: UTCDateTime | None
    assignee_id: str | None = None  # Phase 9.2: the workspace member it's for (null: everyone)


class StatusChangeOut(BaseModel):
    old: Status | None
    new: Status
    changed_at: UTCDateTime
    note: str | None


class NoteOut(BaseModel):
    """One note (Phase 9.4): ``notes`` is all of them as one text. Who wrote it
    is a user id, "(deleted)" once their account is gone; a workspace's members
    list says who that is (Phase 9.2)."""

    id: int
    text: str  # may span lines
    created_at: UTCDateTime
    edited_at: UTCDateTime | None
    author_id: str  # who wrote it ("(deleted)" once their account is gone)
    can_edit: bool  # whether the caller may edit or delete it


PayoutStatus = Literal["pending", "paid"]


class TrackedOut(BaseModel):
    uid: str
    status: Status
    added_at: UTCDateTime
    updated_at: UTCDateTime
    notes: str
    repo_url: str | None
    team: list[str]
    checklist: list[ChecklistItemOut]
    next_action: DeadlineOut | None
    history: list[StatusChangeOut]
    hackathon: ListingOut | None
    # Phase 9.4: submission links, the outcome, housekeeping, notes as entries
    demo_url: str | None = None
    deck_url: str | None = None
    submission_url: str | None = None
    placement: str | None = None
    prize_won: str | None = None
    payout_status: PayoutStatus | None = None
    results_at: UTCDateTime | None = None
    archived_at: UTCDateTime | None = None
    deleted_at: UTCDateTime | None = None  # set only in the trash (GET /api/tracked?trash=true)
    # Phase 9.2: the workspace whose board this is (null: your own), and the
    # notes as entries with their authors (``notes`` above is the same text)
    workspace_id: int | None = None
    note_entries: list[NoteOut] = []


class HackathonDetail(ListingOut):
    rounds: list[RoundOut]
    date_changes: list[DateChangeOut]
    first_seen_at: UTCDateTime | None
    last_seen_at: UTCDateTime | None
    delisted_at: UTCDateTime | None
    tracking: TrackedOut | None


class TrackIn(BaseModel):
    uid: str
    status: Status | None = None


class TrackedPatch(BaseModel):
    status: Status | None = None
    status_note: str | None = None
    repo_url: str | None = None
    # Phase 9.4: null clears one; given or not is told apart (model_fields_set)
    demo_url: str | None = None
    deck_url: str | None = None
    submission_url: str | None = None
    placement: str | None = None
    prize_won: str | None = None
    payout_status: PayoutStatus | None = None
    results_at: datetime | None = None
    archived: bool | None = None


class NoteIn(BaseModel):
    text: str


class TeamIn(BaseModel):
    name: str


class TodoIn(BaseModel):
    text: str
    due_at: datetime | None = None
    assignee_id: str | None = Field(default=None, max_length=200)  # Phase 9.2: a workspace member


class TodoPatch(BaseModel):
    """Any of these (Phase 9.4: text and due date too); ``due_at: null`` clears it."""

    done: bool | None = None
    text: str | None = None
    due_at: datetime | None = None


class ArchivedOut(BaseModel):
    archived: list[str]  # uids, oldest tracked first


class PortfolioItem(BaseModel):
    uid: str
    title: str
    url: str | None
    organizer: str | None
    source: str
    date: UTCDateTime | None
    status: Status
    placement: str | None
    prize_won: str | None
    payout_status: PayoutStatus | None
    results_at: UTCDateTime | None
    links: dict[str, str]  # repo, demo, deck, submission: the ones set
    team: list[str]
    archived: bool


class PortfolioOut(BaseModel):
    items: list[PortfolioItem]


# --- calendar -------------------------------------------------------------------


class CalendarEvent(BaseModel):
    uid: str
    title: str
    label: str
    at: UTCDateTime
    approximate: bool
    kind: EventKind
    tracked_status: Status | None


class CalendarOut(BaseModel):
    events: list[CalendarEvent]


# --- sync -----------------------------------------------------------------------


class SyncRunOut(BaseModel):
    source: str
    started_at: UTCDateTime
    finished_at: UTCDateTime | None
    fetched: int
    created: int
    updated: int
    enriched: int
    enrich_errors: int
    delisted: int
    error: str | None


class SyncStatusOut(BaseModel):
    runs: list[SyncRunOut]
    running: bool


class SyncStarted(BaseModel):
    started: bool


# --- searches & prefs -----------------------------------------------------------


AlertLevel = Literal["off", "instant", "daily", "weekly"]


class SearchOut(BaseModel):
    name: str
    filter: dict[str, Any]
    description: str
    is_default: bool
    # Phase 9.1: email/chat digests of new matches (off, after each sync, daily, weekly)
    alert: AlertLevel = "off"


class SearchIn(BaseModel):
    filter: dict[str, Any]
    alert: AlertLevel | None = None  # None: keep the saved search's alert as it is


class AlertIn(BaseModel):
    alert: AlertLevel


class PrefOut(BaseModel):
    value: str | None
    description: str


class PrefIn(BaseModel):
    value: str


class PrefSet(BaseModel):
    key: str
    value: str
    description: str
    # notify_email, when it needs confirming: what happened to the confirmation email
    confirmation: str | None = None


# --- notifications and calendar feed (Phase 5) ------------------------------------


class FeedOut(BaseModel):
    url: str
    webcal_url: str


class ChannelOut(BaseModel):
    configured: bool
    available: bool
    destination: str | None
    # email only, and only for accounts that must confirm their address
    confirmation: Literal["confirmed", "pending", "bounced", "unconfirmed"] | None = None


ChannelKey = Literal["email", "telegram", "discord", "ntfy", "webhook"]
RouteKind = Literal["reminder", "moved", "digest", "account"]


class NotifyOut(BaseModel):
    channels: dict[ChannelKey, ChannelOut]
    remind_offsets: str
    last_pass_at: UTCDateTime | None
    # Phase 9.3
    quiet_hours: str | None = None  # "22:00-07:00" in the user's timezone
    routes: dict[RouteKind, list[ChannelKey]] = {}  # which channels get each kind (all, unless set)
    webhook_format: Literal["json", "slack"] = "json"


class MuteOut(BaseModel):
    uid: str
    workspace_id: int | None
    muted: bool


class UnsubscribeOut(BaseModel):
    kind: RouteKind
    done: bool


class NotifyTestOut(BaseModel):
    results: dict[str, str]


class EmailConfirmIn(BaseModel):
    token: str = Field(max_length=200)


class EmailConfirmOut(BaseModel):
    address: str


class ConfirmationSent(BaseModel):
    detail: str


# --- accounts, sessions and admin (Phase 7) -------------------------------------


class SessionOut(BaseModel):
    id: int
    created_at: UTCDateTime
    last_seen_at: UTCDateTime
    user_agent: str | None
    current: bool  # the session this request came with


class SessionsOut(BaseModel):
    sessions: list[SessionOut]


class AdminUserOut(BaseModel):
    id: str
    provider: str
    login: str
    name: str
    created_at: UTCDateTime
    last_login_at: UTCDateTime | None
    disabled_at: UTCDateTime | None
    is_admin: bool
    tracked: int
    sessions: int


class AdminUsersOut(BaseModel):
    users: list[AdminUserOut]


class InviteOut(BaseModel):
    id: int
    note: str
    created_by: str
    created_at: UTCDateTime
    expires_at: UTCDateTime | None
    used_by: str | None
    used_at: UTCDateTime | None
    status: Literal["open", "used", "expired"]


class InvitesOut(BaseModel):
    invites: list[InviteOut]


class InviteIn(BaseModel):
    note: str = Field(default="", max_length=200)
    days: int = Field(default=14, ge=1, le=90)


class InviteCreated(BaseModel):
    invite: InviteOut
    code: str  # shown this once; only its hash is stored
    url: str  # the dashboard with ?invite=<code>, ready to send


# --- hackathons added by hand and suggestions for everyone (Phase 8.4) -----------
# A hackathon added by hand is sent as ``logr.manual.ListingFields`` (POST and
# PUT /api/hackathons) and comes back as a ListingOut with ``owned: true``.

SuggestionStatus = Literal["pending", "approved", "rejected"]


class SuggestionIn(BaseModel):
    """Either ``uid`` (a hackathon you added by hand) or ``listing`` (a new one)."""

    model_config = ConfigDict(extra="forbid")
    uid: str | None = None
    listing: ListingFields | None = None
    # show your GitHub login on the listing once it's approved; off unless asked
    # for, and refused (400) for an account without one (Google: an email address)
    credit: bool = False

    @model_validator(mode="after")
    def _one(self) -> SuggestionIn:
        if (self.uid is None) == (self.listing is None):
            raise ValueError("give either uid (a hackathon you added) or listing (a new one)")
        return self


class SuggestionOut(BaseModel):
    id: int
    listing: ListingFields
    credit: bool
    status: SuggestionStatus
    created_at: UTCDateTime
    reviewed_at: UTCDateTime | None
    reason: str | None  # why it was rejected or taken down
    uid: str | None  # the public listing, once approved


class SuggestionsOut(BaseModel):
    suggestions: list[SuggestionOut]


class DuplicateOut(BaseModel):
    uid: str
    title: str
    url: str
    source: str
    why: Literal["same link", "same title and dates"]


class AdminSuggestionOut(SuggestionOut):
    user_id: str
    login: str | None  # None once the account is deleted
    reviewed_by: str | None
    duplicates: list[DuplicateOut]  # public listings it may repeat (pending ones only)


class AdminSuggestionsOut(BaseModel):
    suggestions: list[AdminSuggestionOut]


class ReasonIn(BaseModel):
    reason: str = Field(max_length=500)

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("give a reason")
        return v


class TakeDownIn(BaseModel):
    reason: str = Field(default="", max_length=500)


# --- discovery: not interested, last visit (Phase 8.3) ----------------------------


class NotInterestedIn(BaseModel):
    uid: str = Field(max_length=300)


class NotInterestedOut(BaseModel):
    uid: str
    at: UTCDateTime
    hackathon: ListingOut | None = None  # null if the listing has gone


class NotInterestedList(BaseModel):
    items: list[NotInterestedOut]


class SeenOut(BaseModel):
    previous: UTCDateTime | None  # the visit before this one (null: the first)
    seen_at: UTCDateTime


# --- shared workspaces (Phase 9.2) --------------------------------------------------

WorkspaceRole = Literal["owner", "editor", "viewer"]
MemberRole = Literal["editor", "viewer"]  # what an invite or a role change can make someone


class WorkspaceIn(BaseModel):
    name: str = Field(max_length=200)


class WorkspaceOut(BaseModel):
    id: int
    name: str
    role: WorkspaceRole  # yours
    members: int
    created_at: UTCDateTime


class WorkspacesOut(BaseModel):
    enabled: bool  # LOGR_WORKSPACES: when false, the list is empty and the rest of the API answers 404
    workspaces: list[WorkspaceOut]


class MemberOut(BaseModel):
    """A member as the other members see them: never an email address."""

    user_id: str
    role: WorkspaceRole
    joined_at: UTCDateTime
    login: str | None  # a GitHub user name
    name: str | None
    avatar_url: str | None


class MembersOut(BaseModel):
    members: list[MemberOut]


class RoleIn(BaseModel):
    role: MemberRole


class TransferIn(BaseModel):
    user_id: str = Field(max_length=200)


class WsInviteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: MemberRole = "editor"
    max_uses: int | None = Field(default=1, ge=1)  # null: anyone with the link, until it expires
    email: str | None = Field(default=None, max_length=254)  # send the link to this address


class WsInviteOut(BaseModel):
    id: int
    role: MemberRole
    created_by: str
    created_at: UTCDateTime
    expires_at: UTCDateTime | None
    max_uses: int | None
    uses: int
    email: str | None
    status: Literal["open", "used", "expired", "revoked"]


class WsInvitesOut(BaseModel):
    invites: list[WsInviteOut]


class WsInviteCreated(BaseModel):
    invite: WsInviteOut
    token: str  # shown this once; only its hash is stored
    url: str  # the dashboard's join page, the token in the fragment (never sent to a server)
    emailed: bool = False


class InvitePreviewOut(BaseModel):
    workspace_id: int
    workspace_name: str
    role: WorkspaceRole
    invited_by: str | None
    expires_at: UTCDateTime | None
    member: bool  # you're in it already


class MoveIn(BaseModel):
    uid: str = Field(max_length=300)


class EventOut(BaseModel):
    id: int
    uid: str | None
    actor_id: str
    kind: str  # tracked, untracked, status, note, todo_done, joined, left, removed, role, owner, moved_in,
    # and Phase 9.4's restored, deleted, archived, unarchived
    detail: str | None  # status: "old>new"; todo_done: the to-do; removed, role, owner: the member's user id
    at: UTCDateTime


class EventsOut(BaseModel):
    events: list[EventOut]


class AssigneeIn(BaseModel):
    assignee_id: str | None = Field(max_length=200)  # a member of the workspace; null: everyone

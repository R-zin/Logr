"""Reading a hackathon from text or a link (Phase 10.1-10.2), signed in:

- ``POST /api/ingest`` ``{"text": ...}`` or ``{"url": ...}`` (exactly one) asks
  the extractor for a draft and returns it (201; 200 when it is a pending
  draft of the same input, which costs nothing again). A link is fetched only
  through ``ingest_policy`` (the SSRF guard, LinkedIn never, robots.txt, bot
  walls); its refusals come back as 400 with ``paste_instead``. Text may say
  where it came from (``source_url``, never fetched) and how
  (``source_kind``: ``email`` or ``extension`` for those ways in).
- ``GET /api/ingest/drafts`` (yours, newest first), ``GET .../{id}``,
  ``POST .../{id}/save`` (the confirmation: the only way a draft becomes a
  listing; ``?workspace_id=`` with ``"track": true`` puts it on that board)
  and ``DELETE .../{id}`` (discard). Someone else's draft is 404.

Only users with a confirmed email address may extract; the daily cap and the
monthly budget are 429 and 503 with ``reason`` (``logr.extract``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from logr import extract, ingest, ingest_policy, limits, suggestions
from logr.extract import Draft
from logr.limits import URL_CHARS
from logr.models import Kind, Mode

from . import ratelimit
from .deps import RowId, TrackingScope, UserViewDep, View, bad_request, not_found
from .ratelimit import Limit
from .schemas import ListingOut, SuggestionOut, TrackedOut, UTCDateTime

router = APIRouter(prefix="/api/ingest")

# Pages fetched for one user: each is a request Logr makes to someone's site.
FETCH_LIMIT = Limit("ingest-fetch", 30, 3600)
NO_SUCH_DRAFT = "no such draft"
_UNAVAILABLE_STATUS = {"user_cap": 429, "budget": 503, "not_configured": 503}


def _without_secrets(v: str, name: str) -> str:
    """``v`` without its fragment (never sent to a server, and may hold a token), refused when it carries a user
    name or password: those would be stored, shown back and sent to the AI provider in the prompt."""
    try:
        p = urlsplit(v)
    except ValueError:
        return v  # the caller's own checks say what is wrong with it
    if p.username is not None or p.password is not None or "@" in p.netloc:
        raise ValueError(f"{name} must not contain a user name or password")
    return v.split("#", 1)[0]


class IngestIn(BaseModel):
    """What to read: ``text`` or ``url``, exactly one."""

    model_config = ConfigDict(extra="forbid")
    text: str | None = Field(default=None, description="pasted text (at most limits.INGEST_TEXT_CHARS)")
    url: str | None = Field(default=None, max_length=URL_CHARS, description="a page for Logr to read")
    source_url: str | None = Field(default=None, max_length=URL_CHARS,
                                   description="with text: the page it came from (never fetched)")
    source_kind: Literal["text", "url", "email", "extension"] | None = Field(
        default=None, description="with text: text (default), email or extension")
    tz: str | None = Field(default=None, max_length=64,
                           description="IANA zone for dates the text gives without one (default: your tz pref)")

    @field_validator("source_url")
    @classmethod
    def _http(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        try:
            p = urlsplit(v)
        except ValueError:
            raise ValueError("source_url must be an http(s) address") from None
        if p.scheme.lower() not in ("http", "https") or not p.hostname or any(c.isspace() for c in v):
            raise ValueError("source_url must be an http(s) address")
        return _without_secrets(v, "source_url")

    @field_validator("url")
    @classmethod
    def _no_userinfo(cls, v: str | None) -> str | None:
        return None if v is None else _without_secrets(v.strip(), "url")

    @model_validator(mode="after")
    def _one(self) -> IngestIn:
        if (self.text is None) == (self.url is None):
            raise ValueError("send either text or url, not both")
        if self.url is not None and (self.source_url is not None or self.source_kind not in (None, "url")):
            raise ValueError("source_url and source_kind go with text; a url is read by Logr itself")
        if self.text is not None and self.source_kind == "url":
            raise ValueError("source_kind url means Logr read the page itself: send the url instead")
        return self


class DraftOut(Draft):
    """A draft (``logr.extract.Draft``) with its id and where it stands."""

    id: int
    created_at: UTCDateTime
    source_kind: str
    status: Literal["pending", "saved", "discarded"]
    saved_uid: str | None = None  # the listing it became, once saved


class DraftsOut(BaseModel):
    drafts: list[DraftOut]


class ListingEdits(BaseModel):
    """The user's changes to a draft before saving it: any field of
    ``ListingIn``; one left out keeps the draft's value, null clears it."""

    model_config = ConfigDict(extra="forbid")
    title: str | None = None
    url: str | None = None
    organizer: str | None = None
    mode: Mode | None = None
    location: str | None = None
    prize: str | None = None
    themes: list[str] | None = None
    team_size_min: int | None = None
    team_size_max: int | None = None
    kind: Kind | None = None
    registration_opens_at: datetime | None = None
    registration_closes_at: datetime | None = None
    submission_deadline: datetime | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None


class SaveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    listing: ListingEdits = Field(default_factory=ListingEdits)
    override_not_hackathon: bool = False  # needed when the draft says it isn't a hackathon
    suggest: bool = False  # also suggest it for everyone (Phase 8.4)
    credit: bool = False  # with your GitHub login, once approved
    track: bool = False  # also track it: on your board, or on ?workspace_id='s


class SavedOut(BaseModel):
    draft: DraftOut
    hackathon: ListingOut
    suggestion: SuggestionOut | None
    tracked: TrackedOut | None


def _out(rec: ingest.DraftRecord) -> DraftOut:
    return DraftOut(**rec.draft.model_dump(), id=rec.id, created_at=rec.created_at, source_kind=rec.source_kind,
                    status=rec.status, saved_uid=rec.saved_uid)  # type: ignore[arg-type]  # the column CHECKs it


def _refused(status: int, detail: str, **more: Any) -> JSONResponse:
    return JSONResponse({"detail": detail, **more}, status_code=status)


def _unavailable(exc: extract.ExtractorUnavailable) -> JSONResponse:
    return _refused(_UNAVAILABLE_STATUS[exc.reason], str(exc), reason=exc.reason)


def _user_tz(body: IngestIn, view: View) -> str:
    """The zone for dates the text gives without one: the request's, else the
    user's preference, else UTC."""
    name = body.tz or view.pref_values.get("tz") or "UTC"
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise bad_request(f"unknown timezone {name!r}: give an IANA name like Asia/Kolkata") from None
    return name


@router.post("", response_model=DraftOut, status_code=201,
             responses={200: {"description": "your pending draft of the same input"}})
def read_hackathon(body: IngestIn, request: Request, response: Response, view: UserViewDep) -> Any:
    """A draft for you to check; nothing is saved until you confirm it."""
    db = view.store.db
    if not ingest.may_extract(db, view.user_id):
        return _refused(403, str(ingest.NeedsVerifiedEmail()))
    tz = _user_tz(body, view)
    try:
        extractor = extract.get_extractor(db, request.app.state.llm)
    except extract.ExtractorUnavailable as exc:
        return _unavailable(exc)
    if body.text is not None:
        if len(body.text) > limits.INGEST_TEXT_CHARS:
            raise bad_request(f"the text is too long: at most {limits.INGEST_TEXT_CHARS} characters. Paste only "
                              "the part about the hackathon.")
        text, kind, source_url = body.text, body.source_kind or "text", body.source_url
    else:
        ratelimit.enforce(request, FETCH_LIMIT, view.user_id)
        try:
            source_url, text = ingest_policy.fetch_text(body.url or "")
        except ingest_policy.CantFetch as exc:
            return _refused(400, str(exc), paste_instead=isinstance(exc, ingest_policy.PasteInstead))
        if not text.strip():
            return _refused(400, "Logr found no text on that page. Open it and paste its text instead.",
                            paste_instead=True)
        kind = "url"
    try:
        rec, created = ingest.create(db, view.user_id, text, source_kind=kind, source_url=source_url,
                                     extractor=extractor, user_tz=tz)
    except extract.ExtractorUnavailable as exc:
        return _unavailable(exc)
    except extract.ExtractorError as exc:
        return _refused(502, str(exc))
    except ingest.NeedsVerifiedEmail as exc:
        return _refused(403, str(exc))
    except ValueError as exc:  # nothing to read
        raise bad_request(str(exc)) from None
    if not created:
        response.status_code = 200
    return _out(rec)


@router.get("/drafts", response_model=DraftsOut)
def my_drafts(view: UserViewDep, status: Literal["pending", "saved", "discarded"] | None = None) -> DraftsOut:
    return DraftsOut(drafts=[_out(r) for r in ingest.mine(view.store.db, view.user_id, status)])


def _get(view: View, draft_id: int) -> ingest.DraftRecord:
    try:
        return ingest.get(view.store.db, view.user_id, draft_id)
    except ingest.NotFound:
        raise not_found(NO_SUCH_DRAFT) from None


@router.get("/drafts/{draft_id}", response_model=DraftOut)
def one_draft(draft_id: RowId, view: UserViewDep) -> DraftOut:
    return _out(_get(view, draft_id))


def _problems(exc: ValidationError) -> str:
    return "; ".join((f"{'.'.join(map(str, e['loc']))}: " if e["loc"] else "") + e["msg"].removeprefix(
        "Value error, ") for e in exc.errors())


@router.post("/drafts/{draft_id}/save", response_model=SavedOut, dependencies=[TrackingScope])
def save_draft(draft_id: RowId, body: SaveIn, view: UserViewDep) -> Any:
    """Confirm the draft: saved as a hackathon added by hand, with your edits."""
    if view.scope is not None and not body.track:
        raise bad_request("workspace_id says which board to track it on: send \"track\": true with it")
    try:
        done = ingest.save(view.store, view.user_id, draft_id, body.listing.model_dump(exclude_unset=True),
                           override_not_hackathon=body.override_not_hackathon, suggest=body.suggest,
                           credit=body.credit, tracker=view.tracker if body.track else None)
    except ingest.NotFound:
        raise not_found(NO_SUCH_DRAFT) from None
    except (ingest.NotPending, ingest.NotAHackathon) as exc:
        return _refused(409, str(exc))
    except ValidationError as exc:
        raise bad_request(_problems(exc)) from None
    except suggestions.NoPublicName as exc:
        raise bad_request(str(exc)) from None
    h = view.store.get(done.hackathon.uid) or done.hackathon  # a workspace's once tracked there
    s = done.suggestion
    return SavedOut(
        draft=_out(done.record), hackathon=view.listing_out(h, []),
        suggestion=SuggestionOut(id=s.id, listing=s.listing, credit=s.credit, status=s.status,  # type: ignore[arg-type]
                                 created_at=s.created_at, reviewed_at=s.reviewed_at, reason=s.reason,
                                 uid=s.uid) if s is not None else None,
        tracked=view.tracked_out(done.tracked) if done.tracked is not None else None)


@router.delete("/drafts/{draft_id}", status_code=204)
def discard_draft(draft_id: RowId, view: UserViewDep) -> Response:
    """Discard a pending draft (kept, marked discarded, until retention deletes it)."""
    try:
        ingest.discard(view.store.db, view.user_id, draft_id)
    except ingest.NotFound:
        raise not_found(NO_SUCH_DRAFT) from None
    except ingest.NotPending as exc:
        return _refused(409, str(exc))
    return Response(status_code=204)

"""Suggestions for everyone (Phase 8.4).

Signed in: POST /api/suggestions (a new hackathon, or one you added by hand),
GET /api/suggestions (yours, with their status and any reason), DELETE
/api/suggestions/{id}/credit (take your name off it, also once approved).
Admins: GET /api/admin/suggestions (the review queue, with warnings about
listings already public), PUT /api/admin/suggestions/{id} (correct it),
POST .../approve and .../reject, and POST /api/admin/hackathons/{uid}/take-down
for a community listing."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Response

from logr import manual, suggestions
from logr.manual import ListingFields
from logr.store import Store

from .deps import AdminDep, RowId, StoreDep, UserViewDep, bad_request, not_found
from .schemas import (
    AdminSuggestionOut,
    AdminSuggestionsOut,
    DuplicateOut,
    ReasonIn,
    SuggestionIn,
    SuggestionOut,
    SuggestionsOut,
    TakeDownIn,
)

router = APIRouter(prefix="/api/suggestions")
admin_router = APIRouter(prefix="/api/admin")


def _out(s: suggestions.Suggestion) -> SuggestionOut:
    return SuggestionOut(id=s.id, listing=s.listing, credit=s.credit, status=s.status,  # type: ignore[arg-type]
                         created_at=s.created_at, reviewed_at=s.reviewed_at, reason=s.reason, uid=s.uid)


def _admin_out(s: suggestions.Suggestion, logins: dict[str, str],
               catalog: suggestions.Catalog | None = None) -> AdminSuggestionOut:
    dups = catalog.duplicates(s.listing) if catalog is not None and s.status == suggestions.PENDING else []
    return AdminSuggestionOut(**dict(_out(s)), user_id=s.user_id, login=logins.get(s.user_id),
                              reviewed_by=s.reviewed_by,
                              duplicates=[DuplicateOut(uid=d.uid, title=d.title, url=d.url, source=d.source,
                                                       why=d.why) for d in dups])  # type: ignore[arg-type]


def _one(store: Store, s: suggestions.Suggestion) -> AdminSuggestionOut:
    catalog = suggestions.Catalog(store.all()) if s.status == suggestions.PENDING else None
    return _admin_out(s, suggestions.logins(store.db, [s.user_id]), catalog)


def _conflict(exc: Exception) -> HTTPException:
    return HTTPException(status_code=409, detail=str(exc))


# --- yours ------------------------------------------------------------------------


@router.post("", response_model=SuggestionOut, status_code=201)
def make_suggestion(body: SuggestionIn, view: UserViewDep) -> SuggestionOut:
    try:
        if body.uid is not None:
            s = suggestions.suggest_own(view.store, view.user_id, body.uid, credit=body.credit)
        else:
            assert body.listing is not None  # SuggestionIn checks there's one of them
            s = suggestions.suggest(view.store.db, view.user_id, body.listing, credit=body.credit)
    except manual.NotYours:
        raise not_found(f"no hackathon {body.uid!r} that you added") from None
    except suggestions.NoPublicName as exc:
        raise bad_request(str(exc)) from None
    return _out(s)


@router.delete("/{suggestion_id}/credit", response_model=SuggestionOut)
def withdraw_credit(suggestion_id: RowId, view: UserViewDep) -> SuggestionOut:
    """Take your name off a suggestion, and off its public listing once approved."""
    try:
        return _out(suggestions.withdraw_credit(view.store.db, view.user_id, suggestion_id))
    except suggestions.NotFound as exc:
        raise not_found(str(exc)) from None


@router.get("", response_model=SuggestionsOut)
def my_suggestions(view: UserViewDep) -> SuggestionsOut:
    return SuggestionsOut(suggestions=[_out(s) for s in suggestions.mine(view.store.db, view.user_id)])


# --- review (admins) ------------------------------------------------------------------


@admin_router.get("/suggestions", response_model=AdminSuggestionsOut)
def review_queue(store: StoreDep, _: AdminDep,
                 status: Literal["pending", "approved", "rejected", "all"] = "pending") -> AdminSuggestionsOut:
    items = suggestions.review_queue(store.db, None if status == "all" else status)
    logins = suggestions.logins(store.db, (s.user_id for s in items))
    catalog = suggestions.Catalog(store.all()) if any(s.status == suggestions.PENDING for s in items) else None
    return AdminSuggestionsOut(suggestions=[_admin_out(s, logins, catalog) for s in items])


@admin_router.put("/suggestions/{suggestion_id}", response_model=AdminSuggestionOut)
def edit_suggestion(suggestion_id: RowId, body: ListingFields, store: StoreDep, _: AdminDep) -> AdminSuggestionOut:
    try:
        return _one(store, suggestions.edit(store.db, suggestion_id, body))
    except suggestions.NotFound as exc:
        raise not_found(str(exc)) from None
    except suggestions.NotPending as exc:
        raise _conflict(exc) from None


@admin_router.post("/suggestions/{suggestion_id}/approve", response_model=AdminSuggestionOut)
def approve_suggestion(suggestion_id: RowId, store: StoreDep, admin: AdminDep) -> AdminSuggestionOut:
    """Add it to the public catalog as a community listing."""
    try:
        return _one(store, suggestions.approve(store, suggestion_id, admin.id))
    except suggestions.NotFound as exc:
        raise not_found(str(exc)) from None
    except suggestions.NotPending as exc:
        raise _conflict(exc) from None


@admin_router.post("/suggestions/{suggestion_id}/reject", response_model=AdminSuggestionOut)
def reject_suggestion(suggestion_id: RowId, body: ReasonIn, store: StoreDep, admin: AdminDep) -> AdminSuggestionOut:
    try:
        return _one(store, suggestions.reject(store.db, suggestion_id, admin.id, body.reason))
    except suggestions.NotFound as exc:
        raise not_found(str(exc)) from None
    except suggestions.NotPending as exc:
        raise _conflict(exc) from None


@admin_router.post("/hackathons/{uid}/take-down", status_code=204)
def take_down(uid: str, body: TakeDownIn, store: StoreDep, admin: AdminDep) -> Response:
    """Remove a community listing from the public catalog."""
    try:
        suggestions.take_down(store, uid, admin.id, body.reason)
    except suggestions.NotFound as exc:
        raise not_found(str(exc)) from None
    return Response(status_code=204)

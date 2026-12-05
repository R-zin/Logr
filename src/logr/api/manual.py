"""Hackathons added by hand (signed in): POST /api/hackathons, PUT and DELETE
/api/hackathons/{uid}. Each is the caller's own and nobody else's: another
user's uid (or a public listing's) is 404, as if it didn't exist.

Phase 9 review: one on a workspace's board is the workspace's (``logr.manual``):
its editors may PUT it and its owner DELETE it (a viewer gets 403, a
non-member 404)."""

from __future__ import annotations

from fastapi import APIRouter, Response

from logr import manual
from logr.manual import ListingFields

from .deps import UserViewDep, not_found
from .schemas import ListingOut

router = APIRouter(prefix="/api/hackathons")


@router.post("", response_model=ListingOut, status_code=201)
def add_hackathon(body: ListingFields, view: UserViewDep) -> ListingOut:
    """A hackathon only you see: in your Discover list, calendar and reminders."""
    h = manual.add(view.store, view.user_id, body)
    return view.listing_out(h, [])


@router.put("/{uid}", response_model=ListingOut)
def edit_hackathon(uid: str, body: ListingFields, view: UserViewDep) -> ListingOut:
    try:
        h = manual.edit(view.store, view.user_id, uid, body)
    except manual.NotYours:
        raise not_found(f"no hackathon {uid!r} that you added") from None
    return view.listing_out(h, [])


@router.delete("/{uid}", status_code=204)
def delete_hackathon(uid: str, view: UserViewDep) -> Response:
    """Delete it, with its date history and your tracking of it (a workspace's:
    with the workspace's tracking of it, which only its owner may)."""
    try:
        manual.remove(view.store, view.user_id, uid)
    except manual.NotYours:
        raise not_found(f"no hackathon {uid!r} that you added") from None
    return Response(status_code=204)

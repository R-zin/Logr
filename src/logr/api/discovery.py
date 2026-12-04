"""Discovery, signed in (Phase 8.3): "not interested" with undo, and the
last look at Discover that "new" is measured from.

Both are per user and never part of the listings cache; ``GET
/api/hackathons`` applies them on top (``View.hidden``, ``View.pref_values``).
"""

from __future__ import annotations

from fastapi import APIRouter, Response

from logr import discovery

from .deps import UserViewDep, not_found
from .schemas import NotInterestedIn, NotInterestedList, NotInterestedOut, SeenOut

router = APIRouter(prefix="/api")


@router.get("/not-interested", response_model=NotInterestedList)
def list_not_interested(view: UserViewDep) -> NotInterestedList:
    """Most recently hidden first, each with its listing (null if it has gone)."""
    return NotInterestedList(items=[NotInterestedOut(uid=uid, at=at, hackathon=view.listing_for(uid))
                                    for uid, at in view.not_interested.all()])


@router.post("/not-interested", response_model=NotInterestedOut, status_code=201)
def hide(body: NotInterestedIn, view: UserViewDep, response: Response) -> NotInterestedOut:
    """201 when hidden now, 200 when it already was. Only a listing this user
    may see (``View.visible``): anything else is 404, as for tracking."""
    h = view.store.get(body.uid)
    if h is None or not view.visible(h):
        raise not_found(f"no hackathon {body.uid!r}")
    if not view.not_interested.add(body.uid):
        response.status_code = 200
    at = next(at for uid, at in view.not_interested.all() if uid == body.uid)
    return NotInterestedOut(uid=body.uid, at=at)


@router.delete("/not-interested/{uid}", status_code=204)
def unhide(uid: str, view: UserViewDep) -> Response:
    """Undo. 404 when this user hadn't hidden it (whoever else has)."""
    if not view.not_interested.remove(uid):
        raise not_found(f"{uid!r} isn't hidden")
    return Response(status_code=204)


@router.post("/discover/seen", response_model=SeenOut)
def mark_seen(view: UserViewDep) -> SeenOut:
    """Record now as this user's last look at Discover; listings first seen
    after it are marked new next time. An explicit call, so that reading the
    list never changes anything: the dashboard makes it once per visit."""
    previous = discovery.mark_seen(view.prefs, view.now)
    return SeenOut(previous=previous, seen_at=view.now)

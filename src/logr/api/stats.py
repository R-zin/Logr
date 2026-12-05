"""GET /api/stats (signed in): the Stats page's numbers (``logr.stats``).

Your own board, or with ``workspace_id`` a workspace you are a member of (any
role may read; anyone else gets 404, as on every workspace route). Months are
counted in ``tz``, else your ``tz`` preference, else UTC.
"""

from __future__ import annotations

from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query

from logr import stats
from logr.scopes import Forbidden, NotFound, Role, scope_for

from .deps import UserViewDep, bad_request, not_found

router = APIRouter()


@router.get("/api/stats", response_model=stats.Stats)
def get_stats(view: UserViewDep,
              workspace_id: Annotated[int | None, Query(ge=1)] = None,
              months: Annotated[int, Query(ge=1, le=stats.MONTHS_MAX)] = stats.MONTHS_DEFAULT,
              tz: Annotated[str | None, Query(max_length=64)] = None) -> stats.Stats:
    try:
        scope = scope_for(view.store.db, view.user_id, workspace_id, Role.VIEWER)
    except NotFound:
        raise not_found(f"no workspace {workspace_id}") from None
    except Forbidden as exc:  # pragma: no cover - every member may read
        raise HTTPException(status_code=403, detail=str(exc)) from None
    name = (tz or "").strip()
    if name:
        try:
            zone = ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise bad_request(f"unknown timezone {name!r} (use an IANA name like Asia/Kolkata)") from None
    else:
        name, zone = _pref_tz(view)
    return stats.compute(view.store.db, scope, viewer_id=view.user_id, tz=zone, tz_name=name, months=months)


def _pref_tz(view: UserViewDep) -> tuple[str, ZoneInfo]:
    """The user's ``tz`` preference, or UTC when it's unset or unknown."""
    name = (view.pref_values.get("tz") or "").strip()
    if name:
        try:
            return name, ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    return "UTC", ZoneInfo("UTC")

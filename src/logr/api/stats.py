"""GET /api/stats (signed in): the Stats page's numbers (``logr.stats``).

Your own board, or with ``workspace_id`` a workspace you are a member of (any
role may read; anyone else gets 404, as on every workspace route: the check is
``deps.tracking_scope``, the tracking routes' own). Months are counted in
``tz``, else your ``tz`` preference, else UTC.
"""

from __future__ import annotations

from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Query

from logr import stats
from logr.scopes import Scope

from .deps import TrackingScope, UserViewDep, bad_request

router = APIRouter()


@router.get("/api/stats", response_model=stats.Stats, dependencies=[TrackingScope])
def get_stats(view: UserViewDep,
              months: Annotated[int, Query(ge=1, le=stats.MONTHS_MAX)] = stats.MONTHS_DEFAULT,
              tz: Annotated[str | None, Query(max_length=64)] = None) -> stats.Stats:
    """``?workspace_id=`` (taken by ``TrackingScope``): that workspace's board."""
    scope = view.scope or Scope.user(view.user_id)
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

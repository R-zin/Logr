"""Saved searches and preferences (signed in): /api/searches, /api/prefs."""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request, Response

from logr import discovery, limits, notify, workspaces
from logr.searches import PREF_KEYS, SECRET_PREF_KEYS, Filter
from logr.sources.luma import resolve_place

from . import ratelimit
from .deps import UserViewDep, View, bad_request, not_found
from .feeds import email_needs_link, send_link
from .schemas import AlertIn, PrefIn, PrefOut, PrefSet, SearchIn, SearchOut

router = APIRouter(prefix="/api")


def _norm_name(name: str) -> str:
    return name.strip().lower()


def _default_name(view: View) -> str | None:
    d = view.prefs.get("default_search")
    return _norm_name(d) if d else None


def _search_out(name: str, f: Filter, default: str | None, alert: str = "off") -> SearchOut:
    return SearchOut(name=name, filter=f.to_dict(), description=f.describe(), is_default=default == name,
                     alert=alert)  # type: ignore[arg-type]


@router.get("/searches", response_model=list[SearchOut])
def list_searches(view: UserViewDep) -> list[SearchOut]:
    default = _default_name(view)
    alerts = view.searches.alerts()
    return [_search_out(n, f, default, alerts.get(n, "off")) for n, f in view.searches.all()]


@router.put("/searches/{name}", response_model=SearchOut)
def save_search(name: str, body: SearchIn, view: UserViewDep) -> SearchOut:
    try:
        f = Filter.from_dict(body.filter)
    except (ValueError, TypeError) as exc:
        raise bad_request(f"bad filter: {exc}") from None
    if f.is_empty():
        raise bad_request("nothing to save; give at least one filter criterion")
    try:
        view.searches.save(name, f, alert=body.alert)
    except ValueError as exc:
        raise bad_request(str(exc)) from None
    key = _norm_name(name)
    return _search_out(key, view.searches.get(key) or f, _default_name(view), view.searches.alerts().get(key, "off"))


@router.put("/searches/{name}/alert", response_model=SearchOut)
def set_search_alert(name: str, body: AlertIn, view: UserViewDep) -> SearchOut:
    """Phase 9.1: digests of new matches for this search (off, instant, daily, weekly)."""
    key = _norm_name(name)
    if not view.searches.set_alert(key, body.alert):
        raise not_found(f"no saved search {key!r}")
    f = view.searches.get(key)
    assert f is not None
    return _search_out(key, f, _default_name(view), body.alert)


@router.delete("/searches/{name}", status_code=204)
def delete_search(name: str, view: UserViewDep) -> Response:
    key = _norm_name(name)
    if not view.searches.delete(key):
        raise not_found(f"no saved search {key!r}")
    if _default_name(view) == key:
        view.prefs.unset("default_search")
    return Response(status_code=204)


@router.get("/prefs", response_model=dict[str, PrefOut])
def get_prefs(view: UserViewDep) -> dict[str, PrefOut]:
    values = view.prefs.all()
    return {k: PrefOut(value=_display(k, values.get(k)), description=desc) for k, desc in PREF_KEYS.items()}


NOTIFY_PREF_KEYS = notify.VALIDATED_PREF_KEYS
MASK_CHAR = "\u2022"  # "•", which notify.mask_secret uses for the hidden part


def _display(key: str, value: str | None) -> str | None:
    """A pref value as shown to clients: secrets masked."""
    return notify.mask_secret(value) if value and key in SECRET_PREF_KEYS else value


def validate_pref(key: str, value: str, view: View) -> str:
    """Same rules as ``logr prefs set`` (cli._validate_pref); returns the value to store."""
    value = value.strip()
    limits.check_text(key, value, limits.PREF_CHARS)  # before parsing it (400 via LimitReached)
    if key == "tz":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise bad_request(f"unknown timezone {value!r} (use an IANA name like Asia/Kolkata)") from None
    elif key == "default_search":
        value = _norm_name(value)
        if not value or view.searches.get(value) is None:
            raise bad_request(f"no saved search {value!r}")
    elif key == "luma_near":
        places = [p.strip() for p in value.split(";") if p.strip()]
        if not places:
            raise bad_request("luma_near needs at least one place")
        for p in places:
            try:
                resolve_place(p)
            except ValueError as exc:
                raise bad_request(str(exc)) from None
        value = ";".join(places)
    elif key in NOTIFY_PREF_KEYS:
        if key in SECRET_PREF_KEYS:
            # The client only ever sees the masked form; never store it back.
            current = view.prefs.get(key)
            if MASK_CHAR in value or (current and value == notify.mask_secret(current)):
                raise bad_request("enter the full ntfy topic address" if key == "notify_ntfy"
                                  else "enter the full webhook URL")
        try:
            value = notify.validate_pref(key, value)
        except ValueError as exc:
            raise bad_request(str(exc)) from None
    elif key in discovery.PREF_KEYS:  # the profile and the last look at Discover (Phase 8.2-8.3)
        try:
            value = discovery.validate_pref(key, value)
        except ValueError as exc:
            raise bad_request(str(exc)) from None
    elif key == workspaces.FEED_PREF:  # Phase 9.2
        try:
            value = workspaces.validate_feed_pref(value)
        except ValueError as exc:
            raise bad_request(str(exc)) from None
    return value


@router.put("/prefs/{key}", response_model=PrefSet)
def set_pref(request: Request, key: str, body: PrefIn, view: UserViewDep) -> PrefSet:
    if key not in PREF_KEYS:
        raise not_found(f"unknown preference {key!r}")
    value = validate_pref(key, body.value, view)
    link = key == "notify_email" and email_needs_link(request, view, value)
    if link:
        ratelimit.enforce(request, ratelimit.EMAIL_CONFIRM, view.user_id)
    view.prefs.set(key, value)
    return PrefSet(key=key, value=_display(key, value) or value, description=PREF_KEYS[key],
                   confirmation=send_link(request, view, value) if link else None)


@router.delete("/prefs/{key}", status_code=204)
def unset_pref(key: str, view: UserViewDep) -> Response:
    if key not in PREF_KEYS:
        raise not_found(f"unknown preference {key!r}")
    view.prefs.unset(key)
    return Response(status_code=204)

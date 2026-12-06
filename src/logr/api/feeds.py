"""Notifications and the calendar feed (Phase 5): /api/calendar.ics, /api/feed,
/api/notify."""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response

from logr import emailconfirm, ics, notify
from logr.models import utcnow
from logr.searches import SECRET_PREF_KEYS

from . import ratelimit
from .deps import StoreDep, UserViewDep, View, bad_request, not_found
from .schemas import (
    ChannelOut,
    ConfirmationSent,
    EmailConfirmIn,
    EmailConfirmOut,
    FeedOut,
    NotifyOut,
    NotifyTestOut,
)

router = APIRouter(prefix="/api")

ChannelName = Literal["email", "telegram", "discord", "ntfy", "webhook"]
CHANNEL_PREFS: dict[ChannelName, str] = {
    "email": "notify_email", "telegram": "notify_telegram_chat", "discord": "notify_discord_webhook",
    "ntfy": "notify_ntfy", "webhook": "notify_webhook"}  # ntfy and webhook: Phase 9.3
ICS_TYPE = "text/calendar; charset=utf-8"


def notifier_config(request: Request) -> notify.NotifierConfig:
    return request.app.state.notifier


# --- calendar feed -----------------------------------------------------------------


@router.get("/calendar.ics", response_class=Response,
            responses={200: {"content": {"text/calendar": {}}}, 404: {"description": "missing or unknown token"}})
def calendar_ics(request: Request, store: StoreDep, token: str | None = None) -> Response:
    # The token is the credential: no cookie needed, and a missing token is a 404
    # like an unknown one, so guessing learns nothing.
    user_id = ics.FeedTokens(store.db).user_for(token or "")
    if user_id is None:
        raise not_found("unknown calendar feed")
    # every subscriber's calendar app polls this: take the merged groups from the cache
    groups = View(store, None, cache=getattr(request.app.state, "listings", None)).listings(include_delisted=True)
    best = {uid: lst.primary for uid, lst in groups.by_uid.items()}
    body = ics.build_calendar(ics.tracked_events(store, user_id, utcnow(), best=best))
    return Response(content=body.encode("utf-8"), media_type=ICS_TYPE,
                    headers={"Cache-Control": "private, max-age=300"})


def _base_url(request: Request) -> str:
    base = notifier_config(request).base_url or os.environ.get("LOGR_BASE_URL", "").strip()
    return (base or str(request.base_url)).rstrip("/")


def _feed_out(request: Request, token: str) -> FeedOut:
    url = f"{_base_url(request)}/api/calendar.ics?token={token}"
    _, sep, rest = url.partition("://")
    return FeedOut(url=url, webcal_url=f"webcal://{rest}" if sep else url)


@router.get("/feed", response_model=FeedOut)
def get_feed(request: Request, view: UserViewDep) -> FeedOut:
    return _feed_out(request, ics.FeedTokens(view.store.db).get_or_create(view.user_id))


@router.post("/feed/rotate", response_model=FeedOut)
def rotate_feed(request: Request, view: UserViewDep) -> FeedOut:
    return _feed_out(request, ics.FeedTokens(view.store.db).rotate(view.user_id))


# --- notifications -----------------------------------------------------------------


def _fmt_offset(o: timedelta) -> str:
    secs = int(o.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs % size == 0:
            return f"{secs // size}{unit}"
    return f"{secs // 60}m"  # pragma: no cover - offsets are whole minutes


DEFAULT_OFFSETS_TEXT = ",".join(_fmt_offset(o) for o in notify.DEFAULT_OFFSETS)


def _user_prefs(view: View) -> dict[str, str]:
    return {k: v for k, v in view.prefs.all().items() if v}


@router.get("/notify", response_model=NotifyOut)
def get_notify(request: Request, view: UserViewDep) -> NotifyOut:
    config = notifier_config(request)
    prefs = _user_prefs(view)
    available = {"email": config.email_enabled, "telegram": config.telegram_enabled, "discord": True,
                 "ntfy": True, "webhook": True}
    channels: dict[ChannelName, ChannelOut] = {}
    for name, key in CHANNEL_PREFS.items():
        value = prefs.get(key)
        if value and key in SECRET_PREF_KEYS:
            value = notify.mask_secret(value)
        confirmation = None
        if value and name == "email" and emailconfirm.needs_confirmation(view.user_id):
            confirmation = emailconfirm.state(view.store.db, view.user_id, value)
        channels[name] = ChannelOut(configured=bool(value), available=available[name], destination=value,
                                    confirmation=confirmation)
    return NotifyOut(
        channels=channels,
        remind_offsets=prefs.get("remind_offsets") or DEFAULT_OFFSETS_TEXT,
        last_pass_at=notify.Outbox(view.store.db).last_pass(view.user_id),
        **_controls(prefs),
    )


def _controls(prefs: dict[str, str]) -> dict:
    """Phase 9.3: quiet hours, routing and the webhook's format, for GET /api/notify."""
    routes = notify.routes_of(prefs)
    fmt = (prefs.get("notify_webhook_format") or "json").strip().lower()
    return {"quiet_hours": prefs.get("quiet_hours") or None,
            "routes": {k: [c for c in notify.CHANNEL_NAMES if c in chans] for k, chans in routes.items()},
            "webhook_format": fmt if fmt in notify.WEBHOOK_FORMATS else "json"}


@router.post("/notify/test", response_model=NotifyTestOut)
def test_notify(request: Request, view: UserViewDep) -> NotifyTestOut:
    prefs = _user_prefs(view)
    if not any(prefs.get(k) for k in CHANNEL_PREFS.values()):
        raise bad_request("no notification channel configured; set notify_email, "
                          "notify_telegram_chat, notify_discord_webhook, notify_ntfy or notify_webhook first")
    ratelimit.enforce(request, ratelimit.NOTIFY_TEST, view.user_id)
    usable = emailconfirm.usable_prefs(view.store.db, view.user_id, prefs)
    results = notify.send_test(usable, notifier_config(request))
    if "notify_email" in prefs and "notify_email" not in usable:
        bounced = emailconfirm.state(view.store.db, view.user_id, prefs["notify_email"]) == "bounced"
        results["email"] = ("this address bounced; send a new confirmation link to use it again" if bounced
                            else "not confirmed yet: open the link in the confirmation email")
    return NotifyTestOut(results=dict(sorted(results.items())))


# --- confirming the reminder email address ------------------------------------


def email_needs_link(request: Request, view: View, address: str) -> bool:
    """Saving ``address`` should send a confirmation link."""
    return (emailconfirm.needs_confirmation(view.user_id) and notifier_config(request).email_enabled
            and emailconfirm.state(view.store.db, view.user_id, address) != "confirmed")


def send_link(request: Request, view: View, address: str) -> str:
    """Send the link (the caller has applied the rate limit); a sentence for the user."""
    try:
        notify.send_confirmation(view.store.db, view.user_id, address, notifier_config(request), _base_url(request))
    except notify.ChannelError as exc:
        return f"couldn't send the confirmation email ({exc}); try again later"
    return f"we sent a confirmation link to {address}: reminders start once you open it"


@router.post("/notify/email/resend", response_model=ConfirmationSent)
def resend_confirmation(request: Request, view: UserViewDep) -> ConfirmationSent:
    address = _user_prefs(view).get("notify_email")
    if not address:
        raise bad_request("set an email address first")
    if not email_needs_link(request, view, address):
        raise bad_request("this address doesn't need confirming" if notifier_config(request).email_enabled
                          else "the server can't send email (no SMTP configured)")
    ratelimit.enforce(request, ratelimit.EMAIL_CONFIRM, view.user_id)
    return ConfirmationSent(detail=send_link(request, view, address))


@router.post("/email/confirm", response_model=EmailConfirmOut,
             responses={400: {"description": "the link is unknown, used or expired"}})
def confirm_email(body: EmailConfirmIn, store: StoreDep) -> EmailConfirmOut:
    # The token is the proof (whoever has it can read that mailbox); no session
    # needed, so the link works in any browser. A POST, so link scanners that
    # fetch it don't confirm on the user's behalf.
    done = emailconfirm.confirm(store.db, body.token)
    if done is None:
        raise HTTPException(400, "this confirmation link is unknown, already used or expired; "
                                 "send a new one from Settings")
    return EmailConfirmOut(address=done[1])

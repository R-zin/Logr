"""Phase 10.2: your forwarding address (``logr.mailingest``).

GET /api/mailbox, POST /api/mailbox (turn it on), POST /api/mailbox/rotate
(a new address; the old one stops working), DELETE /api/mailbox (turn it off).
Mail to the address becomes a draft only when it comes from one of your
confirmed addresses (``senders``).
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from logr import mailingest

from .deps import StoreDep, UserDep, not_found
from .schemas import UTCDateTime

router = APIRouter(prefix="/api/mailbox")

NOT_SET_UP = "forwarding email to Logr isn't set up on this server"


class MailboxOut(BaseModel):
    available: bool  # this server reads forwarded email (LOGR_INGEST_*)
    address: str | None  # null: turned off
    created_at: UTCDateTime | None
    senders: list[str]  # mail to it must come from one of these: your confirmed addresses


def _config() -> mailingest.MailConfig | None:
    try:
        return mailingest.MailConfig.from_env()
    except ValueError:  # logr serve refuses a bad value at start; one changed since means off
        return None


def _out(store: StoreDep, user_id: str, config: mailingest.MailConfig | None) -> MailboxOut:
    box = mailingest.mailbox_of(store.db, user_id)
    senders = mailingest.senders(store.db, user_id)
    if box is None or config is None:
        return MailboxOut(available=config is not None, address=None, created_at=None, senders=senders)
    return MailboxOut(available=True, address=config.address(box.address_token),
                      created_at=datetime.fromisoformat(box.created_at.replace("Z", "+00:00")), senders=senders)


def _required() -> mailingest.MailConfig:
    config = _config()
    if config is None:
        raise HTTPException(409, NOT_SET_UP)
    return config


@router.get("", response_model=MailboxOut)
def my_mailbox(store: StoreDep, user: UserDep) -> MailboxOut:
    return _out(store, user.id, _config())


@router.post("", response_model=MailboxOut)
def turn_on(store: StoreDep, user: UserDep) -> MailboxOut:
    """Your address (the same one if it's on already); 409 where the server doesn't read email."""
    config = _required()
    mailingest.enable(store.db, user.id)
    return _out(store, user.id, config)


@router.post("/rotate", response_model=MailboxOut)
def rotate(store: StoreDep, user: UserDep) -> MailboxOut:
    config = _required()
    if mailingest.rotate(store.db, user.id) is None:
        raise not_found("forwarding is off: turn it on first")
    return _out(store, user.id, config)


@router.delete("", status_code=204)
def turn_off(store: StoreDep, user: UserDep) -> Response:
    """Mail to your address is no longer read (also when it was off already)."""
    mailingest.disable(store.db, user.id)
    return Response(status_code=204)

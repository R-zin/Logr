"""Phase 10.2: your personal access tokens (``logr.apitokens``).

GET /api/tokens, POST /api/tokens (the token is in this answer only),
DELETE /api/tokens/{token_id} (revoke). Managing tokens needs a session: an
access token can't list, make or revoke tokens (``apitokens.TOKEN_ROUTES``).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, Response
from pydantic import BaseModel, ConfigDict, Field

from logr import accounts, apitokens

from .deps import MAX_ID, StoreDep, UserDep, not_found
from .schemas import UTCDateTime

router = APIRouter(prefix="/api/tokens")


class TokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=500)  # checked again, closer, by apitokens.clean_name
    expires_days: int | None = None  # None: until you revoke it


class TokenOut(BaseModel):
    id: int
    name: str
    prefix: str  # its first characters, to tell your tokens apart
    created_at: UTCDateTime
    last_used_at: UTCDateTime | None
    expires_at: UTCDateTime | None
    expired: bool


class TokensOut(BaseModel):
    tokens: list[TokenOut]


class TokenCreated(BaseModel):
    token: str  # shown this once: the server keeps only its hash
    api_token: TokenOut


def _out(t: apitokens.ApiToken) -> TokenOut:
    return TokenOut(id=t.id, name=t.name, prefix=t.prefix, created_at=t.created_at, last_used_at=t.last_used_at,
                    expires_at=t.expires_at, expired=t.expired(accounts.utcnow()))


@router.get("", response_model=TokensOut)
def my_tokens(store: StoreDep, user: UserDep) -> TokensOut:
    return TokensOut(tokens=[_out(t) for t in apitokens.tokens_of(store.db, user.id)])


@router.post("", response_model=TokenCreated, status_code=201)
def create_token(body: TokenIn, store: StoreDep, user: UserDep) -> TokenCreated:
    """400 for a bad name or expiry, or past ``limits.API_TOKENS_MAX`` working tokens."""
    info, token = apitokens.create(store.db, user.id, body.name, days=body.expires_days)
    return TokenCreated(token=token, api_token=_out(info))


@router.delete("/{token_id}", status_code=204)
def revoke_token(token_id: Annotated[int, Path(ge=1, le=MAX_ID)], store: StoreDep, user: UserDep) -> Response:
    """It stops working at once; 404 for someone else's or one already revoked."""
    if not apitokens.revoke(store.db, user.id, token_id):
        raise not_found("no such token")
    return Response(status_code=204)

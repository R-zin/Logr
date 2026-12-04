"""Conditional GETs: ``ETag`` and ``If-None-Match`` for the reads the dashboard repeats.

The tag is a hash of the response body, so it changes whenever the body could
for any reason: a sync, your own tracking, another filter, a deadline passing.
Fields that differ on every request without meaning anything (the listing's
``now``) are left out of the hash, which is why the tag is weak (``W/``): two
responses with the same tag say the same thing, not byte for byte the same.

A request whose ``If-None-Match`` holds the current tag gets 304 with no body,
which the browser answers from its own copy. Signed-in responses are
``Cache-Control: private, no-cache`` (a browser may keep them but must ask each
time; shared caches must not keep them); signed-out ones are the same for
everyone, so just ``no-cache``. Both vary on Cookie, so a browser never reuses
one account's copy for another.
"""

from __future__ import annotations

import hashlib

from fastapi import Request, Response
from pydantic import BaseModel

PRIVATE = "private, no-cache"
PUBLIC = "no-cache"


def tag_for(data: bytes) -> str:
    return f'W/"{hashlib.sha256(data).hexdigest()[:32]}"'


def matches(header: str | None, tag: str) -> bool:
    """``If-None-Match`` against ``tag`` (weak comparison, as RFC 9110 asks for it)."""
    if not header:
        return False
    if header.strip() == "*":
        return True
    bare = tag.removeprefix("W/")
    return any(t.strip().removeprefix("W/") == bare for t in header.split(","))


def json_response(request: Request, body: bytes, *, private: bool, tagged: bytes | None = None) -> Response:
    """``body`` (JSON) with an ETag of ``tagged`` (default: the body itself), or
    304 if the client already has it."""
    tag = tag_for(body if tagged is None else tagged)
    headers = {"ETag": tag, "Cache-Control": PRIVATE if private else PUBLIC, "Vary": "Cookie"}
    if matches(request.headers.get("if-none-match"), tag):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


def model_response(request: Request, model: BaseModel, *, private: bool,
                   volatile: set[str] | None = None) -> Response:
    """``json_response`` for a response model; ``volatile`` fields aren't hashed."""
    body = model.model_dump_json().encode()
    tagged = model.model_dump_json(exclude=volatile).encode() if volatile else None
    return json_response(request, body, private=private, tagged=tagged)

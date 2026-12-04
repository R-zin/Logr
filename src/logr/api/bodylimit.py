"""A cap on the size of request bodies: 413 for anything over ``MAX_BODY``.

Nothing else stops a client (signed in or not) from sending a body of any size,
which the server would read into memory and parse in full; the write limit
counts requests, not bytes. Logr's largest legitimate body is a few tens of KB
(a note, a saved search, a to-do list), so 1 MiB is generous; there is no
upload or import over the API (``logr import`` is a CLI command). The
Caddyfile in ``deploy/`` sets the same limit in front.

A declared ``Content-Length`` over the limit is refused before the app runs; a
body without one (chunked) is counted as it is read, and refused once it goes
over.
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY = 1024 * 1024  # bytes; keep deploy/Caddyfile's request_body max_size the same


class BodyTooLarge(HTTPException):
    """Raised from ``receive``: an HTTPException, so FastAPI's body parsing lets
    it through (it turns other errors into 400) and the app answers 413."""

    def __init__(self, limit: int) -> None:
        super().__init__(status_code=413, detail=too_large_detail(limit))


def too_large_detail(limit: int) -> str:
    size = f"{limit // (1024 * 1024)} MiB" if limit % (1024 * 1024) == 0 else f"{limit} bytes"
    return f"request body too large: at most {size}"


def _declared_length(scope: Scope) -> int | None:
    value = Headers(scope=scope).get("content-length")
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


class BodyLimit:
    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.max_bytes
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await _refuse(limit)(scope, receive, send)
            return
        received = 0
        started = False

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge(limit)
            return message

        async def watched(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted, watched)
        except BodyTooLarge:
            if started:
                raise
            await _refuse(limit)(scope, receive, send)


def _refuse(limit: int) -> JSONResponse:
    # Connection: close, since the rest of the body is never read.
    return JSONResponse({"detail": too_large_detail(limit)}, status_code=413, headers={"Connection": "close"})

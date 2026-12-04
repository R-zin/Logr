"""Shared HTTP client: polite defaults, retries with backoff on transient
errors, and a cap on how much of a response is read."""

from __future__ import annotations

import time
from typing import Any

import httpx

USER_AGENT = "Logr/0.1 (hackathon deadline tracker; +https://github.com/r-zin/logr)"
RETRY_STATUSES = {429, 500, 502, 503, 504}
# The most of one response Logr reads (after decompression). The largest real
# page a connector reads is a few hundred KB; a source that sends far more is
# broken or hostile, and parsing it would hold the sync lock and the memory.
MAX_RESPONSE_BYTES = 10 * 1024 * 1024


class ResponseTooLarge(ValueError):
    """A response body over ``MAX_RESPONSE_BYTES``: the source's sync fails."""


class Http:
    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        retries: int = 3,
        backoff: float = 1.0,
        min_interval: float = 0.5,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(20.0),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
        )
        self.retries = retries
        self.backoff = backoff
        self.min_interval = min_interval  # crude per-process rate limit
        self.max_bytes = max_bytes
        self._last = 0.0

    def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        """One request, its body read up to ``max_bytes`` (``ResponseTooLarge``
        past that, without reading the rest)."""
        with self.client.stream(method, url, **kw) as resp:
            declared = resp.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > self.max_bytes:
                raise ResponseTooLarge(f"the response is {declared} bytes, over the {self.max_bytes} Logr reads")
            body = bytearray()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > self.max_bytes:
                    raise ResponseTooLarge(f"the response is over the {self.max_bytes} bytes Logr reads")
            # the body is decoded already: drop the headers that described the encoded one
            headers = [(k, v) for k, v in resp.headers.multi_items()
                       if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
            return httpx.Response(resp.status_code, headers=headers, content=bytes(body), request=resp.request)

    def _throttle(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            self._throttle()
            try:
                resp = self._send(method, url, **kw)
                if resp.status_code in RETRY_STATUSES and attempt < self.retries:
                    retry_after = resp.headers.get("Retry-After", "")
                    delay = float(retry_after) if retry_after.isdigit() else self.backoff * 2**attempt
                    time.sleep(min(delay, 30))
                    continue
                resp.raise_for_status()
                return resp
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self.retries:
                    time.sleep(self.backoff * 2**attempt)
        raise last_exc  # type: ignore[misc]

    def get_json(self, url: str, **kw: Any) -> Any:
        return self.request("GET", url, **kw).json()

    def post_json(self, url: str, **kw: Any) -> Any:
        return self.request("POST", url, **kw).json()

    def get_text(self, url: str, **kw: Any) -> str:
        # "*/*", not "text/html": Devpost's edge answers 403 to an HTML Accept
        # header from a non-browser user agent, and we don't pretend to be a browser.
        headers = {"Accept": "*/*"} | kw.pop("headers", {})
        return self.request("GET", url, headers=headers, **kw).text

    def close(self) -> None:
        self.client.close()

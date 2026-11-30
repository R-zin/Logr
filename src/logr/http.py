"""Shared HTTP client: polite defaults, retries with backoff on transient errors."""

from __future__ import annotations

import time
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

import httpx

USER_AGENT = "Logr/0.1 (hackathon deadline tracker; +https://github.com/r-zin/logr)"
RETRY_STATUSES = {429, 500, 502, 503, 504}


class BudgetExceeded(Exception):
    """This run already sent its allowed number of requests to a site."""


def site_of(url: str) -> str:
    """Registrable-ish domain, so per-hackathon subdomains (x.devpost.com) share
    one budget with devpost.com. Good enough for the hosts Logr talks to."""
    host = (urlsplit(url).hostname or "").lower()
    return ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else host


class Http:
    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        retries: int = 3,
        backoff: float = 1.0,
        min_interval: float = 0.5,
        budget_per_site: int | None = None,
    ) -> None:
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(20.0),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
        )
        self.retries = retries
        self.backoff = backoff
        self.min_interval = min_interval  # crude per-process rate limit
        self._last = 0.0
        # Hard cap on requests per site for the lifetime of this client (one sync
        # run): a runaway paginator or a misbehaving endpoint can't hammer a site.
        self.budget_per_site = budget_per_site
        self.sent: Counter[str] = Counter()

    def _throttle(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        site = site_of(url)
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            # Checked per attempt: retries are requests the site receives too.
            if self.budget_per_site is not None and self.sent[site] >= self.budget_per_site:
                raise BudgetExceeded(f"request budget for {site} used up ({self.budget_per_site} this run)")
            self._throttle()
            self.sent[site] += 1
            try:
                resp = self.client.request(method, url, **kw)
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

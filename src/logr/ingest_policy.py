"""Which pages Logr reads when a user gives it an address, and when it gives up
(docs/PLAN.md 10.2). Every request goes through ``netguard.fetch`` (the SSRF
guard); this module adds the manners:

- **LinkedIn is never fetched** (``NEVER_FETCH``: linkedin.com, linkedin.cn,
  lnkd.in and their subdomains), not even its name looked up, and not after a
  redirect either. The user is asked to paste the post's text instead.
- **robots.txt is honoured** for Logr's user agent (product token ``Logr``)
  on every hop, by RFC 9309: Logr's own group if the file has one, else ``*``;
  the most specific rule wins and ``Allow`` wins a tie; ``*`` and ``$`` are
  wildcards, matched in linear time. Only the first 500 KiB (and at most
  ``ROBOTS_MAX_LINES`` lines of ``ROBOTS_MAX_LINE`` characters) are parsed, the
  rest is ignored, as RFC 9309 allows. It is fetched through the same guard and kept in memory for
  ``ROBOTS_TTL``. A missing file (404 or 410, or an HTML page standing in for
  it) allows everything. One Logr can't read (an error, a refusal, a timeout)
  refuses: Logr doesn't read a site whose rules it couldn't check. That isn't
  remembered, so a later try asks again.
- **A refusal is final**: 401, 403 or 429, or a bot-challenge page
  (``is_challenge``), and Logr gives up at once and asks for the text. It never
  retries, changes its user agent or otherwise works around a wall.

``fetch_page`` raises ``CantFetch`` (a ``ValueError``) with a message for the
user; ``PasteInstead``, its subclass, when the answer is to paste the text.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from logr import netguard, pagetext
from logr.netguard import Page, Resolver

NEVER_FETCH = frozenset({"linkedin.com", "linkedin.cn", "lnkd.in"})
AGENT = "logr"  # the product token robots.txt groups are matched against (logr.http.USER_AGENT)
ROBOTS_TTL = 24 * 3600.0  # seconds a robots.txt is kept
ROBOTS_TIMEOUT = 5.0
ROBOTS_MAX_BYTES = 500 * 1024  # RFC 9309 asks crawlers to read at least 500 KiB
ROBOTS_MAX_LINES = 10_000  # lines parsed: the rest is ignored (a file of nothing but rules is no use to anyone)
ROBOTS_MAX_LINE = 2_000  # characters: a longer line is ignored
_PATH_MAX = 8_192  # characters of a path matched against the rules
_ROBOTS_KEPT = 1_000  # sites whose robots.txt is kept at once

_monotonic = time.monotonic  # replaced in tests


class CantFetch(ValueError):
    """Logr didn't read the page. The message is for the user and never
    contains the address's path or query."""


class PasteInstead(CantFetch):
    """Logr won't read this page (LinkedIn, robots.txt, a refusal or a bot
    wall): the user should open it and paste its text."""


def _host(url: str) -> str | None:
    try:
        host = urlsplit(url.strip()).hostname or ""
        return host.encode("idna").decode("ascii").lower().rstrip(".") or None
    except (ValueError, UnicodeError):
        return None


def never_fetched(url: str) -> bool:
    """On a host Logr never fetches (``NEVER_FETCH`` or a subdomain of one)."""
    host = _host(url)
    return host is not None and any(host == h or host.endswith("." + h) for h in NEVER_FETCH)


def _refuse_never_fetched(url: str) -> None:
    if never_fetched(url):
        raise PasteInstead("Logr doesn't read LinkedIn pages. Open the post, copy its text and paste it instead.")


# --- robots.txt ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Rule:
    allow: bool
    pattern: str


def _rules(text: str) -> list[_Rule]:
    """The rules that apply to Logr: its own groups merged if there are any,
    else the ``*`` groups merged, else none (everything allowed)."""
    groups: list[tuple[set[str], list[_Rule]]] = []
    naming = False  # the last line was a user-agent line: another one joins the same group
    for raw in text.splitlines()[:ROBOTS_MAX_LINES]:
        if len(raw) > ROBOTS_MAX_LINE:
            continue
        line = raw.split("#", 1)[0].strip()
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if not naming:
                groups.append((set(), []))
            groups[-1][0].add(value.split("/", 1)[0].strip().lower())
            naming = True
            continue
        naming = False
        if key in ("allow", "disallow") and groups:  # a rule before any user-agent line is in no group
            groups[-1][1].append(_Rule(key == "allow", value))
    for wanted in (AGENT, "*"):
        rules = [r for names, group in groups if wanted in names for r in group]
        if any(wanted in names for names, _ in groups):
            return rules
    return []


def _matches(pattern: str, path: str) -> bool:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    parts = body.split("*")
    if len(parts) == 1:
        return path == body if anchored else path.startswith(body)
    # Linear time, with no backtracking: the first part is a prefix, each middle part is found leftmost after the
    # one before (the leftmost match leaves the most room), the last is a suffix when anchored, else found too.
    if not path.startswith(parts[0]):
        return False
    pos = len(parts[0])
    for part in parts[1:-1]:
        i = path.find(part, pos)
        if i < 0:
            return False
        pos = i + len(part)
    last = parts[-1]
    if anchored:
        return path.endswith(last) and len(path) - len(last) >= pos
    return path.find(last, pos) >= 0


def _allowed(rules: list[_Rule], path: str) -> bool:
    if path == "/robots.txt":
        return True
    path = path[:_PATH_MAX]
    best: _Rule | None = None
    for rule in rules:
        if not rule.pattern or not _matches(rule.pattern, path):
            continue  # an empty pattern matches nothing ("Disallow:" allows all)
        if best is None or len(rule.pattern) > len(best.pattern) or (
                len(rule.pattern) == len(best.pattern) and rule.allow):
            best = rule
    return best is None or best.allow


def allowed_by_robots(text: str, path: str) -> bool:
    """Whether a robots.txt with ``text`` lets Logr fetch ``path`` (its path
    and query, e.g. ``/events?x=1``)."""
    return _allowed(_rules(text), path or "/")


_cache: OrderedDict[str, tuple[float, list[_Rule]]] = OrderedDict()
_cache_lock = threading.Lock()


def clear_robots_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _site_rules(t: netguard.Target, transport: httpx.BaseTransport | None, resolver: Resolver | None) -> list[_Rule]:
    key = f"{t.scheme}://{t.host_header}"
    now = _monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < ROBOTS_TTL:
            return hit[1]
    unreadable = CantFetch("Logr couldn't read this site's robots.txt, which says what automated programs may "
                           "read, so it won't read the page. Try again later, or paste the page's text instead.")
    try:
        page = netguard.fetch(f"{key}/robots.txt", max_bytes=ROBOTS_MAX_BYTES, timeout=ROBOTS_TIMEOUT,
                              accept=("text/plain", "text/html"), check=_refuse_never_fetched,
                              transport=transport, resolver=resolver, truncate=True)
    except (netguard.Refused, netguard.NetError):
        raise unreadable from None
    if page.status_code in (404, 410) or (page.ok and page.media_type != "text/plain"):
        rules: list[_Rule] = []  # no robots.txt: everything is allowed
    elif page.ok:
        body = page.body
        if len(body) >= ROBOTS_MAX_BYTES:  # cut at the limit: the half line at the end is ignored
            body = body[: body.rfind(b"\n") + 1]
        rules = _rules(pagetext.decode(body, page.content_type))
    else:
        raise unreadable
    with _cache_lock:
        _cache[key] = (now, rules)
        _cache.move_to_end(key)
        while len(_cache) > _ROBOTS_KEPT:
            _cache.popitem(last=False)
    return rules


# --- bot walls ----------------------------------------------------------------------------------

# Found only on challenge pages (Cloudflare, Imperva, DataDome, PerimeterX, AWS WAF, SiteGround).
_CHALLENGE = re.compile(
    r"window\._cf_chl_opt|cf-browser-verification|cf_chl_prog|<title>\s*just a moment\.\.\.\s*</title>"
    r"|<title>\s*attention required! \| cloudflare\s*</title>|_incapsula_resource|captcha-delivery\.com"
    r"|px-captcha|awswafintegration|sgcaptcha", re.IGNORECASE)
# Said by challenge pages, but an ordinary page may say them too: counted on small pages only.
_CHALLENGE_WORDS = re.compile(r"verify you are (?:a )?human|checking your browser|are you a robot"
                              r"|enable javascript and cookies to continue", re.IGNORECASE)
_SMALL_PAGE = 30_000


def is_challenge(page: Page) -> bool:
    """A bot wall rather than the page: Logr gives up on it."""
    if page.headers.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    head = page.body[:200_000].decode("utf-8", errors="replace")
    return bool(_CHALLENGE.search(head)) or (len(page.body) < _SMALL_PAGE and bool(_CHALLENGE_WORDS.search(head)))


# --- fetching -----------------------------------------------------------------------------------


def fetch_page(url: str, *, transport: httpx.BaseTransport | None = None,
               resolver: Resolver | None = None) -> Page:
    """The page at ``url`` as ``netguard.fetch`` returns it, under the rules in
    the module docstring; ``CantFetch`` or ``PasteInstead`` otherwise.
    ``transport`` and ``resolver`` are for tests."""
    _refuse_never_fetched(url)  # before anything, a name lookup included

    def check(hop: str) -> None:
        _refuse_never_fetched(hop)
        t = netguard.check_url(hop, allow_http=True)
        if not _allowed(_site_rules(t, transport, resolver), t.target):
            raise PasteInstead("This site's robots.txt asks automated programs like Logr not to read this page. "
                               "Open it and paste its text instead.")

    try:
        page = netguard.fetch(url, check=check, transport=transport, resolver=resolver)
    except netguard.Refused as exc:
        raise CantFetch(str(exc)) from None
    except netguard.NetError as exc:
        raise CantFetch(f"Logr couldn't load the page: {exc}. Try again later, or paste its text instead.") from None
    if page.status_code in (401, 403, 429) or is_challenge(page):
        raise PasteInstead("The site didn't let Logr read this page (it asks automated programs to stay away or "
                           "to sign in). Open it in your browser and paste its text instead.")
    if page.status_code in (404, 410):
        raise CantFetch(f"The page wasn't found ({page.status_code}). Check the address.")
    if not page.ok:
        raise CantFetch(f"The site answered with an error ({page.status_code}). Try again later, or paste the "
                        "page's text instead.")
    return page


def fetch_text(url: str, *, transport: httpx.BaseTransport | None = None,
               resolver: Resolver | None = None) -> tuple[str, str]:
    """``(final address, the page as text)`` (``pagetext.page_text``)."""
    page = fetch_page(url, transport=transport, resolver=resolver)
    return page.url, pagetext.page_text(page.body, page.content_type, base_url=page.url)

"""Requests to addresses users type in, without letting them reach the server's
own network (SSRF guard).

On a public server a user can save any URL as a notification channel (ntfy, a
webhook), and Logr then POSTs to it. Without a guard that is a way to make the
server talk to things only it can reach: its own admin ports on 127.0.0.1, the
cloud provider's metadata service at 169.254.169.254 (which hands out
credentials), a database on the private network. So every such request goes
through ``post``, which:

- accepts only ``https`` (``http`` only when the caller allows it: an operator
  setting, for a self-hosted ntfy), no user:password in the URL, a host name;
- resolves the name once and refuses it if ANY address it resolves to is not a
  public unicast address (``is_public``: private, loopback, link-local and the
  metadata addresses, CGNAT, multicast, reserved, documentation, and IPv6 forms
  that carry an IPv4 address, checked as that address);
- connects to the address it checked (the URL's host is replaced by the IP; the
  name goes in ``Host`` and in TLS SNI, so the certificate is still checked
  against the name). It never looks the name up again, so a DNS answer that
  changes between the check and the connection (DNS rebinding) can't slip past;
- follows no redirect (a 3xx is refused), uses no proxy, sends no cookie;
- gives up after ``TIMEOUT`` seconds in all and reads at most ``MAX_RESPONSE``
  bytes of the answer. "In all" is a hard deadline on the whole request: the
  name lookup (``getaddrinfo`` has no timeout of its own), connecting, the TLS
  handshake, the status line and headers (a server can send them a byte at a
  time, each read getting a fresh read timeout) and the body. The request runs
  in a worker thread the caller stops waiting for at the deadline; its
  transport is closed then, so the worker ends at its next read.

Errors never include the URL's path or query: for a webhook they are the secret.

Phase 10's URL fetcher reuses this module (docs/PLAN.md 10.2).
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import urljoin, urlsplit

import httpx

from logr.http import USER_AGENT

TIMEOUT = 5.0  # seconds for the whole request: connect, send, and read the answer
MAX_RESPONSE = 64 * 1024  # bytes of the answer read at most
MAX_URL = 2048
# fetch (Phase 10.2): a page a user asks Logr to read
FETCH_TIMEOUT = 10.0  # seconds for everything, every redirect included
FETCH_MAX_BYTES = 2_000_000  # of the page, after decompression
FETCH_ACCEPT = ("text/html", "application/json", "text/plain")
MAX_HOPS = 5  # redirects followed at most

Resolver = Callable[[str, int], list[str]]
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_T = TypeVar("_T")


class Refused(ValueError):
    """The URL or the address it leads to isn't allowed. The message is for
    users and never contains the URL."""


class NetError(Exception):
    """The request was allowed but failed: no connection, a timeout, a broken
    answer. The message names the error type, never the URL."""


# Never public, whatever ipaddress's flags say in a given Python version.
_BLOCKED_V4 = tuple(ipaddress.IPv4Network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
))
_BLOCKED_V6 = tuple(ipaddress.IPv6Network(n) for n in (
    "::/96",  # unspecified, loopback and the deprecated IPv4-compatible form
    "64:ff9b:1::/48",  # local-use NAT64
    "100::/64",  # discard
    "2001::/23",  # IETF protocol assignments, Teredo among them
    "2001:db8::/32", "3fff::/20",  # documentation
    "2002::/16",  # 6to4: carries an IPv4 address and goes through relays
    "5f00::/16",  # SRv6
    "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",  # unique-local, link-local, site-local, multicast
))
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


def _embedded_v4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 one stands for: ``::ffff:a.b.c.d`` or NAT64 ``64:ff9b::/96``."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def listed(address: IPAddress) -> bool:
    """In one of the blocked ranges above (an IPv6 form of an IPv4 address is
    looked up as that address). The lists alone refuse every kind of
    non-public address, in every Python version; ``is_public`` adds
    ``ipaddress``'s own flags on top, for ranges registered later."""
    if isinstance(address, ipaddress.IPv4Address):
        return any(address in net for net in _BLOCKED_V4)
    v4 = _embedded_v4(address)
    if v4 is not None:
        return listed(v4)
    return bool(address.scope_id) or any(address in net for net in _BLOCKED_V6)


def is_public(address: str | IPAddress) -> bool:
    """A public unicast address a request may go to: not ``listed``, and
    global by ``ipaddress``'s flags. IPv6 forms that carry an IPv4 address are
    judged as that address; anything that doesn't parse is not public."""
    try:
        ip = ipaddress.ip_address(address) if isinstance(address, str) else address
    except ValueError:
        return False
    if listed(ip):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        ip = _embedded_v4(ip) or ip
    site_local = isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_link_local or ip.is_loopback
                                 or ip.is_private or ip.is_unspecified or site_local)


@dataclass(frozen=True)
class Target:
    """A checked URL: ``host`` is lower-case ASCII (IDNA), without brackets;
    ``target`` is the path and query as given (no fragment)."""

    scheme: str
    host: str
    port: int
    target: str

    @property
    def host_header(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        default = 443 if self.scheme == "https" else 80
        return host if self.port == default else f"{host}:{self.port}"

    @property
    def is_ip(self) -> bool:
        try:
            ipaddress.ip_address(self.host)
        except ValueError:
            return False
        return True


def check_url(url: str, *, allow_http: bool = False) -> Target:
    """The URL's shape, without any network access: what's checked when a
    channel is saved. ``post`` checks the addresses it resolves to as well."""
    if not isinstance(url, str) or not url.strip() or len(url) > MAX_URL:
        raise Refused("enter a full address starting with https://")
    url = url.strip()
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise Refused("the address can't contain spaces or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused("that isn't a valid address") from None
    scheme = parts.scheme.lower()
    allowed = ("https", "http") if allow_http else ("https",)
    if scheme not in allowed:
        raise Refused("the address must start with https://" if not allow_http
                      else "the address must start with https:// or http://")
    if parts.username is not None or parts.password is not None:
        raise Refused("the address can't contain a user name or password")
    host = parts.hostname or ""
    if not host:
        raise Refused("the address has no host name")
    try:
        host = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        raise Refused("the host name isn't valid") from None
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise Refused("the address must be on the public internet")
    if port is None:
        port = 443 if scheme == "https" else 80
    if not 1 <= port <= 65535:
        raise Refused("the port isn't valid")
    t = Target(scheme, host, port, (parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
    if t.is_ip and not is_public(host):
        raise Refused("the address must be on the public internet")
    return t


def system_resolver(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to, in the system resolver's order."""
    out: list[str] = []
    for *_, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP):
        addr = str(sockaddr[0])
        if addr not in out:
            out.append(addr)
    return out


def resolve_public(t: Target, resolver: Resolver | None = None) -> str:
    """The address to connect to: the first one ``t.host`` resolves to, when
    every one of them is public (one private answer among public ones is how
    DNS rebinding tricks a check, so it refuses them all)."""
    if t.is_ip:
        return t.host
    try:
        addrs = (resolver or system_resolver)(t.host, t.port)
    except (OSError, UnicodeError, ValueError):
        raise Refused("the host name doesn't resolve") from None
    if not addrs:
        raise Refused("the host name doesn't resolve")
    if not all(is_public(a) for a in addrs):
        raise Refused("the address must be on the public internet: its host name leads to a private, "
                      "local or reserved network address")
    return str(ipaddress.ip_address(addrs[0]))  # normalized; a scope id (fe80::1%eth0) was refused above


@dataclass(frozen=True)
class Reply:
    status_code: int
    body: bytes  # at most MAX_RESPONSE bytes
    headers: Mapping[str, str]

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


_monotonic = time.monotonic  # replaced in tests


def _new_transport() -> httpx.BaseTransport:
    """A transport for one request: no proxy (``HTTPTransport`` reads no
    environment), no retries. Replaced in tests, which never reach the network."""
    return httpx.HTTPTransport(retries=0)


def post(url: str, *, content: bytes, headers: Mapping[str, str] | None = None, allow_http: bool = False,
         timeout: float = TIMEOUT, max_bytes: int = MAX_RESPONSE, transport: httpx.BaseTransport | None = None,
         resolver: Resolver | None = None) -> Reply:
    """POST ``content`` to ``url`` under the rules in the module docstring.
    Raises ``Refused`` (not allowed, including a redirect) or ``NetError``,
    within ``timeout`` seconds whatever the other end does.
    ``transport`` and ``resolver`` are for tests (an ``httpx.MockTransport``
    and a fake lookup): tests never reach the network."""
    t = check_url(url, allow_http=allow_http)
    # A fresh transport per request: a pooled connection made for one name must
    # never carry a request for another name on the same address.
    transports = _Transports(transport)
    return _within(timeout, "netguard-post", transports,
                   lambda: _post(t, content, headers, timeout, max_bytes, transports.new(), resolver))


class _Transports:
    """The transports one call opens (one per request), all closed when the
    call ends or its deadline passes. A transport given by a test is used for
    every request and never closed."""

    def __init__(self, given: httpx.BaseTransport | None) -> None:
        self.given = given
        self.opened: list[httpx.BaseTransport] = []
        self.closed = False
        self.lock = threading.Lock()

    def new(self) -> httpx.BaseTransport:
        if self.given is not None:
            return self.given
        tr = _new_transport()
        with self.lock:
            if self.closed:  # the deadline passed while this hop was being prepared
                tr.close()
                raise NetError("stopped at the deadline")
            self.opened.append(tr)
        return tr

    def close(self) -> None:
        with self.lock:
            self.closed = True
            opened, self.opened = self.opened, []
        for tr in opened:
            try:
                tr.close()  # at the deadline: the worker's next read fails, and it ends
            except Exception:  # noqa: BLE001,S110 - closing is all that's left to do
                pass


def _within(timeout: float, name: str, transports: _Transports, work: Callable[[], _T]) -> _T:
    """``work()`` in a worker thread that the caller stops waiting for after
    ``timeout`` seconds (``NetError``): a hard deadline over everything it
    does, the name lookup (``getaddrinfo`` has no timeout of its own), connecting,
    TLS and headers sent a byte at a time included. Its transports are closed
    then, so the worker ends at its next read."""
    result: list[Any] = []
    finished = threading.Event()

    def run() -> None:
        try:
            result.append(work())
        except BaseException as exc:  # noqa: BLE001 - handed to the caller's thread
            result.append(exc)
        finally:
            finished.set()

    threading.Thread(target=run, name=name, daemon=True).start()
    try:
        if not finished.wait(timeout):
            raise NetError(f"no answer within {timeout:g} s")
    finally:
        transports.close()
    out = result[0]
    if isinstance(out, BaseException):
        raise out
    return out


def _post(t: Target, content: bytes, headers: Mapping[str, str] | None, timeout: float, max_bytes: int,
          tr: httpx.BaseTransport, resolver: Resolver | None) -> Reply:
    """``post``'s request, in its worker thread."""
    ip = resolve_public(t, resolver)
    start = _monotonic()
    host = f"[{ip}]" if ":" in ip else ip
    extensions: dict = {"timeout": {"connect": timeout, "read": timeout, "write": timeout, "pool": timeout}}
    if not t.is_ip:
        extensions["sni_hostname"] = t.host
    request = httpx.Request("POST", f"{t.scheme}://{host}:{t.port}{t.target}",
                            headers={**(headers or {}), "Host": t.host_header}, content=content,
                            extensions=extensions)
    try:
        response = tr.handle_request(request)
    except httpx.HTTPError as exc:
        raise NetError(f"network error ({type(exc).__name__})") from None
    try:
        if 300 <= response.status_code < 400:
            raise Refused("the address answered with a redirect, which isn't followed")
        body = bytearray()
        try:
            for chunk in response.stream:  # type: ignore[union-attr]
                if _monotonic() - start > timeout:
                    raise NetError(f"the answer took too long (over {timeout:g} s)")
                body += chunk[: max_bytes - len(body)]
                if len(body) >= max_bytes:
                    break
        except httpx.HTTPError as exc:
            raise NetError(f"network error ({type(exc).__name__})") from None
        return Reply(response.status_code, bytes(body), dict(response.headers))
    finally:
        response.close()


# --- fetch: GET a page a user gave (Phase 10.2) ---------------------------------------------------


@dataclass(frozen=True)
class Page:
    url: str  # where it was found, after redirects (without a fragment)
    status_code: int
    content_type: str  # the Content-Type header as sent ("" if none)
    body: bytes  # decompressed; at most the max_bytes asked for
    headers: Mapping[str, str]  # of the last response, names in lower case
    redirects: int = 0

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def media_type(self) -> str:
        """``text/html`` of ``text/html; charset=utf-8``, in lower case."""
        return _media_type(self.content_type)


def _media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


_HTML_ALIASES = {"text/html": ("application/xhtml+xml",)}


def fetch(url: str, *, max_bytes: int = FETCH_MAX_BYTES, timeout: float = FETCH_TIMEOUT,
          accept: tuple[str, ...] = FETCH_ACCEPT, check: Callable[[str], None] | None = None,
          transport: httpx.BaseTransport | None = None, resolver: Resolver | None = None,
          truncate: bool = False) -> Page:
    """GET ``url`` for a user (the page of a hackathon), under the same rules as
    ``post``: an address checked before connecting, the connection made to the
    address checked, no proxy, no cookie, Logr's own User-Agent (never a
    browser's), and a hard deadline of ``timeout`` seconds over everything.

    http and https are allowed. Redirects are followed by hand, at most
    ``MAX_HOPS``, and every hop is checked again from the start: its scheme and
    host (``check_url``), then ``check(hop_url)`` if given (the caller's own
    rules: Phase 10's ``ingest_policy`` refuses LinkedIn and honours
    robots.txt there), then the addresses its name resolves to. A loop is
    refused. A successful answer must be one of the ``accept`` media types
    (``text/html`` takes ``application/xhtml+xml`` too) and at most
    ``max_bytes`` once decompressed (gzip or deflate), or, with ``truncate``,
    cut at ``max_bytes`` instead of refused (robots.txt: RFC 9309 reads its
    first 500 KiB and ignores the rest). Any other final status
    comes back as a ``Page`` for the caller to judge: an error page can be a
    bot wall it must give up at.

    Raises ``Refused`` (not allowed) or ``NetError`` (failed), never naming the
    address's path or query."""
    first = check_url(url, allow_http=True)
    transports = _Transports(transport)
    return _within(timeout, "netguard-fetch", transports,
                   lambda: _fetch(first, url, max_bytes, timeout, accept, check, transports, resolver, truncate))


def _canonical(t: Target) -> str:
    return f"{t.scheme}://{t.host_header}{t.target}"


def _fetch(t: Target, url: str, max_bytes: int, timeout: float, accept: tuple[str, ...],
           check: Callable[[str], None] | None, transports: _Transports, resolver: Resolver | None,
           truncate: bool = False) -> Page:
    start = _monotonic()
    seen: set[str] = set()
    current = url.strip().split("#", 1)[0]
    for hop in range(MAX_HOPS + 1):
        seen.add(_canonical(t))
        if check is not None:
            check(current)
        response = _get(t, accept, timeout, transports.new(), resolver)
        try:
            if 300 <= response.status_code < 400:
                location = response.headers.get("location", "").strip()
                if not location:
                    raise NetError(f"the site answered {response.status_code} without saying where to go")
                if hop == MAX_HOPS:
                    raise Refused(f"the page sent Logr through too many redirects (more than {MAX_HOPS})")
                current = urljoin(current, location).split("#", 1)[0]
                t = check_url(current, allow_http=True)
                if _canonical(t) in seen:
                    raise Refused("the page redirects in a loop")
                continue
            ctype = response.headers.get("content-type", "")
            if 200 <= response.status_code < 300 and not _accepted(_media_type(ctype), accept):
                raise Refused(f"the address isn't a web page Logr can read (it is {_media_type(ctype) or 'unknown'})")
            body = _read(response, max_bytes, start, timeout, truncate)
            return Page(current, response.status_code, ctype, body,
                        {k.lower(): v for k, v in response.headers.items()}, hop)
        finally:
            response.close()
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises


def _accepted(media_type: str, accept: tuple[str, ...]) -> bool:
    return any(media_type == a or media_type in _HTML_ALIASES.get(a, ()) for a in accept)


def _get(t: Target, accept: tuple[str, ...], timeout: float, tr: httpx.BaseTransport,
         resolver: Resolver | None) -> httpx.Response:
    """One GET to the address ``t`` resolves to (checked), its headers read."""
    ip = resolve_public(t, resolver)
    host = f"[{ip}]" if ":" in ip else ip
    extensions: dict = {"timeout": {"connect": timeout, "read": timeout, "write": timeout, "pool": timeout}}
    if not t.is_ip:
        extensions["sni_hostname"] = t.host
    request = httpx.Request("GET", f"{t.scheme}://{host}:{t.port}{t.target}", extensions=extensions,
                            headers={"Host": t.host_header, "User-Agent": USER_AGENT, "Accept": ", ".join(accept),
                                     "Accept-Encoding": "gzip, deflate"})
    try:
        return tr.handle_request(request)
    except httpx.HTTPError as exc:
        raise NetError(f"network error ({type(exc).__name__})") from None


def _read(response: httpx.Response, max_bytes: int, start: float, timeout: float, truncate: bool = False) -> bytes:
    """The body, decompressed, refused past ``max_bytes`` (a compression bomb
    included: it is unpacked a piece at a time), or cut there if ``truncate``."""
    too_big = Refused(f"the page is larger than {max_bytes / 1_000_000:g} MB, more than Logr reads")
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > max_bytes and not truncate:
        raise too_big
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity", "gzip", "x-gzip", "deflate"):
        raise NetError(f"the page is compressed in a way Logr doesn't read ({encoding[:20]})")
    unpack = zlib.decompressobj(wbits=47) if encoding not in ("", "identity") else None  # 47: gzip or zlib header
    body = bytearray()
    try:
        for chunk in response.stream:  # type: ignore[union-attr]
            if _monotonic() - start > timeout:
                raise NetError(f"the page took too long (over {timeout:g} s)")
            if unpack is None:
                body += chunk
            else:
                body += unpack.decompress(chunk, max_bytes + 1 - len(body))
                if unpack.unconsumed_tail and not truncate:
                    raise too_big
            if len(body) > max_bytes or (truncate and len(body) == max_bytes):
                if truncate:
                    return bytes(body[:max_bytes])
                raise too_big
        if unpack is not None:
            body += unpack.flush()
    except httpx.HTTPError as exc:
        raise NetError(f"network error ({type(exc).__name__})") from None
    except zlib.error:
        raise NetError("the page's compressed data is broken") from None
    if len(body) > max_bytes:
        raise too_big
    return bytes(body)

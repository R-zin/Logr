"""netguard.fetch: GET a page a user gave, under the SSRF guard (Phase 10.2).

Every refusal of Phase 9's suite (tests/test_netguard.py) holds for fetch too,
on the first request and after every redirect. Never touches the network: a
fake resolver and an httpx transport stand in, except the slow-headers case,
which needs a real socket and uses one on 127.0.0.1."""

from __future__ import annotations

import gzip
import socket
import threading
import time
import zlib

import httpx
import pytest
from test_netguard import BLOCKED, PUBLIC, resolver

from logr import http, netguard
from logr.netguard import NetError, Refused, fetch

OTHER = "151.101.1.69"  # another public address


class Site(httpx.BaseTransport):
    """Answers by Host header: ``pages[host + target] -> Response``; records requests."""

    def __init__(self, pages: dict[str, httpx.Response]) -> None:
        self.pages = pages
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = request.headers["host"] + request.url.raw_path.decode()
        return self.pages.get(key, httpx.Response(404, text="not here", headers={"Content-Type": "text/html"}))


def html(body: str = "<p>Garage Hack</p>", status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, text=body, headers={"Content-Type": "text/html; charset=utf-8", **headers})


def moved(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"Location": location})


def names(mapping: dict[str, list[str]]):
    calls: list[str] = []

    def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        return list(mapping.get(host, [PUBLIC]))
    resolve.calls = calls  # type: ignore[attr-defined]
    return resolve


# --- the first request: Phase 9's rules ------------------------------------------------------------


@pytest.mark.parametrize("ip", list(BLOCKED.values()), ids=list(BLOCKED))
def test_a_name_leading_to_any_blocked_address_is_refused(ip):
    site = Site({})
    with pytest.raises(Refused):
        fetch("https://event.example.org/hack", resolver=resolver(ip), transport=site)
    assert site.requests == []


@pytest.mark.parametrize("ip", list(BLOCKED.values()), ids=list(BLOCKED))
def test_a_blocked_address_typed_in_is_refused(ip):
    host = f"[{ip}]" if ":" in ip else ip
    with pytest.raises(Refused):
        fetch(f"http://{host}/", resolver=resolver(PUBLIC), transport=Site({}))


@pytest.mark.parametrize("url", ["ftp://event.example.org/x", "file:///etc/passwd", "javascript:alert(1)",
                                 "https://user:pw@event.example.org/", "https://localhost/", "https://a.localhost/",
                                 "https:///nohost", "event.example.org/x", "https://event.example.org:0/", ""])
def test_addresses_of_the_wrong_shape_are_refused(url):
    with pytest.raises(Refused):
        fetch(url, resolver=resolver(PUBLIC), transport=Site({}))


def test_mixed_and_failed_lookups_are_refused():
    with pytest.raises(Refused):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC, "10.0.0.1"), transport=Site({}))

    def broken(host, port):
        raise OSError("no such host")
    with pytest.raises(Refused):
        fetch("https://event.example.org/", resolver=broken, transport=Site({}))


def test_a_page_is_fetched_from_the_checked_address_as_logr_without_cookies():
    site = Site({"event.example.org/hack?x=1": html("<p>Garage Hack</p>", **{"Set-Cookie": "sid=1"})})
    rebind = iter([[PUBLIC], ["127.0.0.1"]])
    page = fetch("https://event.example.org/hack?x=1#top", resolver=lambda h, p: next(rebind), transport=site)
    assert page.ok and page.body == b"<p>Garage Hack</p>" and page.url == "https://event.example.org/hack?x=1"
    assert page.media_type == "text/html" and page.content_type == "text/html; charset=utf-8"
    [req] = site.requests
    assert req.method == "GET" and req.url.host == PUBLIC and req.headers["host"] == "event.example.org"
    assert req.extensions["sni_hostname"] == "event.example.org"
    assert req.headers["user-agent"] == http.USER_AGENT and "Mozilla" not in req.headers["user-agent"]
    assert "cookie" not in req.headers and "authorization" not in req.headers and "referer" not in req.headers
    assert all(0 < v <= netguard.FETCH_TIMEOUT for v in req.extensions["timeout"].values())


def test_http_is_allowed_for_pages():
    site = Site({"club.example.org/": html()})
    assert fetch("http://club.example.org", resolver=resolver(PUBLIC), transport=site).ok
    assert site.requests[0].url.scheme == "http"


# --- redirects: every hop checked again ---------------------------------------------------------------


@pytest.mark.parametrize("ip", list(BLOCKED.values()), ids=list(BLOCKED))
def test_a_redirect_to_a_name_leading_to_a_blocked_address_is_refused(ip):
    site = Site({"event.example.org/": moved("https://inside.example.org/admin")})
    with pytest.raises(Refused):
        fetch("https://event.example.org/", resolver=names({"inside.example.org": [ip]}), transport=site)
    assert [r.headers["host"] for r in site.requests] == ["event.example.org"]


@pytest.mark.parametrize("location", [
    "http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:8000/api/admin", "http://[::1]/",
    "http://10.0.0.1/", "file:///etc/passwd", "ftp://event.example.org/", "https://u:p@event.example.org/x",
    "https://localhost/x", "gopher://event.example.org/"])
def test_a_redirect_to_a_private_address_or_another_scheme_is_refused(location):
    site = Site({"event.example.org/": moved(location, 301)})
    with pytest.raises(Refused):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site)
    assert len(site.requests) == 1


def test_redirects_are_followed_each_hop_resolved_and_checked():
    site = Site({"lnk.example.net/abc": moved("https://event.example.org/old", 301),
                 "event.example.org/old": moved("/new?ref=1", 308),
                 "event.example.org/new?ref=1": moved("https://www.event.example.org/final", 303),
                 "www.event.example.org/final": html("<p>here</p>")})
    resolve = names({"lnk.example.net": [OTHER]})
    hops: list[str] = []
    page = fetch("https://lnk.example.net/abc", resolver=resolve, transport=site, check=hops.append)
    assert page.body == b"<p>here</p>" and page.url == "https://www.event.example.org/final"
    assert hops == ["https://lnk.example.net/abc", "https://event.example.org/old",
                    "https://event.example.org/new?ref=1", "https://www.event.example.org/final"]
    assert resolve.calls == ["lnk.example.net", "event.example.org", "event.example.org", "www.event.example.org"]
    assert [r.url.host for r in site.requests] == [OTHER, PUBLIC, PUBLIC, PUBLIC]
    assert [r.headers["host"] for r in site.requests] == [
        "lnk.example.net", "event.example.org", "event.example.org", "www.event.example.org"]
    assert all(r.method == "GET" and "cookie" not in r.headers for r in site.requests)


def test_the_check_hook_can_stop_a_hop_before_it_is_requested():
    site = Site({"event.example.org/": moved("https://elsewhere.example.com/")})

    def check(url: str) -> None:
        if "elsewhere" in url:
            raise Refused("not that one")
    with pytest.raises(Refused, match="not that one"):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site, check=check)
    assert len(site.requests) == 1


def test_a_redirect_loop_is_refused():
    site = Site({"event.example.org/a": moved("/b"), "event.example.org/b": moved("https://event.example.org/a")})
    with pytest.raises(Refused, match="loop"):
        fetch("https://event.example.org/a", resolver=resolver(PUBLIC), transport=site)
    assert len(site.requests) == 2


def test_more_than_five_redirects_are_refused():
    pages = {f"event.example.org/{i}": moved(f"/{i + 1}") for i in range(10)}
    site = Site(pages)
    with pytest.raises(Refused, match="too many redirects"):
        fetch("https://event.example.org/0", resolver=resolver(PUBLIC), transport=site)
    assert len(site.requests) == netguard.MAX_HOPS + 1
    site = Site({**{f"event.example.org/{i}": moved(f"/{i + 1}") for i in range(5)},
                 "event.example.org/5": html()})
    assert fetch("https://event.example.org/0", resolver=resolver(PUBLIC), transport=site).ok  # five is fine


def test_a_redirect_without_a_destination_fails():
    site = Site({"event.example.org/": httpx.Response(302)})
    with pytest.raises(NetError):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site)


# --- what comes back ----------------------------------------------------------------------------------


@pytest.mark.parametrize("ctype", ["application/pdf", "image/png", "application/octet-stream",
                                   "application/javascript", "text/csv", ""])
def test_a_page_of_the_wrong_type_is_refused(ctype):
    headers = {"Content-Type": ctype} if ctype else {}
    site = Site({"event.example.org/": httpx.Response(200, content=b"%PDF-1.7", headers=headers)})
    with pytest.raises(Refused, match="web page"):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site)


def test_accepted_types_and_their_parameters():
    for ctype in ("text/html", "TEXT/HTML; charset=ISO-8859-1", "application/xhtml+xml", "application/json",
                  "text/plain; charset=utf-8"):
        site = Site({"event.example.org/": httpx.Response(200, content=b"x", headers={"Content-Type": ctype})})
        assert fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site).ok, ctype
    site = Site({"event.example.org/": httpx.Response(200, content=b"{}", headers={"Content-Type": "text/html"})})
    with pytest.raises(Refused):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site, accept=("application/json",))


def test_an_error_page_comes_back_for_the_caller_to_judge():
    site = Site({"event.example.org/": html("<title>Just a moment...</title>", 403)})
    page = fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site)
    assert page.status_code == 403 and not page.ok and b"Just a moment" in page.body


def test_a_page_larger_than_the_cap_is_refused():
    site = Site({"event.example.org/": html("x" * 3_000)})
    with pytest.raises(Refused, match="larger than"):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site, max_bytes=2_000)
    assert netguard.FETCH_MAX_BYTES == 2_000_000


def test_an_endless_page_is_refused_once_it_passes_the_cap_not_read_to_the_end():
    class Endless(httpx.SyncByteStream):
        def __init__(self):
            self.sent = 0

        def __iter__(self):
            while True:
                self.sent += 1_000
                yield b"x" * 1_000

    stream = Endless()
    resp = httpx.Response(200, stream=stream, headers={"Content-Type": "text/html"})
    with pytest.raises(Refused, match="larger than"):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=Site({"event.example.org/": resp}),
              max_bytes=5_000, timeout=2)
    assert stream.sent <= 6_000


def test_a_declared_length_over_the_cap_is_refused_before_reading():
    class Never(httpx.SyncByteStream):
        def __iter__(self):
            raise AssertionError("the body was read")
            yield b""  # pragma: no cover

    resp = httpx.Response(200, stream=Never(), headers={"Content-Type": "text/html",
                                                         "Content-Length": str(netguard.FETCH_MAX_BYTES + 1)})
    with pytest.raises(Refused, match="larger than"):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=Site({"event.example.org/": resp}))


def test_compressed_pages_are_unpacked_and_a_compression_bomb_is_refused():
    body = b"<p>Garage Hack</p>"
    for encoding, packed in (("gzip", gzip.compress(body)), ("deflate", zlib.compress(body))):
        site = Site({"event.example.org/": httpx.Response(
            200, content=packed, headers={"Content-Type": "text/html", "Content-Encoding": encoding})})
        assert fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site).body == body
    bomb = gzip.compress(b"\0" * 50_000_000)
    assert len(bomb) < 100_000
    site = Site({"event.example.org/": httpx.Response(
        200, content=bomb, headers={"Content-Type": "text/html", "Content-Encoding": "gzip"})})
    with pytest.raises(Refused, match="larger than"):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site)
    site = Site({"event.example.org/": httpx.Response(
        200, content=b"??", headers={"Content-Type": "text/html", "Content-Encoding": "br"})})
    with pytest.raises(NetError):
        fetch("https://event.example.org/", resolver=resolver(PUBLIC), transport=site)


def test_errors_never_carry_the_address():
    def boom(request):
        raise httpx.ConnectError(f"failed to reach {request.url}")
    with pytest.raises(NetError) as e:
        fetch("https://event.example.org/SECRETPATH?token=SECRET", resolver=resolver(PUBLIC),
              transport=httpx.MockTransport(boom))
    assert "SECRET" not in str(e.value)
    with pytest.raises(Refused) as e:
        fetch("https://event.example.org/SECRETPATH", resolver=resolver("10.0.0.1"), transport=Site({}))
    assert "SECRET" not in str(e.value)


# --- the deadline covers everything -----------------------------------------------------------------


def test_the_deadline_covers_a_name_lookup_that_hangs():
    def stuck(host, port):
        time.sleep(3)
        return [PUBLIC]
    start = time.monotonic()
    with pytest.raises(NetError):
        fetch("https://event.example.org/", timeout=0.3, resolver=stuck, transport=Site({}))
    assert time.monotonic() - start < 1.5


def test_the_deadline_covers_all_the_redirects_together():
    class Slow(Site):
        def handle_request(self, request):
            time.sleep(0.2)
            return super().handle_request(request)
    site = Slow({f"event.example.org/{i}": moved(f"/{i + 1}") for i in range(5)})
    start = time.monotonic()
    with pytest.raises(NetError):
        fetch("https://event.example.org/0", timeout=0.5, resolver=resolver(PUBLIC), transport=site)
    assert time.monotonic() - start < 1.5


def test_the_deadline_covers_headers_sent_a_byte_at_a_time(monkeypatch):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(10)
    port = srv.getsockname()[1]
    done = threading.Event()

    def slow_server() -> None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5)
            try:
                conn.recv(65536)
                for b in b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nX-Slow: aaaaaaaaaa":
                    if done.is_set():
                        return
                    conn.sendall(bytes([b]))
                    time.sleep(0.1)
            except OSError:
                return

    t = threading.Thread(target=slow_server, daemon=True)
    t.start()
    monkeypatch.setattr(netguard, "is_public", lambda address: True)  # let it reach this local server
    start = time.monotonic()
    try:
        with pytest.raises(NetError):
            fetch(f"http://event.example.org:{port}/", timeout=0.5, resolver=lambda host, port: ["127.0.0.1"])
    finally:
        elapsed = time.monotonic() - start
        done.set()
        srv.close()
        t.join(10)
    assert elapsed < 2.0, f"fetch(timeout=0.5) took {elapsed:.1f} s"


def test_post_still_follows_no_redirect():
    # fetch follows redirects; post (ntfy, webhooks) still refuses them
    site = Site({"hooks.example.com/x": moved("https://hooks.example.com/y")})
    with pytest.raises(Refused, match="redirect"):
        netguard.post("https://hooks.example.com/x", content=b"{}", resolver=resolver(PUBLIC), transport=site)

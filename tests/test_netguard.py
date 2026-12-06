"""The SSRF guard (logr.netguard): requests to addresses users type in.

Never touches the network: every test passes a fake resolver and an
httpx.MockTransport (or a transport that records what it was asked)."""

from __future__ import annotations

import httpx
import pytest

from logr import netguard
from logr.netguard import NetError, Refused, check_url, is_public, post

PUBLIC = "93.184.216.34"


def resolver(*answers: str, calls: list | None = None):
    def resolve(host: str, port: int) -> list[str]:
        if calls is not None:
            calls.append((host, port))
        return list(answers)
    return resolve


class Recorder(httpx.BaseTransport):
    """A transport that records requests and answers with ``response``."""

    def __init__(self, response: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.response = response or httpx.Response(200, text="ok")

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response


# --- which addresses are public --------------------------------------------------------------

BLOCKED = {
    "loopback v4": "127.0.0.1",
    "loopback v4 (other)": "127.8.9.10",
    "private 10/8": "10.1.2.3",
    "private 172.16/12": "172.20.0.5",
    "private 192.168/16": "192.168.1.1",
    "link-local / cloud metadata": "169.254.169.254",
    "CGNAT 100.64/10": "100.64.0.1",
    "Alibaba metadata (CGNAT)": "100.100.100.200",
    "this network 0/8": "0.0.0.0",
    "multicast v4": "224.0.0.1",
    "reserved 240/4": "240.0.0.1",
    "broadcast": "255.255.255.255",
    "IETF 192.0.0/24": "192.0.0.192",
    "documentation": "192.0.2.10",
    "benchmarking 198.18/15": "198.18.0.1",
    "loopback v6": "::1",
    "unspecified v6": "::",
    "link-local v6": "fe80::1",
    "unique-local v6": "fd12:3456::1",
    "AWS metadata v6": "fd00:ec2::254",
    "site-local v6": "fec0::1",
    "multicast v6": "ff02::1",
    "v4-mapped loopback": "::ffff:127.0.0.1",
    "v4-mapped metadata": "::ffff:169.254.169.254",
    "v4-mapped private": "::ffff:10.0.0.1",
    "v4-compatible loopback": "::127.0.0.1",
    "NAT64 of metadata": "64:ff9b::a9fe:a9fe",
    "NAT64 local-use": "64:ff9b:1::1",
    "6to4": "2002:7f00:1::1",
    "Teredo": "2001::1",
    "documentation v6": "2001:db8::1",
    "discard v6": "100::1",
}


@pytest.mark.parametrize("ip", list(BLOCKED.values()), ids=list(BLOCKED))
def test_non_public_addresses_are_refused(ip):
    assert is_public(ip) is False


@pytest.mark.parametrize("ip", list(BLOCKED.values()), ids=list(BLOCKED))
def test_the_explicit_lists_alone_refuse_every_class(ip):
    """Whatever a Python version's ipaddress flags say, the lists catch it."""
    import ipaddress
    assert netguard.listed(ipaddress.ip_address(ip)) is True


@pytest.mark.parametrize("ip", [PUBLIC, "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8",
                                "64:ff9b::808:808"])
def test_public_addresses_pass(ip):
    assert is_public(ip) is True


def test_garbage_is_not_public():
    assert is_public("not-an-ip") is False
    assert is_public("") is False


# --- what a URL may look like -----------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://ntfy.example.com/topic",  # http only when the operator allows it
    "ftp://ntfy.example.com/topic",
    "javascript:alert(1)",
    "file:///etc/passwd",
    "https://user:pass@hooks.example.com/x",  # credentials in the URL
    "https:///no-host",
    "https://hooks.example.com:0/x",
    "https://hooks.example.com:99999/x",
    "https://localhost/x",
    "https://foo.localhost/x",
    "https://127.0.0.1/x",
    "https://[::1]/x",
    "https://169.254.169.254/latest/meta-data/",
    "https://10.0.0.1/x",
    "hooks.example.com/x",
    "",
])
def test_check_url_refuses(url):
    with pytest.raises(Refused):
        check_url(url)


def test_check_url_accepts_https_and_http_only_when_allowed():
    t = check_url("https://Hooks.Example.com/services/T1/B2/abc?x=1#frag")
    assert (t.scheme, t.host, t.port, t.target) == ("https", "hooks.example.com", 443, "/services/T1/B2/abc?x=1")
    assert t.host_header == "hooks.example.com"
    assert check_url("http://ntfy.example.com:8080/t", allow_http=True).host_header == "ntfy.example.com:8080"
    with pytest.raises(Refused):
        check_url("http://ntfy.example.com/t", allow_http=False)


def test_refusals_never_echo_the_url():
    secret = "https://hooks.example.com/services/SECRETPATH"
    with pytest.raises(Refused) as e:
        post(secret, content=b"{}", resolver=resolver("10.0.0.1"), transport=Recorder())
    assert "SECRETPATH" not in str(e.value)


# --- resolving and connecting -----------------------------------------------------------------


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.7", "169.254.169.254", "100.64.1.1", "::1",
                                "fd00:ec2::254", "::ffff:192.168.0.1", "224.0.0.251"])
def test_a_name_that_resolves_to_a_non_public_address_is_refused(ip):
    tr = Recorder()
    with pytest.raises(Refused):
        post("https://hooks.example.com/x", content=b"{}", resolver=resolver(ip), transport=tr)
    assert tr.requests == []  # nothing was sent


def test_mixed_answers_are_refused():
    tr = Recorder()
    with pytest.raises(Refused):
        post("https://hooks.example.com/x", content=b"{}", resolver=resolver(PUBLIC, "10.0.0.1"), transport=tr)
    assert tr.requests == []


def test_dns_failure_is_refused():
    def broken(host, port):
        raise OSError("no such host")
    with pytest.raises(Refused):
        post("https://nowhere.example/x", content=b"{}", resolver=broken, transport=Recorder())
    with pytest.raises(Refused):
        post("https://nowhere.example/x", content=b"{}", resolver=resolver(), transport=Recorder())


def test_connects_to_the_address_it_checked():
    """No second lookup (DNS rebinding): the request goes to the IP that was
    checked, with the name in Host and in TLS SNI so the certificate is still
    checked against the name."""
    calls: list = []
    answers = iter([[PUBLIC], ["127.0.0.1"]])

    def rebinding(host, port):
        calls.append((host, port))
        return next(answers)

    tr = Recorder()
    reply = post("https://hooks.example.com/services/abc?x=1", content=b'{"a":1}',
                 headers={"Content-Type": "application/json"}, resolver=rebinding, transport=tr)
    assert reply.status_code == 200 and reply.body == b"ok"
    assert calls == [("hooks.example.com", 443)]
    [req] = tr.requests
    assert req.url.host == PUBLIC and req.url.port in (None, 443) and req.url.raw_path == b"/services/abc?x=1"
    assert req.headers["host"] == "hooks.example.com"
    assert req.extensions["sni_hostname"] == "hooks.example.com"
    assert req.method == "POST" and req.content == b'{"a":1}'


def test_ipv6_address_is_bracketed_and_http_port_kept():
    tr = Recorder()
    post("http://ntfy.example.com:8080/", content=b"x", allow_http=True,
         resolver=resolver("2606:4700:4700::1111"), transport=tr)
    [req] = tr.requests
    assert req.url.host == "2606:4700:4700::1111" and req.url.port == 8080
    assert req.headers["host"] == "ntfy.example.com:8080"


def test_redirects_are_not_followed():
    tr = Recorder(httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}))
    with pytest.raises(Refused, match="redirect"):
        post("https://hooks.example.com/x", content=b"{}", resolver=resolver(PUBLIC), transport=tr)
    assert len(tr.requests) == 1


def test_only_a_small_response_is_read():
    tr = Recorder(httpx.Response(200, content=b"x" * (netguard.MAX_RESPONSE * 4)))
    reply = post("https://hooks.example.com/x", content=b"{}", resolver=resolver(PUBLIC), transport=tr)
    assert len(reply.body) == netguard.MAX_RESPONSE


def test_network_errors_and_timeouts_are_net_errors_without_the_url():
    def boom(request):
        raise httpx.ConnectTimeout(f"timed out connecting to {request.url}")
    with pytest.raises(NetError) as e:
        post("https://hooks.example.com/SECRETPATH", content=b"{}", resolver=resolver(PUBLIC),
             transport=httpx.MockTransport(boom))
    assert "SECRETPATH" not in str(e.value) and "ConnectTimeout" in str(e.value)


def test_timeout_is_five_seconds_and_a_slow_response_is_cut_off(monkeypatch):
    assert netguard.TIMEOUT == 5.0
    clock = iter([0.0, 1.0, 2.0, 6.0, 7.0, 8.0])
    monkeypatch.setattr(netguard, "_monotonic", lambda: next(clock))

    class Drip(httpx.SyncByteStream):
        def __iter__(self):
            yield from (b"a", b"b", b"c", b"d")

    tr = Recorder(httpx.Response(200, stream=Drip()))
    with pytest.raises(NetError, match="too long"):
        post("https://hooks.example.com/x", content=b"{}", resolver=resolver(PUBLIC), transport=tr)
    [req] = tr.requests
    assert all(0 < v <= 5.0 for v in req.extensions["timeout"].values())

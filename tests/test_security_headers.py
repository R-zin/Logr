"""Phase 7.3: security headers on every response, and the dashboard's Content
Security Policy built from the hashes the web build writes (web/out/csp.json)."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re

import pytest
from fastapi.testclient import TestClient
from test_auth import fake_providers, oauth_env, sign_in

from logr.api import create_app
from logr.auth import SESSION_COOKIE, AuthConfig
from logr.store import Store

CSRF = {"X-Requested-With": "logr"}
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
COMMON = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "strict-origin-when-cross-origin",
    "cross-origin-opener-policy": "same-origin",
    "x-frame-options": "DENY",
}


def sha(text: str) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


def directives(csp: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in csp.split(";"):
        name, *values = part.split()
        assert name not in out, f"directive {name} twice in {csp!r}"
        out[name] = values
    return out


def assert_common(r) -> None:
    for name, value in COMMON.items():
        assert r.headers.get(name) == value, (name, r.request.url)
    pp = r.headers["permissions-policy"]
    for feature in ("camera", "microphone", "geolocation", "payment", "usb"):
        assert f"{feature}=()" in pp


# --- every response ----------------------------------------------------------------


def _local(tmp_path, static=None):
    s = Store(tmp_path / "l.db")
    s.close()
    return create_app(tmp_path / "l.db", auth=AuthConfig(), static_dir=static)


def test_api_responses_carry_the_security_headers(tmp_path):
    c = TestClient(_local(tmp_path))
    token = c.get("/api/feed").json()["url"].split("token=")[1]
    responses = [
        c.get("/api/hackathons"),
        c.get("/api/me"),
        c.get("/api/nope"),  # the router's 404
        c.post("/api/tracked", json={"uid": "x"}),  # refused: no CSRF header
        c.post("/api/tracked", headers=CSRF, json={}),  # 422
        c.get("/api/calendar.ics", params={"token": token}),  # the calendar feed
        c.get("/api/calendar.ics"),
        c.get("/api/openapi.json"),
    ]
    assert [r.status_code for r in responses] == [200, 200, 404, 403, 422, 200, 404, 200]
    for r in responses:
        assert_common(r)
        assert r.headers["content-security-policy"] == API_CSP
        assert "strict-transport-security" not in r.headers  # plain http


def test_rate_limited_responses_carry_them_too(tmp_path):
    from logr.api import ratelimit
    app = _local(tmp_path)
    c = TestClient(app)
    app.state.limiter.hit = lambda rule, key: 30.0 if rule is ratelimit.READ else 0.0
    r = c.get("/api/hackathons")
    assert r.status_code == 429
    assert_common(r)
    assert r.headers["content-security-policy"] == API_CSP


def test_hsts_only_when_the_request_came_over_https(tmp_path):
    app = _local(tmp_path)
    r = TestClient(app, base_url="https://logr.example").get("/api/me")
    assert r.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
    assert "strict-transport-security" not in TestClient(app).get("/api/me").headers


def test_hsts_trusts_x_forwarded_proto_only_from_trusted_proxies(tmp_path):
    # `logr serve` runs uvicorn with proxy_headers and LOGR_TRUSTED_PROXIES: the
    # scheme a trusted proxy reports counts, a client's own claim doesn't.
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    wrapped = ProxyHeadersMiddleware(_local(tmp_path), trusted_hosts="127.0.0.1")
    https = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.4"}
    proxy = TestClient(wrapped, client=("127.0.0.1", 5000))
    assert "strict-transport-security" in proxy.get("/api/me", headers=https).headers
    assert "strict-transport-security" not in proxy.get("/api/me").headers
    stranger = TestClient(wrapped, client=("203.0.113.9", 5000))
    assert "strict-transport-security" not in stranger.get("/api/me", headers=https).headers


def test_session_cookie_is_secure_httponly_and_lax_on_https(tmp_path, monkeypatch):
    fake_providers(monkeypatch)
    app = create_app(tmp_path / "o.db", auth=AuthConfig.from_env(
        oauth_env(LOGR_BASE_URL="https://logr.example", LOGR_SIGNUP="open")))
    c = TestClient(app, base_url="https://logr.example", follow_redirects=False)
    r = sign_in(c)
    assert r.status_code == 302
    assert_common(r)
    (cookie,) = [h for h in r.headers.get_list("set-cookie") if h.startswith(f"{SESSION_COOKIE}=")]
    flags = {f.strip().lower() for f in cookie.split(";")[1:]}
    assert {"secure", "httponly", "samesite=lax", "path=/"} <= flags
    assert r.headers["strict-transport-security"]


# --- the dashboard's per-page policy ----------------------------------------------------

INDEX_JS = "self.__next_f.push([1,\"index\"])"
ADMIN_JS = "self.__next_f.push([1,\"admin\"])"
NOTFOUND_JS = "self.__next_f.push([1,\"404\"])"


def _page(js: str) -> str:
    return (f'<!DOCTYPE html><html><head><script src="/_next/static/chunks/a.js" async=""></script></head>'
            f"<body><main>hi</main><script>{js}</script></body></html>")


def _export(tmp_path, manifest: dict | None | str = "default"):
    """A tiny stand-in for web/out, with or without its csp.json."""
    out = tmp_path / "out"
    (out / "admin").mkdir(parents=True)
    (out / "settings").mkdir()
    (out / "_next" / "static" / "chunks").mkdir(parents=True)
    (out / "index.html").write_text(_page(INDEX_JS))
    (out / "admin" / "index.html").write_text(_page(ADMIN_JS))
    (out / "settings" / "index.html").write_text(_page("x()"))
    (out / "404.html").write_text(_page(NOTFOUND_JS))
    (out / "_next" / "static" / "chunks" / "a.js").write_text("console.log(1)")
    if manifest == "default":
        manifest = {"version": 1, "pages": {
            "index.html": {"script": [sha(INDEX_JS)], "style": [], "style_attr": []},
            "admin/index.html": {"script": [sha(ADMIN_JS)], "style": [], "style_attr": []},
            "settings/index.html": {"script": [sha("x()")], "style": [sha("p{}")],
                                    "style_attr": [sha("color:red")]},
            "404.html": {"script": [sha(NOTFOUND_JS)], "style": [], "style_attr": []},
        }}
    if manifest is not None:
        (out / "csp.json").write_text(manifest if isinstance(manifest, str) else json.dumps(manifest))
    return out


def test_each_page_allows_exactly_its_own_inline_scripts(tmp_path):
    c = TestClient(_local(tmp_path, _export(tmp_path)))
    pages = {"/": INDEX_JS, "/admin/": ADMIN_JS, "/no/such/page": NOTFOUND_JS}
    for path, js in pages.items():
        r = c.get(path)
        assert r.status_code == (404 if "no/such" in path else 200)
        assert_common(r)
        d = directives(r.headers["content-security-policy"])
        assert d["script-src"] == ["'self'", f"'{sha(js)}'"], path
        assert d["default-src"] == ["'self'"]
        assert d["style-src"] == ["'self'"]
        assert d["connect-src"] == ["'self'"]
        assert d["img-src"] == ["'self'", "https://avatars.githubusercontent.com", "https://lh3.googleusercontent.com"]
        assert d["object-src"] == ["'none'"] and d["frame-ancestors"] == ["'none'"]
        assert d["base-uri"] == ["'self'"] and d["form-action"] == ["'self'"]
        assert "'unsafe-inline'" not in r.headers["content-security-policy"]
        assert "'unsafe-eval'" not in r.headers["content-security-policy"]
    # a conditional request that gets 304 keeps the page's policy
    r = c.get("/admin/")
    again = c.get("/admin/", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304
    assert directives(again.headers["content-security-policy"])["script-src"] == ["'self'", f"'{sha(ADMIN_JS)}'"]


def test_inline_styles_need_their_hash_and_style_attributes_unsafe_hashes(tmp_path):
    c = TestClient(_local(tmp_path, _export(tmp_path)))
    d = directives(c.get("/settings/").headers["content-security-policy"])
    assert d["style-src"] == ["'self'", f"'{sha('p{}')}'", "'unsafe-hashes'", f"'{sha('color:red')}'"]


def test_assets_and_redirects_get_the_strict_policy(tmp_path):
    c = TestClient(_local(tmp_path, _export(tmp_path)), follow_redirects=False)
    js = c.get("/_next/static/chunks/a.js")
    assert js.status_code == 200 and js.headers["content-security-policy"] == API_CSP
    assert_common(js)
    redirect = c.get("/admin")
    assert redirect.status_code == 307 and redirect.headers["content-security-policy"] == API_CSP


def test_without_a_manifest_pages_allow_no_inline_script_and_it_warns_once(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    c = TestClient(_local(tmp_path, _export(tmp_path, manifest=None)))
    for path in ("/", "/admin/", "/", "/nope"):
        d = directives(c.get(path).headers["content-security-policy"])
        assert d["script-src"] == ["'self'"]
        assert d["frame-ancestors"] == ["'none'"]
    warnings = [r for r in caplog.records if "csp.json" in r.getMessage()]
    assert len(warnings) == 1 and "npm run build" in warnings[0].getMessage()


def test_a_page_missing_from_the_manifest_allows_no_inline_script(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    m = json.loads((_export(tmp_path) / "csp.json").read_text())
    del m["pages"]["admin/index.html"]
    (tmp_path / "out" / "csp.json").write_text(json.dumps(m))
    c = TestClient(_local(tmp_path, tmp_path / "out"))
    for _ in range(2):
        assert directives(c.get("/admin/").headers["content-security-policy"])["script-src"] == ["'self'"]
    assert directives(c.get("/").headers["content-security-policy"])["script-src"] == ["'self'", f"'{sha(INDEX_JS)}'"]
    assert len([r for r in caplog.records if "admin/index.html" in r.getMessage()]) == 1


@pytest.mark.parametrize("bad", [
    "not json",
    json.dumps({"version": 1, "pages": {"index.html": {"script": ["'unsafe-inline'"]}}}),
    json.dumps({"version": 1, "pages": {"index.html": {"script": ["sha256-AAAA; script-src *"]}}}),
    json.dumps({"version": 1, "pages": {"index.html": {"script": "sha256-AAAA"}}}),
    json.dumps({"version": 99, "pages": {}}),
])
def test_a_broken_or_tampered_manifest_cannot_widen_the_policy(tmp_path, bad, caplog):
    c = TestClient(_local(tmp_path, _export(tmp_path, manifest=bad)))
    csp = c.get("/").headers["content-security-policy"]
    assert directives(csp)["script-src"] == ["'self'"]
    assert "unsafe-inline" not in csp and "*" not in csp


def test_the_api_docs_page_allows_its_own_inline_script_only(tmp_path):
    r = TestClient(_local(tmp_path)).get("/api/docs")
    assert r.status_code == 200
    assert_common(r)
    inline = [m for m in re.findall(r"<script>(.*?)</script>", r.text, re.S)]
    assert inline
    d = directives(r.headers["content-security-policy"])
    assert d["default-src"] == ["'none'"] and d["frame-ancestors"] == ["'none'"]
    assert sorted(d["script-src"]) == sorted(["https://cdn.jsdelivr.net", *(f"'{sha(s)}'" for s in inline)])
    assert "'unsafe-inline'" not in r.headers["content-security-policy"]


def test_api_docs_page_is_off_on_a_hosted_server_unless_asked(tmp_path, monkeypatch):
    # /api/docs runs Swagger UI's scripts from a CDN on the API's own origin: fine on
    # your own machine, not on a server where people are signed in.
    monkeypatch.delenv("LOGR_API_DOCS", raising=False)
    Store(tmp_path / "o.db").close()
    oauth = lambda **kw: TestClient(create_app(tmp_path / "o.db", auth=AuthConfig.from_env(oauth_env()), **kw))  # noqa: E731
    assert oauth().get("/api/docs").status_code == 404
    assert oauth().get("/api/openapi.json").status_code == 200  # the schema is plain JSON: kept
    assert oauth(api_docs=True).get("/api/docs").status_code == 200
    monkeypatch.setenv("LOGR_API_DOCS", "on")
    assert oauth().get("/api/docs").status_code == 200
    assert TestClient(_local(tmp_path)).get("/api/docs").status_code == 200  # local mode: on
    monkeypatch.setenv("LOGR_API_DOCS", "off")
    assert TestClient(_local(tmp_path)).get("/api/docs").status_code == 404
    monkeypatch.setenv("LOGR_API_DOCS", "maybe")
    with pytest.raises(ValueError, match="LOGR_API_DOCS"):
        _local(tmp_path)

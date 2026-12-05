"""Phase 9.5: the installable web app. The manifest and icons the browser
needs to offer "Install", and how ``logr serve`` serves the service worker.

What the worker does is tested in web/scripts/sw.test.mjs (Node) and in the
browser by web/scripts/e2e-oauth.mjs; web/scripts/pwa-check.mjs checks a
running server against the install criteria.
"""

from __future__ import annotations

import importlib.util
import json
import re
import struct
from pathlib import Path

from fastapi.testclient import TestClient

from logr.api import create_app
from logr.api.security import SW_CSP, PageHashes, dashboard_csp
from logr.auth import AuthConfig
from logr.store import Store

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
PUBLIC = WEB / "public"


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    assert data[12:16] == b"IHDR"
    return struct.unpack(">II", data[16:24])


def canvas_colour() -> str:
    """The light canvas colour of web/app/globals.css (``--canvas: r g b``)."""
    css = (WEB / "app" / "globals.css").read_text()
    r, g, b = (int(x) for x in re.search(r"--canvas:\s*(\d+)\s+(\d+)\s+(\d+)", css).groups())  # type: ignore[union-attr]
    return f"#{r:02x}{g:02x}{b:02x}"


def manifest() -> dict:
    return json.loads((PUBLIC / "manifest.webmanifest").read_text())


def test_the_manifest_has_what_browsers_need_to_install():
    m = manifest()
    assert m["name"] == "Logr" and 0 < len(m["short_name"]) <= 12
    assert m["display"] == "standalone"
    assert m["scope"] == "/" and m["start_url"].startswith(m["scope"]) and m["id"] == "/"
    assert m["start_url"] == "/mine/"  # the installed app opens on your hackathons, readable offline
    assert m["theme_color"] == m["background_color"] == canvas_colour()
    assert not m.get("prefer_related_applications")
    icons = {(i["sizes"], i.get("purpose", "any")): i for i in m["icons"]}
    assert {("192x192", "any"), ("512x512", "any"), ("192x192", "maskable"), ("512x512", "maskable")} <= icons.keys()
    for (sizes, _), icon in icons.items():
        assert icon["type"] == "image/png" and icon["src"].startswith("/icons/")
        w, h = png_size((PUBLIC / icon["src"].lstrip("/")).read_bytes())
        assert f"{w}x{h}" == sizes, icon["src"]


def test_the_icons_are_what_the_script_draws():
    # scripts/make_icons.py draws them (Logr's mark: an "L" on the accent
    # colour); committed, and redrawn byte for byte from the script.
    spec = importlib.util.spec_from_file_location("make_icons", ROOT / "scripts" / "make_icons.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name, data in mod.render_all().items():
        assert (PUBLIC / "icons" / name).read_bytes() == data, f"run scripts/make_icons.py: {name} is stale"
    for i in manifest()["icons"]:
        assert Path(i["src"]).name in mod.render_all()


def test_the_layout_links_the_manifest_and_registers_the_worker():
    layout = (WEB / "app" / "layout.tsx").read_text()
    assert 'manifest: "/manifest.webmanifest"' in layout
    assert "<ServiceWorkerRegistration />" in layout
    offline = (WEB / "components" / "Offline.tsx").read_text()
    # production builds only, and only where the browser has service workers
    assert 'process.env.NODE_ENV !== "production"' in offline and '"serviceWorker" in navigator' in offline
    assert 'register("/sw.js", { scope: "/" })' in offline
    package = json.loads((WEB / "package.json").read_text())
    assert "node scripts/sw-build.mjs" in package["scripts"]["build"]


def test_dashboard_pages_may_load_the_worker_and_manifest_from_this_origin_only():
    csp = dashboard_csp(PageHashes())
    assert "worker-src 'self';" in csp and "manifest-src 'self';" in csp
    assert "'unsafe-inline'" not in csp and "blob:" not in csp


def _export(tmp_path: Path) -> Path:
    out = tmp_path / "out"
    (out / "icons").mkdir(parents=True)
    (out / "nested").mkdir()
    (out / "index.html").write_text("<html><body><main>hi</main></body></html>")
    (out / "sw.js").write_text("self.addEventListener('fetch', () => {});")
    (out / "nested" / "sw.js").write_text("// not the worker")
    (out / "manifest.webmanifest").write_text(json.dumps(manifest()))
    (out / "icons" / "icon-192.png").write_bytes((PUBLIC / "icons" / "icon-192.png").read_bytes())
    (out / "csp.json").write_text(json.dumps({"version": 1, "pages": {"index.html": {"script": []}}}))
    return out


def test_the_worker_is_served_with_a_policy_that_lets_it_fetch_from_this_origin(tmp_path):
    # A worker runs under the CSP of its own script's response. The strict
    # policy other files get (default-src 'none') would stop it fetching at all.
    Store(tmp_path / "l.db").close()
    c = TestClient(create_app(tmp_path / "l.db", auth=AuthConfig(), static_dir=_export(tmp_path)))
    r = c.get("/sw.js")
    assert r.status_code == 200 and r.headers["content-type"].split(";")[0] in ("text/javascript",
                                                                                 "application/javascript")
    assert r.headers["content-security-policy"] == SW_CSP
    assert SW_CSP.startswith("default-src 'none'; connect-src 'self';") and "unsafe" not in SW_CSP
    assert r.headers["cache-control"] == "no-cache"  # a new build's worker is seen at once
    assert "service-worker-allowed" not in r.headers  # its scope is the root it is served from
    # the same name anywhere else is an ordinary file
    other = c.get("/nested/sw.js")
    assert other.headers["content-security-policy"].startswith("default-src 'none'; frame-ancestors")
    m = c.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.headers["content-type"].startswith("application/manifest+json")
    assert m.json()["short_name"] == manifest()["short_name"]
    icon = c.get("/icons/icon-192.png")
    assert icon.headers["content-type"] == "image/png" and png_size(icon.content) == (192, 192)
    # API answers stay out of every cache but the worker's own copy of the tracked list
    assert c.get("/api/me").headers["cache-control"] == "private, no-store"

"""Phase 10.2, the pieces together: a personal access token (the browser
extension's way in) and ``POST /api/ingest`` (the API's way to make a draft).

The extension sends ``{text, source_kind: "extension", source_url}`` or ``{url}``
with ``Authorization: Bearer`` and no cookie; it opens ``/add/?draft=ID``
with the id in the answer. A token user must meet exactly the rules a cookie
user meets: a confirmed email, the page-fetch limit, the daily cap, the cap on
drafts. These tests use real sessions and real tokens (no stand-in user).
"""
from __future__ import annotations

# ruff: noqa: F811
# (the fixtures imported from test_ingest are used by name, as test arguments)
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_ingest import (  # noqa: F401 - fixtures: the database with confirmed users, the fake extractor, the web
    ALICE,
    CAROL,
    CSRF,
    GARAGE,
    HIRING,
    TEXT,
    db_path,
    fake,
    oauth_config,
    page,
    site,
)
from test_netguard_fetch import html

from logr import accounts, extract, ingest, limits
from logr.api import create_app
from logr.api import ingest as ingest_routes
from logr.api.ratelimit import Limit
from logr.auth import SESSION_COOKIE
from logr.extract import FakeExtractor

WEB = Path(__file__).resolve().parents[1] / "web"


class Who:
    """One user, as the dashboard (cookie) and as the extension (token)."""

    def __init__(self, app, db_path, user_id: str) -> None:
        db = sqlite3.connect(db_path)
        cookie = accounts.start_session(db, user_id)
        db.close()
        self.page = TestClient(app, cookies={SESSION_COOKIE: cookie})
        made = self.page.post("/api/tokens", headers=CSRF, json={"name": "extension"})
        assert made.status_code == 201, made.text
        self.bearer = {"Authorization": f"Bearer {made.json()['token']}"}
        self.ext = TestClient(app)  # no cookie

    def send(self, body: dict, *, token: bool):
        if token:
            return self.ext.post("/api/ingest", headers=self.bearer, json=body)
        return self.page.post("/api/ingest", headers=CSRF, json=body)


@pytest.fixture
def app(db_path):
    return create_app(db_path, auth=oauth_config())


@pytest.fixture
def alice(app, db_path):
    return Who(app, db_path, ALICE)


@pytest.fixture
def carol(app, db_path):
    return Who(app, db_path, CAROL)  # no confirmed email address


def test_what_the_extension_sends_becomes_an_extension_draft_whose_id_opens_the_review_link(alice, fake, site):
    r = alice.ext.post("/api/ingest", headers=alice.bearer, json={
        "text": TEXT, "source_kind": "extension", "source_url": "https://devpost.com/h"})  # no cookie, no CSRF header
    assert r.status_code == 201, r.text
    d = r.json()
    assert (d["source_kind"], d["source_url"], d["status"]) == ("extension", "https://devpost.com/h", "pending")
    assert d["values"]["title"] == "Garage Hack" and site.requests == []  # sent as text: nothing fetched
    # the extension's review link is the one the server and the dashboard use
    link = f"/add/?draft={d['id']}"
    assert ingest.review_path(d["id"]) == link
    # what that page loads is this draft, for its owner (and with the token too)
    assert alice.page.get(f"/api/ingest/drafts/{d['id']}").json()["values"]["title"] == "Garage Hack"
    assert alice.ext.get(f"/api/ingest/drafts/{d['id']}", headers=alice.bearer).json()["id"] == d["id"]
    again = alice.send({"text": TEXT, "source_kind": "extension", "source_url": "https://devpost.com/h"}, token=True)
    assert again.status_code == 200 and again.json()["id"] == d["id"]  # one draft, not two


def test_the_add_page_opens_the_draft_named_in_the_link():
    panel = (WEB / "components" / "IngestPanel.tsx").read_text()
    assert 'useSearchParams().get("draft")' in panel and "ingestApi.get(wanted)" in panel
    assert "setDraft(d)" in panel
    assert "/ingest/drafts/${id}" in (WEB / "lib" / "api.ts").read_text()
    assert "<IngestPanel" in (WEB / "app" / "add" / "page.tsx").read_text()


def test_the_extension_and_the_server_agree_on_the_request():
    ext = (Path(__file__).resolve().parents[1] / "extension" / "lib.js").read_text()
    assert 'source_kind: "extension"' in ext and "body.source_url" in ext and "/api/ingest" in ext
    assert "source_kind" in ingest_routes.IngestIn.model_fields and "source_url" in ingest_routes.IngestIn.model_fields
    assert set(ingest.SOURCE_KINDS) >= {"extension", "email", "text", "url"}


@pytest.mark.parametrize("token", [False, True])
def test_a_token_user_meets_the_verified_email_gate_like_a_cookie_user(carol, fake, token):
    r = carol.send({"text": TEXT, "source_kind": "extension"}, token=token)
    assert r.status_code == 403 and "confirm an email address" in r.json()["detail"]
    assert fake.calls == []  # refused before any extraction (which costs money)
    assert carol.page.get("/api/ingest/drafts").json() == {"drafts": []}


def test_fetching_pages_is_limited_per_user_whether_it_is_a_token_or_a_cookie(alice, fake, site, monkeypatch):
    monkeypatch.setattr(ingest_routes, "FETCH_LIMIT", Limit("ingest-fetch-test2", 2, 3600))
    site.pages["event.example.org/hack"] = html(page(TEXT))
    body = {"url": "https://event.example.org/hack"}
    assert alice.send(body, token=True).status_code == 201
    assert alice.send(body, token=False).status_code == 200  # the same user: the same budget
    r = alice.send(body, token=True)
    assert r.status_code == 429 and alice.send(body, token=False).status_code == 429


@pytest.mark.parametrize("token", [False, True])
def test_the_daily_cap_and_the_drafts_cap_are_the_users_whichever_way_they_come(alice, db_path, monkeypatch, token):
    capped = FakeExtractor({"Garage Hack": GARAGE}, unavailable="user_cap")
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: capped)
    r = alice.send({"text": TEXT}, token=token)
    assert r.status_code == 429 and r.json()["reason"] == "user_cap"
    ok = FakeExtractor({"Garage Hack": GARAGE, "We are hiring": GARAGE, "Linkless Jam": GARAGE})
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: ok)
    monkeypatch.setattr(limits, "INGEST_DRAFTS_MAX", 2)
    ids = [alice.send({"text": t}, token=token).json()["id"] for t in (TEXT, HIRING, "Linkless Jam")]
    listed = alice.page.get("/api/ingest/drafts").json()["drafts"]
    assert [d["id"] for d in listed] == [ids[2], ids[1]]  # the oldest went


def test_a_token_cannot_save_or_discard_what_it_made(alice, fake):
    did = alice.send({"text": TEXT, "source_kind": "extension"}, token=True).json()["id"]
    for method, path, body in (("POST", f"/api/ingest/drafts/{did}/save", {"listing": {}}),
                               ("DELETE", f"/api/ingest/drafts/{did}", None)):
        r = alice.ext.request(method, path, headers=alice.bearer, json=body)
        assert r.status_code == 403, (method, r.text)
    assert alice.page.get(f"/api/ingest/drafts/{did}").json()["status"] == "pending"

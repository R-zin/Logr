"""Phase 10.1-10.2: reading a hackathon from pasted text or a link (``POST
/api/ingest``), and saving the draft only when its user confirms it.

What a user sees is checked through the API, with two signed-in users who
have confirmed an email address (Alice and Bob) and one who hasn't (Carol, a
Google account):

- a draft is never a listing until ``POST .../save``; the text sent is never
  stored, only its fingerprint and the draft;
- only users with a confirmed email address may extract (the local user of
  local mode is exempt); the daily cap and the monthly budget come back as 429
  and 503 with the reason; the same input twice costs one extraction;
- a link goes through ``ingest_policy`` only, and its refusals (LinkedIn,
  robots.txt, a bot wall) reach the user with "paste the text instead";
- a draft that says it isn't a hackathon needs ``override_not_hackathon``;
  edits are checked as ``logr add`` checks them; ``suggest`` also suggests it
  for everyone with 8.4's rules; ``track`` puts it on a board
  (``?workspace_id=`` for a workspace's);
- someone else's draft is 404.

Nothing touches the network: the extractor is ``FakeExtractor`` and pages
come from an ``httpx`` transport with a fake resolver."""

from __future__ import annotations

import functools
import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_netguard import PUBLIC, resolver
from test_netguard_fetch import Site, html

import logr.auth
from logr import extract, ingest, ingest_policy, limits, suggestions, workspaces
from logr.api import create_app
from logr.api import ingest as ingest_routes
from logr.api.ratelimit import Limit
from logr.auth import AuthConfig, OAuthProvider, User
from logr.extract import Extraction, FakeExtractor
from logr.store import Store

CSRF = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
DAY = (NOW + timedelta(days=30)).date()
USERS = {
    "alice": User(id="github:1", provider="github", login="alice", name="Alice"),
    "bob": User(id="github:2", provider="github", login="bob", name="Bob"),
    "carol": User(id="google:3", provider="google", login="carol@example.com", name="Carol"),
}
ALICE, BOB, CAROL = (u.id for u in USERS.values())
SECRET = "Ask for Priya at gate 4"  # in the text, in no quote: must never be stored

TEXT = f"""Garage Hack: a 36-hour build weekend by the Robotics Club.
Registration closes: {DAY:%d %B %Y}, 23:00 IST
Prizes worth ₹1,50,000. Teams of 2 to 4.
Register at https://garage.example.org/register
{SECRET}.
"""
HIRING = "We are hiring a senior engineer for our platform team. Apply by Friday."


def val(value, evidence, confidence="high"):
    return {"value": value, "confidence": confidence, "evidence": evidence}


GARAGE = Extraction.model_validate({
    "is_hackathon": True, "reason": "a hackathon with a deadline and prizes",
    "title": val("Garage Hack", "Garage Hack: a 36-hour build weekend"),
    "organizer": val("Robotics Club", "by the Robotics Club"),
    "url": val("https://garage.example.org/register", "Register at https://garage.example.org/register"),
    "registration_closes": {"local": f"{DAY} 23:00", "tz": "Asia/Kolkata", "tz_source": "stated",
                            "evidence": f"Registration closes: {DAY:%d %B %Y}, 23:00 IST", "confidence": "high"},
    "prize": val("₹1,50,000", "Prizes worth ₹1,50,000", "medium"),
    "team_size_min": val(2, "Teams of 2 to 4"), "team_size_max": val(4, "Teams of 2 to 4"),
})
NOT_A_HACKATHON = Extraction.model_validate({
    "is_hackathon": False, "reason": "a job posting",
    "title": val("Senior engineer", "hiring a senior engineer"),
    "url": val("https://jobs.example.org/senior", "a quote that is not in the text", "low"),
})
NO_LINK = Extraction.model_validate({"is_hackathon": True, "reason": "a hackathon",
                                     "title": val("Linkless Jam", "Linkless Jam")})


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def confirm_email(db: sqlite3.Connection, user_id: str, address: str, *, bounced: bool = False) -> None:
    db.execute("INSERT INTO email_addresses (user_id, address, confirmed_at, bounced_at) VALUES (?,?,?,?)",
               (user_id, address, iso(NOW), iso(NOW) if bounced else None))
    db.commit()


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "logr.db"
    s = Store(path)
    for u in USERS.values():
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                     (u.id, u.provider, u.login, u.name, iso(NOW)))
    s.db.commit()
    confirm_email(s.db, ALICE, "alice@example.com")
    confirm_email(s.db, BOB, "bob@example.com")
    s.close()
    return path


@pytest.fixture
def fake(monkeypatch) -> FakeExtractor:
    """The extractor every request gets (``extract.get_extractor`` replaced)."""
    f = FakeExtractor({"Garage Hack": GARAGE, "We are hiring": NOT_A_HACKATHON, "Linkless Jam": NO_LINK})
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: f)
    return f


def oauth_config() -> AuthConfig:
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    return AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh}, admins=frozenset())


@pytest.fixture
def client(db_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(logr.auth, "_resolve_user", lambda request: USERS.get(request.headers.get("X-Test-User", "")))
    return TestClient(create_app(db_path, auth=oauth_config()))


def as_(who: str) -> dict[str, str]:
    return {**CSRF, "X-Test-User": who}


def ingest_text(client: TestClient, who: str, text: str = TEXT, **more):
    return client.post("/api/ingest", headers=as_(who), json={"text": text, **more})


def rows(db_path, sql: str, *args) -> list[tuple]:
    db = sqlite3.connect(db_path)
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def manual_listings(db_path) -> list[tuple]:
    return rows(db_path, "SELECT uid, owner, title FROM hackathons WHERE source = 'manual' ORDER BY uid")


def dump(db_path) -> str:
    db = sqlite3.connect(db_path)
    try:
        return "\n".join(db.iterdump())
    finally:
        db.close()


# --- a draft, and nothing saved until it is confirmed ----------------------------------------------


def test_pasted_text_becomes_a_draft_with_confidence_and_evidence_and_nothing_is_saved(client, db_path, fake):
    r = ingest_text(client, "alice")
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["status"] == "pending" and d["source_kind"] == "text" and d["saved_uid"] is None
    assert d["is_hackathon"] is True and d["values"]["title"] == "Garage Hack"
    assert d["values"]["url"] == "https://garage.example.org/register"
    assert d["values"]["registration_closes_at"] == f"{DAY}T17:30:00Z"  # 23:00 IST, converted by Logr
    assert d["fields"]["title"] == {"confidence": "high", "evidence": "Garage Hack: a 36-hour build weekend",
                                    "evidence_found": True, "approximate": False, "tz": None}
    assert d["fields"]["prize"]["confidence"] == "medium"
    assert d["fields"]["registration_closes_at"]["tz"] == "Asia/Kolkata"
    # a draft, not a listing: nobody sees anything new until Alice confirms it
    assert manual_listings(db_path) == []
    mine = client.get("/api/hackathons", headers=as_("alice"), params={"source": "manual"}).json()["items"]
    assert mine == []
    assert client.get(f"/api/ingest/drafts/{d['id']}", headers=as_("alice")).json()["status"] == "pending"

    saved = client.post(f"/api/ingest/drafts/{d['id']}/save", headers=as_("alice"), json={})
    assert saved.status_code == 200, saved.text
    h = saved.json()["hackathon"]
    assert h["uid"].startswith("manual:") and h["owned"] is True and h["title"] == "Garage Hack"
    assert h["registration_closes_at"] == f"{DAY}T17:30:00Z" and h["team_size_max"] == 4
    assert saved.json()["suggestion"] is None and saved.json()["tracked"] is None
    assert manual_listings(db_path) == [(h["uid"], f"u:{ALICE}", "Garage Hack")]
    again = client.get(f"/api/ingest/drafts/{d['id']}", headers=as_("alice")).json()
    assert (again["status"], again["saved_uid"]) == ("saved", h["uid"])
    # only Alice sees it, like any hackathon added by hand
    assert client.get(f"/api/hackathons/{h['uid']}", headers=as_("bob")).status_code == 404


def test_the_text_sent_is_never_stored_only_its_fingerprint_and_the_draft(client, db_path, fake):
    d = ingest_text(client, "alice").json()
    assert SECRET not in dump(db_path)
    [(sha, draft)] = rows(db_path, "SELECT input_sha256, draft FROM ingest_drafts")
    assert len(sha) == 64 and int(sha, 16) >= 0 and SECRET not in draft
    assert sha == hashlib.sha256(f"\n{' '.join(TEXT.split())}".encode()).hexdigest()
    assert "Garage Hack: a 36-hour build weekend" in draft  # the quotes are what's kept of it
    client.post(f"/api/ingest/drafts/{d['id']}/save", headers=as_("alice"), json={})
    assert SECRET not in dump(db_path)


def test_the_extractor_is_asked_for_an_ingest_counted_against_the_user(client, fake):
    ingest_text(client, "alice")
    assert fake.calls == [{"purpose": "ingest", "user_id": ALICE, "source_url": None, "chars": len(TEXT)}]


# --- who may, and the money limits ---------------------------------------------------------------


def test_only_users_with_a_confirmed_email_may_extract(client, db_path, fake):
    r = ingest_text(client, "carol")
    assert r.status_code == 403 and "confirm an email address" in r.json()["detail"]
    assert fake.calls == [] and rows(db_path, "SELECT * FROM ingest_drafts") == []
    db = sqlite3.connect(db_path)
    confirm_email(db, CAROL, "carol-old@example.com", bounced=True)  # a bounced one doesn't count
    db.close()
    assert ingest_text(client, "carol").status_code == 403 and fake.calls == []
    db = sqlite3.connect(db_path)
    confirm_email(db, CAROL, "carol@example.com")
    db.close()
    assert ingest_text(client, "carol").status_code == 201
    assert client.post("/api/ingest", headers=CSRF, json={"text": TEXT}).status_code == 401  # signed out


def test_the_local_user_of_local_mode_needs_no_confirmed_email(db_path, fake):
    c = TestClient(create_app(db_path, auth=AuthConfig(mode="local")))
    r = c.post("/api/ingest", headers=CSRF, json={"text": TEXT})
    assert r.status_code == 201 and fake.calls[0]["user_id"] == "local"


@pytest.mark.parametrize("reason,status", [("user_cap", 429), ("budget", 503)])
def test_the_daily_cap_and_the_budget_are_clear_errors_with_the_reason(client, db_path, monkeypatch, reason, status):
    f = FakeExtractor({"Garage Hack": GARAGE}, unavailable=reason)
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: f)
    r = ingest_text(client, "alice")
    assert r.status_code == status
    assert r.json() == {"detail": str(extract.ExtractorUnavailable(reason)), "reason": reason}
    assert rows(db_path, "SELECT * FROM ingest_drafts") == []


def test_without_an_extractor_configured_it_says_so(client, db_path):
    r = ingest_text(client, "alice")  # the real get_extractor, with no LOGR_LLM_* set
    assert r.status_code == 503 and r.json()["reason"] == "not_configured"
    assert "isn't set up" in r.json()["detail"]


def test_an_extraction_that_fails_is_reported_and_nothing_is_kept(client, db_path, fake):
    r = ingest_text(client, "alice", text="Just some words about nothing in particular.")
    assert r.status_code == 502 and r.json()["detail"] == "Logr couldn't read a hackathon from that text."
    assert rows(db_path, "SELECT * FROM ingest_drafts") == []


def test_the_same_input_twice_costs_one_extraction(client, db_path, fake):
    first = ingest_text(client, "alice")
    again = ingest_text(client, "alice", text="  " + TEXT.replace("\n", "\n\n"))  # only the spacing differs
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == first.json()["id"] and len(fake.calls) == 1
    assert len(rows(db_path, "SELECT * FROM ingest_drafts")) == 1
    # Bob's is his own draft (one extraction each: the extractor's cache makes his free)
    bob = ingest_text(client, "bob")
    assert bob.status_code == 201 and bob.json()["id"] != first.json()["id"] and len(fake.calls) == 2
    # once Alice discards hers, asking again makes a new draft
    assert client.delete(f"/api/ingest/drafts/{first.json()['id']}", headers=as_("alice")).status_code == 204
    third = ingest_text(client, "alice")
    assert third.status_code == 201 and third.json()["id"] not in (first.json()["id"], bob.json()["id"])


# --- links: fetched only through ingest_policy ---------------------------------------------------


@pytest.fixture
def site(monkeypatch) -> Site:
    """The web, as far as ``ingest_policy.fetch_text`` can see it."""
    ingest_policy.clear_robots_cache()
    s = Site({})
    monkeypatch.setattr(ingest_policy, "fetch_text", functools.partial(ingest_policy.fetch_text, transport=s,
                                                                       resolver=resolver(PUBLIC)))
    yield s
    ingest_policy.clear_robots_cache()


def page(body: str) -> str:
    return f"<html><head><title>Garage Hack</title></head><body><pre>{body}</pre></body></html>"


def test_a_link_is_read_and_becomes_a_draft_without_keeping_the_page(client, db_path, fake, site):
    site.pages["event.example.org/hack"] = html(page(TEXT))
    r = client.post("/api/ingest", headers=as_("alice"), json={"url": "https://event.example.org/hack"})
    assert r.status_code == 201, r.text
    d = r.json()
    assert (d["source_kind"], d["source_url"]) == ("url", "https://event.example.org/hack")
    assert d["values"]["title"] == "Garage Hack" and fake.calls[0]["source_url"] == "https://event.example.org/hack"
    assert SECRET not in dump(db_path)
    assert rows(db_path, "SELECT source_kind, source_url FROM ingest_drafts") == [
        ("url", "https://event.example.org/hack")]


@pytest.mark.parametrize("url,pages,words", [
    ("https://www.linkedin.com/posts/club_garage-hack-123", {}, "LinkedIn"),
    ("https://event.example.org/hack", {"event.example.org/robots.txt": html("User-agent: *\nDisallow: /hack\n",
                                                                             **{"Content-Type": "text/plain"})},
     "robots.txt"),
    ("https://event.example.org/hack", {"event.example.org/hack": html("<title>Just a moment...</title>", 403)},
     "didn't let Logr read"),
    ("https://event.example.org/hack", {"event.example.org/hack": html(
        "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>",
        200, **{"cf-mitigated": "challenge"})}, "didn't let Logr read"),
], ids=["linkedin", "robots", "403", "bot-wall"])
def test_pages_logr_wont_read_ask_the_user_to_paste_the_text(client, db_path, fake, site, url, pages, words):
    site.pages.update(pages)
    r = client.post("/api/ingest", headers=as_("alice"), json={"url": url})
    assert r.status_code == 400 and r.json()["paste_instead"] is True
    assert words in r.json()["detail"] and "paste" in r.json()["detail"].lower()
    assert fake.calls == [] and rows(db_path, "SELECT * FROM ingest_drafts") == []
    if "linkedin" in url:
        assert site.requests == []  # never even asked


def test_a_page_that_isnt_there_is_a_plain_error(client, fake, site):
    r = client.post("/api/ingest", headers=as_("alice"), json={"url": "https://event.example.org/gone"})
    assert r.status_code == 400 and r.json()["paste_instead"] is False and "wasn't found" in r.json()["detail"]
    r = client.post("/api/ingest", headers=as_("alice"), json={"url": "http://10.0.0.1/admin"})
    assert r.status_code == 400 and fake.calls == []  # the SSRF guard's refusal, as a message


def test_a_long_page_is_shortened_and_the_draft_says_so(client, fake, site, monkeypatch):
    monkeypatch.setattr(limits, "INGEST_TEXT_CHARS", 3_000)
    filler = "\n".join(f"Line {i} about the venue, the food and the schedule." for i in range(400))
    site.pages["event.example.org/hack"] = html(page(TEXT + filler))
    d = client.post("/api/ingest", headers=as_("alice"), json={"url": "https://event.example.org/hack"}).json()
    assert d["truncated"] is True and any("shortened" in w for w in d["warnings"])
    assert fake.calls[0]["chars"] <= 3_000 + 200  # cut before the extractor saw it


def test_pasted_text_over_the_limit_is_refused_with_the_limit(client, fake, monkeypatch):
    monkeypatch.setattr(limits, "INGEST_TEXT_CHARS", 100)
    r = ingest_text(client, "alice")
    assert r.status_code == 400 and "at most 100 characters" in r.json()["detail"] and fake.calls == []
    assert ingest_text(client, "alice", text="   \n ").status_code == 400


def test_fetching_pages_is_rate_limited_per_user(client, fake, site, monkeypatch):
    monkeypatch.setattr(ingest_routes, "FETCH_LIMIT", Limit("ingest-fetch-test", 2, 3600))
    site.pages["event.example.org/hack"] = html(page(TEXT))
    body = {"url": "https://event.example.org/hack"}
    assert [client.post("/api/ingest", headers=as_("alice"), json=body).status_code for _ in range(3)] == [201, 200,
                                                                                                          429]
    assert client.post("/api/ingest", headers=as_("bob"), json=body).status_code == 201


@pytest.mark.parametrize("body", [
    {"text": TEXT, "url": "https://event.example.org/hack"}, {}, {"text": TEXT, "source_kind": "url"},
    {"url": "https://event.example.org/hack", "source_kind": "extension"},
    {"url": "https://event.example.org/hack", "source_url": "https://other.example.org/"},
    {"text": TEXT, "source_url": "ftp://files.example.org/x"}, {"text": TEXT, "owner": "u:github:2"},
])
def test_a_request_names_exactly_one_input(client, fake, body):
    assert client.post("/api/ingest", headers=as_("alice"), json=body).status_code == 422
    assert fake.calls == []


def test_an_unknown_timezone_is_refused(client, fake):
    r = ingest_text(client, "alice", tz="Mars/Olympus")
    assert r.status_code == 400 and "timezone" in r.json()["detail"] and fake.calls == []


def test_the_timezone_is_the_requests_then_the_users_preference(client, fake):
    no_zone = TEXT.replace("23:00 IST", "23:00")
    zoneless = GARAGE.model_copy(update={"registration_closes": GARAGE.registration_closes.model_copy(
        update={"tz": None, "tz_source": "unknown", "evidence": f"Registration closes: {DAY:%d %B %Y}, 23:00"})})
    fake.canned = {"Garage Hack": zoneless}
    d = ingest_text(client, "alice", text=no_zone, tz="Europe/Oslo").json()
    assert d["fields"]["registration_closes_at"]["tz"] == "Europe/Oslo"
    client.put("/api/prefs/tz", headers=as_("bob"), json={"value": "Asia/Tokyo"})
    d = ingest_text(client, "bob", text=no_zone).json()
    assert d["fields"]["registration_closes_at"]["tz"] == "Asia/Tokyo"


def test_the_browser_extension_and_email_send_text_with_where_it_came_from(client, db_path, fake, site):
    r = ingest_text(client, "alice", source_kind="extension",
                    source_url="https://www.linkedin.com/posts/club_garage-hack-123")
    assert r.status_code == 201 and r.json()["source_kind"] == "extension"
    assert r.json()["source_url"] == "https://www.linkedin.com/posts/club_garage-hack-123"
    assert site.requests == []  # sent as text: nothing is fetched
    r = ingest_text(client, "bob", source_kind="email")
    assert r.status_code == 201 and r.json()["source_kind"] == "email" and r.json()["source_url"] is None


# --- confirming ---------------------------------------------------------------------------------


def draft_of(client: TestClient, who: str = "alice", text: str = TEXT) -> int:
    r = ingest_text(client, who, text=text)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def save(client: TestClient, draft_id: int, who: str = "alice", params: dict | None = None, **body):
    return client.post(f"/api/ingest/drafts/{draft_id}/save", headers=as_(who), json=body, params=params)


def test_a_draft_that_isnt_a_hackathon_needs_an_explicit_override(client, db_path, fake):
    r = ingest_text(client, "alice", text=HIRING)
    d = r.json()
    assert r.status_code == 201 and d["is_hackathon"] is False and d["reason"] == "a job posting"
    assert "This doesn't look like a hackathon: a job posting." in d["warnings"]
    assert d["fields"]["url"]["evidence_found"] is False and d["fields"]["url"]["confidence"] == "low"
    refused = save(client, d["id"])
    assert refused.status_code == 409 and "doesn't look like a hackathon" in refused.json()["detail"]
    assert manual_listings(db_path) == [] and client.get(f"/api/ingest/drafts/{d['id']}",
                                                         headers=as_("alice")).json()["status"] == "pending"
    ok = save(client, d["id"], override_not_hackathon=True)
    assert ok.status_code == 200 and ok.json()["hackathon"]["title"] == "Senior engineer"


def test_the_users_edits_are_applied_and_checked_like_logr_add(client, db_path, fake):
    d = draft_of(client)
    bad = save(client, d, listing={"url": "http://garage.example.org/"})
    assert bad.status_code == 400 and "https" in bad.json()["detail"]
    bad = save(client, d, listing={"title": "x" * 201})
    assert bad.status_code == 400 and "too long" in bad.json()["detail"]
    assert save(client, d, listing={"owner": "u:github:2"}).status_code == 422  # only a listing's own fields
    assert manual_listings(db_path) == []
    closes = iso(NOW + timedelta(days=40))
    ok = save(client, d, listing={"title": "Garage Hack 2027", "prize": None, "registration_closes_at": closes,
                                  "themes": ["Robots", "robots", "AI"], "mode": "offline"})
    assert ok.status_code == 200, ok.text
    h = ok.json()["hackathon"]
    assert (h["title"], h["prize"], h["registration_closes_at"], h["themes"], h["mode"]) == (
        "Garage Hack 2027", None, closes, ["Robots", "AI"], "offline")
    assert h["organizer"] == "Robotics Club" and h["team_size_min"] == 2  # what wasn't edited is the draft's


def test_a_draft_without_a_link_needs_one_before_it_is_saved(client, db_path, fake):
    d = ingest_text(client, "alice", text="Linkless Jam this weekend").json()
    assert d["values"]["url"] is None
    r = save(client, d["id"])
    assert r.status_code == 400 and "url" in r.json()["detail"] and manual_listings(db_path) == []
    assert save(client, d["id"], listing={"url": "https://jam.example.org/"}).status_code == 200


def test_a_draft_is_saved_once_and_a_discarded_one_not_at_all(client, db_path, fake):
    d = draft_of(client)
    assert save(client, d).status_code == 200
    again = save(client, d)
    assert again.status_code == 409 and "already saved" in again.json()["detail"]
    assert client.delete(f"/api/ingest/drafts/{d}", headers=as_("alice")).status_code == 409
    assert len(manual_listings(db_path)) == 1
    other = draft_of(client, text=HIRING)
    assert client.delete(f"/api/ingest/drafts/{other}", headers=as_("alice")).status_code == 204
    assert client.delete(f"/api/ingest/drafts/{other}", headers=as_("alice")).status_code == 204  # twice is fine
    assert client.get(f"/api/ingest/drafts/{other}", headers=as_("alice")).json()["status"] == "discarded"
    r = save(client, other, override_not_hackathon=True)
    assert r.status_code == 409 and "discarded" in r.json()["detail"] and len(manual_listings(db_path)) == 1


def test_a_listing_limit_leaves_the_draft_pending(client, db_path, fake, monkeypatch):
    monkeypatch.setattr(logr.manual, "MANUAL_MAX", 0)
    d = draft_of(client)
    r = save(client, d)
    assert r.status_code == 400 and "at most 0 hackathons added by hand" in r.json()["detail"]
    assert client.get(f"/api/ingest/drafts/{d}", headers=as_("alice")).json()["status"] == "pending"
    monkeypatch.setattr(logr.manual, "MANUAL_MAX", 200)
    assert save(client, d).status_code == 200


def test_someone_elses_draft_is_not_found_and_stays_as_it_was(client, db_path, fake):
    d = draft_of(client)
    before = rows(db_path, "SELECT * FROM ingest_drafts")
    for r in (client.get(f"/api/ingest/drafts/{d}", headers=as_("bob")), save(client, d, who="bob"),
              save(client, d, who="bob", override_not_hackathon=True, listing={"title": "mine now"}),
              client.delete(f"/api/ingest/drafts/{d}", headers=as_("bob")),
              client.get("/api/ingest/drafts/999999", headers=as_("bob"))):
        assert (r.status_code, r.json()) == (404, {"detail": "no such draft"}), r.text
    assert rows(db_path, "SELECT * FROM ingest_drafts") == before and manual_listings(db_path) == []
    assert client.get("/api/ingest/drafts", headers=as_("bob")).json() == {"drafts": []}


def test_drafts_are_listed_newest_first_and_the_oldest_go_past_the_limit(client, db_path, fake, monkeypatch):
    first = draft_of(client)
    second = draft_of(client, text=HIRING)
    save(client, first)
    listed = client.get("/api/ingest/drafts", headers=as_("alice")).json()["drafts"]
    assert [(x["id"], x["status"]) for x in listed] == [(second, "pending"), (first, "saved")]
    assert client.get("/api/ingest/drafts", headers=as_("alice"), params={"status": "pending"}).json()[
        "drafts"][0]["id"] == second
    monkeypatch.setattr(limits, "INGEST_DRAFTS_MAX", 2)
    third = draft_of(client, text="Linkless Jam")
    assert [x["id"] for x in client.get("/api/ingest/drafts", headers=as_("alice")).json()["drafts"]] == [third,
                                                                                                         second]


def test_two_confirmations_at_once_save_it_once(db_path, monkeypatch):
    """The second request read the draft while it was still pending; the claim stops it."""
    s = Store(db_path)
    rec, _ = ingest.create(s.db, ALICE, TEXT, source_kind="text", extractor=FakeExtractor({"Garage Hack": GARAGE}),
                           user_tz="UTC")
    ingest.save(s, ALICE, rec.id)
    real = ingest.get
    stale = iter([rec])  # as the other request saw it, before the first one saved it
    monkeypatch.setattr(ingest, "get", lambda db, user_id, draft_id: next(stale, None) or real(db, user_id, draft_id))
    with pytest.raises(ingest.NotPending):
        ingest.save(s, ALICE, rec.id)
    assert len(manual_listings(db_path)) == 1
    s.close()


def test_a_save_that_fails_after_the_draft_was_claimed_leaves_it_pending(db_path, monkeypatch):
    s = Store(db_path)
    rec, _ = ingest.create(s.db, ALICE, TEXT, source_kind="text", extractor=FakeExtractor({"Garage Hack": GARAGE}),
                           user_tz="UTC")

    def full(*a, **kw):
        raise limits.LimitReached("the disk is full")  # what another request's add could cause meanwhile
    monkeypatch.setattr(logr.manual, "add", full)
    with pytest.raises(limits.LimitReached):
        ingest.save(s, ALICE, rec.id)
    assert ingest.get(s.db, ALICE, rec.id).status == "pending"
    monkeypatch.undo()
    assert ingest.save(s, ALICE, rec.id).record.status == "saved"
    s.close()


# --- also suggest it for everyone; track it on a board -----------------------------------------------


def test_suggest_also_suggests_it_for_everyone_with_the_usual_rules(client, db_path, fake):
    d = draft_of(client)
    r = save(client, d, suggest=True, credit=True)
    assert r.status_code == 200, r.text
    s = r.json()["suggestion"]
    assert s["status"] == "pending" and s["credit"] is True and s["listing"]["title"] == "Garage Hack"
    assert r.json()["hackathon"]["owned"] is True  # saved for Alice as well
    [mine] = client.get("/api/suggestions", headers=as_("alice")).json()["suggestions"]
    assert mine["id"] == s["id"]


def test_credit_for_an_account_without_a_public_name_refuses_before_anything_is_saved(client, db_path, fake):
    db = sqlite3.connect(db_path)
    confirm_email(db, CAROL, "carol@example.com")
    db.close()
    d = draft_of(client, who="carol")
    r = save(client, d, who="carol", suggest=True, credit=True)
    assert r.status_code == 400 and "GitHub user name" in r.json()["detail"]
    assert manual_listings(db_path) == [] and rows(db_path, "SELECT * FROM suggestions") == []
    assert client.get(f"/api/ingest/drafts/{d}", headers=as_("carol")).json()["status"] == "pending"
    assert save(client, d, who="carol", suggest=True).status_code == 200


def test_the_suggestion_limit_refuses_before_anything_is_saved(client, db_path, fake, monkeypatch):
    monkeypatch.setattr(suggestions, "SUGGESTIONS_PENDING_MAX", 0)
    d = draft_of(client)
    r = save(client, d, suggest=True)
    assert r.status_code == 400 and "suggestions waiting for review" in r.json()["detail"]
    assert manual_listings(db_path) == [] and rows(db_path, "SELECT * FROM suggestions") == []


def test_track_puts_it_on_your_board(client, fake):
    d = draft_of(client)
    r = save(client, d, track=True)
    assert r.status_code == 200 and r.json()["tracked"]["status"] == "interested"
    uid = r.json()["hackathon"]["uid"]
    assert [t["uid"] for t in client.get("/api/tracked", headers=as_("alice")).json()] == [uid]


def test_track_on_a_workspace_board(client, db_path, fake, monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    s = Store(db_path)
    wid = workspaces.create(s.db, ALICE, "Team").id
    s.close()
    ws = {"workspace_id": str(wid)}
    d = draft_of(client)
    r = save(client, d, params=ws)
    assert r.status_code == 400 and "track" in r.json()["detail"]
    assert save(client, d, who="bob", params=ws, track=True).json() == {"detail": "no such workspace"}
    r = save(client, d, params=ws, track=True)
    assert r.status_code == 200, r.text
    uid = r.json()["hackathon"]["uid"]
    assert r.json()["tracked"]["workspace_id"] == wid
    assert [t["uid"] for t in client.get("/api/tracked", headers=as_("alice"), params=ws).json()] == [uid]
    assert client.get("/api/tracked", headers=as_("alice")).json() == []  # not on her own board
    assert manual_listings(db_path) == [(uid, f"w:{wid}", "Garage Hack")]  # the workspace's from now on


# --- for the other ways in (email, the extension): the same function --------------------------------


def test_create_is_what_email_and_the_extension_call(db_path):
    s = Store(db_path)
    f = FakeExtractor({"Garage Hack": GARAGE})
    rec, created = ingest.create(s.db, BOB, TEXT, source_kind="email", extractor=f, user_tz="UTC")
    assert created and rec.source_kind == "email" and rec.status == "pending" and rec.draft.values.title == \
        "Garage Hack"
    assert ingest.create(s.db, BOB, TEXT, source_kind="email", extractor=f, user_tz="UTC") == (rec, False)
    with pytest.raises(ingest.NeedsVerifiedEmail):
        ingest.create(s.db, CAROL, TEXT, source_kind="email", extractor=f, user_tz="UTC")
    with pytest.raises(ValueError):
        ingest.create(s.db, BOB, TEXT, source_kind="carrier pigeon", extractor=f, user_tz="UTC")
    assert len(f.calls) == 1
    s.close()

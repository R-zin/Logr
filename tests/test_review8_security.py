"""Phase 8 security and privacy review: tests that reveal bugs.

Each test here failed on the code as reviewed (4487f22) because of the bug
it names (they were ``test_reveals_bug_*``); renamed once fixed, they keep it
fixed. tests/test_review8_fixes.py pins each layer of the fixes. Nothing here
reaches the network.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import logr.auth
from logr import discovery, manual, userdata
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider, User
from logr.manual import ListingFields
from logr.models import Hackathon, Source, owner_key
from logr.sources.hack2skill import Hack2skillConnector
from logr.sources.hackclub import HackClubConnector
from logr.sources.hackquest import HackQuestConnector, rsc_stream
from logr.sources.mlh import MLHConnector, page_data
from logr.sources.unstop import parse_entry_fee, parse_prizes
from logr.store import Store

FIX = Path(__file__).parent / "fixtures"
CSRF = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
SOON = NOW + timedelta(days=10)
EMAIL = "gina.private@gmail.com"
USERS = {
    # Google users' login is their email address (auth._google_user: login = email or sub)
    "gina": User(id="google:111", provider="google", login=EMAIL, name="Gina"),
    "bob": User(id="github:2", provider="github", login="bob", name="Bob"),
    "root": User(id="github:42", provider="github", login="root", name="Root"),
}


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def fields(**kw) -> dict:
    return {"title": "Community Jam", "url": "https://jam.example.org/", "mode": "online",
            "submission_deadline": iso(SOON)} | kw


@pytest.fixture
def db_path(tmp_path) -> Path:
    path = tmp_path / "logr.db"
    s = Store(path)
    for u in USERS.values():
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                     (u.id, u.provider, u.login, u.name, iso(NOW)))
    s.db.commit()
    s.close()
    return path


@pytest.fixture
def client(db_path, monkeypatch) -> TestClient:
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    cfg = AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh},
                     admins=frozenset({USERS["root"].id}))
    monkeypatch.setattr(logr.auth, "_resolve_user", lambda request: USERS.get(request.headers.get("X-Test-User", "")))
    # see a crash as the 500 a visitor gets, not as an exception in the test
    return TestClient(create_app(db_path, auth=cfg), raise_server_exceptions=False)


def as_(who: str | None) -> dict[str, str]:
    return {**CSRF, "X-Test-User": who} if who else dict(CSRF)


# --- 1. A Google user's email address is published as the suggestion credit -------------


def test_a_google_email_is_never_published_as_credit(client):
    """A Google user's ``login`` is their email address. "Suggest for everyone"
    credited the login by default (``credit: true``; the dashboard's "Credit me:
    show my login" box started ticked), so once an admin approved, the address
    was on a public listing that anyone, signed out, can read. Now credit is off
    unless asked for, and a Google account can't ask for it."""
    r = client.post("/api/suggestions", json={"listing": fields(), "credit": True}, headers=as_("gina"))
    assert r.status_code == 400, r.text
    r = client.post("/api/suggestions", json={"listing": fields()}, headers=as_("gina"))
    assert r.status_code == 201, r.text
    r = client.post(f"/api/admin/suggestions/{r.json()['id']}/approve", headers=as_("root"))
    assert r.status_code == 200, r.text
    uid = r.json()["uid"]

    detail = client.get(f"/api/hackathons/{uid}")  # signed out
    listing = client.get("/api/hackathons")
    assert detail.status_code == listing.status_code == 200
    assert EMAIL not in detail.text, "a suggester's email address is shown to everyone"
    assert EMAIL not in listing.text, "a suggester's email address is shown to everyone"


# --- 2. A date at the end of the calendar: 500, or stored and crashing later ------------


def test_listing_dates_out_of_range_are_refused(client):
    """``ListingFields`` converts with ``astimezone`` instead of ``models.to_utc``,
    so a time near either end of the calendar is an OverflowError (500) or is
    stored, and a stored 9999-12-31 crashes ``logr list`` for anyone whose
    display zone is ahead of UTC once such a suggestion is approved."""
    for path, body in (("/api/hackathons", fields(submission_deadline="0001-01-01T00:00:00+05:00")),
                       ("/api/suggestions", {"listing": fields(starts_at="9999-12-31T23:59:59-05:00")})):
        r = client.post(path, json=body, headers=as_("bob"))
        assert r.status_code in (400, 422), f"{path}: {r.status_code} {r.text[:80]}"
    with pytest.raises(ValueError):
        ListingFields.model_validate(fields(submission_deadline="9999-12-31T23:59:59Z"))


# --- 3. One odd value in one event stops a whole source's sync -------------------------


def _hackclub(**bad) -> list[dict]:
    events = json.loads((FIX / "hackclub.json").read_text())
    return [events[0], dict(events[1], **bad)]


def _mlh(mutate) -> dict:
    page = (FIX / "mlh.html").read_text()
    data = page_data(page)
    events = data["props"]["upcomingEvents"]
    mutate(events[1])
    return data


def _hackquest_page(mutate) -> str:
    """tests/fixtures/hackquest.html with its open hackathons changed by ``mutate``."""
    page = (FIX / "hackquest.html").read_text()
    stream = rsc_stream(page)
    head, rest = stream.split("2a:", 1)
    live, tail = rest.split("\n", 1)
    data = json.loads(live)
    mutate(data["data"])
    new = head + "2a:" + json.dumps(data) + "\n" + tail
    return f"<html><body><script>self.__next_f.push({json.dumps([1, new])})</script></body></html>"


def _set(key, value):
    def mutate(e):
        e[key] = value
    return mutate


def _set_teach_stack(items):
    items[1]["info"]["teachStack"] = 5


def _h2s(registrations) -> dict:
    e = {"status": "APPROVED", "title": "H", "eventUrl": "h", "registrationEnd": iso(SOON),
         "tags": {"registrations": {"value": registrations}}}
    return {"data": {"flagshipEvents": [dict(e, _id="a"), dict(e, _id="b")]}}


def _unchanged(e):
    pass


# (the parse with one odd value, the same parse without it)
ODD_EVENTS = {
    # Place.country_code wants [A-Z]{2}; str.isalpha() lets "É" through
    "hackclub country code": (lambda: HackClubConnector.parse(_hackclub(countryCode="Éa")),
                              lambda: HackClubConnector.parse(_hackclub())),
    "mlh country code": (lambda: MLHConnector._parse(_mlh(_set("venueAddress", {"country": "Éa"}))),
                         lambda: MLHConnector._parse(_mlh(_unchanged))),
    "mlh formatType not text": (lambda: MLHConnector._parse(_mlh(_set("formatType", 1))),
                                lambda: MLHConnector._parse(_mlh(_unchanged))),
    "mlh customFields a list": (lambda: MLHConnector._parse(_mlh(_set("customFields", ["x"]))),
                                lambda: MLHConnector._parse(_mlh(_unchanged))),
    "hackquest teachStack a number": (lambda: HackQuestConnector.parse(_hackquest_page(_set_teach_stack)),
                                      lambda: HackQuestConnector.parse(_hackquest_page(_unchanged))),
    # base.number(): float(int) overflows for a huge integer
    "hack2skill registrations": (lambda: Hack2skillConnector.parse(_h2s(10 ** 400)),
                                 lambda: Hack2skillConnector.parse(_h2s(5))),
}


@pytest.mark.parametrize("case", list(ODD_EVENTS))
def test_one_odd_value_loses_neither_the_event_nor_the_source(case):
    """PLAN.md "Status of Phase 8": "A malformed value becomes unknown instead of
    losing the listing". One event's odd value used to raise out of the parser,
    so ``sync`` recorded the whole source as failed and none of its listings
    updated. Now the odd value is dropped and the event kept (and an event that
    still can't be read is skipped alone: tests/test_review8_fixes.py)."""
    odd, plain = ODD_EVENTS[case]
    try:
        items = list(odd())
    except Exception as exc:  # noqa: BLE001 — the bug: any exception loses the source
        pytest.fail(f"{case}: {type(exc).__name__}: {exc}")
    assert len(items) == len(list(plain())) >= 2, "the odd value is dropped, not the event"


def test_unstop_huge_numbers_dont_overflow():
    """The same root cause in Unstop (on by default): a prize or fee that is a
    huge JSON integer is an OverflowError, which loses every Unstop listing."""
    try:
        assert parse_prizes([{"rank": 1, "cash": 10 ** 400}]) == []  # an amount that isn't one says nothing
        assert parse_entry_fee({"isPaid": 1, "payment_services": [{"amount": 10 ** 400}]}) is None
    except OverflowError as exc:
        pytest.fail(f"OverflowError: {exc}")


# --- 4. Quadratic regexes over a source's page ------------------------------------------


def _seconds(fn) -> float:
    t = time.perf_counter()
    try:
        fn()
    except ValueError:
        pass  # "no data" is fine; how long it took to say so is the point
    return time.perf_counter() - t


def test_mlh_page_is_scanned_in_linear_time():
    """``mlh._DATA`` (``<script ...data-page="app"...>(.*?)</script>``, re.S)
    rescanned to the end of the page from every opening tag: a 144 KB page of
    opening tags took seconds, a few MB hours, with the sync lock held."""
    page = '<script data-page="app">' * 6000
    assert _seconds(lambda: page_data(page)) < 0.5


def test_hackquest_page_is_scanned_in_linear_time():
    """``hackquest._PUSH`` (``self.__next_f.push((\\[.*?\\]))</script>``, re.S) likewise."""
    page = "self.__next_f.push([" * 6000
    assert _seconds(lambda: rsc_stream(page)) < 0.5


# --- 5. Source text isn't capped (facts only, huge payloads) ---------------------------


def test_source_text_is_capped():
    """PLAN.md 8.1: "Text copied from a source is capped at 200 characters on one
    line" (and tests/test_facts_only.py rule 2). The model caps only the v3
    sub-objects; a new connector's title, organizer or location is stored
    whole, so one event can put megabytes (or a description) into every
    listing response."""
    long = "Read about us. " * 2000  # 30,000 characters of prose
    events = json.loads((FIX / "hackclub.json").read_text())
    [h] = HackClubConnector.parse([dict(events[1], name=long)])
    data = _mlh(lambda e: None)
    data["props"]["upcomingEvents"][0]["location"] = long
    m = next(iter(MLHConnector._parse(data)))
    assert len(h.title) <= 200, f"title of {len(h.title)} characters stored"
    assert len(m.location or "") <= 200, f"location of {len(m.location or '')} characters stored"


# --- 6. Import: checked less than `logr add` -------------------------------------------


@pytest.fixture
def store(tmp_path) -> Store:
    s = Store(tmp_path / "import.db")
    for u in ("github:1", "github:2"):
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, 't')",
                     (u, u, u))
    s.db.commit()
    return s


def _export_with(listing: dict | None = None, prefs: list[dict] | None = None) -> dict:
    return {"format": "logr-export", "version": 1, "tables": {"preferences": prefs or []},
            "hackathons": [listing] if listing else []}


def test_import_refuses_fields_logr_add_refuses(store):
    """userdata._validate_listings said a file's listings are "checked like
    ``logr add``", but only the ``ListingFields`` part was checked: the rest of
    the record was stored as the file said, e.g. a ``javascript:`` participants
    link (rendered as a link on the detail page), a fake "suggested by" credit
    and a 50,000-character round name. Now the file is refused."""
    h = Hackathon(source=Source.MANUAL, source_id="tok", title="Mine", url="https://mine.example.org/",
                  owner="u:x", registration_closes_at=SOON)
    rec = h.model_dump(mode="json", exclude={"fetched_at", "owner"}) | {
        "links": {"participants": "javascript:alert(document.cookie)"},
        "suggested_by": "root",
        "rounds": [{"name": "R" * 50_000, "starts_at": iso(SOON)}],
    }
    for extra in ("links", "suggested_by", "rounds"):
        with pytest.raises(userdata.BadExport, match=extra):
            userdata.import_user(store.db, _export_with(listing=rec | {
                k: v for k, v in h.model_dump(mode="json").items() if k in {"links", "suggested_by", "rounds"} - {extra}
            }), "github:2")
    assert store.owned(owner_key("github:2")) == []


@pytest.mark.parametrize("key,value", [
    ("skills", "x" * 100),  # one skill of 100 characters; the API allows 40 (limits.SKILL_CHARS)
    ("profile_age", "7"),  # the API allows 10..100
    ("discover_seen_at", "not a time"),
], ids=["skill-too-long", "age-out-of-range", "seen-at-not-a-time"])
def test_import_validates_profile_prefs(store, key, value):
    """userdata._check_pref: "A preference must be one Logr knows, with a value
    the CLI or dashboard would have accepted". The Phase 8 keys
    (``discovery.PREF_KEYS``) weren't passed through ``discovery.validate_pref``."""
    with pytest.raises(ValueError):
        discovery.validate_pref(key, value)  # what the API and CLI do
    with pytest.raises(userdata.BadExport):
        userdata.import_user(store.db, _export_with(prefs=[{"key": key, "value": value, "updated_at": "t"}]),
                             "github:2")


# --- 7. Export: the "not interested" list is missing -----------------------------------


def test_export_has_the_hidden_listings(store):
    """The privacy page says "You can download all your data"; the
    ``not_interested`` table (8.3, user data in ``migrations.USER_TABLES``) was
    not in the download."""
    pub = Hackathon(source=Source.DEVPOST, source_id="hidden-one", title="Hidden", url="https://devpost.com/h",
                    registration_closes_at=SOON)
    store.upsert_many([pub])
    discovery.NotInterested(store.db, "github:1").add(pub.uid)
    data = userdata.export_user(store.db, "github:1")
    assert pub.uid in json.dumps(data), "the hidden listing isn't in the user's export"


# --- sanity: the manual-listing privacy rules these tests rely on hold ------------------


def test_private_listing_is_404_for_others_and_absent_from_shared_answers(client):
    """Not a bug: recorded so a fix above can't quietly break the core rule."""
    r = client.post("/api/hackathons", json=fields(title="Bob's Secret"), headers=as_("bob"))
    assert r.status_code == 201
    uid = r.json()["uid"]
    for who in (None, "gina", "root"):
        assert client.get(f"/api/hackathons/{uid}", headers=as_(who)).status_code == 404
        assert "Bob's Secret" not in client.get("/api/hackathons", headers=as_(who)).text
        assert "Bob's Secret" not in client.get(
            "/api/calendar", params={"from": iso(NOW), "to": iso(NOW + timedelta(days=60)), "scope": "all"},
            headers=as_(who)).text
    for who in ("gina", "root"):
        assert client.post("/api/tracked", json={"uid": uid}, headers=as_(who)).status_code == 404
        assert client.post("/api/not-interested", json={"uid": uid}, headers=as_(who)).status_code == 404
        assert client.post("/api/suggestions", json={"uid": uid}, headers=as_(who)).status_code == 404
        assert client.put(f"/api/hackathons/{uid}", json=fields(), headers=as_(who)).status_code == 404
        assert client.delete(f"/api/hackathons/{uid}", headers=as_(who)).status_code == 404
    assert manual.count(Store(client.app.state.db_path).db, USERS["bob"].id) == 1

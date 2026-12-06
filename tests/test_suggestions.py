"""Phase 8.4: "Suggest for everyone".

A signed-in user suggests a hackathon (a new one, or one they added by hand);
it waits in an admin review queue; an admin edits, approves or rejects it.
Approved, it joins the public catalog as a ``community`` listing, credited to
the suggester's GitHub login if they asked ("Done when: a suggestion moves
through review into the catalog"). Suggestions are limited per user, and an admin can take a community
listing down again.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import logr.auth
import logr.suggestions
from logr import suggestions
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider, User
from logr.manual import ListingFields
from logr.models import Hackathon, Mode, Source, owner_key
from logr.store import Store

CSRF = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
SOON = NOW + timedelta(days=10)
USERS = {
    "alice": User(id="github:1", provider="github", login="alice", name="Alice"),
    "bob": User(id="github:2", provider="github", login="bob", name="Bob"),
    "root": User(id="github:42", provider="github", login="root", name="Root"),
}
ALICE, ROOT = USERS["alice"].id, USERS["root"].id


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def fields(**kw) -> dict:
    return {"title": "Community Jam", "url": "https://jam.example.org/", "mode": "online",
            "submission_deadline": iso(SOON), "starts_at": iso(SOON - timedelta(days=2))} | kw


INCEPTRIX = Hackathon(source=Source.DEVPOST, source_id="inceptrix", title="Inceptrix 3.0",
                      url="https://devpost.com/inceptrix", mode=Mode.ONLINE, starts_at=SOON,
                      submission_deadline=SOON + timedelta(days=2))


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "logr.db"
    s = Store(path)
    s.upsert_many([INCEPTRIX])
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
    cfg = AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh}, admins=frozenset({ROOT}))
    monkeypatch.setattr(logr.auth, "_resolve_user", lambda request: USERS.get(request.headers.get("X-Test-User", "")))
    return TestClient(create_app(db_path, auth=cfg))


def as_(who: str | None) -> dict[str, str]:
    return {**CSRF, "X-Test-User": who} if who else dict(CSRF)


def suggest(client: TestClient, who: str = "alice", credit: bool | None = None, **kw) -> dict:
    body: dict = {"listing": fields(**kw)}
    if credit is not None:
        body["credit"] = credit
    r = client.post("/api/suggestions", json=body, headers=as_(who))
    assert r.status_code == 201, r.text
    return r.json()


def listed(client: TestClient, who: str | None) -> dict[str, dict]:
    r = client.get("/api/hackathons", params={"include_closed": "true", "limit": 500}, headers=as_(who))
    return {i["uid"]: i for i in r.json()["items"]}


def queue(client: TestClient, status: str = "pending") -> list[dict]:
    r = client.get("/api/admin/suggestions", params={"status": status}, headers=as_("root"))
    assert r.status_code == 200, r.text
    return r.json()["suggestions"]


def approve(client: TestClient, sid: int) -> dict:
    r = client.post(f"/api/admin/suggestions/{sid}/approve", headers=as_("root"))
    assert r.status_code == 200, r.text
    return r.json()


# --- the whole way through ---------------------------------------------------------


def test_a_suggestion_moves_through_review_into_the_catalog(client, db_path):
    assert listed(client, None)  # the public listings cache is built before the approval
    s = suggest(client, credit=True)  # credit is off unless asked for
    assert (s["status"], s["uid"], s["credit"], s["listing"]["title"]) == ("pending", None, True, "Community Jam")
    for who in ("bob", None, "alice"):
        assert not any(i["title"] == "Community Jam" for i in listed(client, who).values())

    [q] = queue(client)
    assert (q["id"], q["user_id"], q["login"], q["status"], q["duplicates"]) == (s["id"], ALICE, "alice", "pending", [])
    version = Store(db_path).catalog_version()
    done = approve(client, s["id"])
    uid = f"community:{s['id']}"
    assert (done["status"], done["uid"], done["reviewed_by"]) == ("approved", uid, ROOT)
    assert Store(db_path).catalog_version() > version, "the public listings cache must notice"

    for who in ("bob", None):
        item = listed(client, who)[uid]
        assert (item["title"], item["source"], item["suggested_by"], item["owned"]) == (
            "Community Jam", "community", "alice", False)
    assert client.get(f"/api/hackathons/{uid}").json()["suggested_by"] == "alice"
    assert client.post("/api/tracked", json={"uid": uid}, headers=as_("bob")).status_code == 201

    [mine] = client.get("/api/suggestions", headers=as_("alice")).json()["suggestions"]
    assert (mine["status"], mine["uid"], mine["reason"]) == ("approved", uid, None) and mine["reviewed_at"]
    assert "reviewed_by" not in mine and "user_id" not in mine  # the admin's id is theirs, not yours
    assert queue(client) == [] and [q["id"] for q in queue(client, "approved")] == [s["id"]]


def test_suggesting_one_you_added_by_hand(client, db_path):
    r = client.post("/api/hackathons", json=fields(title="Garage Hack"), headers=as_("alice"))
    manual_uid = r.json()["uid"]
    assert client.post("/api/suggestions", json={"uid": manual_uid}, headers=as_("bob")).status_code == 404
    assert client.post("/api/suggestions", json={"uid": "devpost:inceptrix"}, headers=as_("alice")).status_code == 404
    s = client.post("/api/suggestions", json={"uid": manual_uid}, headers=as_("alice")).json()
    assert (s["listing"]["title"], s["listing"]["url"]) == ("Garage Hack", "https://jam.example.org/")
    uid = approve(client, s["id"])["uid"]

    bob = listed(client, "bob")
    assert bob[uid]["title"] == "Garage Hack" and manual_uid not in bob
    assert manual_uid.split(":")[1] not in client.get(f"/api/hackathons/{uid}", headers=as_("bob")).text
    assert Store(db_path).get(manual_uid).owner == owner_key(ALICE)  # still private, still hers
    assert listed(client, "alice")[manual_uid]["owned"] is True


@pytest.mark.parametrize("body", [{}, {"uid": "manual:x", "listing": fields()}, {"listing": fields(url="http://x.org")},
                                  {"listing": fields(), "owner": "u:github:2"}])
def test_a_suggestion_names_one_listing(client, db_path, body):
    assert client.post("/api/suggestions", json=body, headers=as_("alice")).status_code == 422
    assert suggestions.mine(Store(db_path).db, ALICE) == []


def test_rejected_with_a_reason_the_suggester_sees(client):
    s = suggest(client)
    path = f"/api/admin/suggestions/{s['id']}/reject"
    assert client.post(path, json={"reason": "  "}, headers=as_("root")).status_code == 422
    assert client.post(path, json={"reason": "x" * 501}, headers=as_("root")).status_code == 422
    r = client.post(path, json={"reason": "It's a webinar, not a hackathon"}, headers=as_("root"))
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    [mine] = client.get("/api/suggestions", headers=as_("alice")).json()["suggestions"]
    assert (mine["status"], mine["reason"], mine["uid"]) == ("rejected", "It's a webinar, not a hackathon", None)
    assert client.post(f"/api/admin/suggestions/{s['id']}/approve", headers=as_("root")).status_code == 409
    assert client.post(path, json={"reason": "again"}, headers=as_("root")).status_code == 409
    assert not any(i["title"] == "Community Jam" for i in listed(client, None).values())
    assert client.post("/api/admin/suggestions/999/approve", headers=as_("root")).status_code == 404


def test_an_admin_corrects_a_suggestion_before_approving_it(client):
    s = suggest(client, title="Comunity Jam")
    path = f"/api/admin/suggestions/{s['id']}"
    assert client.put(path, json=fields(url="http://jam.example.org/"), headers=as_("root")).status_code == 422
    r = client.put(path, json=fields(title="Community Jam", prize="$1,000"), headers=as_("root"))
    assert r.status_code == 200 and (r.json()["listing"]["title"], r.json()["status"]) == ("Community Jam", "pending")
    uid = approve(client, s["id"])["uid"]
    assert (listed(client, "bob")[uid]["title"], listed(client, "bob")[uid]["prize"]) == ("Community Jam", "$1,000")
    assert client.put(path, json=fields(title="Too late"), headers=as_("root")).status_code == 409
    assert client.put("/api/admin/suggestions/999", json=fields(), headers=as_("root")).status_code == 404


def test_the_admin_is_warned_about_listings_already_public(client):
    same_link = suggest(client, title="Something else", url="https://www.devpost.com/inceptrix/")
    same_event = suggest(client, title="Inceptrix 3.0 Hackathon", url="https://inceptrix.example.org/",
                         starts_at=iso(SOON + timedelta(hours=3)), submission_deadline=None)
    next_year = suggest(client, title="Inceptrix 3.0", url="https://inceptrix.example.org/next",
                        starts_at=iso(SOON + timedelta(days=365)), submission_deadline=None)
    other = suggest(client, title="Unrelated Jam", url="https://unrelated.example.org/")
    # one of Bob's own listings has Unrelated Jam's link: private, so no warning names it
    client.post("/api/hackathons", json=fields(title="Bob's copy", url="https://unrelated.example.org/"),
                headers=as_("bob"))
    warned = {q["id"]: [(d["uid"], d["why"]) for d in q["duplicates"]] for q in queue(client)}
    assert warned == {same_link["id"]: [("devpost:inceptrix", "same link")],
                      same_event["id"]: [("devpost:inceptrix", "same title and dates")],
                      next_year["id"]: [], other["id"]: []}
    uid = approve(client, other["id"])["uid"]
    again = suggest(client, "bob", title="Unrelated Jam again", url="https://unrelated.example.org")
    assert {q["id"]: [d["uid"] for d in q["duplicates"]] for q in queue(client)}[again["id"]] == [uid]


def test_suggestions_are_limited_per_user(client, monkeypatch):
    monkeypatch.setattr(logr.suggestions, "SUGGESTIONS_PENDING_MAX", 2)
    monkeypatch.setattr(logr.suggestions, "SUGGESTIONS_DAY_MAX", 3)
    first, _ = suggest(client), suggest(client, title="Two")
    r = client.post("/api/suggestions", json={"listing": fields(title="Three")}, headers=as_("alice"))
    assert (r.status_code, r.json()["detail"]) == (400, "at most 2 suggestions waiting for review")
    client.post(f"/api/admin/suggestions/{first['id']}/reject", json={"reason": "dup"}, headers=as_("root"))
    third = suggest(client, title="Three")
    client.post(f"/api/admin/suggestions/{third['id']}/reject", json={"reason": "dup"}, headers=as_("root"))
    r = client.post("/api/suggestions", json={"listing": fields(title="Four")}, headers=as_("alice"))
    assert (r.status_code, r.json()["detail"]) == (400, "at most 3 suggestions a day")
    suggest(client, "bob")  # per user


def test_the_daily_cap_is_a_rolling_day(db_path, monkeypatch):
    monkeypatch.setattr(logr.suggestions, "SUGGESTIONS_DAY_MAX", 1)
    db = Store(db_path).db
    listing = ListingFields.model_validate(fields())
    suggestions.suggest(db, ALICE, listing, now=NOW)
    with pytest.raises(ValueError, match="a day"):
        suggestions.suggest(db, ALICE, listing, now=NOW + timedelta(hours=23))
    suggestions.suggest(db, ALICE, listing, now=NOW + timedelta(hours=25))


def test_only_admins_review(client):
    s = suggest(client)
    for who, code in (("bob", 403), ("alice", 403), (None, 401)):
        assert client.get("/api/admin/suggestions", headers=as_(who)).status_code == code
        assert client.post(f"/api/admin/suggestions/{s['id']}/approve", headers=as_(who)).status_code == code
        assert client.put(f"/api/admin/suggestions/{s['id']}", json=fields(title="mine"),
                          headers=as_(who)).status_code == code
    [q] = queue(client)
    assert (q["status"], q["listing"]["title"]) == ("pending", "Community Jam")


def test_you_see_only_your_own_suggestions(client):
    suggest(client)
    assert client.get("/api/suggestions", headers=as_("bob")).json() == {"suggestions": []}
    assert client.get("/api/suggestions", headers=as_(None)).status_code == 401


def test_you_can_choose_not_to_be_credited(client):
    s = suggest(client, credit=False)
    assert queue(client)[0]["login"] == "alice"  # the admin still sees who suggested it
    uid = approve(client, s["id"])["uid"]
    assert listed(client, None)[uid]["suggested_by"] is None
    assert "alice" not in client.get(f"/api/hackathons/{uid}").text


def test_a_rejection_always_says_why(db_path):
    # the CLI or a script calling the domain layer gets the same rule as the API
    store = Store(db_path)
    s = suggestions.suggest(store.db, ALICE, ListingFields.model_validate(fields()))
    with pytest.raises(ValueError, match="give a reason"):
        suggestions.reject(store.db, s.id, ROOT, " \n ")
    assert suggestions.get(store.db, s.id).status == "pending"


def test_approving_is_all_or_nothing(db_path, monkeypatch):
    store = Store(db_path)
    s = suggestions.suggest(store.db, ALICE, ListingFields.model_validate(fields()))

    def broken(items):
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "upsert_many", broken)
    with pytest.raises(RuntimeError):
        suggestions.approve(store, s.id, ROOT)
    monkeypatch.undo()
    assert suggestions.get(store.db, s.id).status == "pending" and store.get(f"community:{s.id}") is None
    approved = suggestions.approve(store, s.id, ROOT)
    assert approved.status == "approved" and store.get(approved.uid).title == "Community Jam"
    with pytest.raises(suggestions.NotPending):
        suggestions.approve(store, s.id, ROOT)


def test_an_admin_takes_a_community_listing_down(client, db_path):
    uid = approve(client, suggest(client)["id"])["uid"]
    client.post("/api/tracked", json={"uid": uid}, headers=as_("bob"))
    mine = client.post("/api/hackathons", json=fields(title="Alice's own"), headers=as_("alice")).json()["uid"]
    path = f"/api/admin/hackathons/{uid}/take-down"
    assert client.post(path, json={"reason": "Spam"}, headers=as_("bob")).status_code == 403
    version = Store(db_path).catalog_version()
    assert client.post(path, json={"reason": "Spam"}, headers=as_("root")).status_code == 204
    assert Store(db_path).catalog_version() > version
    assert uid not in listed(client, None) and client.get(f"/api/hackathons/{uid}").status_code == 404
    [s] = client.get("/api/suggestions", headers=as_("alice")).json()["suggestions"]
    assert (s["status"], s["reason"]) == ("rejected", "Taken down: Spam")
    assert [t["uid"] for t in client.get("/api/tracked", headers=as_("bob")).json()] == [uid]  # Bob's own data stays
    # only community listings: not a synced one, and never someone's private one
    for other in ("devpost:inceptrix", mine):
        assert client.post(f"/api/admin/hackathons/{other}/take-down", json={}, headers=as_("root")).status_code == 404
        assert Store(db_path).get(other) is not None

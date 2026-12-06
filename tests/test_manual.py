"""Phase 8.4: hackathons added by hand (``source=manual``).

Private to whoever added one: only its owner ever sees, tracks, edits or
deletes it (checked here through the API with two signed-in users), and it
reaches the owner's Discover list, detail page, tracked list, calendar feed and
reminders like any other hackathon. Added through ``logr add``, the API and the
dashboard, all validated by ``logr.manual.ListingFields``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import logr.auth
import logr.manual
from logr import cli, notify
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider, User
from logr.models import Hackathon, Mode, Source, owner_key
from logr.notify import NotifierConfig
from logr.scopes import Scope
from logr.store import Store
from logr.tracking import Status, Tracker

CSRF = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
SOON = NOW + timedelta(days=10)
USERS = {
    "alice": User(id="github:1", provider="github", login="alice", name="Alice"),
    "bob": User(id="github:2", provider="github", login="bob", name="Bob"),
}
ALICE, BOB = USERS["alice"].id, USERS["bob"].id


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def fields(**kw) -> dict:
    return {"title": "Garage Hack", "url": "https://garage.example.org/hack", "mode": "offline",
            "location": "Pune", "prize": "₹50,000", "registration_closes_at": iso(SOON),
            "starts_at": iso(SOON + timedelta(days=2)), "ends_at": iso(SOON + timedelta(days=3))} | kw


def public_twin() -> Hackathon:
    """The same event, listed publicly on Devfolio."""
    return Hackathon(source=Source.DEVFOLIO, source_id="garage", title="Garage Hack", url="https://devfolio.co/garage",
                     mode=Mode.OFFLINE, registration_closes_at=SOON, starts_at=SOON + timedelta(days=2))


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "logr.db"
    s = Store(path)
    s.upsert_many([public_twin()])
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
    cfg = AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh}, admins=frozenset())
    monkeypatch.setattr(logr.auth, "_resolve_user", lambda request: USERS.get(request.headers.get("X-Test-User", "")))
    return TestClient(create_app(db_path, auth=cfg))


def as_(who: str) -> dict[str, str]:
    return {**CSRF, "X-Test-User": who}


def add(client: TestClient, who: str = "alice", **kw) -> dict:
    r = client.post("/api/hackathons", json=fields(**kw), headers=as_(who))
    assert r.status_code == 201, r.text
    return r.json()


def uids(client: TestClient, who: str | None, **params) -> list[str]:
    r = client.get("/api/hackathons", params=params, headers=as_(who) if who else None)
    assert r.status_code == 200, r.text
    return [i["uid"] for i in r.json()["items"]]


# --- adding one, and who sees it ------------------------------------------------


def test_a_hackathon_added_by_hand_is_listed_for_its_owner_only(client, db_path):
    made = add(client)
    uid = made["uid"]
    assert (made["source"], made["owned"], made["title"], made["location"]) == ("manual", True, "Garage Hack", "Pune")
    sid = uid.split(":", 1)[1]
    assert uid.startswith("manual:") and len(sid) >= 16  # random, so it can't be guessed
    assert "github" not in uid and "alice" not in uid  # nothing ties the uid to its owner
    assert Store(db_path).get(uid).owner == owner_key(ALICE)

    mine = client.get("/api/hackathons", headers=as_("alice")).json()["items"]
    assert [(i["uid"], i["owned"]) for i in mine if i["source"] == "manual"] == [(uid, True)]
    assert uid not in uids(client, "bob") and uid not in uids(client, None)
    assert uid not in uids(client, "bob", q="Garage", include_closed="true", source="manual")
    assert uids(client, "bob", source="manual") == []


def test_only_the_owner_sees_tracks_edits_or_deletes_it(client, db_path):
    uid = add(client)["uid"]
    before = Store(db_path).get(uid).model_dump(exclude={"fetched_at"})
    assert client.get(f"/api/hackathons/{uid}", headers=as_("bob")).status_code == 404
    assert client.get(f"/api/hackathons/{uid}").status_code == 404
    assert client.post("/api/tracked", json={"uid": uid}, headers=as_("bob")).status_code == 404
    r = client.put(f"/api/hackathons/{uid}", json=fields(title="Bob was here"), headers=as_("bob"))
    assert r.status_code == 404
    assert client.delete(f"/api/hackathons/{uid}", headers=as_("bob")).status_code == 404
    assert client.put(f"/api/hackathons/{uid}", json=fields(title="x"), headers=CSRF).status_code == 401
    assert client.post("/api/hackathons", json=fields(), headers=CSRF).status_code == 401
    assert Store(db_path).get(uid).model_dump(exclude={"fetched_at"}) == before
    assert Tracker(Store(db_path).db, Scope.user(BOB)).all() == []

    detail = client.get(f"/api/hackathons/{uid}", headers=as_("alice")).json()
    assert detail["owned"] is True and detail["title"] == "Garage Hack"
    assert client.post("/api/tracked", json={"uid": uid}, headers=as_("alice")).status_code == 201


def test_it_is_never_merged_with_its_public_twin(client):
    uid = add(client)["uid"]
    items = {i["uid"]: i for i in client.get("/api/hackathons", headers=as_("alice")).json()["items"]}
    assert set(items) == {uid, "devfolio:garage"}
    assert items[uid]["also_listed"] == [] and items[uid]["sources"] == ["manual"]
    assert items["devfolio:garage"]["sources"] == ["devfolio"] and items["devfolio:garage"]["owned"] is False
    assert client.get(f"/api/hackathons/{uid}", headers=as_("alice")).json()["also_listed"] == []


def test_discover_filters_apply_to_your_own_listings(client):
    uid = add(client)["uid"]
    assert uids(client, "alice", source="manual") == [uid]
    assert uid in uids(client, "alice", q="garage")
    assert uid not in uids(client, "alice", mode="online")
    assert uid not in uids(client, "alice", source="devfolio")


def test_editing_and_deleting_your_own(client, db_path):
    uid = add(client)["uid"]
    client.post("/api/tracked", json={"uid": uid}, headers=as_("alice"))
    later = SOON + timedelta(days=1)
    r = client.put(f"/api/hackathons/{uid}", json=fields(title="Garage Hack II", registration_closes_at=iso(later)),
                   headers=as_("alice"))
    assert r.status_code == 200 and r.json()["title"] == "Garage Hack II" and r.json()["owned"] is True
    detail = client.get(f"/api/hackathons/{uid}", headers=as_("alice")).json()
    assert detail["registration_closes_at"] == iso(later)
    assert [c["field"] for c in detail["date_changes"]] == ["registration_closes_at"]
    tracked = client.get("/api/tracked", headers=as_("alice")).json()
    assert [t["hackathon"]["title"] for t in tracked] == ["Garage Hack II"]

    assert client.delete(f"/api/hackathons/{uid}", headers=as_("alice")).status_code == 204
    assert client.get(f"/api/hackathons/{uid}", headers=as_("alice")).status_code == 404
    assert client.get("/api/tracked", headers=as_("alice")).json() == []
    s = Store(db_path)
    left = {t: s.db.execute(f"SELECT COUNT(*) FROM {t} WHERE uid=?", (uid,)).fetchone()[0]
            for t in ("hackathons", "date_changes", "tracked", "tracked_status_history")}
    assert left == dict.fromkeys(left, 0)
    assert client.delete(f"/api/hackathons/{uid}", headers=as_("alice")).status_code == 404


def test_public_listings_cant_be_edited_or_deleted_through_these_routes(client, db_path):
    assert client.put("/api/hackathons/devfolio:garage", json=fields(), headers=as_("alice")).status_code == 404
    assert client.delete("/api/hackathons/devfolio:garage", headers=as_("alice")).status_code == 404
    assert Store(db_path).get("devfolio:garage").model_dump(exclude={"fetched_at"}) == public_twin().model_dump(
        exclude={"fetched_at"})


@pytest.mark.parametrize("bad", [
    {"url": "http://garage.example.org/hack"},  # https only
    {"url": "javascript:alert(1)"},
    {"url": "https://user:pw@garage.example.org/"},
    {"url": "https://localhost/hack"},
    {"url": "https://garage.example.org/" + "x" * 500},
    {"url": "https://garage.example.org/a b"},
    {"title": "   "},
    {"title": "x" * 201},
    {"location": "x" * 201},
    {"themes": [f"t{i}" for i in range(11)]},
    {"themes": ["x" * 51]},
    {"registration_closes_at": "2026-12-20T10:00:00"},  # no timezone
    {"starts_at": iso(SOON + timedelta(days=3)), "ends_at": iso(SOON + timedelta(days=2))},
    {"team_size_min": 4, "team_size_max": 2},
    {"team_size_max": 0},
    {"mode": "underwater"},
    {"owner": "u:github:2"},  # not a field anyone may set
    {"source": "devpost"},
])
def test_what_a_person_types_is_checked_like_any_listing(client, db_path, bad):
    r = client.post("/api/hackathons", json=fields(**bad), headers=as_("alice"))
    assert r.status_code == 422, r.text
    assert Store(db_path).owned(owner_key(ALICE)) == []


def test_text_is_tidied(client):
    made = add(client, title="  Garage\n\nHack  ", location="", prize="  ", themes=[" AI ", "ai", "", "Web3"])
    assert (made["title"], made["location"], made["prize"]) == ("Garage Hack", None, None)
    assert made["themes"] == ["AI", "Web3"]


def test_at_most_manual_max_per_user(client, monkeypatch):
    monkeypatch.setattr(logr.manual, "MANUAL_MAX", 2)
    add(client)
    add(client, title="Two")
    r = client.post("/api/hackathons", json=fields(title="Three"), headers=as_("alice"))
    assert (r.status_code, r.json()["detail"]) == (400, "at most 2 hackathons added by hand")
    add(client, "bob", title="Bob's own")  # per user


# --- reminders and the calendar feed ("Done when: a hackathon added by hand gets reminders")


class Recorder:
    """A channel_factory whose one channel records what it was sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, notify.Message]] = []

    def factory(self, prefs, config):
        rec = self

        class _Ch:
            name = "discord"

            def send(self, msg):
                rec.sent.append((prefs.get("notify_discord_webhook", ""), msg))

        return [_Ch()] if prefs.get("notify_discord_webhook") else []


def test_a_hackathon_added_by_hand_gets_reminders(client, db_path):
    closes = NOW + timedelta(hours=20)
    uid = add(client, registration_closes_at=iso(closes), starts_at=None, ends_at=None)["uid"]
    assert client.post("/api/tracked", json={"uid": uid}, headers=as_("alice")).status_code == 201
    hook = "https://discord.com/api/webhooks/123456/" + "a" * 40
    r = client.put("/api/prefs/notify_discord_webhook", json={"value": hook}, headers=as_("alice"))
    assert r.status_code == 200
    s = Store(db_path)
    msgs = notify.collect(s, ALICE, NOW, since=None)
    assert [m.subject for m in msgs] == ["⏰ Garage Hack — registration closes in 20 hours"]
    assert msgs[0].uid == uid and "https://garage.example.org/hack" in msgs[0].text
    assert notify.collect(s, BOB, NOW, since=None) == []
    rec = Recorder()
    rep = notify.run_pass(s, NOW, NotifierConfig(), channel_factory=rec.factory)
    assert rep.sent == 1 and [(d, m.subject) for d, m in rec.sent] == [(hook, msgs[0].subject)]


def test_it_is_in_the_owners_calendar_feed_only(client):
    uid = add(client)["uid"]
    client.post("/api/tracked", json={"uid": uid}, headers=as_("alice"))
    client.post("/api/tracked", json={"uid": "devfolio:garage"}, headers=as_("bob"))
    feeds = {who: client.get("/api/feed", headers=as_(who)).json()["url"].split("token=")[1]
             for who in ("alice", "bob")}
    alice = client.get("/api/calendar.ics", params={"token": feeds["alice"]}).text
    bob = client.get("/api/calendar.ics", params={"token": feeds["bob"]}).text
    assert "SUMMARY:⏰ Garage Hack — registration closes" in alice and "garage.example.org" in alice
    assert "garage.example.org" not in bob and "devfolio.co/garage" in bob
    span = {"from": iso(NOW), "to": iso(NOW + timedelta(days=30))}
    events = client.get("/api/calendar", params=span, headers=as_("alice")).json()["events"]
    assert {e["uid"] for e in events} == {uid}
    everything = client.get("/api/calendar", params=span | {"scope": "all"}, headers=as_("alice")).json()["events"]
    assert uid in {e["uid"] for e in everything}
    others = client.get("/api/calendar", params=span | {"scope": "all"}, headers=as_("bob")).json()["events"]
    assert uid not in {e["uid"] for e in others}


def test_editing_its_dates_alerts_nobody_but_the_owner(tmp_path):
    # Bob has a tracked row naming Alice's listing (an old import, say): moving
    # its dates must not tell him anything about it.
    s = Store(tmp_path / "a.db")
    first = NOW - timedelta(hours=2)
    h = Hackathon(source=Source.MANUAL, source_id="secret-token-123456", title="Alice's private hack",
                  url="https://private.example.org/", registration_closes_at=SOON, owner=owner_key(ALICE))
    s.upsert_many([h])
    for user in (ALICE, BOB):
        Tracker(s.db, Scope.user(user)).track(h.uid, Status.INTERESTED)
        s.db.execute("UPDATE tracked SET added_at=? WHERE scope_id=?", (iso(first), Scope.user(user).key))
    s.db.commit()
    s.upsert_many([h.model_copy(update={"registration_closes_at": SOON + timedelta(days=2)})])
    # The move is stamped with the real clock when upsert_many runs, which on a slow machine is long
    # after NOW was taken (at import): look from just after the real clock, not from NOW.
    later = datetime.now(UTC) + timedelta(minutes=1)
    alice = notify.collect(s, ALICE, later, since=first)
    assert [m.kind for m in alice] == ["moved"] and "Alice's private hack" in alice[0].subject
    bob = notify.collect(s, BOB, later, since=first)
    assert bob == [], [m.text for m in bob]


# --- the CLI ----------------------------------------------------------------------


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    monkeypatch.delenv("LOGR_TZ", raising=False)
    path = tmp_path / "cli.db"
    s = Store(path)
    s.upsert_many([public_twin(), Hackathon(source=Source.MANUAL, source_id="someone-elses-token-0001",
                                            title="Someone else's", url="https://else.example.org/",
                                            registration_closes_at=SOON, owner=owner_key("github:2"))])
    s.close()
    return path


def run(db, *argv) -> int:
    return cli.main(["--db", str(db), "--tz", "UTC", *argv])


def test_logr_add_edit_and_remove(cli_db, capsys):
    assert run(cli_db, "add", "Garage Hack", "https://garage.example.org/hack", "--closes", "2030-01-20",
               "--starts", "2030-01-22 09:30", "--mode", "offline", "--location", "Pune", "--prize", "₹50,000",
               "--theme", "AI", "--theme", "Health") == 0
    out = capsys.readouterr().out
    [uid] = [h.uid for h in Store(cli_db).owned(owner_key("local"))]
    assert uid in out and "Added Garage Hack" in out
    h = Store(cli_db).get(uid)
    assert h.registration_closes_at == datetime(2030, 1, 20, 23, 59, tzinfo=UTC)
    assert h.starts_at == datetime(2030, 1, 22, 9, 30, tzinfo=UTC)
    assert (h.mode, h.location, h.themes) == (Mode.OFFLINE, "Pune", ["AI", "Health"])

    assert run(cli_db, "list", "--all", "-v") == 0
    listed = capsys.readouterr().out
    assert "Garage Hack" in listed and uid in listed and "Someone else's" not in listed
    assert run(cli_db, "show", uid) == 0 and "Pune" in capsys.readouterr().out

    assert run(cli_db, "edit", uid, "--title", "Garage Hack II", "--location", "none") == 0
    h2 = Store(cli_db).get(uid)
    assert (h2.title, h2.location, h2.registration_closes_at) == ("Garage Hack II", None, h.registration_closes_at)
    assert run(cli_db, "remove", uid) == 0 and "Removed Garage Hack II" in capsys.readouterr().out
    assert Store(cli_db).get(uid) is None


def test_logr_add_refuses_what_the_api_refuses(cli_db, capsys):
    assert run(cli_db, "add", "Garage Hack", "http://garage.example.org/") == 2
    assert "https" in capsys.readouterr().err
    assert run(cli_db, "add", "Garage Hack", "https://garage.example.org/", "--closes", "soon") == 2
    assert Store(cli_db).owned(owner_key("local")) == []


def test_the_cli_never_shows_or_changes_someone_elses(cli_db, capsys):
    other = "manual:someone-elses-token-0001"
    assert run(cli_db, "show", other) == 1
    assert run(cli_db, "track", other) == 1
    assert run(cli_db, "edit", other, "--title", "mine now") == 1
    assert run(cli_db, "remove", other) == 1
    err = capsys.readouterr()
    assert "Someone else's" not in err.out + err.err
    assert Store(cli_db).get(other).title == "Someone else's"
    assert Tracker(Store(cli_db).db, Scope.user("local")).all() == []

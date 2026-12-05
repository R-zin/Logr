"""Phase 8.2-8.3 through the API and the CLI: the new filters, sorts and
eligibility badges, "new since last visit", "not interested" with undo, and
the detail page's field changes and participants link.

Per-user data (profile, hidden listings, last visit) is applied on top of the
shared listings cache and never stored in it: the tests interleave users and
check the cache isn't rebuilt by any of it.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from logr import accounts, cli, limits
from logr import store as store_mod
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider
from logr.models import Eligibility, Hackathon, Kind, Level, Links, Mode, Money, Place, Source, owner_key
from logr.scopes import Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Tracker

H = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
A, B = "github:1", "github:2"


def d(days: float) -> datetime:
    return NOW + timedelta(days=days)


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def hk(sid: str, title: str, source: Source = Source.DEVFOLIO, **kw) -> Hackathon:
    return Hackathon(source=source, source_id=sid, title=title, url=f"https://{source.value}.example/{sid}", **kw)


QUIZ, IDEA, PRO, INVITE, PLAIN = ("unstop:quiz", "unstop:idea", "devpost:pro", "devpost:invite", "devfolio:plain")


def seed() -> list[Hackathon]:
    return [
        hk("idea", "Saffron Ideathon", Source.UNSTOP, kind=Kind.IDEATHON, entry_fee=Money(amount=0, currency="INR"),
           place=Place(city="Pune", country_code="IN"), event_tz="Asia/Kolkata",
           eligibility=Eligibility(students_only=True, levels=[Level.UNDERGRAD], min_age=18, max_age=25),
           participants=900, starts_at=d(12), registration_closes_at=d(4)),
        hk("quiz", "Cobalt Quiz", Source.UNSTOP, kind=Kind.QUIZ, entry_fee=Money(amount=199, currency="INR"),
           participants=50, starts_at=d(3), registration_closes_at=d(2)),
        hk("pro", "Granite Pro Jam", Source.DEVPOST, mode=Mode.ONLINE, participants=300, starts_at=d(-2),
           eligibility=Eligibility(levels=[Level.PROFESSIONAL], countries=["US"]), registration_closes_at=d(6)),
        hk("invite", "Velvet Invite Summit", Source.DEVPOST, eligibility=Eligibility(invite_only=True),
           registration_closes_at=d(8)),
        hk("plain", "Plain Maple Buildfest", Source.DEVFOLIO, registration_closes_at=d(9),
           links=Links(participants="https://devfolio.example/plain/participants")),
    ]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "d.db"
    s = Store(path)
    s.upsert_many(seed())
    s.close()
    return path


@pytest.fixture
def client(db):
    return TestClient(create_app(db, auth=AuthConfig(mode="local")))


def titles(r) -> list[str]:
    assert r.status_code == 200, r.text
    return [i["title"] for i in r.json()["items"]]


# --- filters -----------------------------------------------------------------------------


def test_the_new_filters_through_the_api(client):
    assert titles(client.get("/api/hackathons")) == [
        "Cobalt Quiz", "Saffron Ideathon", "Granite Pro Jam", "Plain Maple Buildfest"]  # invite-only left out
    r = client.get("/api/hackathons?free=true")
    assert titles(r) == ["Saffron Ideathon"] and r.json()["filter"] == {"free": True}
    assert titles(client.get("/api/hackathons?kind=ideathon&kind=quiz")) == ["Cobalt Quiz", "Saffron Ideathon"]
    r = client.get("/api/hackathons?country=in")
    assert titles(r) == ["Saffron Ideathon"] and r.json()["filter"] == {"country": "IN"}
    assert titles(client.get("/api/hackathons?country=US")) == ["Granite Pro Jam"]  # open to US people only
    assert titles(client.get("/api/hackathons?open_to=student")) == [
        "Cobalt Quiz", "Saffron Ideathon", "Plain Maple Buildfest"]
    assert titles(client.get("/api/hackathons?open_to=professional")) == [
        "Cobalt Quiz", "Granite Pro Jam", "Plain Maple Buildfest"]
    assert titles(client.get("/api/hackathons?free=true&open_to=student")) == ["Saffron Ideathon"]
    r = client.get("/api/hackathons?include_invite_only=true")
    assert "Velvet Invite Summit" in titles(r)
    invite = next(i for i in r.json()["items"] if i["uid"] == INVITE)
    assert invite["eligibility_warnings"] == ["Invite only"]


@pytest.mark.parametrize("query,status", [
    ("country=Narnia", 400), ("open_to=everyone", 422), ("kind=hackathons", 422), ("sort=random", 422),
    ("new_since=yesterday", 400),
])
def test_bad_filter_values_are_refused(client, query, status):
    assert client.get(f"/api/hackathons?{query}").status_code == status


def test_a_saved_search_keeps_the_new_filters(client):
    body = {"filter": {"free": True, "open_to": "student", "kinds": ["ideathon"], "country": "in"}}
    r = client.put("/api/searches/free-for-students", headers=H, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["description"] == "ideathon · country IN · open to students · free to enter"
    assert titles(client.get("/api/hackathons?saved=free-for-students")) == ["Saffron Ideathon"]
    assert client.put("/api/searches/bad", headers=H, json={"filter": {"country": "Narnia"}}).status_code == 400


def test_invite_only_still_shows_by_uid_and_in_its_trackers_list(client):
    assert client.get(f"/api/hackathons/{INVITE}").status_code == 200
    assert client.post("/api/tracked", headers=H, json={"uid": INVITE}).status_code == 201
    assert [t["uid"] for t in client.get("/api/tracked").json()] == [INVITE]
    assert INVITE not in [i["uid"] for i in client.get("/api/hackathons").json()["items"]]


# --- the profile and "may not be eligible" ----------------------------------------------------


def warnings(c, uid: str) -> list[str]:
    items = c.get("/api/hackathons?include_invite_only=true&limit=500").json()["items"]
    return next(i["eligibility_warnings"] for i in items if i["uid"] == uid)


def test_eligibility_warnings_follow_the_users_profile(client):
    assert warnings(client, IDEA) == []  # no profile: nothing to compare
    for key, value in [("profile_student", "no"), ("profile_age", "30"), ("profile_country", "in")]:
        r = client.put(f"/api/prefs/{key}", headers=H, json={"value": value})
        assert r.status_code == 200, r.text
    assert client.get("/api/prefs").json()["profile_country"]["value"] == "IN"
    assert warnings(client, IDEA) == ["For students", "Ages 18–25"]
    assert warnings(client, PRO) == ["Open to US only"]
    assert warnings(client, QUIZ) == []
    # still listed: a badge, never a reason to hide
    assert IDEA in [i["uid"] for i in client.get("/api/hackathons").json()["items"]]
    assert client.get(f"/api/hackathons/{IDEA}").json()["eligibility_warnings"] == ["For students", "Ages 18–25"]
    client.post("/api/tracked", headers=H, json={"uid": IDEA})
    assert client.get("/api/tracked").json()[0]["hackathon"]["eligibility_warnings"] == ["For students",
                                                                                          "Ages 18–25"]


@pytest.mark.parametrize("key,value", [("profile_student", "sometimes"), ("profile_age", "7"),
                                       ("profile_country", "Narnia"), ("skills", "x" * 41),
                                       ("discover_seen_at", "last week")])
def test_bad_profile_values_are_refused_by_the_api(client, key, value):
    r = client.put(f"/api/prefs/{key}", headers=H, json={"value": value})
    assert r.status_code == 400 and r.json()["detail"]
    assert client.get("/api/prefs").json()[key]["value"] is None


# --- sorting -----------------------------------------------------------------------------------


def test_the_new_sorts(client, db, monkeypatch):
    assert titles(client.get("/api/hackathons?sort=participants")) == [
        "Saffron Ideathon", "Granite Pro Jam", "Cobalt Quiz", "Plain Maple Buildfest"]
    assert titles(client.get("/api/hackathons?sort=starts")) == [
        "Cobalt Quiz", "Saffron Ideathon", "Granite Pro Jam", "Plain Maple Buildfest"]  # under way, then unknown
    s = Store(db)
    monkeypatch.setattr(store_mod, "utcnow", lambda: NOW + timedelta(hours=2))
    s.upsert_many([hk("fresh", "Fresh Lantern Jam", registration_closes_at=d(20))])
    s.close()
    assert titles(client.get("/api/hackathons?sort=newest"))[0] == "Fresh Lantern Jam"
    assert titles(client.get("/api/hackathons?sort=prize"))  # still there


# --- new since last visit ---------------------------------------------------------------------


def test_new_since_the_last_look_at_discover(client, db, monkeypatch):
    body = client.get("/api/hackathons").json()
    assert body["new_since"] is None and body["new_count"] == 0 and not any(i["new"] for i in body["items"])
    assert client.get("/api/prefs").json()["discover_seen_at"]["value"] is None, "reading the list marks nothing"
    seen = client.post("/api/discover/seen", headers=H).json()
    assert seen["previous"] is None and seen["seen_at"]
    s = Store(db)
    monkeypatch.setattr(store_mod, "utcnow", lambda: datetime.now(UTC) + timedelta(hours=1))
    s.upsert_many([hk("fresh", "Fresh Lantern Jam", registration_closes_at=d(20))])
    s.close()
    body = client.get("/api/hackathons").json()
    assert body["new_since"] == seen["seen_at"] and body["new_count"] == 1
    assert [i["title"] for i in body["items"] if i["new"]] == ["Fresh Lantern Jam"]
    assert titles(client.get("/api/hackathons?new_only=true")) == ["Fresh Lantern Jam"]
    # the dashboard keeps one visit's marker while it is open
    earlier = client.get(f"/api/hackathons?new_since={iso(NOW - timedelta(days=1))}").json()
    assert earlier["new_count"] == 5 and all(i["new"] for i in earlier["items"])
    monkeypatch.setattr("logr.api.deps.utcnow", lambda: datetime.now(UTC) + timedelta(hours=2))
    again = client.post("/api/discover/seen", headers=H).json()  # a later visit
    assert again["previous"] == seen["seen_at"]
    assert client.get("/api/hackathons").json()["new_count"] == 0


# --- not interested ---------------------------------------------------------------------------


def test_not_interested_and_undo(client, db):
    v = Store(db).catalog_version()
    r = client.post("/api/not-interested", headers=H, json={"uid": QUIZ})
    assert r.status_code == 201 and r.json()["uid"] == QUIZ and r.json()["at"].endswith("Z")
    assert client.post("/api/not-interested", headers=H, json={"uid": QUIZ}).status_code == 200
    body = client.get("/api/hackathons").json()
    assert QUIZ not in [i["uid"] for i in body["items"]] and body["total"] == 3
    shown = client.get("/api/hackathons?include_hidden=true").json()["items"]
    assert [i["hidden"] for i in shown if i["uid"] == QUIZ] == [True]
    assert not any(i["hidden"] for i in shown if i["uid"] != QUIZ)
    listed = client.get("/api/not-interested").json()["items"]
    assert [(i["uid"], i["hackathon"]["title"]) for i in listed] == [(QUIZ, "Cobalt Quiz")]
    assert Store(db).catalog_version() == v, "hiding is per user: the shared cache stays valid"
    assert client.delete(f"/api/not-interested/{QUIZ}", headers=H).status_code == 204
    assert client.delete(f"/api/not-interested/{QUIZ}", headers=H).status_code == 404
    assert QUIZ in [i["uid"] for i in client.get("/api/hackathons").json()["items"]]
    assert client.post("/api/not-interested", headers=H, json={"uid": "devfolio:nope"}).status_code == 404


def test_hidden_listings_leave_the_all_calendar_too(client):
    window = {"from": iso(d(-1)), "to": iso(d(30)), "scope": "all"}
    before = {e["uid"] for e in client.get("/api/calendar", params=window).json()["events"]}
    assert QUIZ in before
    client.post("/api/not-interested", headers=H, json={"uid": QUIZ})
    after = {e["uid"] for e in client.get("/api/calendar", params=window).json()["events"]}
    assert after == before - {QUIZ}


def test_someone_elses_hand_added_listing_cannot_be_hidden(db, client):
    s = Store(db)
    s.upsert_many([Hackathon(source=Source.MANUAL, source_id="theirs", title="Their Private Jam",
                             url="https://example.org/theirs", owner=owner_key("github:99"),
                             registration_closes_at=d(5))])
    s.close()
    r = client.post("/api/not-interested", headers=H, json={"uid": "manual:theirs"})
    assert r.status_code == 404, "its existence isn't revealed"


def test_the_tracked_list_keeps_its_budget_when_it_needs_the_profile(users, db, sql_log):
    _, c = users
    c[A].put("/api/prefs/profile_student", headers=H, json={"value": "no"})
    for uid in (IDEA, QUIZ, PRO):  # IDEA and PRO state who may take part: the profile is read
        assert c[A].post("/api/tracked", headers=H, json={"uid": uid}).status_code == 201
    assert c[A].get("/api/tracked").status_code == 200  # warm
    sql_log.clear()
    r = c[A].get("/api/tracked")
    assert {t["uid"]: t["hackathon"]["eligibility_warnings"] for t in r.json()}[IDEA] == ["For students"]
    assert sum("FROM preferences" in q for q in sql_log) == 1
    assert len(sql_log) <= 10, "\n".join(sql_log)  # docs/PLAN.md §6


def test_hiding_is_limited_per_user(client, monkeypatch):
    monkeypatch.setattr(limits, "NOT_INTERESTED_MAX", 1)
    assert client.post("/api/not-interested", headers=H, json={"uid": QUIZ}).status_code == 201
    r = client.post("/api/not-interested", headers=H, json={"uid": IDEA})
    assert r.status_code == 400 and "at most 1" in r.json()["detail"]


def test_hiding_one_copy_hides_its_merged_twin(tmp_path):
    path = tmp_path / "t.db"
    s = Store(path)
    s.upsert_many([hk("twin", "Quasar Robotics Open", Source.DEVFOLIO, registration_closes_at=d(5), starts_at=d(10)),
                   hk("evt-twin", "Quasar Robotics Open", Source.LUMA, registration_closes_at=d(10), starts_at=d(10),
                      approx_fields=["registration_closes_at"])])
    s.close()
    c = TestClient(create_app(path, auth=AuthConfig(mode="local")))
    [item] = c.get("/api/hackathons").json()["items"]
    assert item["uid"] == "devfolio:twin" and item["sources"] == ["devfolio", "luma"]
    assert c.post("/api/not-interested", headers=H, json={"uid": "luma:evt-twin"}).status_code == 201
    assert c.get("/api/hackathons").json()["items"] == []


# --- per user, never cached ---------------------------------------------------------------------


def _oauth() -> AuthConfig:
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    return AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh})


@pytest.fixture
def users(db):
    s = Store(db)
    tokens = {}
    for uid in (A, B):
        with s.db:
            s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                         (uid, "github", uid, uid, "2026-01-01T00:00:00Z"))
        tokens[uid] = accounts.start_session(s.db, uid)
    s.close()
    app = create_app(db, auth=_oauth())
    clients = {u: TestClient(app, cookies={"logr_session": t}) for u, t in tokens.items()}
    clients[None] = TestClient(app)
    return app, clients


def test_profiles_hidden_listings_and_visits_never_cross_users(users):
    app, c = users
    assert c[A].put("/api/prefs/profile_student", headers=H, json={"value": "no"}).status_code == 200
    assert c[A].post("/api/not-interested", headers=H, json={"uid": QUIZ}).status_code == 201
    assert c[A].post("/api/discover/seen", headers=H).status_code == 200
    for who in (A, B, None):  # warm the cache for every caller
        c[who].get("/api/hackathons")
    builds = app.state.listings.builds
    for _ in range(2):  # interleaved, so anything shared between them would show
        a, b, anon = (c[w].get("/api/hackathons").json() for w in (A, B, None))
        assert QUIZ not in [i["uid"] for i in a["items"]]
        assert QUIZ in [i["uid"] for i in b["items"]] and QUIZ in [i["uid"] for i in anon["items"]]
        assert next(i for i in a["items"] if i["uid"] == IDEA)["eligibility_warnings"] == ["For students"]
        assert next(i for i in b["items"] if i["uid"] == IDEA)["eligibility_warnings"] == []
        assert a["new_since"] is not None and b["new_since"] is None and anon["new_since"] is None
    assert c[B].get("/api/not-interested").json()["items"] == []
    assert c[B].delete(f"/api/not-interested/{QUIZ}", headers=H).status_code == 404, "A's, not B's"
    assert app.state.listings.builds == builds, "per-user data must not rebuild the shared cache"
    for method, path, body in [("POST", "/api/not-interested", {"uid": QUIZ}), ("GET", "/api/not-interested", None),
                               ("DELETE", f"/api/not-interested/{QUIZ}", None),
                               ("POST", "/api/discover/seen", None)]:
        assert c[None].request(method, path, headers=H, json=body).status_code == 401, path


@pytest.fixture
def sql_log(monkeypatch):
    log: list[str] = []
    real = sqlite3.connect

    def connect(*a, **kw):
        conn = real(*a, **kw)
        conn.set_trace_callback(log.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return log


def test_per_user_extras_cost_two_small_queries_and_no_listing_reads(users, sql_log):
    _, c = users
    c[A].put("/api/prefs/profile_student", headers=H, json={"value": "no"})
    c[A].post("/api/not-interested", headers=H, json={"uid": QUIZ})
    c[A].post("/api/discover/seen", headers=H)
    url = "/api/hackathons?free=true&open_to=student&sort=newest&include_invite_only=true"
    assert c[A].get(url).status_code == 200  # the cache is warm from here on
    sql_log.clear()
    assert c[A].get(url).status_code == 200
    # no listing reads but one: the listings this user added by hand (8.4), by the owner index
    assert [q for q in sql_log if "FROM hackathons" in q] == [
        "SELECT data, first_seen_at FROM hackathons WHERE owner = 'u:github:1' ORDER BY first_seen_at DESC, uid"]
    assert sum("FROM preferences" in q for q in sql_log) == 1, "prefs read once: default search, profile, visit"
    assert sum("FROM not_interested" in q for q in sql_log) == 1
    # as many as before Phase 8: the extras (8.3) and your own listings (8.4) cost what 8.3 saved
    assert len(sql_log) <= 9, "\n".join(sql_log)


# --- the detail page: field changes and the participants link -------------------------------------


def test_detail_lists_field_changes_and_the_participants_link(client, db, monkeypatch):
    s = Store(db)
    monkeypatch.setattr(store_mod, "utcnow", lambda: NOW + timedelta(hours=1))
    quiz = next(h for h in seed() if h.uid == QUIZ)
    s.upsert_many([quiz.model_copy(update={"mode": Mode.OFFLINE, "team_size_max": 3})])
    s.upsert_many([quiz.model_copy(update={"mode": Mode.ONLINE, "team_size_max": 3})])
    s.close()
    changes = client.get(f"/api/hackathons/{QUIZ}").json()["date_changes"]
    assert [(c["field"], c["old_value"], c["new_value"]) for c in changes] == [("mode", "offline", "online")]
    plain = client.get(f"/api/hackathons/{PLAIN}").json()
    assert plain["links"]["participants"] == "https://devfolio.example/plain/participants"
    assert client.get(f"/api/hackathons/{IDEA}").json()["event_tz"] == "Asia/Kolkata"


# --- the CLI ------------------------------------------------------------------------------------


def run(db, *args: str, capsys) -> tuple[int, str, str]:
    code = cli.main(["--db", str(db), "--tz", "UTC", *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def listed(db, *args: str, capsys) -> list[str]:
    code, out, err = run(db, "list", "-f", "json", *args, capsys=capsys)
    assert code == 0, err
    return [i["title"] for i in json.loads(out)]


def test_cli_filters_and_sorts(db, capsys):
    assert listed(db, "--free", "--open-to", "student", capsys=capsys) == ["Saffron Ideathon"]
    assert listed(db, "--kind", "quiz", "--kind", "ideathon", capsys=capsys) == ["Cobalt Quiz", "Saffron Ideathon"]
    assert listed(db, "--country", "us", capsys=capsys) == ["Granite Pro Jam"]
    assert "Velvet Invite Summit" in listed(db, "--include-invite-only", capsys=capsys)
    assert "Velvet Invite Summit" not in listed(db, capsys=capsys)
    assert listed(db, "--sort", "participants", capsys=capsys)[:2] == ["Saffron Ideathon", "Granite Pro Jam"]
    code, _, err = run(db, "list", "--country", "Narnia", capsys=capsys)
    assert code == 2 and "two-letter" in err
    assert run(db, "search", "save", "cheap", "--free", "--kind", "ideathon", capsys=capsys)[0] == 0
    _, out, _ = run(db, "search", "ls", capsys=capsys)
    assert "cheap  ideathon · free to enter" in out
    assert listed(db, "--saved", "cheap", capsys=capsys) == ["Saffron Ideathon"]


def test_cli_profile_and_warnings(db, capsys):
    assert run(db, "prefs", "set", "profile_student", "no", capsys=capsys)[0] == 0
    code, _, err = run(db, "prefs", "set", "profile_age", "7", capsys=capsys)
    assert code == 2 and "profile_age" in err
    code, out, _ = run(db, "list", "-f", "json", capsys=capsys)
    assert {i["title"]: i["eligibility_warnings"] for i in json.loads(out)}["Saffron Ideathon"] == ["For students"]
    _, out, _ = run(db, "list", capsys=capsys)
    assert "! Saffron Ideathon" in out and "'!' = may not be eligible" in out
    _, out, _ = run(db, "show", IDEA, capsys=capsys)
    assert "May not be eligible  For students" in out
    assert "Kind                 ideathon" in out and "Entry fee            Free" in out
    assert "Organizer's zone     Asia/Kolkata" in out
    _, out, _ = run(db, "show", PLAIN, capsys=capsys)
    assert "Participants page    https://devfolio.example/plain/participants" in out


def test_cli_not_interested_and_undo(db, capsys):
    code, out, _ = run(db, "not-interested", QUIZ, capsys=capsys)
    assert code == 0 and "Hidden" in out
    assert "Cobalt Quiz" not in listed(db, capsys=capsys)
    assert "Cobalt Quiz" in listed(db, "--include-hidden", capsys=capsys)
    _, out, _ = run(db, "not-interested", capsys=capsys)
    assert QUIZ in out and "Cobalt Quiz" in out
    assert run(db, "not-interested", "--undo", QUIZ, capsys=capsys)[0] == 0
    assert "Cobalt Quiz" in listed(db, capsys=capsys)
    code, _, err = run(db, "not-interested", "--undo", QUIZ, capsys=capsys)
    assert code == 1 and "not hidden" in err
    assert run(db, "not-interested", "devfolio:nope", capsys=capsys)[0] == 1


def test_cli_new_since_last_visit(db, capsys, monkeypatch):
    _, out, _ = run(db, "list", "--mark-seen", capsys=capsys)
    assert "Marked as seen" in out
    assert Preferences(sqlite3.connect(db)).get("discover_seen_at") is not None
    s = Store(db)
    monkeypatch.setattr(store_mod, "utcnow", lambda: datetime.now(UTC) + timedelta(hours=1))
    s.upsert_many([hk("fresh", "Fresh Lantern Jam", registration_closes_at=d(20))])
    s.close()
    assert listed(db, "--new", capsys=capsys) == ["Fresh Lantern Jam"]
    _, out, _ = run(db, "list", capsys=capsys)
    assert "• Fresh Lantern Jam" in out and "'•' = new since you last looked" in out
    code, out, _ = run(db, "list", "-f", "json", capsys=capsys)
    assert [i["title"] for i in json.loads(out) if i["new"]] == ["Fresh Lantern Jam"]


def test_cli_tracked_invite_only_still_in_mine(db, capsys):
    Tracker(sqlite3.connect(db), Scope.user("local")).track(INVITE)
    _, out, _ = run(db, "mine", capsys=capsys)
    assert "Velvet Invite Summit" in out

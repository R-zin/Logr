"""Phase 7.7, performance with many users: the listings cache, ETags and the
statement budget for the tracked list (docs/PERFORMANCE.md)."""

from __future__ import annotations

import importlib.util
import os
import random
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from logr import accounts, migrations
from logr.api import create_app
from logr.api.deps import View
from logr.auth import AuthConfig, OAuthProvider, User
from logr.cli import select
from logr.dedupe import group
from logr.models import Hackathon, Mode, Source
from logr.scopes import Scope
from logr.searches import Filter, Preferences, SavedSearches, prize_usd
from logr.store import Store
from logr.tracking import Status, Tracker

ROOT = Path(__file__).resolve().parents[1]
H = {"X-Requested-With": "logr"}
A, B = "github:1", "github:2"


def _make_db():
    """scripts/load/make_db.py: the load test's synthetic catalog, reused here."""
    spec = importlib.util.spec_from_file_location("make_db", ROOT / "scripts" / "load" / "make_db.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


make_db = _make_db()


def oauth() -> AuthConfig:
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    return AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh})


def add_user(path: Path, user_id: str) -> str:
    """A signed-up user with a live session; returns the session cookie value."""
    s = Store(path)
    with s.db:
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                     (user_id, "github", user_id, user_id, "2026-01-01T00:00:00Z"))
    token = accounts.start_session(s.db, user_id)
    s.close()
    return token


def hack(source_id: str, title: str, days: float = 5, source: Source = Source.DEVPOST, **kw) -> Hackathon:
    return Hackathon(source=source, source_id=source_id, title=title, url=f"https://{source_id}.example",
                     submission_deadline=datetime.now(UTC) + timedelta(days=days), **kw)


@pytest.fixture
def catalog(tmp_path):
    """A realistic catalog (make_db: five sources, cross-source twins, closed and
    delisted listings) and two signed-in users who track some of it. Returns
    the path, the app, a client per user (None: signed out) and the uids of
    open listings that have no twin (the first three are tracked)."""
    path = tmp_path / "c.db"
    rng = random.Random(3)
    items, twins = make_db.make_listings(rng, datetime.now(UTC), 240)
    assert twins >= 10
    s = Store(path)
    s.upsert_many(items)
    gone = {h.uid for h in items[::25]}
    for src in make_db.SOURCES:
        s.mark_seen(src, {h.uid for h in items if h.source is src and h.uid not in gone}, delist_after=1)
    s.close()
    tokens = {u: add_user(path, u) for u in (A, B)}
    s = Store(path)
    # open listings without a twin, so each shows under its own uid
    solo = [lst.primary.uid for lst in group(s.all()) if not lst.others and lst.primary.is_open()]
    Tracker(s.db, Scope.user(A)).track(solo[0], Status.INTERESTED)
    Tracker(s.db, Scope.user(A)).track(solo[1], Status.REGISTERED)
    Tracker(s.db, Scope.user(B)).track(solo[1], Status.WON)
    Tracker(s.db, Scope.user(B)).track(solo[2], Status.SUBMITTED)
    # A's dashboard opens on a saved search (default_search)
    SavedSearches(s.db, A).save("mine", Filter(modes=[Mode.ONLINE], within_days=40))
    Preferences(s.db, A).set("default_search", "mine")
    s.close()
    app = create_app(path, auth=oauth())
    clients = {u: TestClient(app, cookies={"logr_session": t}) for u, t in tokens.items()}
    clients[None] = TestClient(app)
    return path, app, clients, solo


@pytest.fixture
def sql_log(monkeypatch):
    """Every statement run on every SQLite connection opened from now on."""
    log: list[str] = []
    real = sqlite3.connect

    def connect(*a, **kw):
        conn = real(*a, **kw)
        conn.set_trace_callback(log.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return log


# --- the catalog version ------------------------------------------------------------


def test_catalog_version_moves_with_every_listing_change_and_only_then(tmp_path):
    path = tmp_path / "v.db"
    s = Store(path)
    one, two = hack("one", "One Hack"), hack("two", "Two Hack")
    v = s.catalog_version()
    s.upsert_many([one, two])
    assert s.catalog_version() != v, "new listings"
    v = s.catalog_version()
    s.upsert_many([one, two])  # a sync that finds nothing new: last_seen_at only
    s.mark_seen(Source.DEVPOST, {one.uid, two.uid})
    s.save_enrichment(one.uid, {"prize": "$1"})  # reaches listings only through the next upsert
    assert s.catalog_version() == v, "bookkeeping must not throw the cache away"
    s.upsert_many([one.model_copy(update={"title": "One Hack, renamed"})])
    assert s.catalog_version() != v, "a changed record"
    v = s.catalog_version()
    s.mark_seen(Source.DEVPOST, {one.uid}, delist_after=1)
    assert s.catalog_version() != v, "delisted"
    v = s.catalog_version()
    s.mark_seen(Source.DEVPOST, {one.uid, two.uid})
    assert s.catalog_version() != v, "listed again"
    v = s.catalog_version()
    raw = sqlite3.connect(path)  # any writer at all, not just Store
    with raw:
        raw.execute("DELETE FROM hackathons WHERE uid = ?", (two.uid,))
    raw.close()
    assert s.catalog_version() != v, "deleted (retention)"
    assert migrations.version(s.db) == migrations.latest()


# --- the cache ------------------------------------------------------------------------


def test_repeat_requests_read_one_version_row_not_every_listing(catalog, sql_log):
    _, _, clients, _ = catalog
    for c in clients.values():
        assert c.get("/api/hackathons").status_code == 200
        assert c.get("/api/hackathons?mode=online&include_closed=true").status_code == 200
    sql_log.clear()
    for c in clients.values():
        assert c.get("/api/hackathons").status_code == 200
        assert c.get("/api/hackathons?q=ai&sort=prize&include_closed=true").status_code == 200
    listing_reads = [q for q in sql_log if "FROM hackathons" in q]
    # Phase 8.4: a signed-in request also reads that user's own listings added by
    # hand (never cached: they're private), by the owner index; nothing else.
    own = [q for q in listing_reads if q.startswith("SELECT data, first_seen_at FROM hackathons WHERE owner = 'u:")]
    assert listing_reads == own and len(own) == 2 * sum(1 for u in clients if u is not None), listing_reads
    path, *_ = catalog
    plan = " ".join(r[3] for r in Store(path).db.execute("EXPLAIN QUERY PLAN " + own[0].replace("'u:", "'x:")))
    assert "USING INDEX ix_h_owner" in plan, plan
    assert sum("catalog_version" in q for q in sql_log) == 6  # one tiny read per request


def test_requests_arriving_together_build_once(catalog):
    from logr.catalog import ListingsCache, key

    path, *_ = catalog
    cache = ListingsCache()
    stores = [Store(path) for _ in range(8)]
    version = stores[0].catalog_version()
    gate = threading.Barrier(len(stores))
    got = []

    def request(s: Store) -> None:
        gate.wait()
        got.append(cache.get(s, key(None, False), version))

    threads = [threading.Thread(target=request, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert cache.builds == 1 and len(got) == 8 and all(g is got[0] for g in got)


_WRITE_IN_ANOTHER_PROCESS = """
import sys
from datetime import UTC, datetime, timedelta
from logr.models import Hackathon, Source
from logr.store import Store
s = Store(sys.argv[1])
s.upsert_many([Hackathon(source=Source.DEVFOLIO, source_id="fresh", title="Zyx Fresh Hackathon",
                         url="https://fresh.example",
                         registration_closes_at=datetime.now(UTC) + timedelta(days=3))])
s.close()
"""


def test_a_sync_in_another_process_shows_at_once(catalog):
    # Production: `logr daemon` syncs in its own process while `logr serve` answers.
    path, _, clients, _ = catalog
    c = clients[A]
    assert c.get("/api/hackathons?q=zyx").json()["total"] == 0  # cached now
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    subprocess.run([sys.executable, "-c", _WRITE_IN_ANOTHER_PROCESS, str(path)], check=True, env=env)
    body = c.get("/api/hackathons?q=zyx").json()
    assert body["total"] == 1 and body["items"][0]["uid"] == "devfolio:fresh"
    assert clients[None].get("/api/hackathons/devfolio:fresh").status_code == 200


@pytest.mark.parametrize("change", ["rename", "delist", "delete", "move date"])
def test_a_write_on_another_connection_invalidates_the_cache(catalog, change):
    path, _, clients, solo = catalog
    c = clients[B]
    url = "/api/hackathons?limit=500"
    target = solo[5]
    assert target in {i["uid"] for i in c.get(url).json()["items"]}  # cached now
    other = Store(path)  # the scheduler's connection, say
    h = other.get(target)
    assert h is not None
    later = datetime.now(UTC) + timedelta(days=400)
    if change == "rename":
        other.upsert_many([h.model_copy(update={"title": "Renamed Elsewhere"})])
    elif change == "delist":
        rest = {x.uid for x in other.all(include_delisted=True) if x.source is h.source and x.uid != target}
        other.mark_seen(h.source, rest, delist_after=1)
    elif change == "delete":
        with other.db:
            other.db.execute("DELETE FROM hackathons WHERE uid = ?", (target,))
    else:
        other.upsert_many([h.model_copy(update={"registration_closes_at": later, "submission_deadline": later,
                                                "rounds": [], "approx_fields": []})])
    other.close()
    after = {i["uid"]: i for i in c.get(url).json()["items"]}
    if change == "rename":
        assert after[target]["title"] == "Renamed Elsewhere"
    elif change in ("delist", "delete"):
        assert target not in after
    else:
        assert after[target]["next_deadline"]["at"] == later.isoformat().replace("+00:00", "Z")


def test_users_never_see_each_others_tracked_flags(catalog):
    _, _, clients, solo = catalog
    a, b, anon = clients[A], clients[B], clients[None]

    def flags(c) -> dict[str, str]:
        items = c.get("/api/hackathons?limit=500&no_prefs=true").json()["items"]
        return {i["uid"]: i["tracked_status"] for i in items if i["tracked_status"]}

    for _ in range(2):  # interleaved, so anything shared between them would show
        assert flags(a) == {solo[0]: "interested", solo[1]: "registered"}
        assert flags(b) == {solo[1]: "won", solo[2]: "submitted"}
        assert flags(anon) == {}
    # A's default saved search applies to A only
    assert a.get("/api/hackathons").json()["saved"] == "mine"
    assert b.get("/api/hackathons").json()["saved"] is None
    # nor through ETags: B presenting A's tag for the same URL gets B's own page
    tag = a.get("/api/hackathons?no_prefs=true&limit=500").headers["etag"]
    r = b.get("/api/hackathons?no_prefs=true&limit=500", headers={"If-None-Match": tag})
    assert r.status_code == 200 and r.headers["etag"] != tag
    assert {i["uid"]: i["tracked_status"] for i in r.json()["items"]}.get(solo[0]) is None


def _listing_ref(store: Store, user_id: str | None, now: datetime, f: Filter, merge: bool, sort: str,
                 offset: int, limit: int) -> tuple[list[dict], int]:
    """The listings as the code before the cache built them, per request:
    every stored record parsed and merged, then filtered and sorted; tracked
    flags straight from the user's tracker."""
    rows = select(store.all(f.sources, include_delisted=f.include_closed), now=now, merge=merge, filter=f)
    if sort == "prize":
        rows.sort(key=lambda lst: (prize_usd(lst.primary.prize) is None, -(prize_usd(lst.primary.prize) or 0.0)))
    tracked = {t.uid: t.status.value for t in Tracker(store.db, Scope.user(user_id)).all()} if user_id else {}
    shape = View(store, None, now=now)
    out = []
    for lst in rows[offset: offset + limit]:
        item = shape.listing_out(lst.primary, lst.others).model_dump(mode="json")
        item["tracked_status"] = next((tracked[h.uid] for h in lst.all if h.uid in tracked), None)
        out.append(item)
    return out, len(rows)


MATRIX = [
    "", "mode=online", "mode=offline&region=bengaluru", "within=7", "within=30&mode=online", "q=ai", "q=bengaluru",
    "theme=AI", "theme=Fintech&theme=Health", "source=devfolio", "source=unstop&source=devpost",
    "source=devpost&source=unstop", "source=luma&include_closed=true", "sort=prize", "sort=prize&mode=hybrid",
    "min_prize=1000", "team_size=4", "include_closed=true", "merge=false", "merge=false&include_closed=true",
    "offset=25&limit=25", "limit=500", "limit=500&include_closed=true", "no_prefs=true", "saved=mine",
    "saved=mine&mode=offline",
]


@pytest.mark.parametrize("who", [None, A, B])
def test_cached_listings_equal_the_uncached_path(catalog, who):
    path, _, clients, _ = catalog
    c = clients[who]
    ref = Store(path)
    for q in MATRIX:
        if "saved=" in q and who != A:
            continue
        r = c.get(f"/api/hackathons?{q}")
        assert r.status_code == 200, (q, r.text)
        body = r.json()
        params = dict(p.split("=") for p in q.split("&") if p)
        now = datetime.fromisoformat(body["now"].replace("Z", "+00:00"))
        items, total = _listing_ref(ref, who, now, Filter.from_dict(body["filter"]), params.get("merge") != "false",
                                    params.get("sort", "deadline"), int(params.get("offset", 0)),
                                    int(params.get("limit", 50)))
        assert body["total"] == total, q
        assert body["items"] == items, q
    ref.close()


def _user(user_id: str) -> User:
    return User(id=user_id, provider="github", login=user_id, name=user_id)


def test_cached_tracked_list_and_detail_equal_the_uncached_path(catalog, monkeypatch):
    path, _, clients, solo = catalog
    frozen = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr("logr.api.deps.utcnow", lambda: frozen)
    ref = Store(path)
    delisted = next(h.uid for h in ref.all(include_delisted=True) if ref.meta(h.uid).delisted_at)  # type: ignore[union-attr]
    far = datetime.max.replace(tzinfo=UTC)
    for who in (A, B):
        Tracker(ref.db, Scope.user(who)).track(delisted)
        old = View(ref, _user(who), now=frozen)  # no cache: loads and merges for this request alone
        expected = sorted(old.tracked_list(), key=lambda o: (o.next_action is None,
                                                              o.next_action.at if o.next_action else far))
        assert clients[who].get("/api/tracked").json() == [o.model_dump(mode="json") for o in expected]
        for uid in [*solo[:3], delisted]:
            detail = clients[who].get(f"/api/hackathons/{uid}").json()
            h = ref.get(uid)
            assert h is not None
            want = old.listing_out(h, old.others_of(h))
            assert detail["also_listed"] == [a.model_dump(mode="json") for a in want.also_listed]
            assert detail["tracked_status"] == want.tracked_status
    ref.close()


def test_requests_during_writes_never_go_back_in_time(catalog):
    path, app, _, _ = catalog
    errors: list[str] = []
    done = threading.Event()

    def reader() -> None:
        c = TestClient(app)
        seen = -1
        while not done.is_set():
            r = c.get("/api/hackathons?q=qwv&limit=500")
            if r.status_code != 200:
                errors.append(r.text)
                return
            n = r.json()["total"]
            if n < seen:
                errors.append(f"saw {seen} listings, then {n}")
            seen = n

    readers = [threading.Thread(target=reader) for _ in range(4)]
    for t in readers:
        t.start()
    w = Store(path)
    for i in range(15):
        w.upsert_many([hack(f"qwv{i}", f"Qwv Number{i} Sprint")])
    w.close()
    done.set()
    for t in readers:
        t.join()
    assert errors == []
    assert TestClient(app).get("/api/hackathons?q=qwv&limit=500").json()["total"] == 15


# --- ETags ------------------------------------------------------------------------------


def test_listings_etag_200_then_304_then_changed_then_200(catalog):
    path, _, clients, solo = catalog
    c = clients[A]
    url = "/api/hackathons?no_prefs=true&limit=500"
    first = c.get(url)
    tag = first.headers["etag"]
    assert first.status_code == 200 and tag.startswith('W/"')
    assert first.headers["cache-control"] == "private, no-cache"
    assert "cookie" in first.headers["vary"].lower()

    same = c.get(url, headers={"If-None-Match": tag})
    assert same.status_code == 304 and same.content == b""
    assert same.headers["etag"] == tag and same.headers["cache-control"] == "private, no-cache"
    assert c.get(url, headers={"If-None-Match": f'"other", {tag}'}).status_code == 304
    assert c.get(url, headers={"If-None-Match": '"other"'}).status_code == 200

    target = solo[4]
    s = Store(path)  # a sync, elsewhere
    h = s.get(target)
    assert h is not None
    s.upsert_many([h.model_copy(update={"title": "Changed By Sync"})])
    s.close()
    changed = c.get(url, headers={"If-None-Match": tag})
    assert changed.status_code == 200 and changed.headers["etag"] != tag
    assert {i["uid"]: i["title"] for i in changed.json()["items"]}[target] == "Changed By Sync"

    # your own change (tracking it) changes your page too
    tag = changed.headers["etag"]
    assert c.post("/api/tracked", json={"uid": target}, headers=H).status_code == 201
    mine = c.get(url, headers={"If-None-Match": tag})
    assert mine.status_code == 200
    assert {i["uid"]: i["tracked_status"] for i in mine.json()["items"]}[target] == "interested"


def test_signed_out_listings_are_shared_but_still_revalidated(catalog):
    _, _, clients, _ = catalog
    r = clients[None].get("/api/hackathons")
    assert r.headers["cache-control"] == "no-cache" and "cookie" in r.headers["vary"].lower()
    assert clients[None].get("/api/hackathons", headers={"If-None-Match": r.headers["etag"]}).status_code == 304


def test_etag_on_detail_and_tracked_list(catalog):
    _, _, clients, solo = catalog
    c = clients[A]
    for url in (f"/api/hackathons/{solo[0]}", "/api/tracked"):
        r = c.get(url)
        assert r.status_code == 200 and r.headers["cache-control"] == "private, no-cache"
        assert c.get(url, headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    tag = c.get("/api/tracked").headers["etag"]
    assert c.post(f"/api/tracked/{solo[0]}/notes", json={"text": "hi"}, headers=H).status_code == 200
    after = c.get("/api/tracked", headers={"If-None-Match": tag})
    assert after.status_code == 200
    assert "hi" in {o["uid"]: o["notes"] for o in after.json()}[solo[0]]


# --- the tracked list's statement budget (docs/PLAN.md §6) ----------------------------------


def test_tracked_list_with_50_tracked_runs_at_most_10_statements(catalog, sql_log):
    path, _, clients, solo = catalog
    s = Store(path)
    tr = Tracker(s.db, Scope.user(B))
    added = []
    for h in s.all(include_delisted=True):
        if len(tr.all()) == 48:
            break
        if tr.get(h.uid) is None:
            tr.track(h.uid)
            tr.add_member(h.uid, "Asha")
            tr.add_todo(h.uid, "deck", datetime.now(UTC) + timedelta(days=2))
            tr.set_status(h.uid, Status.REGISTERED)
            tr.append_note(h.uid, "kickoff\nat noon")  # notes are rows since Phase 9: still no query per item
            added.append(h.uid)
    # imported from another server: tracked, but their listings aren't here
    for gone in ("devpost:imported-1", "luma:imported-2"):
        with s.db:
            s.db.execute("INSERT INTO tracked (scope_id, uid, status, added_at, updated_at) VALUES (?,?,?,?,?)",
                         (Scope.user(B).key, gone, "interested", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    assert len(tr.all()) == 50
    s.close()
    c = clients[B]
    assert c.get("/api/tracked").status_code == 200  # the listings cache is warm from here on
    sql_log.clear()
    r = c.get("/api/tracked")
    assert r.status_code == 200 and len(r.json()) == 50
    one = {o["uid"]: o for o in r.json()}[added[0]]
    assert one["team"] == ["Asha"] and one["checklist"][0]["text"] == "deck" and len(one["history"]) == 2
    assert one["notes"].endswith(" UTC] kickoff\nat noon")
    assert {o["uid"]: o for o in r.json()}["devpost:imported-1"]["hackathon"] is None
    assert len(sql_log) <= 10, "\n".join(sql_log)


def test_calendar_feed_polls_use_the_cache(catalog, sql_log, monkeypatch):
    # Calendar apps poll the feed for every subscriber; each poll used to merge
    # the whole catalog to find the best record of each tracked hackathon.
    from logr import ics

    path, _, clients, _ = catalog
    frozen = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr("logr.api.feeds.utcnow", lambda: frozen)
    token = clients[A].get("/api/feed").json()["url"].split("token=")[1]
    poll = clients[None]
    assert poll.get(f"/api/calendar.ics?token={token}").status_code == 200
    sql_log.clear()
    body = poll.get(f"/api/calendar.ics?token={token}").text
    assert [q for q in sql_log if "FROM hackathons" in q] == []

    def events(text: str) -> list[str]:
        return [ln for ln in text.splitlines() if not ln.startswith("DTSTAMP")]

    ref = Store(path)
    assert "BEGIN:VEVENT" in body
    assert events(body) == events(ics.build_calendar(ics.tracked_events(ref, A, frozen)))
    ref.close()


def test_the_cache_keeps_sets_apart_by_enabled_sources(tmp_path, monkeypatch):
    # LOGR_SOURCES is read when each Store opens; a cached set built with one
    # setting is never handed out under another.
    from logr.catalog import ListingsCache
    from logr.models import Hackathon, Source
    db = tmp_path / "c.db"
    s = Store(db)
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id="1", title="Alpha", url="https://a.example"),
                   Hackathon(source=Source.UNSTOP, source_id="2", title="Beta", url="https://b.example")])
    s.close()
    cache = ListingsCache()
    every = Store(db)
    assert {h.title for h in cache.get(every, (None, False), every.catalog_version()).records} == {"Alpha", "Beta"}
    monkeypatch.setenv("LOGR_SOURCES", "unstop")
    some = Store(db)
    assert {h.title for h in cache.get(some, (None, False), some.catalog_version()).records} == {"Beta"}

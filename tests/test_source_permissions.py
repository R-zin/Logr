"""LOGR_SOURCES: the operator turns a source off (its owner asked, or permission
is still pending) and Logr stops syncing it and stops showing its listings at
once. A user's own tracked hackathons stay visible to that user."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from logr import cli, notify, retention
from logr.api import create_app
from logr.auth import AuthConfig
from logr.http import Http
from logr.models import Hackathon, Mode, Source
from logr.scopes import Scope
from logr.sources import CONNECTORS, DEFAULT_OFF
from logr.store import Store, enabled_sources
from logr.sync import sync
from logr.tracking import Tracker

H = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)


def d(days: float) -> datetime:
    return NOW + timedelta(days=days)


def seed() -> list[Hackathon]:
    return [
        # the same hackathon on Devfolio (exact dates, so it is the merged primary) and Luma
        Hackathon(source=Source.DEVFOLIO, source_id="alpha", title="Alpha Quantum AI Hackathon",
                  url="https://devfolio.co/alpha", mode=Mode.ONLINE, prize="$5,000",
                  registration_closes_at=d(5), starts_at=d(10), ends_at=d(12)),
        Hackathon(source=Source.LUMA, source_id="evt-alpha", title="Alpha Quantum AI Hackathon",
                  url="https://lu.ma/alpha", mode=Mode.OFFLINE, location="Bengaluru",
                  registration_closes_at=d(10), starts_at=d(10), approx_fields=["registration_closes_at"]),
        # only on Devfolio
        Hackathon(source=Source.DEVFOLIO, source_id="solo", title="Solo Devfolio Sprint",
                  url="https://devfolio.co/solo", mode=Mode.ONLINE, registration_closes_at=d(3)),
        Hackathon(source=Source.UNSTOP, source_id="1794479", title="Beta Builders Challenge",
                  url="https://unstop.com/beta", mode=Mode.OFFLINE, registration_closes_at=d(2)),
    ]


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.delenv("LOGR_SOURCES", raising=False)
    path = tmp_path / "t.db"
    s = Store(path)
    s.upsert_many(seed())
    s.close()
    return path


def client_for(db, monkeypatch, sources: str | None) -> TestClient:
    if sources is None:
        monkeypatch.delenv("LOGR_SOURCES", raising=False)
    else:
        monkeypatch.setenv("LOGR_SOURCES", sources)
    return TestClient(create_app(db, auth=AuthConfig(mode="local")))


# --- parsing LOGR_SOURCES ----------------------------------------------------------


def test_default_is_every_source_logr_can_sync():
    # ...except the connectors whose owners haven't agreed yet (DEFAULT_OFF, Phase 8.5)
    original = {Source.DEVPOST, Source.DEVFOLIO, Source.UNSTOP, Source.HACK2SKILL, Source.LUMA}
    assert enabled_sources({}) == frozenset(CONNECTORS) - DEFAULT_OFF == original
    assert enabled_sources({"LOGR_SOURCES": "  "}) == original


def test_the_sources_awaiting_permission_can_be_named():
    assert enabled_sources({"LOGR_SOURCES": "MLH, hackclub,hackquest ,hackerearth"}) == {
        Source.MLH, Source.HACKCLUB, Source.HACKQUEST, Source.HACKEREARTH}


def test_a_list_enables_only_those_sources():
    assert enabled_sources({"LOGR_SOURCES": "devpost, Luma ,unstop"}) == {
        Source.DEVPOST, Source.LUMA, Source.UNSTOP}
    assert enabled_sources({"LOGR_SOURCES": "none"}) == frozenset()


@pytest.mark.parametrize("value, bad", [("devpost,taikai", "'taikai'"), ("devpots", "'devpots'"),
                                        ("linkedin", "'linkedin'"), (",", "no sources")])
def test_unknown_names_are_refused_with_the_valid_ones_listed(value, bad):
    with pytest.raises(ValueError) as e:
        enabled_sources({"LOGR_SOURCES": value})
    msg = str(e.value)
    assert "LOGR_SOURCES" in msg and bad in msg
    if "no sources" not in bad:
        assert all(s.value in msg for s in CONNECTORS)


def test_the_server_refuses_to_start_with_an_unknown_source(db, monkeypatch):
    monkeypatch.setenv("LOGR_SOURCES", "devpost,devfoilo")
    with pytest.raises(ValueError, match="devfoilo"):
        create_app(db, auth=AuthConfig(mode="local"))


def test_the_cli_refuses_to_start_with_an_unknown_source(db, monkeypatch, capsys):
    monkeypatch.setenv("LOGR_SOURCES", "devfoilo")
    assert cli.main(["--db", str(db), "list"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: LOGR_SOURCES") and "'devfoilo'" in err and "Traceback" not in err


# --- syncing ----------------------------------------------------------------------


def _recording_http(seen: list[str]) -> Http:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.host)
        if req.url.host == "unstop.com":
            return httpx.Response(200, json={"data": {"data": [], "last_page": 1}})
        return httpx.Response(200, json={})

    return Http(httpx.Client(transport=httpx.MockTransport(handler)), min_interval=0, retries=0)


def test_a_disabled_source_is_not_synced(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGR_SOURCES", "unstop")
    seen: list[str] = []
    store = Store(tmp_path / "s.db")
    reports = sync(store, None, http=_recording_http(seen))
    assert [r.source for r in reports] == [Source.UNSTOP]
    assert set(seen) == {"unstop.com"}  # no request to any other source
    # asking for a disabled source by name doesn't sync it either
    seen.clear()
    assert sync(store, [Source.DEVPOST, Source.UNSTOP], http=_recording_http(seen))[0].source is Source.UNSTOP
    assert set(seen) == {"unstop.com"}


def test_logr_sync_says_a_named_source_is_off(db, monkeypatch, capsys):
    monkeypatch.setenv("LOGR_SOURCES", "unstop")
    called = []
    monkeypatch.setattr(cli, "sync", lambda *a, **k: called.append(a) or [])
    assert cli.main(["--db", str(db), "sync", "--source", "devpost"]) == 2
    err = capsys.readouterr().err
    assert "devpost" in err and "turned off" in err and "LOGR_SOURCES" in err
    assert called == []


# --- public listings ---------------------------------------------------------------


def _items(c: TestClient, **q) -> list[dict]:
    return c.get("/api/hackathons", params={"no_prefs": 1, **q}).json()["items"]


def test_all_enabled_by_default(db, monkeypatch):
    c = client_for(db, monkeypatch, None)
    items = {i["uid"]: i for i in _items(c)}
    assert set(items) == {"devfolio:alpha", "devfolio:solo", "unstop:1794479"}
    assert items["devfolio:alpha"]["sources"] == ["devfolio", "luma"]


def test_disabled_source_listings_disappear_and_twins_show_the_enabled_copy(db, monkeypatch):
    c = client_for(db, monkeypatch, "unstop,luma,devpost,hack2skill")  # devfolio off
    items = {i["uid"]: i for i in _items(c)}
    # only on Devfolio: hidden; merged with Luma: shown with Luma's data and link only
    assert set(items) == {"luma:evt-alpha", "unstop:1794479"}
    alpha = items["luma:evt-alpha"]
    assert alpha["url"] == "https://lu.ma/alpha" and alpha["sources"] == ["luma"]
    assert alpha["also_listed"] == [] and alpha["location"] == "Bengaluru"
    assert "devfolio" not in json.dumps(_items(c))
    # asking for the disabled source by name finds nothing
    assert _items(c, source="devfolio") == []


def test_detail_of_a_disabled_listing_is_404_unless_you_track_it(db, monkeypatch):
    c = client_for(db, monkeypatch, "unstop,luma")
    assert c.get("/api/hackathons/devfolio:solo").status_code == 404
    # a merged twin's detail doesn't point to the disabled copy
    alpha = c.get("/api/hackathons/luma:evt-alpha").json()
    assert alpha["also_listed"] == [] and alpha["sources"] == ["luma"]
    # tracking it now is refused like any unknown uid
    assert c.post("/api/tracked", json={"uid": "devfolio:solo"}, headers=H).status_code == 404


def test_your_own_tracked_hackathons_stay_visible(db, monkeypatch):
    c = client_for(db, monkeypatch, None)
    assert c.post("/api/tracked", json={"uid": "devfolio:solo"}, headers=H).status_code == 201
    c = client_for(db, monkeypatch, "unstop,luma")  # then the operator turns Devfolio off
    assert "devfolio:solo" not in [i["uid"] for i in _items(c)]
    tracked = c.get("/api/tracked").json()
    assert [t["uid"] for t in tracked] == ["devfolio:solo"]
    assert tracked[0]["hackathon"]["title"] == "Solo Devfolio Sprint"
    assert tracked[0]["next_action"] is not None  # its deadline still drives the pipeline
    detail = c.get("/api/hackathons/devfolio:solo")
    assert detail.status_code == 200 and detail.json()["tracking"]["status"] == "interested"
    frm, to = (NOW - timedelta(days=1)).isoformat(), (NOW + timedelta(days=30)).isoformat()
    tracked_cal = c.get("/api/calendar", params={"from": frm, "to": to, "scope": "tracked"}).json()["events"]
    assert {e["uid"] for e in tracked_cal} == {"devfolio:solo"}
    all_cal = c.get("/api/calendar", params={"from": frm, "to": to, "scope": "all"}).json()["events"]
    assert all_cal and "devfolio:solo" not in {e["uid"] for e in all_cal}


def test_cli_list_hides_disabled_sources(db, monkeypatch, capsys):
    monkeypatch.setenv("LOGR_SOURCES", "unstop,luma")
    assert cli.main(["--db", str(db), "list", "--format", "json", "--no-prefs"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {x["uid"] for x in out} == {"luma:evt-alpha", "unstop:1794479"}
    assert all(not x["also_listed"] for x in out)
    assert cli.main(["--db", str(db), "list", "--search", "solo", "--no-prefs"]) == 0
    assert "Solo Devfolio Sprint" not in capsys.readouterr().out


def test_cli_show_and_track_refuse_a_disabled_listing_unless_tracked(db, monkeypatch, capsys):
    monkeypatch.setenv("LOGR_SOURCES", "unstop,luma")
    assert cli.main(["--db", str(db), "show", "devfolio:solo"]) == 1
    out = capsys.readouterr()
    assert "Solo Devfolio Sprint" not in out.out and "turned off" in out.err
    assert cli.main(["--db", str(db), "track", "devfolio:solo"]) == 1
    assert "turned off" in capsys.readouterr().err
    monkeypatch.delenv("LOGR_SOURCES")
    assert cli.main(["--db", str(db), "track", "devfolio:solo"]) == 0
    monkeypatch.setenv("LOGR_SOURCES", "unstop,luma")
    capsys.readouterr()
    assert cli.main(["--db", str(db), "show", "devfolio:solo"]) == 0
    assert "Solo Devfolio Sprint" in capsys.readouterr().out


def test_reminders_for_a_tracked_listing_of_a_disabled_source_still_come(db, monkeypatch):
    s = Store(db)
    Tracker(s.db, Scope.user("local")).track("devfolio:solo")
    s.close()
    monkeypatch.setenv("LOGR_SOURCES", "unstop")
    s = Store(db)
    # registration closes in 3 days: the 7-day reminder is due (smallest due offset)
    msgs = notify.collect(s, "local", NOW, since=None)
    assert [m.uid for m in msgs] == ["devfolio:solo"]


# --- banner images -------------------------------------------------------------------


def test_source_images_are_not_served_unless_the_source_allows_it(db, monkeypatch):
    s = Store(db)
    s.upsert_many([h.model_copy(update={"image_url": f"https://img.example/{h.source_id}.png"}) for h in seed()])
    s.close()
    c = client_for(db, monkeypatch, None)
    assert c.post("/api/tracked", json={"uid": "devfolio:solo"}, headers=H).status_code == 201
    assert [i["image_url"] for i in _items(c)] == [None, None, None]
    assert c.get("/api/hackathons/devfolio:solo").json()["image_url"] is None
    assert c.get("/api/tracked").json()[0]["hackathon"]["image_url"] is None
    # a source that has said yes (images_allowed on its connector) gets its banner shown
    monkeypatch.setattr(CONNECTORS[Source.DEVFOLIO], "images_allowed", True)
    shown = {i["uid"]: i["image_url"] for i in _items(c)}
    assert shown == {"devfolio:alpha": "https://img.example/alpha.png",
                     "devfolio:solo": "https://img.example/solo.png", "unstop:1794479": None}


def test_no_source_allows_images_yet():
    # flip one only after the source has agreed in writing (docs/SOURCES.md)
    assert [s.value for s, c in CONNECTORS.items() if c.images_allowed] == []


# --- health ------------------------------------------------------------------------


def _ran(store: Store, source: str, at: datetime, error: str | None = None) -> int:
    cur = store.db.execute("INSERT INTO sync_runs (source, started_at, finished_at, fetched, error) VALUES (?,?,?,?,?)",
                           (source, at.isoformat(), at.isoformat(), 0 if error else 5, error))
    store.db.commit()
    assert cur.lastrowid is not None
    return cur.lastrowid


def test_health_ignores_a_disabled_source(db, monkeypatch):
    s = Store(db)
    _ran(s, "unstop", NOW - timedelta(hours=1))
    _ran(s, "devpost", NOW - timedelta(hours=40), error="HTTPStatusError: 403")  # failing, then turned off
    s.close()
    c = client_for(db, monkeypatch, "unstop")
    body = c.get("/api/health").json()
    assert [x["source"] for x in body["sources"]] == ["unstop"]
    assert [r["source"] for r in c.get("/api/sync/status").json()["runs"]] == ["unstop"]
    s = Store(db)
    assert notify.health_messages(s, NOW) == []  # no alert about devpost's last (failed) run


def test_health_staleness_counts_only_enabled_sources(db, monkeypatch):
    s = Store(db)
    _ran(s, "unstop", NOW - timedelta(hours=30))
    _ran(s, "devpost", NOW - timedelta(hours=1))  # synced recently, then turned off
    s.close()
    c = client_for(db, monkeypatch, "unstop")
    assert c.get("/api/health").json()["problems"] == ["no successful sync for 30 hours"]
    monkeypatch.setenv("LOGR_SOURCES", "unstop")
    assert [m.key.rsplit(":", 1)[0] for m in notify.health_messages(Store(db), NOW)] == ["health:stale"]


def test_with_every_source_off_health_does_not_ask_for_syncs(db, monkeypatch):
    s = Store(db)
    _ran(s, "unstop", NOW - timedelta(days=3))
    s.close()
    c = client_for(db, monkeypatch, "none")
    body = c.get("/api/health").json()
    assert body["status"] == "ok" and body["sources"] == []
    assert notify.health_messages(Store(db), NOW) == []


# --- takedown: logr prune ----------------------------------------------------------


def test_prune_deletes_untracked_listings_of_disabled_sources(db, monkeypatch, capsys):
    s = Store(db)
    s.save_enrichment("devfolio:solo", {"starts_at": d(9).isoformat()})
    s.upsert_many([seed()[2].model_copy(update={"registration_closes_at": d(4)})])  # a date change
    Tracker(s.db, Scope.user("local")).track("devfolio:alpha")
    s.close()
    monkeypatch.setenv("LOGR_SOURCES", "unstop,luma")
    assert cli.main(["--db", str(db), "prune"]) == 0
    assert "1 listings from sources turned off" in capsys.readouterr().out
    s = Store(db, sources=list(CONNECTORS))  # look with every source on
    left = {h.uid for h in s.all(include_delisted=True)}
    assert left == {"devfolio:alpha", "luma:evt-alpha", "unstop:1794479"}  # tracked one kept
    assert s.get_enrichment("devfolio:solo") is None and s.history("devfolio:solo") == []


def test_prune_keeps_everything_when_all_sources_are_on(db, monkeypatch):
    monkeypatch.delenv("LOGR_SOURCES", raising=False)
    s = Store(db)
    p = retention.prune(s.db, NOW)
    assert p.disabled_listings == 0 and len(s.all()) == 4

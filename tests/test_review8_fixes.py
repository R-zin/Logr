"""Phase 8 review fixes: the behaviour around each bug that
tests/test_review8_security.py and tests/test_review8_correctness.py revealed,
pinned so each layer of a fix has a test that fails without it. Nothing here
reaches the network.
"""

from __future__ import annotations

import gzip
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

import logr.auth
import logr.models
from logr import cli, discovery, manual, notify, userdata
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider, User
from logr.http import Http, ResponseTooLarge
from logr.manual import ListingFields
from logr.models import Hackathon, Links, Mode, Money, Place, Round, Source, in_zone, owner_key
from logr.sources import base, devpost
from logr.sources.base import count_skipped
from logr.sources.hack2skill import Hack2skillConnector
from logr.sources.hackerearth import HackerEarthConnector
from logr.store import Store, insert_listing
from logr.sync import sync

FIX = Path(__file__).parent / "fixtures"
CSRF = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
SOON = NOW + timedelta(days=10)
USERS = {
    "gina": User(id="google:111", provider="google", login="gina.private@gmail.com", name="Gina"),
    # a Google profile without an email: the login is the Google account id
    "gus": User(id="google:222", provider="google", login="104857600123", name="Gus"),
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
    return TestClient(create_app(db_path, auth=cfg), raise_server_exceptions=False)


def as_(who: str | None) -> dict[str, str]:
    return {**CSRF, "X-Test-User": who} if who else dict(CSRF)


def approve(client: TestClient, sid: int) -> str:
    r = client.post(f"/api/admin/suggestions/{sid}/approve", headers=as_("root"))
    assert r.status_code == 200, r.text
    return r.json()["uid"]


# --- 1. credit: only a GitHub login, off unless asked, and withdrawable ----------------------


def test_a_google_account_cant_ask_for_credit(client, db_path):
    r = client.post("/api/suggestions", json={"listing": fields(), "credit": True}, headers=as_("gina"))
    assert r.status_code == 400 and "GitHub" in r.json()["detail"] and "email" in r.json()["detail"]
    assert Store(db_path).db.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 0


def test_credit_is_off_unless_asked_for(client):
    r = client.post("/api/suggestions", json={"listing": fields()}, headers=as_("bob"))
    assert r.status_code == 201 and r.json()["credit"] is False
    uid = approve(client, r.json()["id"])
    assert client.get(f"/api/hackathons/{uid}").json()["suggested_by"] is None


def test_approval_credits_only_a_github_login(client, db_path):
    """A suggestion stored asking for credit by a Google account (as one made
    before this fix would be) is approved without any credit: not the email,
    nor the Google account id a profile without an email has as its login."""
    s = Store(db_path)
    sid = s.db.execute("INSERT INTO suggestions (user_id, data, status, created_at) VALUES (?,?,?,?)",
                       (USERS["gus"].id, json.dumps(ListingFields.model_validate(fields()).model_dump(mode="json")
                                                    | {"credit": True}), "pending", iso(NOW))).lastrowid
    s.db.commit()
    uid = approve(client, sid)
    detail = client.get(f"/api/hackathons/{uid}")
    assert detail.json()["suggested_by"] is None and USERS["gus"].login not in detail.text


def test_a_credit_is_only_ever_a_user_name():
    def credited(name: str) -> str | None:
        return Hackathon(source=Source.COMMUNITY, source_id="1", title="J", url="https://j.example.org/",
                         suggested_by=name).suggested_by

    assert credited("octo-cat") == "octo-cat"
    for bad in ("gina.private@gmail.com", "a b", "-x", "x" * 40, ""):
        assert credited(bad) is None, bad


def test_withdrawing_credit_takes_the_name_off_the_public_listing(client, db_path):
    r = client.post("/api/suggestions", json={"listing": fields(), "credit": True}, headers=as_("bob"))
    sid = r.json()["id"]
    uid = approve(client, sid)
    assert client.get(f"/api/hackathons/{uid}").json()["suggested_by"] == "bob"
    assert client.delete(f"/api/suggestions/{sid}/credit", headers=as_("gina")).status_code == 404  # not hers
    version = Store(db_path).catalog_version()
    r = client.delete(f"/api/suggestions/{sid}/credit", headers=as_("bob"))
    assert r.status_code == 200 and r.json()["credit"] is False
    assert Store(db_path).catalog_version() > version, "the public listings cache must notice"
    assert client.get(f"/api/hackathons/{uid}").json()["suggested_by"] is None
    assert '"bob"' not in client.get("/api/hackathons").text


# --- 2. dates at either end of the calendar ---------------------------------------------------


def test_a_date_at_the_end_of_the_calendar_is_not_kept():
    h = Hackathon(source=Source.DEVPOST, source_id="x", title="X", url="https://x.example.org/",
                  starts_at=datetime(9999, 12, 31, 23, tzinfo=UTC), ends_at=datetime(1, 1, 1, 6, tzinfo=UTC),
                  rounds=[Round(name="Final", starts_at=datetime(9999, 12, 31, tzinfo=UTC))])
    assert h.starts_at is None and h.ends_at is None and h.rounds[0].starts_at is None


def test_showing_a_time_never_overflows():
    far = datetime.max.replace(tzinfo=UTC)
    assert in_zone(far, ZoneInfo("Asia/Kolkata")) == far  # shown in UTC rather than failing
    assert cli._fmt_dt(far, ZoneInfo("Pacific/Kiritimati")).startswith("31 Dec 9999")


def test_a_last_visit_at_the_start_of_the_calendar_is_400_not_500(client):
    r = client.put("/api/prefs/discover_seen_at", json={"value": "0001-01-01T00:00:00+05:00"}, headers=as_("bob"))
    assert r.status_code == 400, r.text


# --- 3. one unreadable event is skipped, counted and logged ----------------------------------


def _h2s(*events: dict) -> dict:
    return {"data": {"flagshipEvents": list(events)}}


def _event(sid: str, **kw) -> dict:
    return {"_id": sid, "status": "APPROVED", "title": f"Jam {sid}", "eventUrl": sid,
            "registrationEnd": iso(SOON)} | kw


def test_an_unreadable_event_is_skipped_counted_and_logged(caplog):
    data = _h2s(_event("a"), _event("b", tags=["not", "an", "object"]), _event("c"))
    with caplog.at_level(logging.WARNING, logger="logr.sources.base"), count_skipped() as skipped:
        items = list(Hack2skillConnector.parse(data))
    assert [h.source_id for h in items] == ["a", "c"] and skipped == ["b"]
    [rec] = caplog.records
    assert "hack2skill" in rec.getMessage() and "'b'" in rec.getMessage() and "Jam b" not in rec.getMessage()


def test_sync_counts_the_skipped_events_and_keeps_the_source(tmp_path):
    data = _h2s(_event("a"), _event("b", tags=["x"]))
    http = Http(httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data))),
                min_interval=0, retries=0)
    s = Store(tmp_path / "s.db", sources=[Source.HACK2SKILL])
    [rep] = sync(s, [Source.HACK2SKILL], http=http)
    assert (rep.error, rep.fetched, rep.skipped) == (None, 1, 1)
    assert [h.uid for h in s.all()] == ["hack2skill:a"]


def test_a_date_that_isnt_one_leaves_the_devpost_listing_without_dates():
    assert devpost.parse_period("Feb 30, 2026") is None
    [h] = devpost.DevpostConnector.parse({"hackathons": [
        {"id": 1, "title": "Leap Jam", "url": "https://leap.devpost.com/", "submission_period_dates": "Feb 30, 2026"}]})
    assert h.submission_deadline is None


# --- 4. no regex that backtracks across a whole page --------------------------------------------


def _seconds(fn) -> float:
    t = time.perf_counter()
    fn()
    return time.perf_counter() - t


@pytest.mark.parametrize("case", ["rows", "cells", "tags", "prize", "link"])
def test_source_text_is_scanned_in_linear_time(case):
    """Pages of opening tags with no closing one: the lazy regexes these
    replaced took seconds here (and minutes at a few times the size)."""
    n = 20_000
    fns = {
        "rows": lambda: devpost.parse_dates_page("<tr>" * n),
        "cells": lambda: devpost.parse_dates_page("<tr>" + "<td>" * n + "</tr>"),
        "tags": lambda: devpost.parse_dates_page("<tr><td>" + "<" * n * 5 + "</td><td>x</td></tr>"),
        "prize": lambda: devpost._prize("<" * n * 5),
        "link": lambda: base.link("https://" + "a" * n * 5 + " b"),
    }
    assert _seconds(fns[case]) < 0.5


def test_the_devpost_dates_page_still_reads(tmp_path):
    rounds = devpost.parse_dates_page((FIX / "devpost_dates.html").read_text())
    assert rounds and all(r.name for r in rounds)


def test_a_response_too_large_is_refused():
    big = b"x" * 2000

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/declared":
            return httpx.Response(200, content=big)
        if req.url.path == "/streamed":  # no Content-Length: counted while read
            return httpx.Response(200, content=iter([big[:1000], big[1000:]]))
        return httpx.Response(200, content=gzip.compress(json.dumps({"ok": 1}).encode()),
                              headers={"Content-Encoding": "gzip", "Content-Type": "application/json"})

    http = Http(httpx.Client(transport=httpx.MockTransport(handler)), min_interval=0, retries=0, max_bytes=1500)
    for path in ("/declared", "/streamed"):
        with pytest.raises(ResponseTooLarge):
            http.get_text(f"https://example.org{path}")
    assert http.get_json("https://example.org/gzip") == {"ok": 1}  # decoded once, not twice


# --- 5. text from any source is capped in the model --------------------------------------------


def test_every_free_text_field_of_a_listing_is_capped_on_one_line():
    long = "Line one.\n\n" + "words " * 100
    h = Hackathon(source=Source.MLH, source_id="x", title=long, url="https://x.example.org/", organizer=long,
                  location=long, prize=long, themes=[long, "", "AI"] + [f"t{i}" for i in range(30)],
                  rounds=[Round(name=long)])
    for v in (h.title, h.organizer, h.location, h.prize, h.themes[0], h.rounds[0].name):
        assert v is not None and len(v) <= logr.models.SHORT_TEXT and "\n" not in v
    assert h.themes[1] == "AI" and len(h.themes) == logr.models.THEMES_KEPT


def test_links_are_http_and_of_sane_length():
    links = Links(submission="javascript:alert(1)", gallery="https://g.example.org/x", participants="ftp://x")
    assert (links.submission, links.gallery, links.participants) == (None, "https://g.example.org/x", None)
    h = Hackathon(source=Source.MLH, source_id="x", title="X", url="https://x.example.org/",
                  image_url="https://i.example.org/" + "a" * 5000)
    assert h.image_url is None
    with pytest.raises(ValueError):
        Hackathon(source=Source.MLH, source_id="x", title="X", url="https://x.example.org/" + "a" * 5000)


# --- 6-8. import and export ---------------------------------------------------------------------


@pytest.fixture
def store(tmp_path) -> Store:
    s = Store(tmp_path / "u.db")
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id="pub", title="Public", url="https://pub.example",
                             registration_closes_at=SOON)])
    return s


def _export(**tables) -> dict:
    return {"format": "logr-export", "version": 1, "tables": tables, "hackathons": []}


def test_an_imported_listing_needs_the_id_logr_gave_it(store):
    rec = {"source": "manual", "source_id": "../../x" + "y" * 100, "title": "Mine", "url": "https://mine.example.org/"}
    with pytest.raises(userdata.BadExport, match="source_id"):
        userdata.import_user(store.db, _export() | {"hackathons": [rec]}, "github:1")


def test_an_import_keeps_only_hidden_listings_the_importer_may_see(store):
    theirs = manual.add(store, "github:2", ListingFields(title="Theirs", url="https://theirs.example.org/"))
    mine = manual.add(store, "github:1", ListingFields(title="Mine", url="https://mine.example.org/"))
    NI = discovery.NotInterested
    NI(store.db, "github:1").add(mine.uid)
    data = userdata.export_user(store.db, "github:1")
    others = ("devpost:pub", theirs.uid, "devpost:gone")
    data["tables"]["not_interested"] += [{"uid": u, "at": iso(NOW)} for u in others]
    out = userdata.import_user(store.db, json.loads(json.dumps(data)), "github:1", replace=True)
    [own] = store.owned(owner_key("github:1"))
    assert NI(store.db, "github:1").uids() == {"devpost:pub", own.uid} and out["not_interested"] == 2


def test_an_import_with_replace_clears_the_hidden_listings(store):
    discovery.NotInterested(store.db, "github:1").add("devpost:pub")
    with pytest.raises(userdata.BadExport, match="already has data"):
        userdata.import_user(store.db, _export(), "github:1")
    userdata.import_user(store.db, _export(), "github:1", replace=True)
    assert discovery.NotInterested(store.db, "github:1").uids() == frozenset()


def test_a_hidden_listing_needs_a_time(store):
    with pytest.raises(userdata.BadExport, match="at must be a time"):
        userdata.import_user(store.db, _export(not_interested=[{"uid": "devpost:pub", "at": "soon"}]), "github:1")


def test_deleting_an_account_deletes_its_hidden_listings(store):
    discovery.NotInterested(store.db, "github:1").add("devpost:pub")
    assert userdata.delete_user(store.db, "github:1")["not_interested"] == 1
    assert discovery.NotInterested(store.db, "github:1").uids() == frozenset()


# --- correctness: facts judged over the merged group, own listings are new, zones ----------------


def _twins(s: Store) -> None:
    """The same jam on Luma (more exact dates: the primary) and on Unstop, which
    alone says it's free and in India."""
    s.upsert_many([
        Hackathon(source=Source.LUMA, source_id="evt-jam", title="Monsoon Build Jam", url="https://lu.ma/jam",
                  mode=Mode.OFFLINE, starts_at=SOON, ends_at=SOON + timedelta(days=1), registration_closes_at=SOON),
        Hackathon(source=Source.UNSTOP, source_id="9", title="Monsoon Build Jam", url="https://unstop.com/jam",
                  mode=Mode.OFFLINE, starts_at=SOON, approx_fields=["starts_at"],
                  entry_fee=Money(amount=0, currency="INR"), place=Place(city="Pune", country_code="IN")),
    ])


def test_facts_a_twin_states_fill_the_merged_listing_in_the_api_and_the_cli(tmp_path, capsys):
    path = tmp_path / "t.db"
    s = Store(path)
    _twins(s)
    s.close()
    client = TestClient(create_app(path, auth=AuthConfig(mode="local")))
    [item] = client.get("/api/hackathons", params={"free": "true", "country": "IN"}).json()["items"]
    assert (item["uid"], item["is_free"], item["place"]["city"]) == ("luma:evt-jam", True, "Pune")
    assert cli.main(["--db", str(path), "--tz", "UTC", "list", "-f", "json", "--free", "--country", "IN"]) == 0
    assert [i["uid"] for i in json.loads(capsys.readouterr().out)] == ["luma:evt-jam"]
    assert Store(path).get("luma:evt-jam").entry_fee is None  # the stored record itself is unchanged


def test_any_invite_only_copy_makes_the_merged_listing_invite_only():
    from logr.dedupe import group
    from logr.models import Eligibility, Level
    from logr.searches import Filter

    primary = Hackathon(source=Source.UNSTOP, source_id="7", title="Vault Invitational", url="https://unstop.com/v",
                        registration_closes_at=SOON, eligibility=Eligibility(levels=[Level.UNDERGRAD]))
    twin = Hackathon(source=Source.DEVPOST, source_id="vault", title="Vault Invitational",
                     url="https://vault.devpost.com/", registration_closes_at=SOON + timedelta(hours=1),
                     approx_fields=["registration_closes_at"], eligibility=Eligibility(invite_only=True))
    [lst] = group([primary, twin])
    assert lst.primary.uid == "unstop:7" and lst.primary.invite_only
    assert lst.primary.eligibility.levels == [Level.UNDERGRAD]  # its own rules are kept
    assert not Filter().matches(lst.primary, NOW)


def test_an_import_holds_at_most_the_hidden_listings_a_user_may_have(store, monkeypatch):
    monkeypatch.setattr(userdata.limits, "NOT_INTERESTED_MAX", 1)
    rows = [{"uid": "devpost:pub", "at": iso(NOW)}, {"uid": "devpost:other", "at": iso(NOW)}]
    with pytest.raises(userdata.BadExport, match="at most 1"):
        userdata.import_user(store.db, _export(not_interested=rows), "github:1")


def test_the_cli_puts_a_hackathon_you_just_added_first_when_sorting_by_newest(tmp_path, capsys):
    path = tmp_path / "n.db"
    s = Store(path)
    s.upsert_many([Hackathon(source=Source.DEVFOLIO, source_id=f"p{i}", title=f"Public Jam {i}",
                             url=f"https://devfolio.example/p{i}", registration_closes_at=SOON) for i in range(3)])
    s.close()
    assert cli.main(["--db", str(path), "add", "Garage Hack", "https://garage.example.org/"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", str(path), "--tz", "UTC", "list", "-f", "json", "--sort", "newest"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["title"] == "Garage Hack"


def test_a_stored_old_zone_name_doesnt_make_the_catalog_unreadable(tmp_path, monkeypatch):
    """A machine whose tz database lacks the legacy names (Debian trixie
    without tzdata-legacy) reading listings stored with them."""
    s = Store(tmp_path / "z.db")
    for sid, zone in (("old", "Canada/Pacific"), ("odd", "Mars/Olympus_Mons")):
        h = Hackathon(source=Source.HACKEREARTH, source_id=sid, title=f"Jam {sid}", url=f"https://he.example/{sid}",
                      registration_closes_at=SOON)
        blob = json.dumps(h.model_dump(mode="json", exclude={"fetched_at"}) | {"event_tz": zone})
        insert_listing(s.db, h, iso(NOW), blob=blob)
    s.db.commit()
    real = logr.models.ZoneInfo

    def no_legacy(name: str):
        if name.startswith(("Canada/", "US/")):
            raise logr.models.ZoneInfoNotFoundError(name)
        return real(name)

    monkeypatch.setattr(logr.models, "ZoneInfo", no_legacy)
    zones = {h.source_id: h.event_tz for h in Store(tmp_path / "z.db", sources=[Source.HACKEREARTH]).all()}
    assert zones == {"old": "America/Vancouver", "odd": None}


def test_an_empty_hackerearth_feed_is_a_failed_sync(tmp_path):
    http = Http(httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"response": []}))),
                min_interval=0, retries=0)
    s = Store(tmp_path / "he.db", sources=[Source.HACKEREARTH])
    [rep] = sync(s, [Source.HACKEREARTH], http=http)
    assert rep.error and "empty" in rep.error
    assert any("hackerearth failed" in m.subject for m in notify.health_messages(s, datetime.now(UTC)))
    assert HackerEarthConnector.may_be_empty


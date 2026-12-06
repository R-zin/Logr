"""Phase 8 correctness review: tests that reveal bugs where the four parallel
pieces of Phase 8 meet (parsers, discovery, hand-added listings, new sources).

Every test here failed on the code it was written against (4487f22) because
of the bug it names (they were ``test_reveals_bug_*``); renamed once fixed,
they keep it fixed. tests/test_review8_fixes.py pins the rest of each fix.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from logr import discovery, manual, notify, userdata
from logr.api import create_app
from logr.auth import AuthConfig
from logr.http import Http
from logr.manual import ListingFields
from logr.models import Eligibility, Hackathon, Level, Mode, Source
from logr.searches import Filter, may_be_open_to
from logr.sources import mlh, unstop
from logr.sources.hackerearth import HackerEarthConnector
from logr.store import Store
from logr.sync import sync

FIX = Path(__file__).parent / "fixtures"
H = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)


def d(days: float) -> datetime:
    return NOW + timedelta(days=days)


# --- 1. Unstop: "students and freshers" read as "professionals only" ----------------------


def _unstop_item(sid: int) -> dict:
    data = json.loads((FIX / "unstop_v3.json").read_text())
    return next(x for x in data["data"]["data"] if x["id"] == sid)


def test_unstop_students_and_freshers_admits_students():
    """Recorded event 1840412 lets "students" and "fresher" register
    (``regnRequirements.eligibility.sector``). Its "eligible" filter names here
    are the discipline ones ("Engineering Students", "Fresher", ...), without
    "Undergraduate"/"Postgraduate". The sector "fresher" adds PROFESSIONAL to
    ``levels`` but "students" adds no student level, so ``levels`` claims the
    event is for professionals only: ``--open-to student`` drops it and a
    student is told "For professionals"."""
    x = _unstop_item(1840412)
    x["filters"] = [f for f in x["filters"]
                    if not (f.get("type") == "eligible" and f.get("name") in ("Undergraduate", "Postgraduate"))]
    e = unstop.parse_eligibility(x)
    assert e is not None and e.students_only is False  # the form admits students and freshers
    assert may_be_open_to("student", e), f"students are admitted, but levels={e.levels}"
    assert discovery.eligibility_warnings(e, discovery.Profile(student=True)) == []


def test_unstop_students_and_freshers_sector_only_admits_students():
    """Same, with no "eligible" filters at all: only the registration form's
    sectors ["students", "fresher"]."""
    x = {"regnRequirements": {"eligibility": json.dumps({"sector": ["students", "fresher"]})}}
    e = unstop.parse_eligibility(x)
    assert e is not None
    h = Hackathon(source=Source.UNSTOP, source_id="1", title="Open Jam", url="https://unstop.com/x",
                  registration_closes_at=d(5), eligibility=e)
    assert Filter(open_to="student").matches(h, NOW), f"students may register, but levels={e.levels}"


# --- 2. invite-only is judged on the merged primary only ---------------------------------


def test_invite_only_is_judged_over_the_merged_group(tmp_path):
    """Devpost's invite-only events are now kept and must be "left out of every
    list unless include_invite_only is set" (docs/API.md). When the same event
    is also on Luma, the Luma copy has more exact dates and becomes the merged
    primary; ``Filter.matches`` and ``eligibility_warnings`` look only at the
    primary, so the invite-only event is listed by default with no badge."""
    s = Store(tmp_path / "l.db")
    s.upsert_many([
        Hackathon(source=Source.DEVPOST, source_id="vault", title="Vault Invitational Hackathon",
                  url="https://vault.devpost.com/", starts_at=d(10), submission_deadline=d(12),
                  approx_fields=["starts_at", "submission_deadline"],
                  eligibility=Eligibility(invite_only=True)),
        Hackathon(source=Source.LUMA, source_id="evt-vault", title="Vault Invitational Hackathon",
                  url="https://lu.ma/vault", mode=Mode.OFFLINE, starts_at=d(10), ends_at=d(12),
                  registration_closes_at=d(10), approx_fields=["registration_closes_at"]),
    ])
    s.close()
    client = TestClient(create_app(tmp_path / "l.db", auth=AuthConfig(mode="local")))
    items = client.get("/api/hackathons").json()["items"]
    shown = [i for i in items if "devpost:vault" in {i["uid"], *(o["uid"] for o in i["also_listed"])}]
    assert shown == [], (
        f"invite-only event listed by default: {[(i['uid'], i['eligibility_warnings']) for i in shown]}")
    items = client.get("/api/hackathons", params={"include_invite_only": "true"}).json()["items"]
    [vault] = [i for i in items if "devpost:vault" in {i["uid"], *(o["uid"] for o in i["also_listed"])}]
    assert vault["eligibility_warnings"] == ["Invite only"]


# --- 3. "not interested" is lost by export -> import -------------------------------------


def test_hidden_listings_are_exported_and_imported(tmp_path):
    """``not_interested`` is user data (USER_TABLES, the privacy page's "Hackathons
    you hide"), and docs/API.md lists everything an export leaves out (feed
    token, notification bookkeeping): hidden listings aren't among them. Yet
    ``export_user`` doesn't write them, so moving to a fresh server brings back
    every listing the user hid."""
    pub = Hackathon(source=Source.DEVPOST, source_id="pub", title="Public", url="https://pub.example",
                    registration_closes_at=d(10))
    src = Store(tmp_path / "a.db")
    src.upsert_many([pub])
    discovery.NotInterested(src.db, "github:1").add(pub.uid)
    data = json.loads(json.dumps(userdata.export_user(src.db, "github:1")))
    dst = Store(tmp_path / "b.db")
    dst.upsert_many([pub])
    userdata.import_user(dst.db, data, "github:1")
    assert discovery.NotInterested(dst.db, "github:1").uids() == {pub.uid}


# --- 4. "newest" puts the hackathon you just added last -------------------------------------


def test_newest_sort_puts_a_just_added_own_listing_first(tmp_path):
    """``sort=newest`` is "most recently first seen by Logr" (docs/API.md). A
    hackathon the user added by hand a moment ago has the newest
    ``first_seen_at`` of all, but ``Store.first_seen`` (and so the cached
    ``Listings.first_seen``) only holds public listings: every own listing
    counts as "unknown" and goes after the whole public catalog."""
    s = Store(tmp_path / "n.db")
    s.upsert_many([Hackathon(source=Source.DEVFOLIO, source_id=f"p{i}", title=f"Public Jam {i}",
                             url=f"https://devfolio.example/p{i}", registration_closes_at=d(5 + i))
                   for i in range(3)])
    s.close()
    client = TestClient(create_app(tmp_path / "n.db", auth=AuthConfig(mode="local")))
    r = client.post("/api/hackathons", headers=H, json={"title": "Garage Hack", "url": "https://garage.example.org/",
                                                        "registration_closes_at": d(20).isoformat()})
    assert r.status_code == 201, r.text
    mine = r.json()["uid"]
    items = client.get("/api/hackathons?sort=newest").json()["items"]
    assert items[0]["uid"] == mine, [i["uid"] for i in items]


# --- 5. MLH: "Undergraduate Students Only" also admits grad students ------------------------


def test_mlh_undergraduate_only_is_undergrad_only():
    """The GRAD pattern ``graduate`` matches inside "Undergraduate", so an
    undergraduate-only restriction is stored as levels [undergrad, grad]."""
    e = mlh._eligibility({"underserved_types": ["Undergraduate Students Only"]})
    assert e is not None and e.students_only is True
    assert e.levels == [Level.UNDERGRAD]


# --- 6. HackerEarth stores an old time-zone name ------------------------------------------------


def test_hackerearth_stores_the_current_zone_name():
    """8.1's rule (PLAN.md status, ``base._ZONE_RENAMES``): old names are stored
    under their current ones, because newer tz databases ship the old names
    only in an optional package, and ``Hackathon`` refuses a zone the machine
    doesn't know. The recorded HackerEarth page names "Canada/Pacific", which
    is stored as is."""
    data = json.loads((FIX / "hackerearth.json").read_text())
    h = next(h for h in HackerEarthConnector.parse(data) if h.title == "ContextCon: Remember Everything")
    assert h.event_tz == "America/Vancouver"


# --- 7. HackerEarth with no hackathon this week reads as a broken source ---------------------------


def test_hackerearth_without_a_hackathon_today_raises_no_alert(tmp_path):
    """HackerEarth's feed is mostly hiring challenges and holds "usually one or
    two" hackathons (hackerearth.py; the recording has 1 of 3). When it has
    none, the feed is fine but the connector yields nothing, the run records
    ``fetched=0``, and every sync sends the admins "hackerearth returned
    nothing ... The source's endpoint or page layout has probably changed"."""
    feed = json.loads((FIX / "hackerearth.json").read_text())
    feed["response"] = [e for e in feed["response"] if "/challenges/hackathon/" not in e["url"]]
    assert feed["response"], "the recorded feed's other challenges"
    http = Http(httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=feed))),
                min_interval=0, retries=0)
    s = Store(tmp_path / "he.db", sources=[Source.HACKEREARTH])
    [rep] = sync(s, [Source.HACKEREARTH], http=http)
    assert rep.error is None
    alarms = [m.subject for m in notify.health_messages(s, datetime.now(UTC))]
    assert not any("returned nothing" in a for a in alarms), alarms


# --- 8. an import accepts what the API refuses ----------------------------------------------------


def test_import_refuses_links_the_api_would_never_store(tmp_path):
    """``_validate_listings`` says an import is "checked like logr add (a file
    anyone can edit could otherwise hold an http: link...)". It checks only the
    ``ListingFields`` subset; ``links`` (rendered as anchors on the detail page),
    ``eligibility``, ``prizes`` etc. from the file are stored unchecked."""
    s = Store(tmp_path / "i.db")
    h = manual.add(s, "github:1", ListingFields(title="Garage Hack", url="https://garage.example.org/"))
    data = json.loads(json.dumps(userdata.export_user(s.db, "github:1")))
    data["hackathons"][0]["links"] = {"submission": "http://evil.example/steal", "gallery": None,
                                      "participants": None}
    dst = Store(tmp_path / "j.db")
    with pytest.raises(userdata.BadExport):
        userdata.import_user(dst.db, data, "github:1")
    assert dst.owned("u:github:1") == [], f"stored: {[x.links for x in dst.owned('u:github:1')]} ({h.uid})"

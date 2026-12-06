"""Phase 8.1 contract: model v3 fields, the schema step that stores them, and
the rules every later Phase 8 change builds on:

- a listing added by hand (``Source.MANUAL``) has an owner, and nothing public
  ever returns it: not ``Store.all``, not the listings cache, not the API;
- changes to private listings don't invalidate the public listings cache;
- connectors whose owners haven't agreed (``DEFAULT_OFF``) stay off unless
  ``LOGR_SOURCES`` names them; listings people add are never turned off.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import logr.store
from logr import migrations
from logr.api import create_app
from logr.models import (
    SHORT_TEXT,
    USER_SOURCES,
    Eligibility,
    Hackathon,
    Kind,
    Level,
    Links,
    Money,
    Place,
    Prize,
    Source,
    owner_key,
)
from logr.scopes import Scope
from logr.sources import CONNECTORS, DEFAULT_OFF
from logr.store import Store, enabled_sources, source_enabled

H = {"X-Requested-With": "logr"}
SOON = datetime.now(UTC).replace(microsecond=0) + timedelta(days=10)


def public(sid: str = "p1", **kw) -> Hackathon:
    return Hackathon(source=Source.DEVFOLIO, source_id=sid, title=f"Public {sid}", url=f"https://devfolio.co/{sid}",
                     registration_closes_at=SOON, **kw)


def mine(sid: str = "m1", user: str = "local", **kw) -> Hackathon:
    return Hackathon(source=Source.MANUAL, source_id=sid, title=f"Mine {sid}", url=f"https://example.org/{sid}",
                     registration_closes_at=SOON, owner=owner_key(user), **kw)


# --- the model ------------------------------------------------------------------


def test_a_record_stored_before_v3_loads_with_every_new_field_unknown():
    old = public().model_dump(mode="json")
    for f in ("kind", "eligibility", "entry_fee", "place", "event_tz", "prizes", "application_required", "links",
              "winners_announced", "owner", "suggested_by"):
        old.pop(f)
    h = Hackathon.model_validate(old)
    assert (h.kind, h.eligibility, h.entry_fee, h.place, h.event_tz, h.prizes, h.application_required, h.links,
            h.winners_announced, h.owner) == (None, None, None, None, None, [], None, None, None, None)
    assert h.is_free is None and h.invite_only is False and h.country_code is None


def test_every_v3_field_survives_the_json_round_trip():
    h = public(
        kind=Kind.IDEATHON,
        eligibility=Eligibility(invite_only=True, students_only=True, levels=[Level.UNDERGRAD, Level.GRAD],
                                min_age=18, max_age=30, countries=["in", "US"], raw_text="Open to students"),
        entry_fee=Money(amount=0, currency="inr"),
        place=Place(venue="IISc", city="Bengaluru", region="Karnataka", country_code="in", lat=13.02, lng=77.57),
        event_tz="Asia/Kolkata",
        prizes=[Prize(rank=1, amount=50000, currency="INR"), Prize(title="Best use of AI", non_cash="Swag kit",
                                                                    sponsor="Acme")],
        application_required=True,
        links=Links(submission="https://devfolio.co/p1/submit", gallery="https://devfolio.co/p1/projects"),
        winners_announced=False,
    )
    back = Hackathon.model_validate_json(h.model_dump_json())
    assert back == h
    assert back.eligibility.countries == ["IN", "US"] and back.place.country_code == "IN"
    assert back.entry_fee.currency == "INR" and back.is_free is True and back.invite_only is True
    assert back.country_code == "IN"


@pytest.mark.parametrize("bad", [
    {"place": {"country_code": "IND"}},
    {"place": {"country_code": "India"}},
    {"eligibility": {"countries": ["usa"]}},
    {"entry_fee": {"amount": 10, "currency": "rupees"}},
    {"entry_fee": {"amount": -1, "currency": "INR"}},
    {"prizes": [{"amount": 5, "currency": "dollars"}]},
    {"place": {"lat": 91}},
    {"place": {"lng": -181}},
])
def test_malformed_v3_values_are_refused(bad):
    data = public().model_dump(mode="json") | bad
    with pytest.raises(ValidationError):
        Hackathon.model_validate(data)


@pytest.mark.parametrize("zone,stored", [
    ("India Standard Time", None),
    ("../../etc/passwd", None),
    ("Canada/Pacific", "America/Vancouver"),  # an old name: stored by its current one
    ("Asia/Calcutta", "Asia/Kolkata"),
])
def test_an_unknown_zone_becomes_unknown_and_an_old_name_is_renamed(zone, stored):
    """Phase 8 review: a zone the machine doesn't know (a tz database without
    the legacy names, a hand edit) is dropped rather than refused, because
    refusing it on read made the whole stored catalog unreadable."""
    h = Hackathon.model_validate(public().model_dump(mode="json") | {"event_tz": zone})
    assert h.event_tz == stored


def test_free_text_copied_from_a_source_is_capped_and_kept_on_one_line():
    long = "Open to all students.\n\n" + "Read the rules carefully. " * 40
    h = public(eligibility=Eligibility(raw_text=long), place=Place(venue="x" * 500),
               prizes=[Prize(title="t" * 300, sponsor="s\n\ns")])
    assert len(h.eligibility.raw_text) == SHORT_TEXT and h.eligibility.raw_text.endswith("…")
    assert "\n" not in h.eligibility.raw_text and h.eligibility.raw_text.startswith("Open to all students. Read")
    assert len(h.place.venue) == SHORT_TEXT and len(h.prizes[0].title) == SHORT_TEXT
    assert h.prizes[0].sponsor == "s s"


def test_a_listing_has_an_owner_exactly_when_it_was_added_by_hand():
    with pytest.raises(ValidationError):
        Hackathon(source=Source.MANUAL, source_id="x", title="X", url="https://x.org")
    with pytest.raises(ValidationError):
        public(owner=owner_key("github:1"))
    with pytest.raises(ValidationError):
        Hackathon(source=Source.COMMUNITY, source_id="1", title="X", url="https://x.org", owner="u:local")
    assert mine().owner == "u:local" and owner_key("github:7") == "u:github:7"


# --- storage --------------------------------------------------------------------


def test_upsert_writes_the_indexed_columns_from_the_record(tmp_path):
    s = Store(tmp_path / "a.db")
    s.upsert_many([public(kind=Kind.QUIZ, place=Place(country_code="IN")), mine()])
    rows = dict((r[0], r[1:]) for r in s.db.execute("SELECT uid, owner, kind, country_code FROM hackathons"))
    assert rows == {"devfolio:p1": (None, "quiz", "IN"), "manual:m1": ("u:local", None, None)}
    s.upsert_many([public(kind=Kind.HACKATHON, place=Place(country_code="US"))])
    assert tuple(s.db.execute("SELECT kind, country_code FROM hackathons WHERE uid='devfolio:p1'").fetchone()) == (
        "hackathon", "US")


def test_nothing_public_returns_a_listing_added_by_hand(tmp_path):
    s = Store(tmp_path / "a.db")
    s.upsert_many([public(), mine("m1", "local"), mine("m2", "github:2")])
    assert [h.uid for h in s.all()] == ["devfolio:p1"]
    assert [h.uid for h in s.all([Source.MANUAL])] == []
    assert [h.uid for h in s.all(include_delisted=True)] == ["devfolio:p1"]
    assert [h.uid for h in s.owned("u:local")] == ["manual:m1"]
    assert [h.uid for h in s.owned("u:github:2")] == ["manual:m2"]
    assert s.owned("u:nobody") == []
    assert s.get("manual:m2").owner == "u:github:2"  # by uid: callers check the owner


def test_the_api_never_lists_or_shows_someone_elses_listing(tmp_path):
    path = tmp_path / "a.db"
    s = Store(path)
    s.upsert_many([public(), mine("m2", "github:2")])
    s.close()
    c = TestClient(create_app(path))
    body = c.get("/api/hackathons", headers=H).json()
    assert [i["uid"] for i in body["items"]] == ["devfolio:p1"]
    assert c.get("/api/hackathons?source=manual", headers=H).json()["items"] == []
    assert c.get("/api/hackathons?q=Mine", headers=H).json()["items"] == []
    assert c.get("/api/hackathons/manual:m2", headers=H).status_code == 404
    cal = c.get(f"/api/calendar?from={(SOON - timedelta(days=30)).date()}&to={(SOON + timedelta(days=30)).date()}",
                headers=H)
    assert "manual:m2" not in cal.text


def test_private_listing_changes_leave_the_public_cache_alone(tmp_path):
    s = Store(tmp_path / "a.db")
    v = s.catalog_version()
    s.upsert_many([mine()])
    s.upsert_many([mine().model_copy(update={"title": "Renamed"})])
    with s.db:
        s.db.execute("UPDATE hackathons SET delisted_at = 'x' WHERE uid = 'manual:m1'")
        s.db.execute("DELETE FROM hackathons WHERE uid = 'manual:m1'")
    assert s.catalog_version() == v, "a private listing moved the public catalog version"
    s.upsert_many([public()])
    assert s.catalog_version() != v
    v = s.catalog_version()
    with s.db:
        s.db.execute("DELETE FROM hackathons WHERE uid = 'devfolio:p1'")
    assert s.catalog_version() != v


def test_a_v5_database_gets_the_columns_filled_from_its_records(tmp_path, monkeypatch):
    db = sqlite3.connect(tmp_path / "v5.db")
    monkeypatch.setattr(migrations, "STEPS", migrations.STEPS[:5])
    migrations.migrate(db)
    rec = public(kind=Kind.CASE_STUDY, place=Place(country_code="GB")).model_dump(mode="json")
    db.execute("INSERT INTO hackathons (uid, source, source_id, title, url, data, first_seen_at, last_seen_at)"
               " VALUES ('devfolio:p1','devfolio','p1','P','https://p',?,'t','t')", (json.dumps(rec),))
    db.commit()
    monkeypatch.undo()
    v = db.execute("SELECT version FROM catalog_version").fetchone()[0]
    assert migrations.migrate(db) == [6, 7, 8]
    assert db.execute("SELECT owner, kind, country_code FROM hackathons").fetchone() == (None, "case_study", "GB")
    assert db.execute("SELECT version FROM catalog_version").fetchone()[0] == v
    with db:
        db.execute("UPDATE hackathons SET data = '{}'")
    assert db.execute("SELECT version FROM catalog_version").fetchone()[0] == v + 1, "public triggers still work"


# --- which sources are on -------------------------------------------------------


def test_connectors_awaiting_permission_stay_off_unless_named(monkeypatch):
    # Even once registered, a DEFAULT_OFF connector isn't on by default.
    monkeypatch.setitem(logr.store.CONNECTORS, Source.MLH, CONNECTORS[Source.DEVPOST])
    assert Source.MLH not in enabled_sources({})
    assert not source_enabled(Source.MLH, enabled_sources({}))
    assert enabled_sources({"LOGR_SOURCES": "mlh,devpost"}) == {Source.MLH, Source.DEVPOST}
    assert DEFAULT_OFF == {Source.MLH, Source.HACKCLUB, Source.HACKQUEST, Source.HACKEREARTH}


def test_listings_people_add_are_never_turned_off():
    for src in USER_SOURCES:
        assert source_enabled(src, frozenset())
    assert USER_SOURCES == {Source.LINKEDIN, Source.MANUAL, Source.COMMUNITY}


def test_a_source_without_a_registered_connector_is_off_and_hidden(tmp_path):
    s = Store(tmp_path / "a.db")
    s.upsert_many([public(), Hackathon(source=Source.HACKEREARTH, source_id="x", title="HE", url="https://he.com/x",
                                       registration_closes_at=SOON)])
    assert Source.HACKEREARTH not in CONNECTORS or Source.HACKEREARTH in DEFAULT_OFF
    assert [h.uid for h in s.all()] == ["devfolio:p1"]


def test_the_owner_sees_and_tracks_their_own_listing_and_nobody_else_can(tmp_path):
    path = tmp_path / "a.db"
    s = Store(path)
    s.upsert_many([public(), mine("m1", "local"), mine("m2", "github:2")])
    s.close()
    c = TestClient(create_app(path))  # local mode: the user is "local"
    assert c.get("/api/hackathons/manual:m1", headers=H).json()["title"] == "Mine m1"
    assert c.post("/api/tracked", json={"uid": "manual:m1"}, headers=H).status_code == 201
    tracked = c.get("/api/tracked", headers=H).json()
    assert [(t["uid"], (t["hackathon"] or {}).get("title")) for t in tracked] == [("manual:m1", "Mine m1")]
    assert c.post("/api/tracked", json={"uid": "manual:m2"}, headers=H).status_code == 404
    # Phase 8.4: the owner's Discover list has their own listing, marked as theirs
    items = c.get("/api/hackathons", headers=H).json()["items"]
    assert {i["uid"]: i["owned"] for i in items} == {"devfolio:p1": False, "manual:m1": True}


def test_reminders_and_the_calendar_never_read_someone_elses_listing(tmp_path):
    from logr.ics import tracked_events
    from logr.tracking import Status, Tracker

    s = Store(tmp_path / "a.db")
    s.upsert_many([mine("m2", "github:2"), mine("m1", "local")])
    # a tracked row naming another user's listing (e.g. from an imported file)
    Tracker(s.db, Scope.user("local")).track("manual:m2", Status.INTERESTED)
    Tracker(s.db, Scope.user("local")).track("manual:m1", Status.INTERESTED)
    assert s.get_for("manual:m2", "local") is None and s.get_for("manual:m2", None) is None
    assert s.get_for("manual:m1", "local").title == "Mine m1"
    text = " ".join(f"{e}" for e in tracked_events(s, "local", datetime.now(UTC)))
    assert "Mine m2" not in text and "Mine m1" in text
    # a day before both deadlines: the reminder for your own names it; the other is only a uid
    from logr.notify import collect
    msgs = collect(s, "local", SOON - timedelta(hours=20), since=None)
    words = " ".join(f"{m.subject} {m.text}" for m in msgs)
    assert "Mine m1" in words and "Mine m2" not in words

"""Phase 8.4 and a user's data as a whole (``logr.userdata``): hackathons added
by hand and suggestions are exported, listings added by hand are imported under
the importing user and nobody else, and deleting an account deletes both and
takes the user's login off the community listings they suggested."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from logr import manual, migrations, suggestions, userdata
from logr.manual import ListingFields
from logr.models import Hackathon, Source, owner_key
from logr.scopes import Scope
from logr.store import Store
from logr.tracking import Status, Tracker

NOW = datetime.now(UTC).replace(microsecond=0)
SOON = NOW + timedelta(days=10)
ALICE, BOB, ROOT = "github:1", "github:2", "github:42"


def listing(title: str = "Garage Hack", **kw) -> ListingFields:
    return ListingFields(title=title, url=f"https://{title.split()[0].lower()}.example.org/",
                         registration_closes_at=SOON, **kw)


@pytest.fixture
def store(tmp_path) -> Store:
    s = Store(tmp_path / "logr.db")
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id="pub", title="Public", url="https://pub.example",
                             registration_closes_at=SOON)])
    for uid, login in ((ALICE, "alice"), (BOB, "bob"), (ROOT, "root")):
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, 't')",
                     (uid, login, login.title()))
    s.db.commit()
    return s


def alices_world(s: Store) -> dict:
    """Alice: a listing added by hand she tracks (with a moved date), one she
    doesn't, a pending suggestion and an approved one (credited to her)."""
    mine = manual.add(s, ALICE, listing())
    other = manual.add(s, ALICE, listing("Second Hack"))
    tr = Tracker(s.db, Scope.user(ALICE))
    tr.track(mine.uid, Status.REGISTERED)
    tr.add_todo(mine.uid, "deck")
    tr.track("devpost:pub")
    manual.edit(s, ALICE, mine.uid, listing(registration_opens_at=NOW).model_copy(
        update={"registration_closes_at": SOON + timedelta(days=1)}))
    pending = suggestions.suggest(s.db, ALICE, listing("Pending Jam"))
    approved = suggestions.approve(s, suggestions.suggest(s.db, ALICE, listing("Approved Jam"), credit=True).id, ROOT)
    return {"mine": mine.uid, "other": other.uid, "pending": pending.id, "community": approved.uid}


# --- export --------------------------------------------------------------------------


def test_export_has_your_listings_added_by_hand_and_your_suggestions(store):
    w = alices_world(store)
    suggestions.suggest(store.db, BOB, listing("Bob's Jam"))
    manual.add(store, BOB, listing("Bob's Hack"))
    data = userdata.export_user(store.db, ALICE)
    assert [h["title"] for h in data["hackathons"]] == ["Garage Hack", "Second Hack"]
    first = data["hackathons"][0]
    assert first["source"] == "manual" and f"manual:{first['source_id']}" == w["mine"]
    assert "owner" not in first and "fetched_at" not in first  # the owner is whoever imports it
    assert [(s["listing"]["title"], s["status"]) for s in data["suggestions"]] == [
        ("Pending Jam", "pending"), ("Approved Jam", "approved")]
    assert all("reviewed_by" not in s and "user_id" not in s for s in data["suggestions"])  # the admin's id isn't yours
    text = json.dumps(data)
    assert "Bob" not in text and ROOT not in text


# --- import --------------------------------------------------------------------------


def test_import_restores_listings_added_by_hand_under_the_importing_user(store, tmp_path):
    w = alices_world(store)
    data = json.loads(json.dumps(userdata.export_user(store.db, ALICE)))
    dst = Store(tmp_path / "other.db")
    counts = userdata.import_user(dst.db, data, "github:9")
    assert counts["hackathons"] == 2
    mine = {h.title: h for h in dst.owned(owner_key("github:9"))}
    assert set(mine) == {"Garage Hack", "Second Hack"}
    assert mine["Garage Hack"].registration_closes_at == SOON + timedelta(days=1)
    t = Tracker(dst.db, Scope.user("github:9")).get(mine["Garage Hack"].uid)
    assert t is not None and t.status is Status.REGISTERED and [c.text for c in t.checklist] == ["deck"]
    assert dst.get_for(mine["Garage Hack"].uid, "github:9") is not None
    assert w["mine"] == mine["Garage Hack"].uid  # a new database: the same uid is free
    assert dst.all() == []  # nothing public came in
    assert userdata.export_user(dst.db, "github:9")["hackathons"] == data["hackathons"]


def test_import_into_the_same_database_never_takes_another_users_listing(store):
    w = alices_world(store)
    data = json.loads(json.dumps(userdata.export_user(store.db, ALICE)))
    userdata.import_user(store.db, data, BOB)
    assert store.get(w["mine"]).owner == owner_key(ALICE)  # still hers
    bobs = {h.title: h.uid for h in store.owned(owner_key(BOB))}
    assert set(bobs) == {"Garage Hack", "Second Hack"} and w["mine"] not in bobs.values()
    tracked = {t.uid for t in Tracker(store.db, Scope.user(BOB)).all()}
    assert tracked == {bobs["Garage Hack"], "devpost:pub"}  # his tracking names his own copy
    assert [c.text for c in Tracker(store.db, Scope.user(BOB)).get(bobs["Garage Hack"]).checklist] == ["deck"]


@pytest.mark.parametrize("mutate,error", [
    (lambda d: d["hackathons"][0].update(source="devpost"), "only hackathons added by hand"),
    (lambda d: d["hackathons"][0].update(url="http://garage.example.org/"), "https"),
    (lambda d: d["hackathons"][0].update(owner="u:github:2"), "owner"),
    (lambda d: d.update(hackathons="nope"), "hackathons"),
    (lambda d: d["hackathons"].append(dict(d["hackathons"][0])), "twice"),
])
def test_bad_listings_in_an_import_are_refused_and_nothing_is_written(store, tmp_path, mutate, error):
    alices_world(store)
    data = json.loads(json.dumps(userdata.export_user(store.db, ALICE)))
    mutate(data)
    dst = Store(tmp_path / "other.db")
    with pytest.raises(userdata.BadExport, match=error):
        userdata.import_user(dst.db, data, "github:9")
    assert dst.db.execute("SELECT COUNT(*) FROM hackathons").fetchone()[0] == 0
    assert Tracker(dst.db, Scope.user("github:9")).all() == []


def test_an_import_cant_track_someone_elses_listing_added_by_hand(store):
    w = alices_world(store)
    forged = {"format": "logr-export", "version": 1, "tables": {"tracked": [
        {"uid": w["mine"], "status": "interested", "added_at": "2026-01-01T00:00:00Z",
         "updated_at": "2026-01-01T00:00:00Z", "notes": "", "repo_url": None}]}}
    with pytest.raises(userdata.BadExport, match="added by hand"):
        userdata.import_user(store.db, forged, BOB)
    assert Tracker(store.db, Scope.user(BOB)).all() == []


def test_an_import_respects_the_limit(store, tmp_path, monkeypatch):
    alices_world(store)
    data = userdata.export_user(store.db, ALICE)
    monkeypatch.setattr(userdata, "MANUAL_MAX", 1)
    with pytest.raises(userdata.BadExport, match="at most 1"):
        userdata.import_user(Store(tmp_path / "o.db").db, data, "github:9")


def test_replace_swaps_your_listings_added_by_hand_and_keeps_out_otherwise(store):
    alices_world(store)
    data = json.loads(json.dumps(userdata.export_user(store.db, ALICE)))
    manual.add(store, BOB, listing("Bob's Hack"))
    with pytest.raises(userdata.BadExport, match="already has data"):
        userdata.import_user(store.db, data, BOB)
    userdata.import_user(store.db, data, BOB, replace=True)
    assert sorted(h.title for h in store.owned(owner_key(BOB))) == ["Garage Hack", "Second Hack"]
    hers = {h.uid for h in store.owned(owner_key(ALICE))}
    userdata.import_user(store.db, userdata.export_user(store.db, ALICE), ALICE, replace=True)
    assert {h.uid for h in store.owned(owner_key(ALICE))} == hers  # your own uids are kept


# --- account deletion -------------------------------------------------------------


def test_deleting_an_account_deletes_its_listings_and_suggestions_and_credit(store):
    w = alices_world(store)
    Tracker(store.db, Scope.user(BOB)).track(w["community"])
    bob_own = manual.add(store, BOB, listing("Bob's Hack"))
    version = store.catalog_version()
    out = userdata.delete_user(store.db, ALICE)
    assert out["hackathons"] == 2 and out["suggestions"] == 2 and out["credits_removed"] == 1
    assert store.owned(owner_key(ALICE)) == []
    for uid in (w["mine"], w["other"]):
        for table in ("hackathons", "date_changes", "tracked", "tracked_checklist"):
            assert store.db.execute(f"SELECT COUNT(*) FROM {table} WHERE uid=?", (uid,)).fetchone()[0] == 0, table
    assert store.db.execute("SELECT COUNT(*) FROM suggestions WHERE user_id=?", (ALICE,)).fetchone()[0] == 0
    community = store.get(w["community"])
    assert community is not None and community.suggested_by is None  # the listing stays, uncredited
    assert store.catalog_version() > version, "the public listings cache must drop her login"
    assert "alice" not in store.db.execute("SELECT data FROM hackathons WHERE uid=?", (w["community"],)).fetchone()[0]
    assert store.get(bob_own.uid) is not None and Tracker(store.db, Scope.user(BOB)).get(w["community"]) is not None


def test_deleting_an_admin_keeps_their_decisions_without_their_id(store):
    alices_world(store)
    userdata.delete_user(store.db, ROOT)
    reviewers = {r[0] for r in store.db.execute("SELECT reviewed_by FROM suggestions WHERE status='approved'")}
    assert reviewers == {suggestions.DELETED}


def test_every_place_a_users_data_lives_is_covered():
    # USER_TABLES are keyed by user_id; listings added by hand by owner. Both
    # must be in export and deletion (see test_userdata for the tables).
    db = sqlite3.connect(":memory:")
    migrations.migrate(db)
    assert "owner" in {r[1] for r in db.execute("PRAGMA table_info(hackathons)")}
    assert "suggestions" in migrations.USER_TABLES

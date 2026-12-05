"""Phase 9.4-9.5 over HTTP: tracking depth in /api/tracked and the portfolio
(docs/API.md "Tracking"). The rules themselves are in tests/test_tracking_depth.py;
these check what a caller sees: status codes, bodies, and which lists leave
trashed and archived hackathons out."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from logr import accounts, limits, userdata
from logr.api import create_app, deps
from logr.auth import SESSION_COOKIE, AuthConfig
from logr.models import Hackathon, Mode, Source
from logr.scopes import Scope
from logr.store import Store
from logr.tracking import Tracker

H = {"X-Requested-With": "logr"}
NOW = datetime.now(UTC).replace(microsecond=0)
LIVE = "devpost:live"  # deadlines ahead
OVER = "devpost:over"  # ended a month ago
OTHER = "devfolio:other"


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def seed() -> list[Hackathon]:
    return [
        Hackathon(source=Source.DEVPOST, source_id="live", title="Live Jam", url="https://devpost.com/live",
                  mode=Mode.ONLINE, registration_closes_at=NOW + timedelta(days=2),
                  submission_deadline=NOW + timedelta(days=5), starts_at=NOW + timedelta(days=1),
                  ends_at=NOW + timedelta(days=6)),
        Hackathon(source=Source.DEVPOST, source_id="over", title="Over | Jam", url="https://devpost.com/over",
                  mode=Mode.ONLINE, submission_deadline=NOW - timedelta(days=40), ends_at=NOW - timedelta(days=30)),
        Hackathon(source=Source.DEVFOLIO, source_id="other", title="Other Hack", url="https://devfolio.co/other",
                  mode=Mode.ONLINE, registration_closes_at=NOW + timedelta(days=9)),
    ]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.db"
    s = Store(path)
    s.upsert_many(seed())
    s.close()
    return path


@pytest.fixture
def client(db):
    return TestClient(create_app(db, auth=AuthConfig(mode="local")))


def track(client, uid: str, **body) -> dict:
    r = client.post("/api/tracked", json={"uid": uid, **body}, headers=H)
    assert r.status_code in (200, 201), r.text
    return r.json()


def patch(client, uid: str, **body):
    return client.patch(f"/api/tracked/{uid}", json=body, headers=H)


def uids(client, **params) -> list[str]:
    r = client.get("/api/tracked", params=params)
    assert r.status_code == 200, r.text
    return sorted(t["uid"] for t in r.json())


# --- the shape ----------------------------------------------------------------------------------


def test_tracked_out_has_the_new_fields(client):
    t = track(client, LIVE)
    for k in ("demo_url", "deck_url", "submission_url", "placement", "prize_won", "payout_status",
              "results_at", "archived_at", "deleted_at"):
        assert t[k] is None, k
    assert t["note_entries"] == []


def test_new_statuses_through_the_api(client):
    track(client, LIVE, status="applied")
    assert patch(client, LIVE, status="waitlisted").json()["status"] == "waitlisted"
    assert patch(client, LIVE, status="accepted").json()["next_action"]["label"] == "event starts"
    track(client, OTHER)
    assert patch(client, OTHER, status="rejected").json()["next_action"] is None
    assert uids(client, status="rejected") == [OTHER]
    assert patch(client, LIVE, status="bogus").status_code == 422


# --- links and outcome ------------------------------------------------------------------------


def test_links_and_outcome_are_set_and_cleared(client):
    track(client, OVER, status="won")
    r = patch(client, OVER, demo_url="https://demo.example/x", deck_url="https://deck.example/d",
              submission_url="https://devpost.com/software/x", placement="1st place", prize_won="$500",
              payout_status="pending", results_at="2026-11-20T18:00:00+05:30")
    assert r.status_code == 200, r.text
    t = r.json()
    assert (t["demo_url"], t["placement"], t["prize_won"], t["payout_status"], t["results_at"]) == (
        "https://demo.example/x", "1st place", "$500", "pending", "2026-11-20T12:30:00Z")
    t = patch(client, OVER, deck_url=None, payout_status="paid").json()
    assert t["deck_url"] is None and t["payout_status"] == "paid" and t["demo_url"] == "https://demo.example/x"


@pytest.mark.parametrize("body", [
    {"demo_url": "http://demo.example/x"},
    {"submission_url": "javascript:alert(1)"},
    {"deck_url": "https://x.example/" + "a" * 600},
    {"placement": "x" * 201},
    {"payout_status": "sent"},
    {"results_at": "2026-11-20T18:00:00"},  # no timezone
])
def test_bad_links_and_outcomes_get_400_and_change_nothing(client, body):
    track(client, OVER)
    r = patch(client, OVER, status="won", **body)
    assert r.status_code in (400, 422), r.text
    after = client.get("/api/tracked").json()[0]
    assert after["status"] == "interested" and after["demo_url"] is None  # nothing half-done


@pytest.mark.parametrize("bad", [{"status_note": "x" * (limits.STATUS_NOTE_CHARS + 1)},
                                 {"repo_url": "https://github.com/" + "a" * limits.URL_CHARS}])
def test_a_bad_status_note_or_repo_leaves_the_links_and_outcome_unchanged(client, bad):
    track(client, OVER)
    r = patch(client, OVER, status="won", placement="1st", demo_url="https://demo.example/x", **bad)
    assert r.status_code == 400, r.text
    after = client.get("/api/tracked").json()[0]
    assert (after["status"], after["placement"], after["demo_url"]) == ("interested", None, None)


# --- trash ---------------------------------------------------------------------------------------


def test_untrack_goes_to_the_trash_and_back(client):
    track(client, LIVE, status="registered")
    client.post(f"/api/tracked/{LIVE}/notes", json={"text": "booked"}, headers=H)
    assert client.delete(f"/api/tracked/{LIVE}", headers=H).status_code == 204
    assert uids(client) == [] and uids(client, archived="true") == []
    trash = client.get("/api/tracked", params={"trash": "true"}).json()
    assert [t["uid"] for t in trash] == [LIVE] and trash[0]["deleted_at"] is not None
    assert trash[0]["next_action"] is None
    detail = client.get(f"/api/hackathons/{LIVE}").json()
    assert detail["tracking"] is None and detail["tracked_status"] is None
    listing = next(i for i in client.get("/api/hackathons").json()["items"] if i["uid"] == LIVE)
    assert listing["tracked_status"] is None
    assert client.delete(f"/api/tracked/{LIVE}", headers=H).status_code == 404  # not tracked any more
    assert client.post(f"/api/tracked/{LIVE}/notes", json={"text": "x"}, headers=H).status_code == 404

    r = client.post(f"/api/tracked/{LIVE}/restore", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "registered" and "booked" in r.json()["notes"]
    assert client.post(f"/api/tracked/{LIVE}/restore", headers=H).status_code == 404
    assert uids(client) == [LIVE] and client.get("/api/tracked", params={"trash": "true"}).json() == []


def test_tracking_a_trashed_one_again_restores_it(client):
    track(client, LIVE, status="registered")
    client.delete(f"/api/tracked/{LIVE}", headers=H)
    r = client.post("/api/tracked", json={"uid": LIVE}, headers=H)
    assert r.status_code == 200  # not 201: it's the one you had, with its history
    assert r.json()["status"] == "registered" and len(r.json()["history"]) == 1


def test_delete_forever(client, db):
    track(client, LIVE)
    client.delete(f"/api/tracked/{LIVE}", headers=H)
    assert client.delete(f"/api/tracked/{LIVE}", params={"forever": "true"}, headers=H).status_code == 204
    assert client.get("/api/tracked", params={"trash": "true"}).json() == []
    track(client, OTHER)
    assert client.delete(f"/api/tracked/{OTHER}", params={"forever": "true"}, headers=H).status_code == 204
    assert client.get("/api/tracked", params={"trash": "true"}).json() == []
    s = Store(db)
    assert s.db.execute("SELECT COUNT(*) FROM tracked").fetchone()[0] == 0
    s.close()
    assert client.delete(f"/api/tracked/{OTHER}", params={"forever": "true"}, headers=H).status_code == 404


# --- archive ---------------------------------------------------------------------------------------


def _calendar(client) -> set[str]:
    r = client.get("/api/calendar", params={"from": iso(NOW - timedelta(days=1)), "to": iso(NOW + timedelta(days=30))})
    return {e["uid"] for e in r.json()["events"]}


def test_archive_by_hand(client):
    track(client, LIVE, status="registered")
    track(client, OTHER)
    assert _calendar(client) == {LIVE, OTHER}
    t = patch(client, LIVE, archived=True).json()
    assert t["archived_at"] is not None and t["next_action"] is None
    assert uids(client) == [OTHER]
    assert uids(client, archived="true") == sorted([LIVE, OTHER])
    assert _calendar(client) == {OTHER}
    # still tracked: its page shows the tracking, the listing its status
    assert client.get(f"/api/hackathons/{LIVE}").json()["tracking"]["archived_at"] == t["archived_at"]
    assert next(i for i in client.get("/api/hackathons").json()["items"]
                if i["uid"] == LIVE)["tracked_status"] == "registered"
    assert patch(client, LIVE, archived=False).json()["archived_at"] is None
    assert uids(client) == sorted([LIVE, OTHER])


def test_archive_every_finished_one(client):
    track(client, LIVE, status="submitted")
    track(client, OVER, status="submitted")
    track(client, OTHER, status="lost")
    r = client.post("/api/tracked/archive-finished", headers=H)
    assert r.status_code == 200 and sorted(r.json()["archived"]) == [OTHER, OVER]
    assert uids(client) == [LIVE]
    assert client.post("/api/tracked/archive-finished", headers=H).json() == {"archived": []}


# --- notes and to-dos ----------------------------------------------------------------------------


def test_a_multi_line_note_is_one_entry(client):
    track(client, LIVE)
    t = client.post(f"/api/tracked/{LIVE}/notes", json={"text": "agenda:\n- slides\n- demo"}, headers=H).json()
    assert [(n["text"], n["edited_at"], n["can_edit"]) for n in t["note_entries"]] == [
        ("agenda:\n- slides\n- demo", None, True)]
    assert t["notes"].endswith(" UTC] agenda:\n- slides\n- demo")  # the old field is unchanged


def test_notes_edit_and_delete(client):
    track(client, LIVE)
    track(client, OTHER)
    nid = client.post(f"/api/tracked/{LIVE}/notes", json={"text": "first"}, headers=H).json()["note_entries"][0]["id"]
    other = client.post(f"/api/tracked/{OTHER}/notes", json={"text": "o"}, headers=H).json()["note_entries"][0]["id"]
    r = client.patch(f"/api/tracked/{LIVE}/notes/{nid}", json={"text": "first, fixed"}, headers=H)
    assert r.status_code == 200
    n = r.json()["note_entries"][0]
    assert (n["id"], n["text"]) == (nid, "first, fixed") and n["edited_at"] is not None
    assert r.json()["notes"].endswith("] first, fixed")
    assert client.patch(f"/api/tracked/{LIVE}/notes/{nid}", json={"text": "  "}, headers=H).status_code == 400
    assert client.patch(f"/api/tracked/{LIVE}/notes/{other}", json={"text": "x"}, headers=H).status_code == 404
    assert client.delete(f"/api/tracked/{LIVE}/notes/{other}", headers=H).status_code == 404
    r = client.delete(f"/api/tracked/{LIVE}/notes/{nid}", headers=H)
    assert r.status_code == 200 and r.json()["note_entries"] == [] and r.json()["notes"] == ""
    assert client.delete(f"/api/tracked/{LIVE}/notes/{nid}", headers=H).status_code == 404


def test_todos_edit(client):
    track(client, LIVE)
    t = client.post(f"/api/tracked/{LIVE}/todos", json={"text": "slides"}, headers=H).json()
    item = t["checklist"][0]["id"]
    due = NOW + timedelta(days=1)
    r = client.patch(f"/api/tracked/{LIVE}/todos/{item}", json={"text": "final slides", "due_at": iso(due)}, headers=H)
    assert r.status_code == 200
    assert r.json()["checklist"][0] == {"id": item, "text": "final slides", "done": False, "due_at": iso(due),
                                        "assignee_id": None}
    r = client.patch(f"/api/tracked/{LIVE}/todos/{item}", json={"done": True, "due_at": None}, headers=H)
    assert r.json()["checklist"][0] == {"id": item, "text": "final slides", "done": True, "due_at": None,
                                        "assignee_id": None}
    assert client.patch(f"/api/tracked/{LIVE}/todos/{item}", json={"text": " "}, headers=H).status_code == 400
    assert client.patch(f"/api/tracked/{LIVE}/todos/{item}", json={}, headers=H).status_code == 200
    assert client.patch(f"/api/tracked/{LIVE}/todos/{item + 9}", json={"text": "x"}, headers=H).status_code == 404


# --- teammates with "/" in the name ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["AC/DC", "a/b/c", "100% sure", "Ravi?", "#1 fan", "..", "x%2Fy"])
def test_any_teammate_name_can_be_removed(client, name):
    track(client, LIVE)
    assert client.post(f"/api/tracked/{LIVE}/team", json={"name": name}, headers=H).json()["team"] == [name]
    r = client.delete(f"/api/tracked/{LIVE}/team", params={"name": name}, headers=H)
    assert r.status_code == 200 and r.json()["team"] == []
    assert client.delete(f"/api/tracked/{LIVE}/team", params={"name": name}, headers=H).status_code == 404


def test_the_path_form_takes_a_slash_too(client):
    track(client, LIVE)
    client.post(f"/api/tracked/{LIVE}/team", json={"name": "AC/DC"}, headers=H)
    r = client.delete(f"/api/tracked/{LIVE}/team/AC%2FDC", headers=H)
    assert r.status_code == 200 and r.json()["team"] == []


# --- portfolio ---------------------------------------------------------------------------------


def test_portfolio_json_and_markdown(client):
    track(client, OVER, status="won")
    patch(client, OVER, placement="1st place", prize_won="$500", demo_url="https://demo.example/x")
    client.post(f"/api/tracked/{OVER}/team", json={"name": "Asha"}, headers=H)
    track(client, LIVE, status="submitted")  # not over
    r = client.get("/api/portfolio")
    assert r.status_code == 200
    [e] = r.json()["items"]
    assert (e["uid"], e["title"], e["placement"], e["prize_won"], e["team"], e["links"]) == (
        OVER, "Over | Jam", "1st place", "$500", ["Asha"], {"demo": "https://demo.example/x"})
    md = client.get("/api/portfolio", params={"format": "md"})
    assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
    assert "| [Over \\| Jam](https://devpost.com/over) |" in md.text
    client.delete(f"/api/tracked/{OVER}", headers=H)
    assert client.get("/api/portfolio").json()["items"] == []  # the trash isn't in it
    assert client.get("/api/portfolio", params={"format": "pdf"}).status_code == 422


def test_portfolio_needs_a_user(tmp_path):
    path = tmp_path / "o.db"
    Store(path).close()
    app = create_app(path, auth=AuthConfig(mode="oauth", session_secret="x" * 32))
    assert TestClient(app).get("/api/portfolio").status_code == 401


# --- in a workspace: only a note's author or an owner changes it --------------------------------


def _user(path, user_id: str) -> TestClient:
    s = Store(path)
    s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                 (user_id, user_id, user_id, NOW.isoformat()))
    s.db.commit()
    token = accounts.start_session(s.db, user_id, "browser")
    s.close()
    return token


def test_workspace_note_permissions_over_http(db, monkeypatch):
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    tokens = {u: _user(db, u) for u in ("github:1", "github:2", "github:3")}
    s = Store(db)
    with s.db:
        wid = s.db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES ('T', 'github:1', 't')"
                           ).lastrowid
        for u, role in (("github:1", "owner"), ("github:2", "editor"), ("github:3", "editor")):
            s.db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (?,?,?,'t')",
                         (wid, u, role))
    Tracker(s.db, Scope.workspace(wid), actor_id="github:1").track(LIVE)
    s.close()
    # what agent (b)'s workspace_id parameter will do: this request's board is the workspace
    monkeypatch.setattr(deps.View, "tracker", property(
        lambda self: Tracker(self.store.db, Scope.workspace(wid), actor_id=self.user_id, migrate=False)))
    app = create_app(db, auth=AuthConfig(mode="oauth", session_secret="x" * 32))
    owner, bob, carol = (TestClient(app, cookies={SESSION_COOKIE: tokens[u]})
                         for u in ("github:1", "github:2", "github:3"))
    t = bob.post(f"/api/tracked/{LIVE}/notes", json={"text": "bob's"}, headers=H).json()
    nid = t["note_entries"][0]["id"]
    assert t["note_entries"][0]["can_edit"] is True and t["note_entries"][0]["author_id"] == "github:2"
    seen = {who: c.get("/api/tracked").json()[0]["note_entries"][0]["can_edit"]
            for who, c in (("owner", owner), ("carol", carol))}
    assert seen == {"owner": True, "carol": False}
    r = carol.patch(f"/api/tracked/{LIVE}/notes/{nid}", json={"text": "carol"}, headers=H)
    assert r.status_code == 403 and "author" in r.json()["detail"]
    assert carol.delete(f"/api/tracked/{LIVE}/notes/{nid}", headers=H).status_code == 403
    assert bob.patch(f"/api/tracked/{LIVE}/notes/{nid}", json={"text": "bob, edited"}, headers=H).status_code == 200
    assert owner.patch(f"/api/tracked/{LIVE}/notes/{nid}", json={"text": "owner"}, headers=H).status_code == 200
    assert owner.delete(f"/api/tracked/{LIVE}/notes/{nid}", headers=H).json()["note_entries"] == []


# --- export and import carry it all ------------------------------------------------------------------


def test_export_import_round_trip_keeps_tracking_depth(client, db):
    track(client, OVER, status="won")
    patch(client, OVER, placement="2nd", prize_won="$50", payout_status="pending",
          results_at="2026-11-20T12:00:00Z", demo_url="https://demo.example/x", archived=True)
    nid = client.post(f"/api/tracked/{OVER}/notes", json={"text": "a\nb"}, headers=H).json()["note_entries"][0]["id"]
    client.patch(f"/api/tracked/{OVER}/notes/{nid}", json={"text": "a\nb, edited"}, headers=H)
    track(client, LIVE, status="rejected")
    client.delete(f"/api/tracked/{LIVE}", headers=H)
    s = Store(db)
    data = userdata.export_user(s.db, "local")
    userdata.import_user(s.db, data, "github:9")
    copy = Tracker(s.db, Scope.user("github:9"))
    t = copy.all(include_archived=True)[0]
    assert (t.status.value, t.placement, t.prize_won, t.payout_status, t.demo_url) == (
        "won", "2nd", "$50", "pending", "https://demo.example/x")
    assert t.results_at == datetime(2026, 11, 20, 12, tzinfo=UTC) and t.archived_at is not None
    assert [(n.text, n.edited_at is not None) for n in t.note_entries] == [("a\nb, edited", True)]
    assert [x.uid for x in copy.trash()] == [LIVE] and copy.trash()[0].status.value == "rejected"
    s.close()


def test_deleting_the_account_deletes_the_trash_and_outcome_too(client, db):
    track(client, OVER, status="won")
    patch(client, OVER, placement="2nd", prize_won="$50", payout_status="pending", archived=True)
    track(client, LIVE)
    client.post(f"/api/tracked/{LIVE}/notes", json={"text": "gone soon"}, headers=H)
    client.delete(f"/api/tracked/{LIVE}", headers=H)
    s = Store(db)
    with s.db:
        s.db.execute("INSERT INTO notify_sent (user_id, key, channel, sent_at) VALUES ('local', ?, 'email', ?)",
                     (f"payout:{OVER}", "2026-11-25T00:00:00Z"))
    userdata.delete_user(s.db, "local")
    for table, col, who in (("tracked", "scope_id", "u:local"), ("tracked_notes", "scope_id", "u:local"),
                            ("tracked_status_history", "scope_id", "u:local"), ("notify_sent", "user_id", "local")):
        assert s.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", (who,)).fetchone()[0] == 0, table
    s.close()

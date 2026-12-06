"""Phase 9.5: your stats (``GET /api/stats``, ``logr stats``, the Stats page).

Counted from one board: the signed-in user's own, or a workspace they are a
member of (``workspace_id``, through ``scopes.scope_for``; anyone else gets
404). Another user's tracking never counts, whatever they track. The outcome
columns (placement, prize won, payout) come from migration step 7 and are NULL
until someone records an outcome, which must not break anything. The answer
costs a fixed number of SQL statements however much is tracked.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from logr import accounts, cli, manual, stats, tracking
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider
from logr.models import Hackathon, Source
from logr.scopes import Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Status, Tracker

ALICE, BOB, CAROL = "github:1", "github:2", "github:3"
NOW = datetime(2026, 12, 5, 9, tzinfo=UTC)
# The statements one GET /api/stats may run, whatever is tracked (docs/API.md):
# opening the database (journal mode, two schema-version checks), the session
# with its user, the timezone preference, and the stats' own two (tracked rows
# with their listings; the status history). A workspace adds its membership check.
BUDGET = 7


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class Clock:
    """``tracking.utcnow``: each status change happens when the test says."""

    def __init__(self) -> None:
        self.now = at("2026-01-01T00:00")

    def __call__(self) -> datetime:
        return self.now


def hk(source: Source, sid: str, title: str, themes: list[str], **kw) -> Hackathon:
    return Hackathon(source=source, source_id=sid, title=title, url=f"https://{sid}.example", themes=themes,
                     submission_deadline=at("2027-03-01T00:00"), **kw)


LISTINGS = [
    hk(Source.DEVPOST, "alpha", "Alpha Hack", ["AI", "Health"]),
    hk(Source.DEVFOLIO, "beta", "Beta Jam", ["ai", "Web3"]),
    hk(Source.UNSTOP, "gamma", "Gamma Quest", ["Fintech"]),
    hk(Source.DEVPOST, "delta", "Delta Build", ["AI"]),
    hk(Source.DEVPOST, "eps", "Epsilon", ["Climate"]),
    hk(Source.DEVPOST, "zeta", "Zeta Trash", ["Trashtheme"]),
    hk(Source.HACK2SKILL, "bobonly", "Bobs Secret Hack", ["Bobtheme"]),
    hk(Source.LUMA, "team", "Team Night", ["Teamtheme"]),
]


def outcome(db: sqlite3.Connection, scope: Scope, uid: str, **cols: str | None) -> None:
    """Record an outcome the way agent (c)'s API will: the step-7 columns."""
    sets = ", ".join(f"{k} = ?" for k in cols)
    with db:
        db.execute(f"UPDATE tracked SET {sets} WHERE scope_id = ? AND uid = ?", (*cols.values(), scope.key, uid))


def walk(tr: Tracker, clock: Clock, uid: str, *steps: tuple[str, Status]) -> None:
    """Track ``uid`` and move it through ``steps`` (when, status); the first step tracks it."""
    (when, first), *rest = steps
    clock.now = at(when)
    tr.track(uid, first)
    for when, status in rest:
        clock.now = at(when)
        tr.set_status(uid, status)


def workspace(db: sqlite3.Connection, members: dict[str, str]) -> int:
    with db:
        wid = db.execute("INSERT INTO workspaces (name, created_by, created_at) VALUES ('Team', ?, ?)",
                         (next(iter(members)), "2026-11-01T00:00:00Z")).lastrowid
        for user, role in members.items():
            db.execute("INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) VALUES (?,?,?,?)",
                       (wid, user, role, "2026-11-01T00:00:00Z"))
    assert wid is not None
    return wid


def oauth() -> AuthConfig:
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    return AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh})


def add_user(db: sqlite3.Connection, user_id: str) -> str:
    with db:
        db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                   (user_id, "github", user_id, user_id, "2026-01-01T00:00:00Z"))
    return accounts.start_session(db, user_id)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Alice's board with a won, a lost, a withdrawn and two interested
    hackathons (one moved back from registered) and one in the trash; Bob's
    board with a richer record of his own on some of the same hackathons; a
    workspace of Alice (viewer) and Carol (owner)."""
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    clock = Clock()
    monkeypatch.setattr(tracking, "utcnow", clock)
    monkeypatch.setattr(stats, "utcnow", lambda: NOW)
    path = tmp_path / "s.db"
    s = Store(path)
    s.upsert_many(LISTINGS)
    db = s.db
    tokens = {u: add_user(db, u) for u in (ALICE, BOB, CAROL)}
    a = Tracker(db, Scope.user(ALICE))
    walk(a, clock, "devpost:alpha", ("2026-09-10T10:00", Status.INTERESTED), ("2026-09-12T10:00", Status.REGISTERED),
         ("2026-09-20T10:00", Status.SUBMITTED), ("2026-10-02T10:00", Status.WON))
    # submitted at 20:00 UTC on 31 October: 1 November in Kolkata
    walk(a, clock, "devfolio:beta", ("2026-10-05T10:00", Status.REGISTERED), ("2026-10-31T20:00", Status.SUBMITTED),
         ("2026-11-20T10:00", Status.LOST))
    walk(a, clock, "unstop:gamma", ("2026-11-03T10:00", Status.REGISTERED), ("2026-11-10T10:00", Status.WITHDRAWN))
    # registered by mistake and moved back: not entered
    walk(a, clock, "devpost:delta", ("2026-11-15T10:00", Status.INTERESTED), ("2026-11-16T10:00", Status.REGISTERED),
         ("2026-11-16T10:05", Status.INTERESTED))
    walk(a, clock, "devpost:eps", ("2026-11-20T10:00", Status.INTERESTED))
    # in the trash (Phase 9.4 untrack): not counted at all
    walk(a, clock, "devpost:zeta", ("2026-11-01T10:00", Status.REGISTERED), ("2026-11-02T10:00", Status.WON))
    outcome(db, Scope.user(ALICE), "devpost:zeta", deleted_at="2026-11-30T00:00:00Z", prize_won="$77,777",
            placement="Trash place")
    outcome(db, Scope.user(ALICE), "devpost:alpha", placement="1st", prize_won="$1,500", payout_status="paid",
            results_at="2026-10-02T10:00:00Z")
    outcome(db, Scope.user(ALICE), "devfolio:beta", placement="Top 10", prize_won="₹10,000",
            payout_status="pending", results_at="2026-11-20T10:00:00Z")
    b = Tracker(db, Scope.user(BOB))
    walk(b, clock, "devpost:alpha", ("2026-09-01T10:00", Status.REGISTERED), ("2026-09-02T10:00", Status.WON))
    outcome(db, Scope.user(BOB), "devpost:alpha", placement="Bobs 2nd", prize_won="$9,999", payout_status="paid")
    walk(b, clock, "hack2skill:bobonly", ("2026-06-01T10:00", Status.SUBMITTED))
    walk(b, clock, "unstop:gamma", ("2026-11-03T10:00", Status.SUBMITTED), ("2026-11-04T10:00", Status.LOST))
    wid = workspace(db, {CAROL: "owner", ALICE: "viewer"})
    w = Tracker(db, Scope.workspace(wid), actor_id=CAROL)
    walk(w, clock, "luma:team", ("2026-11-05T10:00", Status.REGISTERED), ("2026-11-25T10:00", Status.SUBMITTED))
    s.close()
    app = create_app(path, auth=oauth())
    clients = {u: TestClient(app, cookies={"logr_session": t}) for u, t in tokens.items()}
    clients[None] = TestClient(app)
    return path, clients, wid


def month(body: dict, m: str) -> tuple[int, int, int]:
    row = next(x for x in body["months"] if x["month"] == m)
    return row["entered"], row["submitted"], row["finished"]


def test_stats_count_your_own_board(world):
    _, clients, _ = world
    r = clients[ALICE].get("/api/stats", params={"tz": "UTC"})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    body = r.json()
    assert body["scope"] == "user" and body["workspace_id"] is None and body["tz"] == "UTC"
    assert body["total"] == 5  # the trashed one isn't counted
    by_status = {x["status"]: x["count"] for x in body["by_status"]}
    assert by_status == {s.value: {"won": 1, "lost": 1, "withdrawn": 1, "interested": 2}.get(s.value, 0)
                         for s in Status}
    assert [x["status"] for x in body["by_status"]] == [s.value for s in Status]  # pipeline order
    # entered: reached registered or later (withdrawn after registering counts; moved back doesn't)
    assert (body["entered"], body["submitted"], body["finished"]) == (3, 2, 3)
    assert body["submission_rate"] == pytest.approx(2 / 3)
    assert body["wins"] == 1


def test_months_are_counted_in_the_users_timezone(world):
    _, clients, _ = world
    utc = clients[ALICE].get("/api/stats", params={"tz": "UTC"}).json()
    assert [m["month"] for m in utc["months"]] == [f"2026-{i:02d}" for i in range(1, 13)]  # 12 by default
    assert month(utc, "2026-09") == (1, 1, 0)
    assert month(utc, "2026-10") == (1, 1, 1)  # beta entered and submitted; alpha won
    assert month(utc, "2026-11") == (1, 0, 2)  # gamma entered; beta lost, gamma withdrawn
    assert month(utc, "2026-12") == (0, 0, 0)
    kolkata = clients[ALICE].get("/api/stats", params={"tz": "Asia/Kolkata"}).json()
    assert kolkata["tz"] == "Asia/Kolkata"
    assert month(kolkata, "2026-10") == (1, 0, 1) and month(kolkata, "2026-11") == (1, 1, 2)
    # without ?tz: the user's tz preference
    s = Store(world[0])
    Preferences(s.db, ALICE).set("tz", "Asia/Kolkata")
    s.close()
    pref = clients[ALICE].get("/api/stats").json()
    assert pref["tz"] == "Asia/Kolkata" and pref["months"] == kolkata["months"]
    short = clients[ALICE].get("/api/stats", params={"tz": "UTC", "months": 3}).json()
    assert [m["month"] for m in short["months"]] == ["2026-10", "2026-11", "2026-12"]


def test_wins_placements_and_prize_money(world):
    _, clients, _ = world
    body = clients[ALICE].get("/api/stats", params={"tz": "UTC"}).json()
    assert [(p["uid"], p["title"], p["status"], p["placement"], p["prize_won"], p["payout_status"])
            for p in body["placements"]] == [
        ("devfolio:beta", "Beta Jam", "lost", "Top 10", "₹10,000", "pending"),  # latest results first
        ("devpost:alpha", "Alpha Hack", "won", "1st", "$1,500", "paid"),
    ]
    assert body["placements"][0]["results_at"] == "2026-11-20T10:00:00Z"
    prizes = body["prizes"]
    assert prizes["totals"] == [{"currency": "INR", "amount": 10000}, {"currency": "USD", "amount": 1500}]
    assert prizes["approx_usd"] == pytest.approx(1500 + 10000 * stats.RATES_TO_USD["INR"])
    assert (prizes["pending"], prizes["paid"], prizes["unparsed"]) == (1, 1, 0)


def test_sources_and_themes_you_enter_most(world):
    _, clients, _ = world
    body = clients[ALICE].get("/api/stats", params={"tz": "UTC"}).json()
    # only hackathons entered: alpha (devpost), beta (devfolio), gamma (unstop); "AI" and "ai" are one theme
    assert body["sources"] == [{"name": "devfolio", "count": 1}, {"name": "devpost", "count": 1},
                               {"name": "unstop", "count": 1}]
    assert body["themes"] == [{"name": "AI", "count": 2}, {"name": "Fintech", "count": 1},
                              {"name": "Health", "count": 1}, {"name": "Web3", "count": 1}]


def test_other_users_data_is_never_counted(world):
    _, clients, _ = world
    alice = clients[ALICE].get("/api/stats", params={"tz": "UTC"}).text
    for bobs in ("Bobtheme", "Bobs Secret Hack", "hack2skill", "9,999", "9999", "Bobs 2nd", "Teamtheme", "Trash"):
        assert bobs not in alice, bobs
    bob = clients[BOB].get("/api/stats", params={"tz": "UTC"}).json()
    # alpha won, bobonly submitted, gamma lost: all three entered and submitted
    assert bob["total"] == 3 and bob["wins"] == 1 and (bob["entered"], bob["submitted"], bob["finished"]) == (3, 3, 2)
    assert [p["placement"] for p in bob["placements"]] == ["Bobs 2nd"]
    assert bob["prizes"]["totals"] == [{"currency": "USD", "amount": 9999}]
    assert {t["name"] for t in bob["themes"]} == {"AI", "Health", "Bobtheme", "Fintech"}
    for alices in ("Beta Jam", "Top 10", "10,000", "1,500"):
        assert alices not in json.dumps(bob, ensure_ascii=False), alices


def test_nothing_tracked_and_no_outcomes_yet(world):
    _, clients, _ = world
    s = Store(world[0])
    token = add_user(s.db, "github:9")
    Tracker(s.db, Scope.user("github:9")).track("devpost:eps")  # interested only: nothing entered
    s.close()
    c = clients[None]
    c.cookies.set("logr_session", token)
    body = c.get("/api/stats", params={"tz": "UTC"}).json()
    assert body["total"] == 1 and (body["entered"], body["submitted"], body["finished"]) == (0, 0, 0)
    assert body["submission_rate"] is None and body["wins"] == 0
    assert body["placements"] == [] and body["sources"] == [] and body["themes"] == []
    assert body["prizes"] == {"totals": [], "approx_usd": None, "unparsed": 0, "pending": 0, "paid": 0}
    assert all(month(body, m["month"]) == (0, 0, 0) for m in body["months"])


def test_a_won_hackathon_without_an_outcome_and_a_prize_without_an_amount(world):
    path, clients, _ = world
    s = Store(path)
    outcome(s.db, Scope.user(ALICE), "devpost:alpha", placement=None, prize_won=None, payout_status=None,
            results_at=None)
    outcome(s.db, Scope.user(ALICE), "devfolio:beta", prize_won="Swag and an internship interview",
            results_at="not a date")
    s.close()
    body = clients[ALICE].get("/api/stats", params={"tz": "UTC"}).json()
    assert body["wins"] == 1
    # a win shows even with nothing recorded about it
    assert [(p["uid"], p["placement"], p["prize_won"], p["results_at"]) for p in body["placements"]] == [
        ("devfolio:beta", "Top 10", "Swag and an internship interview", None),
        ("devpost:alpha", None, None, None)]
    assert body["prizes"] == {"totals": [], "approx_usd": None, "unparsed": 1, "pending": 1, "paid": 0}


def test_a_workspace_board_for_its_members_only(world, monkeypatch):
    _, clients, wid = world
    for who in (ALICE, CAROL):  # a viewer may read it
        r = clients[who].get("/api/stats", params={"workspace_id": wid, "tz": "UTC"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["scope"] == "workspace" and body["workspace_id"] == wid
        assert body["total"] == 1 and (body["entered"], body["submitted"]) == (1, 1)
        assert body["themes"] == [{"name": "Teamtheme", "count": 1}]
    for who, ws in ((BOB, wid), (ALICE, wid + 1), (ALICE, 0)):  # not a member, no such workspace
        r = clients[who].get("/api/stats", params={"workspace_id": ws})
        assert r.status_code in (404, 422) and "Teamtheme" not in r.text, (who, ws)
    assert clients[BOB].get("/api/stats", params={"workspace_id": wid}).status_code == 404
    monkeypatch.setenv("LOGR_WORKSPACES", "off")
    assert clients[ALICE].get("/api/stats", params={"workspace_id": wid}).status_code == 404


def test_a_listing_someone_else_added_by_hand_shows_no_title_or_themes(world, monkeypatch):
    # Carol tracks a hackathon only she can see (Phase 8.4) on the shared board:
    # its outcome counts for the workspace, but Alice doesn't get its details.
    path, clients, wid = world
    monkeypatch.setattr(tracking, "utcnow", lambda: at("2026-11-26T10:00"))
    s = Store(path)
    mine = hk(Source.MANUAL, "carols", "Carols Private Hack", ["Carolstheme"], owner=f"u:{CAROL}")
    s.upsert_many([mine])
    Tracker(s.db, Scope.workspace(wid), actor_id=CAROL).track(mine.uid, Status.WON)
    # Phase 9 review: tracking it there made it the workspace's (logr.manual); one still Carol's (a board
    # from before that rule) is what this is about
    assert s.get(mine.uid).owner == Scope.workspace(wid).key
    with s.db:
        manual.hand_to(s.db, mine.uid, f"u:{CAROL}")
    s.close()
    alice = clients[ALICE].get("/api/stats", params={"workspace_id": wid, "tz": "UTC"}).json()
    assert [(p["uid"], p["title"]) for p in alice["placements"]] == [(mine.uid, None)]
    assert "Carols" not in json.dumps(alice) and {t["name"] for t in alice["themes"]} == {"Teamtheme"}
    assert {c["name"]: c["count"] for c in alice["sources"]} == {"luma": 1, "manual": 1}
    carol = clients[CAROL].get("/api/stats", params={"workspace_id": wid, "tz": "UTC"}).json()
    assert [p["title"] for p in carol["placements"]] == ["Carols Private Hack"]


def test_bad_parameters_and_signed_out(world):
    _, clients, _ = world
    c = clients[ALICE]
    assert c.get("/api/stats", params={"tz": "Mars/Olympus"}).status_code == 400
    assert c.get("/api/stats", params={"months": 0}).status_code == 422
    assert c.get("/api/stats", params={"months": 61}).status_code == 422
    assert len(c.get("/api/stats", params={"months": 60}).json()["months"]) == 60
    assert clients[None].get("/api/stats").status_code == 401


def test_stats_run_a_fixed_number_of_statements(world, monkeypatch):
    path, clients, wid = world
    log: list[str] = []
    real = sqlite3.connect

    def connect(*a, **kw):
        conn = real(*a, **kw)
        conn.set_trace_callback(log.append)
        return conn

    def count(**params) -> int:
        clients[ALICE].get("/api/stats", params=params)  # warm (session touch, first migrate check)
        log.clear()
        r = clients[ALICE].get("/api/stats", params=params)
        assert r.status_code == 200, r.text
        return len(log)

    monkeypatch.setattr(sqlite3, "connect", connect)
    few = count()
    s = Store(path)
    tr = Tracker(s.db, Scope.user(ALICE))
    extra = [hk(Source.DEVPOST, f"many{i}", f"Many {i}", [f"t{i % 7}"]) for i in range(60)]
    s.upsert_many(extra)
    for h in extra:
        tr.track(h.uid, Status.REGISTERED)
        tr.set_status(h.uid, Status.SUBMITTED)
        tr.set_status(h.uid, Status.LOST)
        outcome(s.db, Scope.user(ALICE), h.uid, placement="Top 50", prize_won="$10")
    s.close()
    many = count()
    assert many == few <= BUDGET, "\n".join(log)
    assert count(tz="UTC") < few  # no preference read when the client names a timezone
    assert count(workspace_id=str(wid)) <= BUDGET + 1  # plus the membership check


# --- the CLI -----------------------------------------------------------------------------------


@pytest.fixture
def local_db(tmp_path, monkeypatch):
    monkeypatch.delenv("LOGR_TZ", raising=False)
    clock = Clock()
    monkeypatch.setattr(tracking, "utcnow", clock)
    monkeypatch.setattr(stats, "utcnow", lambda: NOW)
    path = tmp_path / "l.db"
    s = Store(path)
    s.upsert_many(LISTINGS)
    tr = Tracker(s.db, Scope.user(tracking.LOCAL_USER))
    walk(tr, clock, "devpost:alpha", ("2026-09-10T10:00", Status.REGISTERED), ("2026-09-20T10:00", Status.SUBMITTED),
         ("2026-10-02T10:00", Status.WON))
    walk(tr, clock, "devfolio:beta", ("2026-10-05T10:00", Status.REGISTERED), ("2026-10-31T20:00", Status.SUBMITTED))
    walk(tr, clock, "unstop:gamma", ("2026-11-03T10:00", Status.INTERESTED))
    outcome(s.db, Scope.user(tracking.LOCAL_USER), "devpost:alpha", placement="1st", prize_won="$1,500",
            payout_status="pending")
    # someone else's board in the same file never counts
    other = Tracker(s.db, Scope.user("github:5"))
    walk(other, clock, "hack2skill:bobonly", ("2026-11-03T10:00", Status.WON))
    s.close()
    return path


def test_cli_stats_prints_the_same_numbers(local_db, capsys):
    assert cli.main(["--db", str(local_db), "--tz", "UTC", "stats"]) == 0
    out = capsys.readouterr().out
    assert "3 tracked" in out
    assert "Entered 2 · submitted 2 · finished 1 · submission rate 100% (2 of 2)" in out
    lines = out.splitlines()
    assert any(ln.split() == ["2026-10", "1", "1", "1"] for ln in lines), out
    assert any(ln.split() == ["2026-09", "1", "1", "0"] for ln in lines), out
    assert "1st" in out and "Alpha Hack" in out and "$1,500" in out and "payout pending" in out
    assert "Prize money: USD 1,500" in out
    assert "Sources you enter most: devfolio 1, devpost 1" in out
    assert "Themes you enter most: AI 2, Health 1, Web3 1" in out
    assert "Bob" not in out and "hack2skill" not in out


def test_cli_stats_json_matches_the_api_shape(local_db, capsys):
    assert cli.main(["--db", str(local_db), "--tz", "Asia/Kolkata", "stats", "--json", "--months", "3"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["tz"] == "Asia/Kolkata" and body["scope"] == "user"
    assert [m["month"] for m in body["months"]] == ["2026-10", "2026-11", "2026-12"]
    assert month(body, "2026-11") == (0, 1, 0)  # 31 Oct 20:00 UTC is November in Kolkata
    assert body["placements"][0]["prize_won"] == "$1,500"


def test_cli_stats_with_nothing_tracked(tmp_path, capsys):
    assert cli.main(["--db", str(tmp_path / "e.db"), "--tz", "UTC", "stats"]) == 0
    out = capsys.readouterr().out
    assert "Nothing tracked yet" in out


def test_status_sets_cover_every_status():
    # A status added later (Phase 9.4) must be placed in the stats' sets on purpose.
    known = stats.ENTERED | stats.SUBMITTED | stats.FINISHED | {"interested", "withdrawn"}
    assert {s.value for s in Status} <= known
    assert stats.SUBMITTED <= stats.ENTERED and "withdrawn" in stats.FINISHED and "interested" not in stats.ENTERED

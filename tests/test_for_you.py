"""Phase 10.4: the "For you" order, recommendations without an LLM.

Each scoring rule has a pair of listings that differ in that one thing, the
worse one with the sooner deadline: without the rule, the deadline order wins.
Then the API, the CLI, the statement budget, the shared cache (which never
holds per-user data) and the offline evaluation."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from logr import accounts, cli, recommend
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider
from logr.catalog import load_listings
from logr.dedupe import Listing
from logr.discovery import NotInterested
from logr.models import Eligibility, Hackathon, Mode, Place, Source
from logr.scopes import Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Note, Status, Tracked, Tracker

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
H = {"X-Requested-With": "logr"}
A, B = "github:1", "github:2"


def hk(sid: str, title: str, themes: tuple[str, ...] = (), days: float = 5, **kw) -> Hackathon:
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=title, url=f"https://devpost.example/{sid}",
                     themes=list(themes), submission_deadline=NOW + timedelta(days=days), **kw)


def tracked(h: Hackathon, status: Status = Status.INTERESTED, notes: int = 0) -> Tracked:
    return Tracked(uid=h.uid, status=status, added_at=NOW, updated_at=NOW,
                   note_entries=[Note(id=i, text="n", created_at=NOW, author_id="me") for i in range(notes)])


def rank(rows: list[Hackathon], *, track: list[tuple[Hackathon, Status, int]] = (), hidden: list[Hackathon] = (),
         prefs: dict[str, str] | None = None) -> recommend.Ranked:
    records = {h.uid: h for h in [*rows, *(t[0] for t in track), *hidden]}
    taste = recommend.taste_of([tracked(h, s, n) for h, s, n in track], records.get, [h.uid for h in hidden],
                               prefs or {})
    return recommend.rank([Listing(h) for h in rows], taste, NOW)


def order(r: recommend.Ranked) -> list[str]:
    return [lst.primary.title for lst in r.rows]


SKILLED = {"skills": "cobol"}  # history enough to rank, matching none of the listings below


# --- each part of the score --------------------------------------------------------------------


def test_your_skills_raise_a_listing():
    a, b = hk("a", "Alpha Jam", ("Gaming",), 1), hk("b", "Beta Jam", ("Rust", "Systems"), 2)
    r = rank([a, b], prefs={"skills": "Rust, design"})
    assert order(r) == ["Beta Jam", "Alpha Jam"]
    assert r.reasons[b.uid][0] == "matches your skill: rust"
    assert order(rank([a, b], prefs={"skills": "Haskell"})) == ["Alpha Jam", "Beta Jam"]


def test_themes_you_engaged_with_raise_a_listing_and_say_how():
    old = hk("old", "Old Ledger Hack", ("Web3", "DeFi"), -40)
    a, b = hk("a", "Alpha Jam", ("Healthcare",), 1), hk("b", "Beta Jam", ("Web3",), 2)
    entered = rank([a, b], track=[(old, Status.SUBMITTED, 0)])
    assert order(entered) == ["Beta Jam", "Alpha Jam"]
    assert entered.reasons[b.uid][0] == "like ones you entered: web3"
    assert rank([a, b], track=[(old, Status.INTERESTED, 0)]).reasons[b.uid][0] == "like ones you track: web3"


def test_how_far_you_went_counts():
    x, y = hk("x", "Ledger Cup", ("Web3",), -40), hk("y", "Glacier Cup", ("Climate",), -40)
    a, b = hk("a", "Alpha Jam", ("Climate",), 1), hk("b", "Beta Jam", ("Web3",), 2)
    r = rank([a, b], track=[(x, Status.SUBMITTED, 0), (y, Status.INTERESTED, 0)])
    assert order(r) == ["Beta Jam", "Alpha Jam"]


def test_notes_count():
    x, y = hk("x", "Ledger Cup", ("Web3",), -40), hk("y", "Glacier Cup", ("Climate",), -40)
    a, b = hk("a", "Alpha Jam", ("Climate",), 1), hk("b", "Beta Jam", ("Web3",), 2)
    r = rank([a, b], track=[(x, Status.INTERESTED, 2), (y, Status.INTERESTED, 0)])
    assert order(r) == ["Beta Jam", "Alpha Jam"]


def test_a_listing_you_may_not_be_eligible_for_goes_down():
    a = hk("a", "Alpha Jam", (), 1, eligibility=Eligibility(students_only=True))
    b = hk("b", "Beta Jam", (), 2)
    r = rank([a, b], prefs=SKILLED | {"profile_student": "no"})
    assert order(r) == ["Beta Jam", "Alpha Jam"] and "you may not be eligible" in r.reasons[a.uid]
    assert order(rank([a, b], prefs=SKILLED | {"profile_student": "yes"})) == ["Alpha Jam", "Beta Jam"]


def test_a_bigger_prize_goes_up():
    a, b = hk("a", "Alpha Jam", (), 1, prize="$100"), hk("b", "Beta Jam", (), 2, prize="$10,000")
    r = rank([a, b], prefs=SKILLED)
    assert order(r) == ["Beta Jam", "Alpha Jam"] and "prize ≈ $10,000" in r.reasons[b.uid]


def test_the_mode_you_usually_pick_goes_up():
    past = [(hk(f"p{i}", f"Past {i}", ("Quantum",), -40, mode=Mode.ONLINE), Status.REGISTERED, 0) for i in range(3)]
    a = hk("a", "Alpha Jam", (), 1, mode=Mode.OFFLINE)
    b = hk("b", "Beta Jam", (), 2, mode=Mode.ONLINE)
    r = rank([a, b], track=past)
    assert order(r) == ["Beta Jam", "Alpha Jam"] and "online, like most you track" in r.reasons[b.uid]
    assert order(rank([a, b], track=past[:2])) == ["Alpha Jam", "Beta Jam"], "two aren't a habit yet"


def test_an_event_in_your_country_goes_up():
    a = hk("a", "Alpha Jam", (), 1, mode=Mode.OFFLINE, place=Place(city="Austin", country_code="US"))
    b = hk("b", "Beta Jam", (), 2, mode=Mode.OFFLINE, place=Place(city="Pune", country_code="IN"))
    r = rank([a, b], prefs=SKILLED | {"profile_country": "IN"})
    assert order(r) == ["Beta Jam", "Alpha Jam"] and "in your country" in r.reasons[b.uid]


def test_listings_like_ones_you_hid_go_down():
    gone = hk("gone", "Token Rush", ("Crypto", "NFT"), 3)
    a, b = hk("a", "Alpha Jam", ("Crypto",), 1), hk("b", "Beta Jam", ("Robotics",), 2)
    r = rank([a, b], hidden=[gone])
    assert order(r) == ["Beta Jam", "Alpha Jam"] and r.reasons[a.uid] == ["like ones you hid"]


def test_a_tracked_listing_isnt_recommended_because_of_itself():
    other = hk("other", "Alpha Cup", ("Web3",), 1)
    mine = hk("mine", "Beta Cup", ("Web3",), 2)
    old = hk("old", "Gamma Cup", ("Web3",), -40)
    r = rank([other, mine], track=[(mine, Status.SUBMITTED, 3), (old, Status.INTERESTED, 0)])
    assert order(r) == ["Alpha Cup", "Beta Cup"]  # alike but for being tracked: the deadline decides


def test_without_any_history_it_is_the_deadline_order_with_a_note():
    a, b = hk("a", "Alpha Jam", (), 1, prize="$1"), hk("b", "Beta Jam", ("Rust",), 2, prize="$90,000")
    r = rank([a, b])
    assert order(r) == ["Alpha Jam", "Beta Jam"] and r.reasons == {}
    assert r.note and "deadline" in r.note
    assert rank([a, b], prefs=SKILLED).note is None


def _mixed() -> dict:
    rows = [hk(f"r{i}", f"Row {i} Hack", (("Web3", "AI", "Climate", "Health")[i % 4],), i + 1,
               prize=f"${(i % 5) * 1000}", mode=(Mode.ONLINE, Mode.OFFLINE)[i % 2]) for i in range(12)]
    track = [(hk("t1", "Old AI Cup", ("AI",), -20), Status.WON, 1), (hk("t2", "Old Web3", ("Web3",), -30),
                                                                     Status.INTERESTED, 0)]
    return {"rows": rows, "track": track, "hidden": [hk("h", "Health Hidden", ("Health",), 4)],
            "prefs": {"skills": "python, climate"}}


def test_every_listing_gets_one_to_three_reasons_and_the_order_is_repeatable():
    m = _mixed()
    first = rank(m["rows"], track=m["track"], hidden=m["hidden"], prefs=m["prefs"])
    assert all(1 <= len(first.reasons[lst.primary.uid]) <= 3 for lst in first.rows)
    again = rank(m["rows"], track=m["track"], hidden=m["hidden"], prefs=m["prefs"])
    assert order(again) == order(first) and again.reasons == first.reasons


def test_at_most_three_reasons_the_strongest_first():
    past = [(hk(f"p{i}", f"Past {i}", ("Web3",), -40, mode=Mode.OFFLINE), Status.REGISTERED, 0) for i in range(3)]
    best = hk("best", "Rust Ledger", ("Web3", "Rust"), 2, prize="$5,000", mode=Mode.OFFLINE,
              place=Place(city="Pune", country_code="IN"))
    r = rank([best], track=past, prefs={"skills": "rust", "profile_country": "IN"})
    assert len(r.reasons[best.uid]) == 3 and r.reasons[best.uid][0] == "matches your skill: rust"


def test_the_order_doesnt_depend_on_the_hash_seed():
    code = ("import sys; sys.path.insert(0, 'tests'); import test_for_you as t; m = t._mixed();"
            "r = t.rank(m['rows'], track=m['track'], hidden=m['hidden'], prefs=m['prefs']);"
            "print([(l.primary.uid, round(r.scores[l.primary.uid], 12)) for l in r.rows])")
    outs = {subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True,
                           env=dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH="src")).stdout for seed in "12"}
    assert len(outs) == 1, outs


# --- the API and the CLI ------------------------------------------------------------------------


def oauth() -> AuthConfig:
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    return AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh})


def catalog() -> list[Hackathon]:
    now = datetime.now(UTC)
    return [Hackathon(source=Source.DEVPOST, source_id=sid, title=title, url=f"https://devpost.example/{sid}",
                      themes=list(themes), submission_deadline=now + timedelta(days=days))
            for sid, title, themes, days in [
                ("garden", "Garden Jam", ("Gaming",), 1), ("rusty", "Rusty Forge", ("Rust", "Systems"), 2),
                ("ledger", "Ledger Sprint", ("Web3",), 3), ("clinic", "Clinic Hack", ("Health",), 4),
                ("pastweb", "Past Chain Cup", ("Web3",), -30)]]


@pytest.fixture
def app(tmp_path):
    path = tmp_path / "f.db"
    s = Store(path)
    s.upsert_many(catalog())
    for user in (A, B):
        with s.db:
            s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                         (user, "github", user, user, "2026-01-01T00:00:00Z"))
    tokens = {u: accounts.start_session(s.db, u) for u in (A, B)}
    Preferences(s.db, A).set("skills", "rust")
    Tracker(s.db, Scope.user(B)).track("devpost:pastweb", Status.SUBMITTED)
    s.close()
    app = create_app(path, auth=oauth())
    app.state.clients = {u: TestClient(app, cookies={"logr_session": t}) for u, t in tokens.items()}
    app.state.clients[None] = TestClient(app)
    app.state.path = path
    return app


def got(app, who, query="sort=for_you") -> dict:
    r = app.state.clients[who].get(f"/api/hackathons?{query}")
    assert r.status_code == 200, r.text
    return r.json()


def test_for_you_through_the_api_per_user(app):
    a, b, anon = got(app, A), got(app, B), got(app, None)
    assert [i["uid"] for i in a["items"]][0] == "devpost:rusty"
    assert a["items"][0]["reasons"] == ["matches your skill: rust"] and a["sort_note"] is None
    assert [i["uid"] for i in b["items"]][0] == "devpost:ledger"
    assert b["items"][0]["reasons"][0] == "like ones you entered: web3"
    assert [i["title"] for i in anon["items"]] == ["Garden Jam", "Rusty Forge", "Ledger Sprint", "Clinic Hack"]
    assert "sign in" in anon["sort_note"] and all(i["reasons"] == [] for i in anon["items"])
    plain = got(app, A, "sort=deadline")
    assert plain["sort_note"] is None and all(i["reasons"] == [] for i in plain["items"])


def test_per_user_scores_never_reach_the_shared_cache(app):
    got(app, A)
    got(app, B)  # both sets built; from here nothing per user may change them
    cache = app.state.listings
    builds = cache.builds
    s = Store(app.state.path)
    fresh = {k[0]: load_listings(s, *k[0]) for k in cache._sets}
    s.close()
    for who in (A, B, A):
        got(app, who)
    assert cache.builds == builds
    for k, listings in cache._sets.items():
        def dump(hs):
            return [h.model_dump(exclude={"fetched_at"}) for h in hs]
        assert dump(listings.records) == dump(fresh[k[0]].records)
        assert [dump(lst.all) for lst in listings.groups] == [dump(lst.all) for lst in fresh[k[0]].groups]
        assert all(set(vars(lst)) == {"primary", "others"} for lst in listings.groups)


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


def test_for_you_costs_no_statement_more_than_the_deadline_order(app, sql_log):
    counts = {}
    for sort in ("deadline", "for_you"):
        got(app, B, f"sort={sort}")  # warm: the cache holds every set this order uses
        sql_log.clear()
        got(app, B, f"sort={sort}")
        counts[sort] = list(sql_log)
    assert len(counts["for_you"]) == len(counts["deadline"]), "\n".join(counts["for_you"])
    # 10 each here: the session, the catalog version, the user's own listings, prefs, hidden, the board (3)...
    assert not [q for q in counts["for_you"] if "FROM hackathons" in q and "owner =" not in q]


def test_cli_list_sort_for_you(tmp_path, capsys):
    db = tmp_path / "c.db"
    s = Store(db)
    s.upsert_many(catalog())
    Preferences(s.db).set("skills", "rust")
    NotInterested(s.db).add("devpost:clinic")
    s.close()
    assert cli.main(["--db", str(db), "--tz", "UTC", "list", "--sort", "for-you", "-f", "json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert items[0]["uid"] == "devpost:rusty" and items[0]["reasons"] == ["matches your skill: rust"]
    assert "devpost:clinic" not in [i["uid"] for i in items]
    assert cli.main(["--db", str(db), "--tz", "UTC", "list", "--sort", "for-you"]) == 0
    out = capsys.readouterr().out
    assert out.index("Rusty Forge") < out.index("Garden Jam") and "matches your skill: rust" in out


# --- the evaluation (docs/PLAN.md 10.4) ----------------------------------------------------------


def _eval_module():
    spec = importlib.util.spec_from_file_location("eval_for_you", ROOT / "scripts" / "eval_for_you.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["eval_for_you"] = mod  # its dataclass looks itself up there
    spec.loader.exec_module(mod)
    return mod


def test_for_you_beats_the_deadline_order_for_users_with_clear_tastes(tmp_path):
    ev = _eval_module()
    db = tmp_path / "e.db"
    ev.seed_synthetic(db, users=6, seed=7)
    s = Store(db)
    results = ev.evaluate(s)
    s.close()
    assert len(results) == 6 and all(r.held_out == 10 for r in results)
    for_you, deadline = sum(r.hits_for_you for r in results), sum(r.hits_deadline for r in results)
    assert for_you > deadline + 10, (for_you, deadline)

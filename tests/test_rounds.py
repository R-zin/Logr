"""Phase 10.3: Hack2skill rounds read from a tracked event's public page.

Every page is fetched through ``ingest_policy.fetch_text`` over a fake site
(``Site`` + a fake resolver) and read by ``FakeExtractor``: never the network,
never a real model."""

from __future__ import annotations

import functools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_netguard import PUBLIC, resolver
from test_netguard_fetch import Site, html

from logr import cli, extract, ingest_policy, limits, rounds, scheduler
from logr.extract import Extraction, FakeExtractor, RoundValue
from logr.http import Http
from logr.models import Hackathon, Round, RoundKind, Source
from logr.scopes import Scope
from logr.store import DATE_CHANGE_SQL, Store
from logr.sync import sync
from logr.tracking import Tracker

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
ME = "local"
KEY = "CodeVerse rounds"
IDEA = "Idea Submission: 10 Dec 2026 10:00 to 20 Dec 2026 23:59 IST"
FINALE = "Grand Finale on 9 Jan 2027"
PAGE = f"<h1>CodeVerse 2026</h1><h2>{KEY}</h2><ul><li>{IDEA}</li><li>{FINALE}</li></ul>"


@pytest.fixture(autouse=True)
def _fresh_robots():
    ingest_policy.clear_robots_cache()
    yield
    ingest_policy.clear_robots_cache()


def h2s(sid: str = "codeverse", **kw) -> Hackathon:
    data = {"source": Source.HACK2SKILL, "source_id": sid, "title": f"CodeVerse {sid}",
            "url": f"https://hack2skill.com/event/{sid}", "registration_closes_at": NOW + timedelta(days=3)}
    return Hackathon(**(data | kw))


def rv(name: str, starts: str | None, ends: str | None, evidence: str, **kw) -> RoundValue:
    return RoundValue(name=name, starts=starts, ends=ends, evidence=evidence, **({"tz": "Asia/Kolkata",
                                                                                 "tz_source": "stated"} | kw))


def reading(*rs: RoundValue, key: str = KEY) -> FakeExtractor:
    return FakeExtractor({key: Extraction(is_hackathon=True, reason="an event page", rounds=list(rs))})


IDEA_RV = rv("Idea Submission", "2026-12-10 10:00", "2026-12-20 23:59", IDEA)
FINALE_RV = rv("Grand Finale", "2027-01-09", None, FINALE, tz=None, tz_source="unknown")


def site(pages: dict[str, str | httpx.Response] | None = None, sid: str = "codeverse") -> Site:
    out: dict[str, httpx.Response] = {"hack2skill.com/robots.txt": httpx.Response(404)}
    for path, body in (pages if pages is not None else {f"/event/{sid}": PAGE}).items():
        out["hack2skill.com" + path] = body if isinstance(body, httpx.Response) else html(body)
    return Site(out)


def pages(s: Site) -> list[str]:
    """The event pages requested (robots.txt aside)."""
    return [r.url.raw_path.decode() for r in s.requests if not r.url.path.endswith("/robots.txt")]


def run(store: Store, s: Site, ex, now: datetime = NOW, **kw) -> rounds.Report:
    return rounds.run(store, now, ex, transport=s, resolver=resolver(PUBLIC), **kw)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "r.db")
    s.upsert_many([h2s()])
    Tracker(s.db, Scope.user(ME)).track("hack2skill:codeverse")
    yield s
    s.close()


def row(store: Store, uid: str = "hack2skill:codeverse"):
    """(last checked, next check, last outcome) of a listing's round check, or None."""
    r = store.db.execute("SELECT last_checked_at, next_check_at, last_outcome FROM round_checks WHERE uid=?",
                         (uid,)).fetchone()
    when = lambda v: datetime.fromisoformat(v) if v else None  # noqa: E731
    return None if r is None else (when(r[0]), when(r[1]), r[2])


def moved_rows(store: Store) -> list[tuple]:
    return [tuple(r) for r in store.db.execute(
        f"SELECT uid, field, old_value, new_value FROM date_changes WHERE {DATE_CHANGE_SQL} ORDER BY id")]


# --- the extractor's rounds: to_draft's rules ----------------------------------------------------


def test_rounds_in_a_draft_follow_to_drafts_date_rules():
    text = f"{KEY}. {IDEA}. {FINALE}. Demo Day is announced later."
    ex = Extraction(is_hackathon=True, reason="x", rounds=[
        IDEA_RV, FINALE_RV,
        rv("Demo Day", "2027-01-20 10:00", None, "Demo Day is on 20 Jan"),  # quote not in the text
        rv("Mentoring Week", "2027-01-02", None, FINALE),  # name not in the text
    ])
    d = extract.to_draft(ex, text, "Asia/Kolkata", NOW)
    by = {r.name: r for r in d.rounds}
    idea = by["Idea Submission"]
    assert (idea.starts_at, idea.ends_at) == (datetime(2026, 12, 10, 4, 30, tzinfo=UTC),
                                              datetime(2026, 12, 20, 18, 29, tzinfo=UTC))
    assert not idea.approximate and idea.confidence == "medium" and idea.evidence_found
    finale = by["Grand Finale"]  # a date alone, no zone: the start of that day in the zone assumed, approximate
    assert finale.starts_at == datetime(2027, 1, 8, 18, 30, tzinfo=UTC) and finale.approximate
    assert by["Demo Day"].confidence == "low" and not by["Demo Day"].evidence_found
    assert by["Mentoring Week"].confidence == "low"
    assert any("Mentoring Week" in w for w in d.warnings)


def test_a_round_end_given_as_a_date_is_the_end_of_that_day():
    ex = Extraction(is_hackathon=True, reason="x", rounds=[rv("Prototype", None, "2026-12-28", "Prototype due 28 Dec")])
    d = extract.to_draft(ex, "Prototype due 28 Dec", "UTC", NOW)
    assert d.rounds[0].ends_at == datetime(2026, 12, 28, 18, 29, tzinfo=UTC) and d.rounds[0].approximate


def test_a_round_date_logr_cant_read_is_left_empty_not_fatal():
    ex = Extraction.model_validate({"is_hackathon": True, "reason": "x", "rounds": [
        {"name": "Prototype", "starts": "28th December", "ends": "2026-12-30", "evidence": "Prototype",
         "tz": "UTC", "tz_source": "stated"}]})
    d = extract.to_draft(ex, "Prototype", "UTC", NOW)
    assert d.rounds[0].starts_at is None and d.rounds[0].ends_at == datetime(2026, 12, 30, 23, 59, tzinfo=UTC)
    assert any("28th December" in w for w in d.warnings)


def test_an_approximate_round_makes_an_approximate_deadline_and_exact_rounds_are_stored_as_before():
    exact = Round(name="Idea Submission", ends_at=NOW)
    assert "approximate" not in exact.model_dump(mode="json")  # no listing changes just for this field
    h = h2s(rounds=[Round(name="Prototype Submission", ends_at=NOW + timedelta(days=2), approximate=True),
                    Round(name="Finale", starts_at=NOW + timedelta(days=9), approximate=True)])
    assert [d.approximate for d in h.deadlines() if "Prototype" in d.label] == [True]
    assert [d.approximate for d in h.milestones() if "Finale" in d.label] == [True]
    back = Hackathon.model_validate_json(h.model_dump_json())
    assert [r.approximate for r in back.rounds] == [True, True]


# --- the round check ---------------------------------------------------------------------------


def test_a_tracked_hack2skill_listing_gets_its_rounds_without_a_moved_alert(store):
    s, ex = site(), reading(IDEA_RV, FINALE_RV)
    rep = run(store, s, ex)
    assert [(c.uid, c.outcome, c.rounds) for c in rep.checks] == [("hack2skill:codeverse", "ok", 2)]
    h = store.get("hack2skill:codeverse")
    assert [(r.name, r.kind, r.starts_at, r.ends_at, r.approximate) for r in h.rounds] == [
        ("Idea Submission", RoundKind.SUBMISSION, datetime(2026, 12, 10, 4, 30, tzinfo=UTC),
         datetime(2026, 12, 20, 18, 29, tzinfo=UTC), False),
        ("Grand Finale", RoundKind.EVENT, datetime(2027, 1, 8, 18, 30, tzinfo=UTC), None, True)]
    assert ("Idea Submission ends", datetime(2026, 12, 20, 18, 29, tzinfo=UTC), False) in h.deadlines()
    assert moved_rows(store) == [], "rounds appearing for the first time aren't a move"
    assert ex.calls == [{"purpose": "round_check", "user_id": None, "source_url":
                         "https://hack2skill.com/event/codeverse", "chars": ex.calls[0]["chars"]}]
    assert row(store) == (NOW, NOW + timedelta(days=7), "ok")
    assert pages(s) == ["/event/codeverse"]


def test_rounds_survive_the_next_sync_of_hack2skill(store):
    fixture = json.loads((Path(__file__).parent / "fixtures" / "hack2skill.json").read_text())
    http = Http(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=fixture))),
                min_interval=0, backoff=0)
    assert sync(store, [Source.HACK2SKILL], http=http)[0].error is None
    uid = "hack2skill:67b5a4dd6c3664e409d994e7"  # its link: https://hack2skill.com/event/codeverse2025
    Tracker(store.db, Scope.user(ME)).track(uid)
    run(store, site({"/event/codeverse2025": PAGE}), reading(IDEA_RV))
    assert [r.name for r in store.get(uid).rounds] == ["Idea Submission"]
    [rep] = sync(store, [Source.HACK2SKILL], http=http)
    assert rep.error is None
    assert [r.name for r in store.get(uid).rounds] == ["Idea Submission"], "the sync keeps the rounds read"
    assert moved_rows(store) == []


def test_only_hack2skill_listings_someone_tracks_are_read(store):
    store.upsert_many([h2s("loose"), h2s("binned"), h2s("shelved"), h2s("team"),
                       Hackathon(source=Source.DEVPOST, source_id="dp", title="Devpost one",
                                 url="https://hack2skill.com/event/dp")])
    me = Tracker(store.db, Scope.user(ME))
    me.track("devpost:dp")
    me.track("hack2skill:binned")
    me.untrack("hack2skill:binned")  # in the trash
    me.track("hack2skill:shelved")
    me.archive("hack2skill:shelved")
    with store.db:  # a workspace's board counts like anyone's
        store.db.execute("INSERT INTO tracked (scope_id, uid, status, added_at, updated_at)"
                         " VALUES ('w:1', 'hack2skill:team', 'interested', ?, ?)", (NOW.isoformat(), NOW.isoformat()))
    s = site({f"/event/{sid}": PAGE for sid in ("codeverse", "loose", "binned", "shelved", "team", "dp")})
    rep = run(store, s, reading(IDEA_RV))
    assert sorted(c.uid for c in rep.checks) == ["hack2skill:codeverse", "hack2skill:team"]
    assert sorted(pages(s)) == ["/event/codeverse", "/event/team"]


def test_nothing_is_read_while_hack2skill_is_turned_off(tmp_path):
    s = Store(tmp_path / "off.db", sources=[Source.DEVPOST])
    s.upsert_many([h2s()])
    Tracker(s.db, Scope.user(ME)).track("hack2skill:codeverse")
    web = site()
    assert run(s, web, reading(IDEA_RV)).checks == [] and pages(web) == []
    s.close()


def test_rechecked_weekly_and_not_before(store):
    s = site()
    run(store, s, reading(IDEA_RV))
    assert run(store, s, reading(IDEA_RV), NOW + timedelta(days=7) - timedelta(minutes=1)).checks == []
    assert len(run(store, s, reading(IDEA_RV), NOW + timedelta(days=7)).checks) == 1
    assert pages(s) == ["/event/codeverse"] * 2


def test_untracked_it_is_no_longer_checked(store):
    s = site()
    run(store, s, reading(IDEA_RV))
    Tracker(store.db, Scope.user(ME)).untrack("hack2skill:codeverse")
    assert run(store, s, reading(IDEA_RV), NOW + timedelta(days=30)).checks == []
    assert pages(s) == ["/event/codeverse"] and row(store) is None


def test_an_event_that_is_over_is_not_read_again(store):
    s = site()
    over = h2s(rounds=[Round(name="Finale", starts_at=NOW - timedelta(days=9), ends_at=NOW - timedelta(days=8))])
    store.upsert_many([over])
    assert run(store, s, reading(IDEA_RV)).checks == [] and pages(s) == []
    store.upsert_many([h2s(rounds=[Round(name="Finale", ends_at=NOW - timedelta(days=6))])])
    assert len(run(store, s, reading(IDEA_RV)).checks) == 1, "within a week of its end: still read"


def test_a_moved_round_is_a_date_change_that_alerts(store):
    s = site()
    run(store, s, reading(IDEA_RV, FINALE_RV))
    later = rv("Idea Submission", "2026-12-10 10:00", "2026-12-24 23:59", IDEA)
    rep = run(store, s, reading(later, FINALE_RV), NOW + timedelta(days=7))
    assert rep.checks[0].changes == [("hack2skill:codeverse", "round: Idea Submission",
                                      "2026-12-10T04:30:00Z → 2026-12-20T18:29:00Z",
                                      "2026-12-10T04:30:00Z → 2026-12-24T18:29:00Z")]
    assert moved_rows(store) == rep.checks[0].changes


def test_a_round_renamed_keeps_its_name_and_one_missed_is_kept(store):
    s = site()
    run(store, s, reading(IDEA_RV, FINALE_RV))
    renamed = rv("Idea", "2026-12-10 10:00", "2026-12-20 23:59", IDEA)  # worded differently, same dates
    rep = run(store, s, reading(renamed), NOW + timedelta(days=7))  # the finale wasn't read this time
    assert [r.name for r in store.get("hack2skill:codeverse").rounds] == ["Idea Submission", "Grand Finale"]
    assert rep.checks[0].outcome == "ok" and moved_rows(store) == []


def test_rounds_the_page_doesnt_back_are_not_kept(store):
    s = site()
    made_up = rv("Hidden Round", "2026-12-12 10:00", "2026-12-14 10:00", "Hidden Round from 12 Dec")
    rep = run(store, s, reading(made_up))
    assert rep.checks[0].outcome == "no_rounds" and store.get("hack2skill:codeverse").rounds == []
    assert row(store)[1:] == (NOW + timedelta(days=7), "no_rounds")


def test_a_failure_backs_off_exponentially_up_to_a_cap(store):
    down = site({"/event/codeverse": httpx.Response(503, text="busy", headers={"Content-Type": "text/html"})})
    when, waits = NOW, []
    for _ in range(9):
        rep = run(store, down, reading(IDEA_RV), when)
        assert rep.checks[0].outcome == "error"
        nxt = row(store)[1]
        waits.append(nxt - when)
        assert run(store, down, reading(IDEA_RV), nxt - timedelta(minutes=1)).checks == []
        when = nxt
    assert waits[:4] == [timedelta(hours=6), timedelta(hours=12), timedelta(days=1), timedelta(days=2)]
    assert max(waits) == rounds.RETRY_MAX == waits[-1]
    run(store, site(), reading(IDEA_RV), when)  # it works again: back to weekly
    assert row(store)[1] - when == rounds.CHECK_EVERY


def test_a_refusal_waits_a_week_then_longer(store):
    walled = site({"/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /event/\n",
                                                 headers={"Content-Type": "text/plain"}), "/event/codeverse": PAGE})
    rep = run(store, walled, reading(IDEA_RV))
    assert rep.checks[0].outcome == "refused" and pages(walled) == [], "robots.txt is obeyed"
    assert row(store)[1] == NOW + timedelta(days=7)
    ingest_policy.clear_robots_cache()
    run(store, walled, reading(IDEA_RV), NOW + timedelta(days=7))
    assert row(store)[1] == NOW + timedelta(days=21)


def test_at_most_n_pages_a_run_never_checked_first(store, monkeypatch):
    monkeypatch.setattr(limits, "ROUND_CHECKS_PER_RUN", 3)
    sids = [f"e{i:02}" for i in range(6)]
    s = site({f"/event/{sid}": PAGE for sid in ["codeverse", *sids]})
    run(store, s, reading(IDEA_RV))
    later = NOW + timedelta(days=8)  # codeverse is due again; six more are tracked now
    store.upsert_many([h2s(sid) for sid in sids])
    for sid in sids:
        Tracker(store.db, Scope.user(ME)).track(f"hack2skill:{sid}")
    rep = run(store, s, reading(IDEA_RV), later)
    assert [c.uid for c in rep.checks] == ["hack2skill:e00", "hack2skill:e01", "hack2skill:e02"]
    assert len(pages(s)) == 1 + 3 and rep.waiting == 4
    rep = run(store, s, reading(IDEA_RV), later)
    assert [c.uid for c in rep.checks] == ["hack2skill:e03", "hack2skill:e04", "hack2skill:e05"]
    assert [c.uid for c in run(store, s, reading(IDEA_RV), later).checks] == ["hack2skill:codeverse"]


def test_a_spent_budget_stops_the_run_and_marks_nothing(store):
    store.upsert_many([h2s("second")])
    Tracker(store.db, Scope.user(ME)).track("hack2skill:second")
    s = site({"/event/codeverse": PAGE, "/event/second": PAGE})
    rep = run(store, s, FakeExtractor({}, unavailable="budget"))
    assert rep.paused == "budget" and rep.checks == []
    assert len(pages(s)) == 1, "no more pages once the budget is spent"
    assert row(store)[0] is None and row(store, "hack2skill:second")[0] is None
    assert len(run(store, s, reading(IDEA_RV)).checks) == 2, "the next run, with budget, reads both"


def test_a_check_by_uid_and_who_may_be_checked(store):
    s = site()
    rep = run(store, s, reading(IDEA_RV), uids=["hack2skill:codeverse"])
    assert rep.checks[0].outcome == "ok"
    rep = run(store, s, reading(IDEA_RV), uids=["hack2skill:codeverse"])  # not due: checked anyway, by name
    assert len(rep.checks) == 1 and pages(s) == ["/event/codeverse"] * 2
    store.upsert_many([h2s("loose")])
    with pytest.raises(ValueError, match="nobody tracks"):
        rounds.checkable(store, "hack2skill:loose")
    with pytest.raises(ValueError, match="nobody tracks"):  # by name too: only what someone tracks
        run(store, site({"/event/loose": PAGE}, sid="loose"), reading(IDEA_RV), uids=["hack2skill:loose"])
    with pytest.raises(ValueError, match="Hack2skill"):
        rounds.checkable(store, "devpost:x")


# --- CLI and scheduler ---------------------------------------------------------------------------


@pytest.fixture
def offline(monkeypatch):
    """``logr`` with a fake site and extractor: the CLI and scheduler fetch through ``fetch_text`` as usual."""
    web = site()
    monkeypatch.setattr(ingest_policy, "fetch_text",
                        functools.partial(ingest_policy.fetch_text, transport=web, resolver=resolver(PUBLIC)))
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: reading(IDEA_RV))
    return web


def test_cli_rounds_check(store, tmp_path, offline, capsys):
    db = str(tmp_path / "r.db")
    store.close()
    assert cli.main(["--db", db, "rounds", "check"]) == 0
    out = capsys.readouterr().out
    assert "hack2skill:codeverse" in out and "1 round" in out
    assert cli.main(["--db", db, "rounds", "check", "devpost:x"]) == 2
    assert "Hack2skill" in capsys.readouterr().err


def test_cli_rounds_check_says_when_the_extractor_isnt_set_up(store, tmp_path, monkeypatch, capsys):
    store.close()
    monkeypatch.delenv("LOGR_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("LOGR_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LOGR_LLM_MODEL", raising=False)
    assert cli.main(["--db", str(tmp_path / "r.db"), "rounds", "check"]) == 1
    assert "LOGR_LLM" in capsys.readouterr().err


def test_the_scheduler_runs_round_checks(store, tmp_path, offline):
    db = tmp_path / "r.db"
    store.close()
    args = cli.build_parser().parse_args(["--db", str(db), "daemon"])
    assert "rounds" in [j.name for j in cli._make_scheduler(args).jobs]
    assert "rounds" not in [j.name for j in scheduler.Scheduler(db, sync_fn=lambda now: None).jobs]
    scheduler.default_rounds_fn(db)(NOW)
    s = Store(db)
    assert [r.name for r in s.get("hack2skill:codeverse").rounds] == ["Idea Submission"]
    s.close()

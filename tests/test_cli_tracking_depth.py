"""Phase 9.4-9.5 in the CLI: new statuses, the trash, archive, links and outcome,
editing notes and to-dos, and ``logr portfolio``."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from logr import cli
from logr.models import Hackathon, Mode, Source
from logr.scopes import Scope
from logr.store import Store
from logr.tracking import Status, Tracker

NOW = datetime.now(UTC)
LIVE, OVER = "devfolio:live", "devpost:over"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("LOGR_TZ", "LOGR_LUMA_NEAR"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.db"
    s = Store(path)
    s.upsert_many([
        Hackathon(source=Source.DEVFOLIO, source_id="live", title="Live Sprint", url="https://live.example",
                  mode=Mode.ONLINE, registration_closes_at=NOW + timedelta(days=2),
                  submission_deadline=NOW + timedelta(days=9)),
        Hackathon(source=Source.DEVPOST, source_id="over", title="Over_Jam *2*", url="https://over.example",
                  mode=Mode.ONLINE, submission_deadline=NOW - timedelta(days=40), ends_at=NOW - timedelta(days=30)),
    ])
    s.close()
    return path


def run(db, *argv):
    return cli.main(["--db", str(db), "--tz", "UTC", *argv])


def tracker(db) -> Tracker:
    return Tracker(Store(db).db, Scope.user("local"))


def test_new_statuses(db, capsys):
    assert run(db, "track", LIVE, "--status", "applied") == 0
    assert run(db, "mark", LIVE, "waitlisted") == 0
    assert "applied → waitlisted" in capsys.readouterr().out
    assert run(db, "mark", LIVE, "rejected") == 0
    assert tracker(db).get(LIVE).status is Status.REJECTED
    assert run(db, "mine") == 0
    assert "1 finished hackathon(s) hidden" in capsys.readouterr().out  # rejected is an outcome


def test_untrack_trash_restore(db, capsys):
    run(db, "track", LIVE)
    run(db, "note", LIVE, "keep", "me")
    capsys.readouterr()
    assert run(db, "untrack", LIVE) == 0
    out = capsys.readouterr().out
    assert "trash" in out and f"logr restore {LIVE}" in out
    assert tracker(db).get(LIVE) is None
    assert run(db, "trash") == 0
    out = capsys.readouterr().out
    assert "Live Sprint" in out and "30 days" in out
    assert run(db, "restore", LIVE) == 0
    assert tracker(db).get(LIVE).notes.endswith("keep me")
    assert run(db, "restore", LIVE) == 1
    assert "isn't in the trash" in capsys.readouterr().err
    run(db, "untrack", LIVE)
    assert run(db, "track", LIVE) == 0  # tracking it again restores it
    assert "Restored" in capsys.readouterr().out and tracker(db).get(LIVE).notes.endswith("keep me")
    assert run(db, "untrack", "--forever", LIVE) == 0
    assert tracker(db).trash() == [] and tracker(db).get(LIVE) is None
    assert run(db, "trash") == 0
    assert "empty" in capsys.readouterr().out


def test_archive(db, capsys):
    run(db, "track", LIVE)
    run(db, "track", OVER, "--status", "submitted")
    capsys.readouterr()
    assert run(db, "archive", "--finished") == 0
    assert "Archived 1" in capsys.readouterr().out
    assert [t.uid for t in tracker(db).all()] == [LIVE]
    assert run(db, "mine") == 0
    assert "Over_Jam" not in capsys.readouterr().out
    assert run(db, "mine", "--archived") == 0
    assert "Over_Jam" in capsys.readouterr().out
    assert run(db, "archive", "--undo", OVER) == 0
    assert run(db, "archive", LIVE) == 0
    assert [t.uid for t in tracker(db).all()] == [OVER]
    assert run(db, "archive") == 2  # a uid or --finished
    assert run(db, "archive", "nope:1") == 1


def test_links_and_outcome(db, capsys):
    run(db, "track", OVER, "--status", "won")
    assert run(db, "links", OVER, "--demo", "https://demo.example/x", "--deck", "https://deck.example") == 0
    assert run(db, "outcome", OVER, "--placement", "1st place", "--prize", "$500", "--payout", "pending",
               "--results", "2026-11-20") == 0
    t = tracker(db).get(OVER)
    assert (t.demo_url, t.deck_url, t.placement, t.prize_won, t.payout_status) == (
        "https://demo.example/x", "https://deck.example", "1st place", "$500", "pending")
    assert t.results_at == datetime(2026, 11, 20, 23, 59, tzinfo=UTC)
    capsys.readouterr()
    assert run(db, "links", OVER, "--deck", "none") == 0
    assert tracker(db).get(OVER).deck_url is None
    assert run(db, "outcome", OVER, "--payout", "paid", "--results", "none") == 0
    assert (tracker(db).get(OVER).payout_status, tracker(db).get(OVER).results_at) == ("paid", None)
    assert run(db, "links", OVER, "--demo", "http://plain.example") == 1
    assert "https://" in capsys.readouterr().err
    assert run(db, "show", OVER) == 0
    out = capsys.readouterr().out
    assert "https://demo.example/x" in out and "1st place" in out and "paid" in out


def test_note_edit_and_rm(db, capsys):
    run(db, "track", LIVE)
    run(db, "note", LIVE, "first")
    nid = tracker(db).get(LIVE).note_entries[0].id
    assert run(db, "note", LIVE, "--edit", str(nid), "first,", "fixed") == 0
    assert tracker(db).get(LIVE).note_entries[0].text == "first, fixed"
    assert run(db, "show", LIVE) == 0
    assert f"#{nid}" in capsys.readouterr().out
    assert run(db, "note", LIVE, "--rm", str(nid)) == 0
    assert tracker(db).get(LIVE).note_entries == []
    assert run(db, "note", LIVE, "--rm", str(nid)) == 1
    assert run(db, "note", LIVE) == 2  # nothing to add


def test_todo_edit(db, capsys):
    run(db, "track", LIVE)
    run(db, "todo", LIVE, "add", "slides")
    item = tracker(db).get(LIVE).checklist[0].id
    assert run(db, "todo", LIVE, "edit", str(item), "final", "slides", "--due", "2026-12-24") == 0
    it = tracker(db).get(LIVE).checklist[0]
    assert (it.text, it.due_at) == ("final slides", datetime(2026, 12, 24, 23, 59, tzinfo=UTC))
    assert run(db, "todo", LIVE, "edit", str(item), "--due", "none") == 0
    assert tracker(db).get(LIVE).checklist[0].due_at is None
    assert run(db, "todo", LIVE, "edit", str(item + 5), "x") == 1


def test_portfolio(db, capsys, tmp_path):
    run(db, "track", OVER, "--status", "won")
    run(db, "outcome", OVER, "--placement", "1st | overall")
    run(db, "team", OVER, "add", "Asha")
    run(db, "track", LIVE, "--status", "submitted")  # not over
    capsys.readouterr()
    assert run(db, "portfolio") == 0
    md = capsys.readouterr().out
    assert "| [Over\\_Jam \\*2\\*](https://over.example) |" in md and "1st \\| overall" in md and "Asha" in md
    assert "Live Sprint" not in md
    assert run(db, "portfolio", "-f", "json") == 0
    [e] = json.loads(capsys.readouterr().out)
    assert (e["uid"], e["placement"], e["team"]) == (OVER, "1st | overall", ["Asha"])
    out = tmp_path / "p.md"
    assert run(db, "portfolio", "-o", str(out)) == 0
    assert out.read_text().startswith("# Hackathons")

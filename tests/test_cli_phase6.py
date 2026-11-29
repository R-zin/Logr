import json
from datetime import datetime, timedelta, timezone

import pytest

from logr import cli, extract
from logr.models import Hackathon, Mode, Source
from logr.store import Store
from logr.tracking import Tracker
from test_extract import POST, FakeClient, answer

UTC = timezone.utc


@pytest.fixture
def db(tmp_path, monkeypatch):
    # every Extractor() in the CLI gets the fake client
    fake = FakeClient(answer())
    monkeypatch.setattr(extract.Extractor, "client", property(lambda self: fake))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    path = tmp_path / "c.db"
    Store(path).close()
    return path


def run(db, *args):
    return cli.main(["--db", str(db), "--tz", "Asia/Kolkata", *args])


def test_add_text_keeps_import_pending_when_not_interactive(db, capsys):
    assert run(db, "add", "--text", POST) == 0
    out = capsys.readouterr().out
    assert "HackNova 2026" in out and "12 Dec 2026 23:59" in out
    assert '← "Registrations close' in out and "~15 Dec 2026 23:59" in out
    assert "logr imports confirm 1" in out
    assert Store(db).all() == []  # nothing saved without confirmation


def test_add_yes_saves_and_tracks(db, capsys):
    assert run(db, "add", "https://www.linkedin.com/posts/acm-rvce-123", "--text", POST, "--yes", "--track") == 0
    out = capsys.readouterr().out
    s = Store(db)
    [h] = s.all()
    assert h.source is Source.LINKEDIN and h.url == "https://www.linkedin.com/posts/acm-rvce-123"
    assert Tracker(s.db).get(h.uid).status.value == "interested"
    assert "Saved" in out and "tracking as interested" in out


def test_add_linkedin_link_without_text_explains(db, capsys):
    assert run(db, "add", "https://www.linkedin.com/posts/x") == 1
    assert "paste" in capsys.readouterr().err


def test_imports_confirm_with_edits_and_discard(db, capsys):
    run(db, "add", "--text", POST)
    run(db, "add", "--text", POST)
    capsys.readouterr()
    assert run(db, "imports") == 0
    assert capsys.readouterr().out.count("HackNova 2026") == 2
    assert run(db, "imports", "confirm", "1", "--set", "submission_deadline=2026-12-15 18:00",
               "--set", "themes=AI, Health") == 0
    [h] = Store(db).all()
    assert h.submission_deadline == datetime(2026, 12, 15, 12, 30, tzinfo=UTC)  # 18:00 IST
    assert not h.is_approx("submission_deadline") and h.themes == ["AI", "Health"]
    assert run(db, "imports", "discard", "2") == 0
    assert run(db, "imports", "discard", "2") == 1
    assert run(db, "imports", "confirm", "1") == 1  # already saved
    capsys.readouterr()
    run(db, "imports", "ls", "--all")
    out = capsys.readouterr().out
    assert "[saved →" in out and "[discarded" in out


def test_manual_add_needs_no_ai(db, capsys, monkeypatch):
    monkeypatch.setattr(extract.Extractor, "client", property(lambda self: pytest.fail("AI must not be called")))
    assert run(db, "add", "https://club.example.edu/hack", "--title", "Club Hack",
               "--deadline", "2026-12-20 17:00", "--yes") == 0
    [h] = Store(db).all()
    assert h.source is Source.WEB and h.registration_closes_at == datetime(2026, 12, 20, 11, 30, tzinfo=UTC)


def test_attach_to_existing(db, capsys):
    s = Store(db)
    s.upsert_many([Hackathon(source=Source.HACK2SKILL, source_id="b", title="Build 2036",
                             url="https://hack2skill.com/event/b")])
    s.close()
    assert run(db, "add", "--text", POST, "--attach", "hack2skill:b", "--yes") == 0
    assert "Added the dates to" in capsys.readouterr().out
    h = Store(db).get("hack2skill:b")
    assert h.submission_deadline is not None and h.title == "Build 2036"


def test_hourly_limit(db, capsys, monkeypatch):
    monkeypatch.setattr("logr.imports.HOURLY_LIMIT", 1)
    assert run(db, "add", "--text", POST) == 0
    assert run(db, "add", "--text", POST) == 1
    assert "AI reads in the last hour" in capsys.readouterr().err


def test_extraction_error_is_clean(db, capsys, monkeypatch):
    fake = FakeClient(answer(is_hackathon=False, notes="it's a job post"))
    monkeypatch.setattr(extract.Extractor, "client", property(lambda self: fake))
    assert run(db, "add", "--text", "We're hiring a backend engineer") == 1
    assert "doesn't look like a hackathon" in capsys.readouterr().err


def test_recommend_and_skills_pref(db, capsys):
    now = datetime.now(UTC)
    s = Store(db)
    s.upsert_many([
        Hackathon(source=Source.DEVPOST, source_id="1", title="Health AI Sprint", url="https://1.example",
                  themes=["Healthcare"], mode=Mode.ONLINE, registration_closes_at=now + timedelta(days=5)),
        Hackathon(source=Source.DEVPOST, source_id="2", title="Pixel Jam", url="https://2.example",
                  themes=["Gaming"], mode=Mode.ONLINE, registration_closes_at=now + timedelta(days=5)),
    ])
    s.close()
    assert run(db, "recommend") == 0
    assert "Tip: tell Logr what you like" in capsys.readouterr().out
    assert run(db, "prefs", "set", "skills", "healthcare") == 0
    assert run(db, "prefs", "set", "skills", "x" * 41) == 2
    capsys.readouterr()
    assert run(db, "recommend", "-f", "json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["title"] == "Health AI Sprint" and "matches your skills: healthcare" in out[0]["reasons"]


def test_list_filter_accepts_hand_added_sources(db, capsys):
    run(db, "add", "--text", POST, "--yes")
    capsys.readouterr()
    assert run(db, "list", "-s", "manual", "-a") == 0
    assert "HackNova 2026" in capsys.readouterr().out

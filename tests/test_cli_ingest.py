"""Phase 10.1: ``logr add --from URL`` and ``logr add --from -`` (text on
stdin) show the draft with each field's confidence and quoted evidence, ask
before saving (or ``--yes``), take the same flags as ``logr add`` to edit it,
and save it exactly like ``logr add``. ``logr drafts`` lists, saves and
discards drafts. Nothing touches the network."""

from __future__ import annotations

import functools
import io
import sqlite3

import pytest
from test_ingest import GARAGE, HIRING, NO_LINK, NOT_A_HACKATHON, SECRET, TEXT, page
from test_netguard import PUBLIC, resolver
from test_netguard_fetch import Site, html

from logr import cli, extract, ingest_policy
from logr.extract import FakeExtractor
from logr.store import Store


def run(db, *argv: str) -> int:
    return cli.main(["--db", str(db), "--tz", "UTC", *argv])


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "logr.db"
    Store(path).close()
    return path


@pytest.fixture
def fake(monkeypatch) -> FakeExtractor:
    f = FakeExtractor({"Garage Hack": GARAGE, "We are hiring": NOT_A_HACKATHON, "Linkless Jam": NO_LINK})
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: f)
    return f


class Answers(list):
    """What the user types when asked, in order; ``asked``: the questions."""

    asked: list[str]


@pytest.fixture
def answers(monkeypatch) -> Answers:
    given = Answers()
    given.asked = []

    def ask(question: str, *, from_tty: bool) -> str:
        given.asked.append(question)
        return given.pop(0)
    monkeypatch.setattr(cli, "_ask", ask)
    return given


def stdin(monkeypatch, text: str) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))


def rows(db, sql: str) -> list[tuple]:
    c = sqlite3.connect(db)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def listings(db) -> list[tuple]:
    return rows(db, "SELECT owner, title, url FROM hackathons WHERE source = 'manual'")


def test_add_from_stdin_shows_confidence_and_evidence_and_saves_with_yes(db, fake, monkeypatch, capsys):
    stdin(monkeypatch, TEXT)
    assert run(db, "add", "--from", "-", "--yes") == 0
    out = capsys.readouterr().out
    assert "Title: Garage Hack  [high]" in out
    assert "“Garage Hack: a 36-hour build weekend”" in out
    assert "Prize: ₹1,50,000  [medium]" in out
    assert "Registration closes: " in out and "“Registration closes: " in out
    assert "Added Garage Hack (manual:" in out
    assert listings(db) == [("u:local", "Garage Hack", "https://garage.example.org/register")]
    assert rows(db, "SELECT status, source_kind FROM ingest_drafts") == [("saved", "text")]
    assert SECRET not in "\n".join(sqlite3.connect(db).iterdump())


def test_it_asks_first_and_no_keeps_the_draft_for_later(db, fake, monkeypatch, capsys, answers):
    stdin(monkeypatch, TEXT)
    answers.append("n")
    assert run(db, "add", "--from", "-") == 0
    out = capsys.readouterr().out
    assert answers.asked == ["Save it? [y/N] "] and "Not saved" in out and "logr drafts save 1" in out
    assert listings(db) == [] and rows(db, "SELECT status FROM ingest_drafts") == [("pending",)]
    answers.append("y")
    assert run(db, "drafts", "save", "1") == 0
    assert listings(db) == [("u:local", "Garage Hack", "https://garage.example.org/register")]


def test_yes_when_asked_saves(db, fake, monkeypatch, answers):
    stdin(monkeypatch, TEXT)
    answers.append("y")
    assert run(db, "add", "--from", "-") == 0 and len(listings(db)) == 1


def test_flags_edit_the_draft_like_logr_add(db, fake, monkeypatch, capsys):
    stdin(monkeypatch, TEXT)
    assert run(db, "add", "--from", "-", "Garage Hack 2027", "--closes", "2030-01-20", "--prize", "none",
               "--theme", "Robots", "--yes") == 0
    [(title, data)] = rows(db, "SELECT title, data FROM hackathons WHERE source = 'manual'")
    assert title == "Garage Hack 2027" and '"registration_closes_at": "2030-01-20T23:59:00Z"' in data
    assert '"prize": null' in data and '"themes": ["Robots"]' in data and '"organizer": "Robotics Club"' in data


def test_an_edit_logr_add_would_refuse_is_refused_and_the_draft_kept(db, fake, monkeypatch, capsys):
    stdin(monkeypatch, TEXT)
    assert run(db, "add", "--from", "-", "Garage Hack", "http://insecure.example.org/", "--yes") == 2
    assert "https" in capsys.readouterr().err
    assert listings(db) == [] and rows(db, "SELECT status FROM ingest_drafts") == [("pending",)]


def test_a_draft_without_a_link_needs_one(db, fake, monkeypatch, capsys):
    stdin(monkeypatch, "Linkless Jam this weekend")
    assert run(db, "add", "--from", "-", "--yes") == 2
    assert "url" in capsys.readouterr().err and listings(db) == []
    assert run(db, "drafts", "save", "1", "--url", "https://jam.example.org/", "--yes") == 0
    assert listings(db) == [("u:local", "Linkless Jam", "https://jam.example.org/")]


def test_not_a_hackathon_needs_anyway(db, fake, monkeypatch, capsys, answers):
    stdin(monkeypatch, HIRING)
    assert run(db, "add", "--from", "-", "--yes") == 2
    err = capsys.readouterr()
    assert "doesn't look like a hackathon: a job posting" in err.out
    assert "--anyway" in err.err and listings(db) == []
    answers.append("y")
    assert run(db, "drafts", "save", "1") == 0
    assert answers.asked == ["Save it anyway, although it doesn't look like a hackathon? [y/N] "]
    assert listings(db) == [("u:local", "Senior engineer", "https://jobs.example.org/senior")]


def test_anyway_with_yes_saves_it(db, fake, monkeypatch):
    stdin(monkeypatch, HIRING)
    assert run(db, "add", "--from", "-", "--yes", "--anyway") == 0 and len(listings(db)) == 1


@pytest.fixture
def site(monkeypatch) -> Site:
    ingest_policy.clear_robots_cache()
    s = Site({})
    monkeypatch.setattr(ingest_policy, "fetch_text", functools.partial(ingest_policy.fetch_text, transport=s,
                                                                       resolver=resolver(PUBLIC)))
    yield s
    ingest_policy.clear_robots_cache()


def test_add_from_a_url(db, fake, site, capsys):
    site.pages["event.example.org/hack"] = html(page(TEXT))
    assert run(db, "add", "--from", "https://event.example.org/hack", "--yes") == 0
    assert rows(db, "SELECT source_kind, source_url, status FROM ingest_drafts") == [
        ("url", "https://event.example.org/hack", "saved")]
    assert "from https://event.example.org/hack" in capsys.readouterr().out


@pytest.mark.parametrize("url,pages,words", [
    ("https://www.linkedin.com/posts/club_garage-hack-123", {}, "LinkedIn"),
    ("https://event.example.org/hack", {"event.example.org/robots.txt": html("User-agent: *\nDisallow: /\n",
                                                                             **{"Content-Type": "text/plain"})},
     "robots.txt"),
], ids=["linkedin", "robots"])
def test_pages_logr_wont_read_say_to_paste_the_text(db, fake, site, capsys, url, pages, words):
    site.pages.update(pages)
    assert run(db, "add", "--from", url, "--yes") == 1
    err = capsys.readouterr().err
    assert words in err and "logr add --from -" in err and fake.calls == []
    assert rows(db, "SELECT * FROM ingest_drafts") == []


def test_when_extraction_is_unavailable_it_says_why(db, monkeypatch, capsys):
    f = FakeExtractor({}, unavailable="user_cap")
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: f)
    stdin(monkeypatch, TEXT)
    assert run(db, "add", "--from", "-", "--yes") == 1
    assert "today's extractions" in capsys.readouterr().err
    monkeypatch.undo()
    stdin(monkeypatch, TEXT)
    assert run(db, "add", "--from", "-", "--yes") == 1  # nothing configured
    assert "isn't set up" in capsys.readouterr().err


def test_input_that_cant_be_used(db, fake, monkeypatch, capsys):
    stdin(monkeypatch, "   \n")
    assert run(db, "add", "--from", "-", "--yes") == 2 and "nothing to read" in capsys.readouterr().err
    stdin(monkeypatch, "x" * 100_001)
    assert run(db, "add", "--from", "-", "--yes") == 2 and "at most 100000 characters" in capsys.readouterr().err
    assert run(db, "add") == 2 and "TITLE and URL" in capsys.readouterr().err  # neither the listing nor --from
    assert fake.calls == []


def test_logr_drafts_lists_and_discards(db, fake, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_ask", lambda q, *, from_tty: "n")
    for text in (TEXT, HIRING):
        stdin(monkeypatch, text)
        run(db, "add", "--from", "-")
    capsys.readouterr()
    assert run(db, "drafts") == 0
    out = capsys.readouterr().out
    assert out.index("#2") < out.index("#1") and "Senior engineer" in out and "Garage Hack" in out
    assert "pending" in out and "not a hackathon" in out
    assert run(db, "drafts", "discard", "2") == 0 and "Discarded draft #2" in capsys.readouterr().out
    assert rows(db, "SELECT id, status FROM ingest_drafts ORDER BY id") == [(1, "pending"), (2, "discarded")]
    assert run(db, "drafts", "discard", "99") == 1 and "no draft #99" in capsys.readouterr().err
    assert run(db, "drafts", "show", "1") == 0 and "“Garage Hack: a 36-hour build weekend”" in capsys.readouterr().out
    assert run(db, "drafts", "save", "2", "--yes", "--anyway") == 1
    assert "discarded" in capsys.readouterr().err and listings(db) == []

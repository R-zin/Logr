"""Phase 9.2 on the command line: ``logr ws ...`` and ``--ws NAME`` on track,
mine, mark and todo. The CLI acts as the local user; workspaces are off by
default unless the server has accounts, and the CLI says so."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from logr import cli, workspaces
from logr.models import Hackathon, Source
from logr.scopes import Role, Scope
from logr.store import Store
from logr.tracking import Status, Tracker

ALICE = "github:1"
LOCAL = "local"
UID = "devpost:team"
SOON = datetime.now(UTC) + timedelta(days=5)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.delenv("LOGR_AUTH", raising=False)
    monkeypatch.delenv("LOGR_BASE_URL", raising=False)
    monkeypatch.setenv("LOGR_WORKSPACES", "on")
    path = tmp_path / "c.db"
    s = Store(path)
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id="team", title="Team Jam", url="https://team.example",
                             submission_deadline=SOON)])
    s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                 (ALICE, "github", "alice", "Alice", "2026-01-01T00:00:00Z"))
    s.db.commit()
    s.close()
    return path


def run(db, *argv: str) -> int:
    return cli.main(["--db", str(db), *argv])


def alices_team(db, role: str = "editor") -> tuple[int, str]:
    """Alice's workspace "Team" and an invite token for it."""
    s = Store(db)
    try:
        wid = workspaces.create(s.db, ALICE, "Team").id
        _, token = workspaces.create_invite(s.db, ALICE, wid, role=role)
        return wid, token
    finally:
        s.close()


def test_workspaces_are_off_by_default_and_the_cli_says_so(db, monkeypatch, capsys):
    monkeypatch.delenv("LOGR_WORKSPACES")
    for argv in (["ws", "ls"], ["ws", "create", "Team"], ["track", UID, "--ws", "Team"], ["mine", "--ws", "Team"]):
        assert run(db, *argv) == 1, argv
        assert "LOGR_WORKSPACES=on" in capsys.readouterr().err
    assert run(db, "track", UID) == 0  # your own board works as ever


def test_create_list_rename_and_members(db, capsys):
    assert run(db, "ws", "create", "Night Owls") == 0
    assert "Created workspace “Night Owls”" in capsys.readouterr().out
    assert run(db, "ws", "ls") == 0
    out = capsys.readouterr().out
    assert "Night Owls" in out and "owner" in out
    assert run(db, "ws", "rename", "night owls", "Early Birds") == 0
    assert run(db, "ws", "members", "Early Birds") == 0
    assert "owner" in capsys.readouterr().out
    assert run(db, "ws", "members", "Nope") == 1
    assert "not in a workspace called 'Nope'" in capsys.readouterr().err


def test_invite_prints_a_link_once_and_join_takes_the_link_or_the_token(db, capsys, monkeypatch):
    monkeypatch.setenv("LOGR_BASE_URL", "https://logr.example/")
    assert run(db, "ws", "create", "Team") == 0
    assert run(db, "ws", "invite", "Team", "--role", "viewer", "--multi") == 0
    out = capsys.readouterr().out
    link = next(w for w in out.split() if w.startswith("https://logr.example/join/#"))
    s = Store(db)
    try:
        assert workspaces.accept(s.db, ALICE, link.split("#", 1)[1]).role == Role.VIEWER
    finally:
        s.close()
    wid, token = alices_team(db)
    assert run(db, "ws", "join", f"https://logr.example/join/#{token}") == 0
    assert "Joined “Team” as editor" in capsys.readouterr().out
    assert run(db, "ws", "join", "--", token) == 1  # a bare token goes after -- (it may start with -); used up
    assert "unknown, used up, expired or revoked" in capsys.readouterr().err
    assert wid


def test_ws_on_track_mine_mark_and_todo_works_on_the_shared_board(db, capsys):
    wid, token = alices_team(db)
    assert run(db, "ws", "join", f"http://127.0.0.1:8000/join/#{token}") == 0
    assert run(db, "track", UID, "--ws", "Team") == 0
    assert run(db, "mark", UID, "registered", "--ws", "team") == 0
    assert run(db, "todo", UID, "add", "slides", "--ws", "Team") == 0
    capsys.readouterr()
    s = Store(db)
    try:
        board = Tracker(s.db, Scope.workspace(wid)).get(UID)
        assert board is not None and board.status == Status.REGISTERED and [i.text for i in board.checklist] == [
            "slides"]
        assert Tracker(s.db, Scope.user(LOCAL)).get(UID) is None  # not on the local user's own board
        item = board.checklist[0].id
    finally:
        s.close()
    assert run(db, "todo", UID, "--ws", "Team", "done", str(item)) == 0  # before the action, too
    assert run(db, "todo", UID, "undo", str(item), "--ws", "Team") == 0
    assert run(db, "todo", UID, "done", str(item), "--ws", "Team") == 0
    assert run(db, "mine", "--ws", "Team") == 0
    out = capsys.readouterr().out
    assert "Team Jam" in out and "registered" in out and "Team" in out
    assert run(db, "mine") == 0
    assert "not tracking any" in capsys.readouterr().out


def test_a_viewer_can_read_but_not_change_the_board(db, capsys):
    wid, token = alices_team(db, role="viewer")
    s = Store(db)
    try:
        Tracker(s.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    finally:
        s.close()
    assert run(db, "ws", "join", f"http://127.0.0.1:8000/join/#{token}") == 0
    assert run(db, "mine", "--ws", "Team") == 0
    assert "Team Jam" in capsys.readouterr().out
    for argv in (["mark", UID, "won"], ["todo", UID, "add", "x"], ["track", UID]):
        assert run(db, *argv, "--ws", "Team") == 1, argv
        assert "editor" in capsys.readouterr().err


def test_leave(db, capsys):
    _, token = alices_team(db)
    assert run(db, "ws", "join", f"http://127.0.0.1:8000/join/#{token}") == 0
    assert run(db, "ws", "leave", "Team") == 0
    assert run(db, "mine", "--ws", "Team") == 1
    assert "not in a workspace called 'Team'" in capsys.readouterr().err
    assert run(db, "ws", "create", "Mine") == 0
    assert run(db, "ws", "leave", "Mine") == 1
    assert "transfer ownership" in capsys.readouterr().err


def test_serve_and_daemon_refuse_a_bad_limit_at_start(tmp_path, monkeypatch, capsys):
    import logr.api

    monkeypatch.setattr(logr.api, "run", lambda *a, **kw: pytest.fail("server started"))
    for name in ("LOGR_WORKSPACES_PER_USER", "LOGR_WORKSPACE_MEMBERS"):
        monkeypatch.setenv(name, "lots")
        assert cli.main(["--db", str(tmp_path / "a.db"), "serve"]) == 2
        assert name in capsys.readouterr().err
        assert cli.main(["--db", str(tmp_path / "a.db"), "daemon"]) == 2
        monkeypatch.delenv(name)


def test_a_listing_someone_added_by_hand_stays_on_the_board_that_shares_it(db, capsys):
    from logr import manual
    wid, token = alices_team(db)
    s = Store(db)
    try:
        own = manual.add(s, ALICE, manual.ListingFields(title="Garage Hack", url="https://garage.example.org/",
                                                        submission_deadline=SOON)).uid
    finally:
        s.close()
    assert run(db, "ws", "join", f"http://127.0.0.1:8000/join/#{token}") == 0
    assert run(db, "track", own, "--ws", "Team") == 1  # not before the workspace tracks it
    s = Store(db)
    try:
        Tracker(s.db, Scope.workspace(wid), actor_id=ALICE).track(own)
    finally:
        s.close()
    capsys.readouterr()
    assert run(db, "mine", "--ws", "Team") == 0
    assert "Garage Hack" in capsys.readouterr().out
    assert run(db, "track", own) == 1  # not on your own board
    assert "no hackathon" in capsys.readouterr().err
    assert run(db, "track", own, "--ws", "Team") == 0
    assert "Already tracking Garage Hack" in capsys.readouterr().out


def test_ws_on_phase_9_4s_commands_trash_archive_outcome_portfolio_stats_and_mute(db, capsys):
    """Merge of 9.2 and 9.4/9.3/9.5: every command about a tracked hackathon
    takes ``--ws``, with the role the API asks for (viewers read, and mute for
    themselves; editors change; a note is its author's or an owner's)."""
    wid, token = alices_team(db)
    assert run(db, "ws", "join", f"http://127.0.0.1:8000/join/#{token}") == 0
    s = Store(db)
    try:
        board = Tracker(s.db, Scope.workspace(wid), actor_id=ALICE)
        board.track(UID, Status.WON)
        alices = board.append_note(UID, "alice's plan").note_entries[0].id
    finally:
        s.close()
    ws = ("--ws", "Team")
    for argv in (["links", UID, "--demo", "https://demo.example"], ["outcome", UID, "--placement", "1st"],
                 ["repo", UID, "https://github.com/a/b"], ["team", UID, "add", "Ravi"], ["note", UID, "mine"],
                 ["archive", UID], ["archive", UID, "--undo"], ["untrack", UID], ["restore", UID], ["mute", UID]):
        assert run(db, *argv, *ws) == 0, (argv, capsys.readouterr())
    assert run(db, "note", UID, "--rm", str(alices), *ws) == 1  # an editor changes only their own notes
    assert "author" in capsys.readouterr().err
    capsys.readouterr()
    for argv, want in ((["show", UID], "1st"), (["trash"], "The trash is empty"), (["mute"], UID),
                       (["portfolio"], "1st"), (["stats", "--json"], '"workspace_id": ' + str(wid))):
        assert run(db, *argv, *ws) == 0, argv
        assert want in capsys.readouterr().out, argv
    s = Store(db)
    try:
        t = Tracker(s.db, Scope.workspace(wid)).get(UID)
        assert t is not None and t.demo_url == "https://demo.example" and t.repo_url == "https://github.com/a/b"
        assert t.team == ["Ravi"] and t.deleted_at is None and t.archived_at is None
        assert [n.text for n in t.note_entries] == ["alice's plan", "mine"]
        assert Tracker(s.db, Scope.user(LOCAL)).all() == []  # the local user's own board is untouched
        kinds = [e.kind for e in reversed(workspaces.activity(s.db, LOCAL, wid))]
        assert kinds[-4:] == ["archived", "unarchived", "untracked", "restored"]
    finally:
        s.close()
    # an editor can't delete it for good (Phase 9 review: that takes everyone's notes); it stays on the board
    capsys.readouterr()
    assert run(db, "untrack", UID, "--forever", *ws) == 1 and "owner role" in capsys.readouterr().err
    s = Store(db)
    try:
        assert Tracker(s.db, Scope.workspace(wid)).get(UID) is not None
    finally:
        s.close()


def test_a_viewer_reads_the_workspaces_trash_portfolio_and_stats_and_mutes_but_changes_nothing(db, capsys):
    wid, token = alices_team(db, role="viewer")
    s = Store(db)
    try:
        Tracker(s.db, Scope.workspace(wid), actor_id=ALICE).track(UID)
    finally:
        s.close()
    assert run(db, "ws", "join", f"http://127.0.0.1:8000/join/#{token}") == 0
    for argv in (["trash"], ["portfolio"], ["stats"], ["show", UID], ["mute", UID], ["mute", UID, "--undo"]):
        assert run(db, *argv, "--ws", "Team") == 0, (argv, capsys.readouterr())
    for argv in (["untrack", UID], ["restore", UID], ["archive", UID], ["archive", "--finished"],
                 ["links", UID, "--demo", "https://d.example"], ["outcome", UID, "--placement", "1st"],
                 ["note", UID, "hi"], ["repo", UID, "--clear"], ["team", UID, "add", "X"]):
        assert run(db, *argv, "--ws", "Team") == 1, argv
        assert "editor" in capsys.readouterr().err, argv
    capsys.readouterr()
    assert run(db, "trash", "--ws", "Nope") == 1

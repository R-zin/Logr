"""Phase 9.1 and 9.3 in the CLI: `logr search save --alert`, `logr search alert`,
`logr search ls` showing alerts, `logr mute`, and the new preferences."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from logr import cli, notify
from logr.models import Hackathon, Source
from logr.scopes import Scope
from logr.searches import Preferences, SavedSearches
from logr.store import Store
from logr.tracking import Tracker

UID = "devpost:a"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in list(__import__("os").environ):
        if var.startswith("LOGR_"):
            monkeypatch.delenv(var, raising=False)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "c.db"
    s = Store(path)
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id="a", title="Hack A", url="https://a.example",
                             registration_closes_at=datetime.now(UTC) + timedelta(days=5))])
    s.close()
    return path


def run(db, *argv):
    return cli.main(["--db", str(db), *argv])


def alerts(db):
    s = Store(db)
    try:
        return SavedSearches(s.db, "local").alerts()
    finally:
        s.close()


def test_save_with_an_alert_and_change_it(db, capsys):
    assert run(db, "search", "save", "ai", "--theme", "ai", "--alert", "daily") == 0
    assert "daily" in capsys.readouterr().out
    assert alerts(db) == {"ai": "daily"}
    assert run(db, "search", "save", "ai", "--theme", "ai", "-m", "online") == 0  # keeps the alert
    assert alerts(db) == {"ai": "daily"}
    assert run(db, "search", "alert", "AI", "weekly") == 0
    assert alerts(db) == {"ai": "weekly"}
    capsys.readouterr()
    assert run(db, "search", "ls") == 0
    assert "alert: weekly" in capsys.readouterr().out
    assert run(db, "search", "alert", "ai", "off") == 0
    assert alerts(db) == {"ai": "off"}


def test_bad_alerts_are_refused(db, capsys):
    with pytest.raises(SystemExit):
        run(db, "search", "save", "ai", "--theme", "ai", "--alert", "hourly")
    assert run(db, "search", "alert", "nope", "daily") == 1
    assert "no saved search" in capsys.readouterr().err


def _muted(db):
    s = Store(db)
    try:
        return notify.mutes_of(s.db, "local")
    finally:
        s.close()


def test_mute_and_unmute(db, capsys):
    assert run(db, "mute", UID) == 1  # not tracked
    assert "not tracking" in capsys.readouterr().err
    s = Store(db)
    Tracker(s.db, Scope.user("local")).track(UID)
    s.close()
    assert run(db, "mute", UID) == 0
    assert _muted(db) == {("u:local", UID)}
    capsys.readouterr()
    assert run(db, "mute") == 0
    assert UID in capsys.readouterr().out
    assert run(db, "mute", "--undo", UID) == 0
    assert _muted(db) == set()
    assert run(db, "mute", "--undo", UID) == 1


def test_the_new_preferences_are_checked_as_in_the_api(db, capsys):
    assert run(db, "prefs", "set", "quiet_hours", "22:00-7:00") == 0
    assert run(db, "prefs", "set", "notify_routes", "digest=email") == 0
    assert run(db, "prefs", "set", "notify_webhook", "https://10.0.0.1/x") != 0
    assert run(db, "prefs", "set", "notify_ntfy", "https://ntfy.sh/") != 0
    s = Store(db)
    try:
        p = Preferences(s.db, "local").all()
    finally:
        s.close()
    assert p["quiet_hours"] == "22:00-07:00" and p["notify_routes"] == "digest=email"
    assert "notify_webhook" not in p and "notify_ntfy" not in p

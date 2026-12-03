"""Operations: what `logr serve` refuses, what it logs, and /api/health."""

import logging
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

import logr.api  # noqa: E402
from logr import cli, migrations  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for var in ("LOGR_AUTH", "LOGR_ADMINS", "LOGR_LOG_LEVEL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def served(monkeypatch):
    calls = []
    monkeypatch.setattr(logr.api, "run", lambda db_path, host="127.0.0.1", port=8000, static_dir=None:
                        calls.append(host))
    return calls


def test_reveals_bug_local_mode_served_to_the_network(tmp_path, served, capsys):
    # Local mode has no sign-in: everyone who can reach the port is "local", with
    # write access. Binding to all interfaces used to just work.
    assert cli.main(["--db", str(tmp_path / "a.db"), "serve", "--host", "0.0.0.0"]) == 2
    assert "--allow-remote" in capsys.readouterr().err
    assert served == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_needs_no_flag(tmp_path, served, host):
    assert cli.main(["--db", str(tmp_path / "a.db"), "serve", "--host", host]) == 0
    assert served == [host]


def test_remote_bind_allowed_with_flag_or_oauth(tmp_path, served, monkeypatch):
    assert cli.main(["--db", str(tmp_path / "a.db"), "serve", "--host", "0.0.0.0", "--allow-remote"]) == 0
    monkeypatch.setenv("LOGR_AUTH", "oauth")
    assert cli.main(["--db", str(tmp_path / "a.db"), "serve", "--host", "0.0.0.0"]) == 0
    assert served == ["0.0.0.0", "0.0.0.0"]


def test_reveals_bug_serve_without_schedule_has_no_logging(tmp_path, served, monkeypatch):
    # Only `serve --schedule` set up logging, so a plain `serve` dropped every
    # INFO message (e.g. what a dashboard "Sync now" did).
    root = logging.getLogger("logr")
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.NOTSET)
    cli.main(["--db", str(tmp_path / "a.db"), "serve"])
    assert root.handlers and root.getEffectiveLevel() == logging.INFO


def test_reveals_bug_feed_token_in_access_log(capsys):
    # Uvicorn logs every request line; a calendar app polls
    # /api/calendar.ics?token=... and the token (a credential) landed in the log.
    import logging.config

    import uvicorn.logging  # noqa: F401

    logging.config.dictConfig(logr.api.app.log_config())
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET",
                                             "/api/calendar.ics?token=s3cretTok3n&x=1", "1.1", 200)
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET",
                                             "/api/auth/github/callback?code=abc123&state=zz", "1.1", 302)
    out = capsys.readouterr()
    text = out.out + out.err
    assert "s3cretTok3n" not in text and "abc123" not in text
    assert "/api/calendar.ics?token=[redacted]&x=1" in text and "code=[redacted]&state=zz" in text


def test_server_runs_with_the_redacting_log_config(tmp_path, monkeypatch):
    import uvicorn

    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    logr.api.app.run(tmp_path / "a.db", host="127.0.0.1", port=9)
    assert seen["log_config"]["handlers"]["access"]["filters"] == ["redact_secrets"]


# --- /api/health -------------------------------------------------------------------


def _health(db_path, monkeypatch, now):
    from fastapi.testclient import TestClient

    from logr.api import create_app, health
    from logr.auth import AuthConfig

    monkeypatch.setattr(health, "utcnow", lambda: now)
    return TestClient(create_app(db_path, auth=AuthConfig(mode="local"))).get("/api/health")


def _ran(store, source, at, error=None):
    run = store.start_run(source)
    store.finish_run(run, fetched=3, result=None, error=error)
    stamp = at.isoformat()
    store.db.execute("UPDATE sync_runs SET started_at=?, finished_at=? WHERE id=?", (stamp, stamp, run))
    store.db.commit()


def test_health_ok_then_degraded(tmp_path, monkeypatch):
    from logr.models import Source
    from logr.scheduler import SchedulerState
    from logr.store import Store

    now = datetime(2027, 1, 10, 12, tzinfo=UTC)
    db = tmp_path / "h.db"
    r = _health(db, monkeypatch, now)
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert r.json()["problems"] == ["no successful sync yet"]

    s = Store(db)
    _ran(s, Source.DEVPOST, now - timedelta(hours=2))
    _ran(s, Source.UNSTOP, now - timedelta(hours=1), error="HTTP 500 at https://unstop.com/api?key=x")
    s.close()
    SchedulerState(db).set_last_run("notify", now - timedelta(minutes=10))
    body = _health(db, monkeypatch, now).json()
    assert body["status"] == "ok" and body["problems"] == []
    assert body["database"] == {"ok": True, "schema_version": migrations.latest()}
    assert [(x["source"], x["last_ok_at"]) for x in body["sources"]] == [
        ("devpost", "2027-01-10T10:00:00Z"), ("unstop", None)]
    assert "HTTP 500" not in str(body) and "key=x" not in str(body)  # no error texts or URLs

    later = now + timedelta(hours=30)
    body = _health(db, monkeypatch, later).json()
    assert body["status"] == "degraded"
    assert body["problems"] == ["no successful sync for 32 hours", "reminders last went out 30 hours ago"]


def test_health_503_when_the_database_cannot_be_read(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from logr.api import create_app
    from logr.auth import AuthConfig

    db = tmp_path / "h.db"
    c = TestClient(create_app(db, auth=AuthConfig(mode="local")))
    db.unlink()
    db.mkdir()  # the path is now a directory: sqlite can't open it
    r = c.get("/api/health")
    assert r.status_code == 503 and r.json()["status"] == "down"

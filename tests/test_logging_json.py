"""LOGR_LOG_FORMAT=json: one JSON object per line from `logr serve` and `logr daemon`,
with credentials in logged URLs still blanked. Text stays the default."""

import io
import json
import logging
import logging.config
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

import httpx  # noqa: E402

from logr import cli, logging_config  # noqa: E402

SRC = Path(__file__).resolve().parents[1] / "src"
SECRETS = ("s3cretFeedTok", "s3cretOAuthCode", "s3cretInvite")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for var in ("LOGR_AUTH", "LOGR_LOG_FORMAT", "LOGR_LOG_LEVEL", "LOGR_SENTRY_DSN"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def logr_logger(monkeypatch):
    """The ``logr`` logger with no handlers, restored afterwards."""
    root = logging.getLogger("logr")
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.NOTSET)
    return root


def _lines(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        if line.strip():
            out.append(json.loads(line))  # raises on any line that isn't one JSON object
    return out


# --- settings -----------------------------------------------------------------------


def test_text_is_the_default():
    assert logging_config.log_format({}) == "text"
    assert logging_config.log_format({"LOGR_LOG_FORMAT": " JSON "}) == "json"
    cfg = logging_config.server_log_config({})
    assert cfg["formatters"]["access"]["()"] == "uvicorn.logging.AccessFormatter"


def test_unknown_format_is_a_startup_error(tmp_path, monkeypatch, capsys):
    import logr.api

    monkeypatch.setattr(logr.api, "run", lambda *a, **kw: pytest.fail("server started"))
    monkeypatch.setenv("LOGR_LOG_FORMAT", "jsno")
    assert cli.main(["--db", str(tmp_path / "a.db"), "serve"]) == 2
    assert "LOGR_LOG_FORMAT" in capsys.readouterr().err
    assert cli.main(["--db", str(tmp_path / "a.db"), "daemon"]) == 2


def test_startup_note_is_json_too(tmp_path, monkeypatch, capsys, logr_logger):
    import logr.api

    monkeypatch.setattr(logr.api, "run", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "DEFAULT_WEB_DIR", tmp_path / "missing")
    monkeypatch.setenv("LOGR_LOG_FORMAT", "json")
    assert cli.main(["--db", str(tmp_path / "a.db"), "serve"]) == 0
    rows = _lines(capsys.readouterr().err)
    assert [r["level"] for r in rows if "no built dashboard" in r["message"]] == ["WARNING"]


# --- formatter -----------------------------------------------------------------------


def test_json_lines_for_app_logs_with_secrets_redacted(logr_logger):
    stream = io.StringIO()
    logging_config.setup({"LOGR_LOG_FORMAT": "json"}, stream=stream)
    log = logging.getLogger("logr.test")
    log.info("fetched %s", "https://x.org/api/calendar.ics?token=s3cretFeedTok")
    try:
        raise RuntimeError("callback failed for /api/auth/github/callback?code=s3cretOAuthCode&state=1")
    except RuntimeError:
        log.exception("sign-in broke")
    log.warning("telegram https://api.telegram.org/bot123456:AAH-s3cretBotTok/sendMessage")
    rows = _lines(stream.getvalue())
    assert [(r["level"], r["logger"]) for r in rows] == [
        ("INFO", "logr.test"), ("ERROR", "logr.test"), ("WARNING", "logr.test")]
    assert all(set(r) >= {"time", "level", "logger", "message"} for r in rows)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", rows[0]["time"])
    assert rows[0]["message"] == "fetched https://x.org/api/calendar.ics?token=[redacted]"
    assert "RuntimeError" in rows[1]["exception"]
    text = stream.getvalue()
    assert "s3cretFeedTok" not in text and "s3cretOAuthCode" not in text and "s3cretBotTok" not in text


def test_text_logs_blank_secrets_in_arguments_that_are_not_text(logr_logger):
    # An exception (or URL object) passed as a %s argument: RedactSecrets only
    # rewrote str arguments, so its credential reached the text log.
    stream = io.StringIO()
    logging_config.setup({"LOGR_LOG_FORMAT": "text"}, stream=stream)
    err = RuntimeError("Client error '404' for url 'https://api.telegram.org/bot123456:AAH-s3cretBotTok/getMe'")
    logging.getLogger("logr.test").warning("telegram failed: %s (%d tries)", err, 3)
    text = stream.getvalue()
    assert "telegram failed: Client error '404'" in text and "(3 tries)" in text
    assert "s3cretBotTok" not in text


def test_formatter_blanks_secrets_on_its_own():
    # The handlers also carry RedactSecrets, but a formatter attached anywhere
    # else (another handler, a library's logger) must not print a credential.
    fmt = logging_config.JsonFormatter()
    access = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("10.0.0.1:5000", "GET", "/api/calendar.ics?token=s3cretFeedTok", "1.1", 200), None)
    app = logging.LogRecord("logr.x", logging.WARNING, "", 0, "joined with %s",
                            ("https://logr.example.org/?invite=s3cretInvite",), None)
    rows = [json.loads(fmt.format(access)), json.loads(fmt.format(app))]
    assert rows[0]["path"] == "/api/calendar.ics?token=[redacted]" and rows[0]["status"] == 200
    assert rows[1]["message"] == "joined with https://logr.example.org/?invite=[redacted]"
    assert not any(s in json.dumps(rows) for s in SECRETS)


def test_json_access_lines(capsys):
    import uvicorn.logging  # noqa: F401

    logging.config.dictConfig(logging_config.server_log_config({"LOGR_LOG_FORMAT": "json"}))
    access = logging.getLogger("uvicorn.access")
    access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET",
                "/api/calendar.ics?token=s3cretFeedTok&x=1", "1.1", 200)
    access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET", "/?invite=s3cretInvite", "1.1", 302)
    logging.getLogger("uvicorn.error").info("Application startup complete.")
    out = capsys.readouterr()
    rows = _lines(out.out) + _lines(out.err)
    assert {"method": "GET", "path": "/api/calendar.ics?token=[redacted]&x=1", "status": 200}.items() <= rows[0].items()
    assert rows[1]["path"] == "/?invite=[redacted]" and rows[1]["status"] == 302
    assert rows[2]["logger"] == "uvicorn.error" and rows[2]["message"] == "Application startup complete."
    assert not any(s in out.out + out.err for s in SECRETS)


# --- the real processes -------------------------------------------------------------


def _env_for(tmp_path, **extra):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONPATH": str(SRC),
           "PYTHONUNBUFFERED": "1", "LOGR_AUTH": "local", "LOGR_LOG_FORMAT": "json"}
    env.update(extra)
    return env


def _wait_for(path: Path, pattern: str, proc: subprocess.Popen, timeout: float = 30) -> re.Match:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        m = re.search(pattern, path.read_text() if path.exists() else "")
        if m:
            return m
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    proc.kill()
    raise AssertionError(f"{pattern!r} never appeared:\n{path.read_text() if path.exists() else ''}")


def test_server_writes_only_json_lines_and_no_secrets(tmp_path):
    out, err = tmp_path / "out.log", tmp_path / "err.log"
    with out.open("w") as fo, err.open("w") as fe:
        proc = subprocess.Popen([sys.executable, "-m", "logr.cli", "--db", str(tmp_path / "s.db"), "serve",
                                 "--port", "0", "--static", str(tmp_path / "no-dashboard")],
                                env=_env_for(tmp_path), stdout=fo, stderr=fe, cwd=tmp_path)
        try:
            port = _wait_for(err, r"Uvicorn running on http://127\.0\.0\.1:(\d+)", proc).group(1)
            base = f"http://127.0.0.1:{port}"
            assert httpx.get(base + "/api/health").status_code == 200
            httpx.get(base + "/api/calendar.ics?token=s3cretFeedTok")
            httpx.get(base + "/api/auth/github/callback?code=s3cretOAuthCode&state=zz")
            httpx.get(base + "/api/me?invite=s3cretInvite")
        finally:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=30)
    text = out.read_text() + err.read_text()
    rows = _lines(out.read_text()) + _lines(err.read_text())
    access = [r for r in rows if r["logger"] == "uvicorn.access"]
    assert [(r["method"], r["path"].split("?")[0], r["status"]) for r in access][:2] == [
        ("GET", "/api/health", 200), ("GET", "/api/calendar.ics", access[1]["status"])]
    assert all(isinstance(r["duration_ms"], int | float) and r["duration_ms"] >= 0 for r in access)
    assert any(r["path"] == "/api/me?invite=[redacted]" for r in access)
    assert not any(s in text for s in SECRETS)


def test_daemon_writes_only_json_lines(tmp_path):
    err = tmp_path / "err.log"
    with err.open("w") as fe:
        proc = subprocess.Popen([sys.executable, "-m", "logr.cli", "--db", str(tmp_path / "d.db"), "daemon"],
                                env=_env_for(tmp_path), stdout=subprocess.PIPE, stderr=fe, cwd=tmp_path, text=True)
        try:
            _wait_for(err, r"scheduler started", proc)
        finally:
            proc.send_signal(signal.SIGTERM)
            stdout, _ = proc.communicate(timeout=40)
    rows = _lines(err.read_text()) + _lines(stdout)
    messages = [r["message"] for r in rows]
    assert any(m.startswith("logr daemon: syncing every 6h") for m in messages)
    assert any("shutting down" in m for m in messages)
    assert all(r["logger"].startswith("logr") for r in rows)

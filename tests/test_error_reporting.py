"""Optional Sentry error reporting (LOGR_SENTRY_DSN): on only with a DSN and the
package; nothing personal or secret leaves the server. A fake ``sentry_sdk``
module stands in for the real one, so nothing touches the network."""

import json
import logging
import sys
import types

import pytest

from logr import cli, error_reporting

DSN = "https://publickey@o1.ingest.example.invalid/42"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for var in ("LOGR_AUTH", "LOGR_LOG_FORMAT", "LOGR_SENTRY_DSN", "LOGR_SENTRY_ENVIRONMENT"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def fake_sentry(monkeypatch):
    mod = types.ModuleType("sentry_sdk")
    mod.VERSION = "3.0.2"  # type: ignore[attr-defined]
    mod.calls = []  # type: ignore[attr-defined]
    mod.init = lambda **kw: mod.calls.append(kw)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentry_sdk", mod)
    return mod


@pytest.fixture
def no_sentry(monkeypatch):
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)  # `import sentry_sdk` raises ImportError


def test_off_without_a_dsn(fake_sentry):
    assert error_reporting.init("web", env={}) is False
    assert error_reporting.init("web", env={"LOGR_SENTRY_DSN": "  "}) is False
    assert fake_sentry.calls == []


def test_on_with_a_dsn_and_no_pii(fake_sentry):
    # sentry-sdk 3 collects user details, frame variables and request bodies
    # unless ``data_collection`` says not to; it rejects the 2.x option names.
    assert error_reporting.init("scheduler", env={"LOGR_SENTRY_DSN": DSN, "LOGR_SENTRY_ENVIRONMENT": "beta"})
    (kw,) = fake_sentry.calls
    assert kw["dsn"] == DSN and kw["environment"] == "beta" and kw["server_name"] == "logr-scheduler"
    assert "send_default_pii" not in kw and "include_local_variables" not in kw
    dc = kw["data_collection"]
    assert dc["user_info"] is False
    assert dc["stack_frame_variables"] is False  # frame locals can hold passwords and user data
    assert dc["http_bodies"] == [] and kw["max_request_body_size"] == "never"
    assert dc["cookies"] == {"mode": "off"}
    assert {"token", "code", "invite"} <= set(dc["url_query_params"]["terms"])
    assert callable(kw["before_send"]) and callable(kw["before_breadcrumb"])


def test_sentry_sdk_2_gets_its_own_option_names(fake_sentry):
    fake_sentry.VERSION = "2.43.0"
    assert error_reporting.init("web", env={"LOGR_SENTRY_DSN": DSN})
    (kw,) = fake_sentry.calls
    assert "data_collection" not in kw
    assert kw["send_default_pii"] is False and kw["include_local_variables"] is False
    assert kw["max_request_body_size"] == "never"


def _event():
    """Roughly what the FastAPI integration sends for an error during a request."""
    return {
        "level": "error",
        "user": {"id": "github:12345", "email": "ana@example.org", "ip_address": "203.0.113.9"},
        "request": {
            "method": "GET",
            "url": "https://logr.example.org/api/calendar.ics?token=s3cretFeedTok",
            "query_string": "token=s3cretFeedTok&code=s3cretOAuthCode",
            "headers": {"Authorization": "Bearer s3cretBearer", "Cookie": "logr_session=s3cretCookie",
                        "X-Forwarded-For": "203.0.113.9", "User-Agent": "cal/1.0", "Host": "logr.example.org"},
            "cookies": {"logr_session": "s3cretCookie"},
            "data": {"note": "my private note"},
            "env": {"REMOTE_ADDR": "203.0.113.9"},
        },
        "exception": {"values": [{"type": "HTTPStatusError", "value":
                                  "Client error for url 'https://api.telegram.org/bot123456:AAH-s3cretBot/sendMessage'"}]},
        "breadcrumbs": {"values": [
            {"category": "uvicorn.access", "message": 'GET /?invite=s3cretInvite HTTP/1.1" 302'},
            {"category": "httpx", "data": {"url": "https://discord.com/api/webhooks/987/s3cretHook"}},
        ]},
    }


SECRETS = ("s3cretFeedTok", "s3cretOAuthCode", "s3cretBearer", "s3cretCookie", "s3cretBot", "s3cretInvite",
           "s3cretHook", "ana@example.org", "203.0.113.9", "my private note")


def test_before_send_strips_personal_data_and_secrets(fake_sentry):
    error_reporting.init("web", env={"LOGR_SENTRY_DSN": DSN})
    out = fake_sentry.calls[0]["before_send"](_event(), {})
    text = json.dumps(out)
    assert [s for s in SECRETS if s in text] == []
    # still useful for debugging
    assert out["request"]["method"] == "GET"
    assert out["request"]["url"] == "https://logr.example.org/api/calendar.ics?token=[redacted]"
    assert out["request"]["headers"] == {"User-Agent": "cal/1.0", "Host": "logr.example.org"}
    assert out["exception"]["values"][0]["type"] == "HTTPStatusError"


def test_breadcrumbs_are_scrubbed_when_recorded(fake_sentry):
    error_reporting.init("web", env={"LOGR_SENTRY_DSN": DSN})
    crumb = fake_sentry.calls[0]["before_breadcrumb"](
        {"category": "uvicorn.access", "message": "GET /api/auth/google/callback?code=s3cretOAuthCode"}, {})
    assert crumb["message"] == "GET /api/auth/google/callback?code=[redacted]"


def test_without_the_package_one_warning_and_carry_on(no_sentry, caplog):
    with caplog.at_level(logging.WARNING, logger="logr"):
        assert error_reporting.init("web", env={"LOGR_SENTRY_DSN": DSN}) is False
    (rec,) = [r for r in caplog.records if r.name.startswith("logr")]
    assert rec.levelno == logging.WARNING and "sentry-sdk" in rec.getMessage()
    assert DSN not in rec.getMessage()  # the DSN's key is a credential


@pytest.fixture
def served(monkeypatch):
    pytest.importorskip("fastapi")
    import logr.api

    calls = []
    monkeypatch.setattr(logr.api, "run", lambda *a, **kw: calls.append(a))
    root = logging.getLogger("logr")
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.NOTSET)
    return calls


def test_serve_reports_errors_when_configured(tmp_path, monkeypatch, served, fake_sentry):
    monkeypatch.setenv("LOGR_SENTRY_DSN", DSN)
    assert cli.main(["--db", str(tmp_path / "a.db"), "serve"]) == 0
    assert [c["server_name"] for c in fake_sentry.calls] == ["logr-web"] and len(served) == 1


def test_serve_starts_without_the_package(tmp_path, monkeypatch, served, no_sentry, caplog):
    monkeypatch.setenv("LOGR_SENTRY_DSN", DSN)
    with caplog.at_level(logging.WARNING, logger="logr"):
        assert cli.main(["--db", str(tmp_path / "a.db"), "serve"]) == 0
    assert len(served) == 1
    assert sum("sentry-sdk" in r.getMessage() for r in caplog.records) == 1

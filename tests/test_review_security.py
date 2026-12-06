"""Phase 7 adversarial security review: each ``test_reveals_bug_*`` fails on the
reviewed code (c85af39) because of the weakness its comment describes."""
from __future__ import annotations

import io
import json
import logging
import smtplib
import sqlite3
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from logr import accounts, emailconfirm, error_reporting, logging_config, notify, scheduler
from logr.api import create_app, ratelimit
from logr.auth import SESSION_COOKIE, AuthConfig
from logr.models import Hackathon, Source
from logr.scopes import Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Tracker

NOW = datetime(2027, 6, 1, 12, tzinfo=UTC)
H = {"X-Requested-With": "logr"}
ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "i",
       "LOGR_GITHUB_CLIENT_SECRET": "s", "LOGR_ADMINS": "github:42"}


def _soon() -> Hackathon:
    return Hackathon(source=Source.DEVPOST, source_id="a", title="Hack A", url="https://a.example",
                     registration_closes_at=NOW + timedelta(hours=20))


def _users(s: Store, *ids: str) -> dict[str, str]:
    tokens = {}
    for uid in ids:
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                     (uid, uid, uid, "2026-01-01T00:00:00Z"))
        s.db.commit()
        tokens[uid] = accounts.start_session(s.db, uid, "test")
    return tokens


def server(tmp_path):
    """An OAuth-mode server with an admin (github:42) and a user (github:7), both signed in."""
    db = tmp_path / "sec.db"
    s = Store(db)
    s.upsert_many([_soon()])
    tokens = _users(s, "github:42", "github:7")
    s.close()
    return create_app(db, auth=AuthConfig.from_env(ENV)), tokens


# --- rate limits ---------------------------------------------------------------------------


def test_reveals_bug_signed_out_writes_dodge_the_limit_with_made_up_cookies(tmp_path, monkeypatch):
    # The write limit is keyed on whatever logr_session cookie the request
    # carries, checked against nothing, so a signed-out client that sends a new
    # made-up cookie with every request is never limited (the per-address
    # fallback only applies when there is no cookie at all).
    monkeypatch.setattr(ratelimit, "WRITE", ratelimit.Limit("write", 3, 60))
    app, _ = server(tmp_path)
    c = TestClient(app, client=("203.0.113.9", 5000))
    codes = [c.post("/api/email/confirm", json={"token": "guess"},
                    headers={**H, "Cookie": f"{SESSION_COOKIE}=made-up-{i}"}).status_code for i in range(10)]
    assert 429 in codes, codes


def test_reveals_bug_a_decoy_session_cookie_dodges_the_write_limit(tmp_path, monkeypatch):
    # The limiter keys on the FIRST logr_session cookie in the header, Starlette
    # signs the request in with the LAST one. A signed-in user (or a script with
    # a stolen cookie) puts a fresh decoy first and is never limited.
    monkeypatch.setattr(ratelimit, "WRITE", ratelimit.Limit("write", 3, 60))
    app, tokens = server(tmp_path)
    c = TestClient(app)
    real = tokens["github:7"]
    codes = [c.put("/api/prefs/tz", json={"value": "UTC"},
                   headers={**H, "Cookie": f"{SESSION_COOKIE}=decoy-{i}; {SESSION_COOKIE}={real}"}).status_code
             for i in range(10)]
    assert codes[:3] == [200, 200, 200]  # signed in as the real session
    assert 429 in codes, codes


def test_reveals_bug_each_address_of_one_ipv6_network_gets_its_own_sign_in_limit(tmp_path):
    # Per-address keys are whole IPv6 addresses; anyone with a /64 (every VPS
    # and most home connections) has 2^64 of them, so the sign-in limit (and
    # the read limit) don't apply to them.
    app, _ = server(tmp_path)
    first = TestClient(app, client=("2001:db8:1:2::1", 5000), follow_redirects=False)
    assert [first.get("/api/auth/github/login").status_code
            for _ in range(ratelimit.AUTH.limit + 1)][-1] == 429
    neighbour = TestClient(app, client=("2001:db8:1:2::2", 5000), follow_redirects=False)
    assert neighbour.get("/api/auth/github/login").status_code == 429


def test_reveals_bug_the_limiter_grows_past_its_key_cap(monkeypatch):
    # Over _MAX_KEYS the limiter only drops keys whose time has passed; live
    # ones (a sign-in key lives 20 s) are all kept, so the dict keeps growing
    # and every further hit copies the whole dict under the lock (about 2.5 ms
    # per request at 52,000 keys instead of microseconds).
    monkeypatch.setattr(ratelimit, "_MAX_KEYS", 100)
    rl = ratelimit.RateLimiter(clock=lambda: 1000.0)
    for i in range(1000):
        rl.hit(ratelimit.AUTH, f"2001:db8::{i:x}")
    assert len(rl._tat) <= 100


# --- headers and caching -------------------------------------------------------------------


def test_reveals_bug_a_server_error_has_no_security_headers(tmp_path):
    # SecurityHeaders sits inside Starlette's ServerErrorMiddleware, so the 500
    # for any unhandled exception goes out without nosniff, CSP or framing
    # rules. A real one any visitor can cause: a far-off date in /api/calendar.
    app, _ = server(tmp_path)

    def boom() -> None:
        raise RuntimeError("unexpected")

    app.add_api_route("/api/review-boom", boom)
    c = TestClient(app, raise_server_exceptions=False)
    for path in ("/api/calendar?from=0001-01-01T00:00:00%2B23:59&to=0001-01-02T00:00:00Z", "/api/review-boom"):
        r = c.get(path)
        assert r.headers.get("x-content-type-options") == "nosniff", (path, r.status_code)
        assert "content-security-policy" in r.headers, (path, r.status_code)


def test_reveals_bug_personal_responses_may_be_kept_by_shared_caches(tmp_path):
    # Only the ETag'd reads say "private"; these signed-in answers (the feed
    # URL is a credential) carry no Cache-Control and no Vary, so a caching
    # proxy or CDN in front of Logr may store one user's answer and serve it
    # to the next request for the same URL.
    app, tokens = server(tmp_path)
    c = TestClient(app, cookies={SESSION_COOKIE: tokens["github:42"]})
    unmarked = {}
    for path in ("/api/feed", "/api/me", "/api/me/sessions", "/api/prefs", "/api/notify", "/api/searches",
                 "/api/admin/users", "/api/admin/invites"):
        r = c.get(path)
        assert r.status_code == 200, path
        cc = r.headers.get("cache-control", "")
        if "private" not in cc and "no-store" not in cc:
            unmarked[path] = cc or None
    assert unmarked == {}


# --- unbounded input -----------------------------------------------------------------------


def test_reveals_bug_request_bodies_have_no_size_limit(tmp_path):
    # Nothing (app, uvicorn or the Caddyfile) caps a request body: a signed-out
    # client's 8 MB JSON is read into memory and parsed in full (the 400 below
    # is the confirm code's answer, after parsing), and the write limit counts
    # requests, not bytes.
    app, _ = server(tmp_path)
    body = json.dumps({"token": "guess", "pad": "a" * (8 * 1024 * 1024)})
    r = TestClient(app).post("/api/email/confirm", content=body,
                             headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 413, r.status_code


def test_reveals_bug_a_preference_value_can_be_any_size(tmp_path):
    # limits.py is there so one account can't fill the disk, but luma_near has
    # no length check: any "lat,lng" float parses, however many digits it has.
    app, tokens = server(tmp_path)
    c = TestClient(app, cookies={SESSION_COOKIE: tokens["github:7"]})
    value = "0." + "0" * 1_000_000 + "1,77.59"
    r = c.put("/api/prefs/luma_near", headers=H, json={"value": value})
    db = sqlite3.connect(app.state.db_path)
    stored = db.execute("SELECT length(value) FROM preferences WHERE user_id='github:7' AND key='luma_near'").fetchone()
    db.close()
    assert (r.status_code, stored) == (400, None)


# --- logs and error reports ----------------------------------------------------------------


def test_reveals_bug_text_logs_keep_credentials_in_exception_text(monkeypatch):
    # logging_config promises credentials in URLs are blanked "either way", but
    # RedactSecrets only rewrites the message and args: the exception text the
    # text formatter appends (LOGR_LOG_FORMAT's default) is written as is. The
    # JSON formatter does redact it.
    root = logging.getLogger("logr")
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    out = io.StringIO()
    logging_config.setup(env={"LOGR_LOG_FORMAT": "text"}, stream=out)
    url = "https://api.telegram.org/bot123456:SECRETbotTOKEN/sendMessage"
    try:
        raise RuntimeError(f"Client error '401 Unauthorized' for url '{url}'")
    except RuntimeError:
        logging.getLogger("logr.scheduler").exception("scheduled job %r failed", "notify")
    assert "scheduled job 'notify' failed" in out.getvalue()
    assert "SECRETbotTOKEN" not in out.getvalue()


class _Refuses550:
    """smtplib.SMTP whose server refuses every recipient for good."""

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **kw):
        pass

    def login(self, *a):
        pass

    def send_message(self, em):
        raise smtplib.SMTPRecipientsRefused({em["To"]: (550, b"5.1.1 no such user")})


def test_reveals_bug_a_bounced_address_goes_into_the_log_and_error_reports(tmp_path, monkeypatch, caplog):
    # The scheduler logs "email bounced for good, stopped: github:7:
    # <address>": a user's email address in the server log (the privacy page
    # lists IP, time, address requested and status only), and, with Sentry on,
    # in breadcrumbs, which scrub_breadcrumb passes through although
    # error_reporting promises "nothing personal".
    db = tmp_path / "b.db"
    s = Store(db)
    s.upsert_many([_soon()])
    _users(s, "github:7")
    Tracker(s.db, Scope.user("github:7")).track("devpost:a")
    Preferences(s.db, "github:7").set("notify_email", "gone@example.com")
    emailconfirm.confirm(s.db, emailconfirm.start(s.db, "github:7", "gone@example.com"))
    s.close()
    for k, v in {"LOGR_SMTP_HOST": "smtp.example.com", "LOGR_SMTP_PORT": "25", "LOGR_SMTP_STARTTLS": "false",
                 "LOGR_SMTP_FROM": "logr@example.com"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(notify.smtplib, "SMTP", _Refuses550)
    monkeypatch.setattr(logging.getLogger("logr"), "handlers", [])  # an earlier test's handler may hold a closed stream
    with caplog.at_level(logging.INFO, logger="logr"):
        scheduler.default_notify_fn(db)(NOW)
    s = Store(db)
    assert emailconfirm.state(s.db, "github:7", "gone@example.com") == "bounced"  # the bounce happened
    s.close()
    lines = [r.getMessage() for r in caplog.records]
    crumbs = [error_reporting.scrub_breadcrumb({"type": "log", "category": "logr.scheduler", "message": m})
              for m in lines]
    assert not [m for m in lines if "gone@example.com" in m]
    assert not [c for c in crumbs if "gone@example.com" in c["message"]]

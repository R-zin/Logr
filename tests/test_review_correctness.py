"""Adversarial correctness review of Phase 7 (cdddad6..c85af39).

Every ``test_reveals_bug_*`` here fails on the reviewed code because of the bug
it names; nothing in ``src/`` was changed by the review.
"""
from __future__ import annotations

import logging
import smtplib
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from logr import accounts, emailconfirm, notify, scheduler
from logr.api import create_app, ratelimit
from logr.auth import AuthConfig
from logr.models import Hackathon, Source
from logr.scopes import Scope
from logr.searches import Preferences
from logr.store import Store
from logr.tracking import Tracker

NOW = datetime(2027, 6, 1, 12, tzinfo=UTC)
H = {"X-Requested-With": "logr"}
OAUTH_ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40,
             "LOGR_GITHUB_CLIENT_ID": "i", "LOGR_GITHUB_CLIENT_SECRET": "s"}


def soon(sid: str = "a") -> Hackathon:
    """Registration closes in 20 hours: the 1-day reminder is due at NOW."""
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=f"H {sid}", url=f"https://{sid}.example",
                     registration_closes_at=NOW + timedelta(hours=20))


def signed_in(tmp_path, user_id: str = "github:7") -> tuple[TestClient, str]:
    """An oauth-mode app and a live session token for ``user_id`` (a plain user, not an admin)."""
    db = tmp_path / "o.db"
    s = Store(db)
    with s.db:
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?,?,?,?,?)",
                     (user_id, "github", "ada", "Ada", "2026-01-01T00:00:00Z"))
    token = accounts.start_session(s.db, user_id, "test")
    s.close()
    return TestClient(create_app(db, auth=AuthConfig.from_env(OAUTH_ENV))), token


# --- rate limits ---------------------------------------------------------------------------


def test_reveals_bug_write_limit_is_bypassed_with_a_second_session_cookie(tmp_path, monkeypatch):
    # RateLimitMiddleware keys the WRITE limit on the FIRST logr_session cookie in
    # the header (ratelimit._session_key), but sign-in reads the LAST one
    # (Starlette's cookie parser: later names win). A script holding a user's
    # cookie prepends a random one per request: every write is made as that
    # user, each in a fresh bucket.
    monkeypatch.setattr(ratelimit, "WRITE", ratelimit.Limit("write", 3, 60))
    c, token = signed_in(tmp_path)
    codes = [c.put("/api/prefs/tz", json={"value": "UTC"},
                   headers={**H, "Cookie": f"logr_session=junk{i}; logr_session={token}"}).status_code
             for i in range(6)]
    assert codes.count(200) <= ratelimit.WRITE.limit, codes  # one user, one session: 3 writes a minute


def test_reveals_bug_read_burst_loses_a_request_to_float_rounding():
    # GCRA adds window/limit (0.05 s for READ, not exact in binary) once per
    # request. At about a third of clock readings the sum after 1,200 additions
    # exceeds 60.0 by a rounding error, so the 1,200th request of a burst gets
    # 429. 98765.4321 is time.monotonic() about 27 hours after boot.
    t = 98765.4321
    rl = ratelimit.RateLimiter(clock=lambda: t)
    allowed = sum(1 for _ in range(ratelimit.READ.limit) if rl.hit(ratelimit.READ, "203.0.113.7") == 0.0)
    assert allowed == ratelimit.READ.limit


# --- the daily message cap ------------------------------------------------------------------


class Recorder:
    """A channel factory whose one channel records what it sends."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def factory(self, prefs, config):
        rec = self

        class Ch:
            name = "discord"

            def send(self, msg):
                rec.sent.append(msg.key)
        return [Ch()]


def test_reveals_bug_daily_cap_misreads_a_delivery_in_the_same_second_as_the_window_edge(tmp_path, monkeypatch):
    # Outbox.delivered_since compares ISO strings. isoformat() drops ".000000",
    # so "...12:00:00.500000Z" sorts BEFORE "...12:00:00Z" ('.' < 'Z'): a message
    # sent half a second inside the 24-hour window isn't counted, and the cap
    # lets one more through.
    monkeypatch.setattr(notify, "DAILY_CAP", 1)
    s = Store(tmp_path / "c.db")
    s.upsert_many([soon()])
    Tracker(s.db, Scope.user("local")).track("devpost:a")  # local mode's user: no confirmation needed
    sent_at = NOW - timedelta(days=1) + timedelta(milliseconds=500)  # 23 h 59 min 59.5 s ago
    notify.Outbox(s.db).mark_sent("local", "earlier", "discord", sent_at)
    rec = Recorder()
    rep = notify.run_pass(s, NOW, notify.NotifierConfig(), channel_factory=rec.factory)
    assert rec.sent == [] and rep.capped == ["local"], f"a 2nd message went out within 24 h: {rec.sent}"


# --- privacy of the logs ----------------------------------------------------------------------


class Refuses550:
    """smtplib.SMTP stand-in whose server refuses every recipient for good."""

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


def test_reveals_bug_a_hard_bounce_writes_the_users_email_address_to_the_log(tmp_path, monkeypatch, caplog):
    # scheduler.default_notify_fn logs every PassReport.bounced entry, which is
    # "user: address", at WARNING: the reminder address (personal data) goes to
    # the daemon's log, and with Sentry on, into breadcrumbs (scrub_breadcrumb
    # blanks URL credentials only). The privacy page says logs hold request lines.
    monkeypatch.setattr(notify.smtplib, "SMTP", Refuses550)
    monkeypatch.setenv("LOGR_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("LOGR_SMTP_FROM", "logr@example.com")
    monkeypatch.delenv("LOGR_AUTH", raising=False)
    db = tmp_path / "b.db"
    s = Store(db)
    s.upsert_many([soon()])
    Tracker(s.db, Scope.user("github:7")).track("devpost:a")
    Preferences(s.db, "github:7").set("notify_email", "gone.person@example.com")
    emailconfirm.confirm(s.db, emailconfirm.start(s.db, "github:7", "gone.person@example.com"))
    s.close()
    # an earlier test may leave a handler on a closed stream on "logr"; caplog is enough here
    monkeypatch.setattr(logging.getLogger("logr"), "handlers", [])
    caplog.set_level(logging.INFO, logger="logr")
    scheduler.default_notify_fn(db)(NOW)
    s = Store(db)
    assert emailconfirm.state(s.db, "github:7", "gone.person@example.com") == "bounced"  # the pass ran
    s.close()
    assert "gone.person@example.com" not in caplog.text


# --- size limits --------------------------------------------------------------------------------


def test_reveals_bug_a_preference_value_has_no_size_limit(tmp_path):
    # limits.py: "they stop one account (or a script with its cookie) from filling
    # the server's disk". PUT /api/prefs/luma_near accepts any number of places,
    # so one non-admin account stores a value as large as the request body (there
    # is no body limit either); 300 KB here.
    c, token = signed_in(tmp_path)
    value = ";".join(["12.9716,77.5946"] * 20_000)
    r = c.put("/api/prefs/luma_near", json={"value": value}, headers={**H, "Cookie": f"logr_session={token}"})
    assert r.status_code == 400, f"stored {len(value):,} characters (HTTP {r.status_code})"

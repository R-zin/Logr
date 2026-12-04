"""Phase 7.2: abuse limits. Sending only to confirmed and allowed destinations,
message caps, rate limits, size limits."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

from logr import notify, userdata
from logr.models import Hackathon, Source
from logr.store import Store
from logr.tracking import Tracker

NOW = datetime(2027, 6, 1, 12, tzinfo=UTC)


def soon(sid="a"):
    return Hackathon(source=Source.DEVPOST, source_id=sid, title=f"H {sid}", url=f"https://{sid}.example",
                     registration_closes_at=NOW + timedelta(hours=20))


def record_posts(monkeypatch) -> list[str]:
    """Every URL the notification channels POST to (nothing leaves the machine)."""
    posted: list[str] = []
    real = httpx.Client

    def handler(req: httpx.Request) -> httpx.Response:
        posted.append(str(req.url))
        return httpx.Response(204)

    monkeypatch.setattr(notify.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    return posted


def test_reveals_bug_an_imported_webhook_can_point_anywhere(tmp_path, monkeypatch):
    # `logr import` wrote preference values as they were in the file, and the
    # Discord channel posted to whatever URL was stored: an export edited to
    # point at an internal address made the server send requests there (SSRF).
    src = Store(tmp_path / "a.db")
    src.upsert_many([soon()])
    Tracker(src.db, "github:7").track("devpost:a")
    data = userdata.export_user(src.db, "github:7")
    data["tables"]["preferences"] = [{"key": "notify_discord_webhook", "updated_at": "2027-01-01T00:00:00Z",
                                      "value": "http://169.254.169.254/latest/meta-data/x"}]
    dst = Store(tmp_path / "b.db")
    dst.upsert_many([soon()])
    posted = record_posts(monkeypatch)
    try:
        userdata.import_user(dst.db, data, "github:7")
    except userdata.BadExport:
        pass  # refusing the file is fine too
    notify.run_pass(dst, NOW, notify.NotifierConfig())
    assert [u for u in posted if not u.startswith("https://discord.com/")] == []


def test_a_bad_destination_already_in_the_database_is_never_used(tmp_path, monkeypatch, caplog):
    # Written by an older version or by hand: the send path checks again.
    from logr.searches import Preferences
    s = Store(tmp_path / "a.db")
    s.upsert_many([soon()])
    Tracker(s.db, "github:7").track("devpost:a")
    s.db.execute("INSERT INTO preferences (user_id, key, value, updated_at) VALUES (?,?,?,?)",
                 ("github:7", "notify_discord_webhook", "http://10.0.0.5/hook", "2027-01-01T00:00:00Z"))
    s.db.commit()
    posted = record_posts(monkeypatch)
    notify.run_pass(s, NOW, notify.NotifierConfig())
    assert posted == []
    assert "ignoring an invalid notify_discord_webhook" in caplog.text and "10.0.0.5" not in caplog.text
    # a valid webhook is still used
    Preferences(s.db, "github:7").set("notify_discord_webhook", "https://discord.com/api/webhooks/12345/" + "a" * 30)
    notify.run_pass(s, NOW + timedelta(hours=1), notify.NotifierConfig())
    assert posted and all(u.startswith("https://discord.com/api/webhooks/12345/") for u in posted)


def test_import_rejects_bad_preference_values(tmp_path):
    import pytest
    s = Store(tmp_path / "a.db")
    base = userdata.export_user(s.db, "x")
    for row, err in [({"key": "is_admin", "value": "1"}, "unknown preference"),
                     ({"key": "tz", "value": "Mars/Base"}, "unknown timezone"),
                     ({"key": "notify_email", "value": "not an email"}, "notify_email must be"),
                     ({"key": "remind_offsets", "value": 5}, "must be text")]:
        data = {**base, "tables": {"preferences": [{**row, "updated_at": "2027-01-01T00:00:00Z"}]}}
        with pytest.raises(userdata.BadExport, match=err):
            userdata.import_user(s.db, data, "x")


# --- size limits per user ----------------------------------------------------------------


def _client(tmp_path, n_listings=1):
    from fastapi.testclient import TestClient

    from logr.api import create_app
    from logr.auth import AuthConfig
    s = Store(tmp_path / "l.db")
    s.upsert_many([soon(str(i)) for i in range(n_listings)])
    s.close()
    return TestClient(create_app(tmp_path / "l.db", auth=AuthConfig())), {"X-Requested-With": "logr"}


def test_size_limits_through_the_api(tmp_path, monkeypatch):
    from logr import limits
    monkeypatch.setattr(limits, "TRACKED_MAX", 3)
    monkeypatch.setattr(limits, "TODOS_MAX", 2)
    monkeypatch.setattr(limits, "TEAM_MAX", 2)
    monkeypatch.setattr(limits, "SEARCHES_MAX", 2)
    monkeypatch.setattr(limits, "NOTES_TOTAL", 300)
    c, H = _client(tmp_path, 4)
    for i in range(3):
        assert c.post("/api/tracked", headers=H, json={"uid": f"devpost:{i}"}).status_code in (200, 201)
    r = c.post("/api/tracked", headers=H, json={"uid": "devpost:3"})
    assert r.status_code == 400 and "at most 3 tracked" in r.json()["detail"]
    assert c.post("/api/tracked", headers=H, json={"uid": "devpost:0"}).status_code in (200, 201)  # idempotent

    u = "/api/tracked/devpost:0"
    r = c.post(f"{u}/notes", headers=H, json={"text": "x" * (limits.NOTE_CHARS + 1)})
    assert r.status_code == 400 and f"{limits.NOTE_CHARS} characters" in r.json()["detail"]
    assert c.post(f"{u}/notes", headers=H, json={"text": "y" * 200}).status_code == 200
    r = c.post(f"{u}/notes", headers=H, json={"text": "z" * 200})
    assert r.status_code == 400 and "notes are full" in r.json()["detail"]

    for t in ("a", "b"):
        assert c.post(f"{u}/todos", headers=H, json={"text": t}).status_code in (200, 201)
    r = c.post(f"{u}/todos", headers=H, json={"text": "c"})
    assert r.status_code == 400 and "at most 2 to-dos" in r.json()["detail"]
    r = c.post("/api/tracked/devpost:1/todos", headers=H, json={"text": "t" * (limits.TODO_CHARS + 1)})
    assert r.status_code == 400

    for n in ("Asha", "Ravi"):
        assert c.post(f"{u}/team", headers=H, json={"name": n}).status_code == 200
    assert c.post(f"{u}/team", headers=H, json={"name": "asha"}).status_code == 200  # duplicate: no-op
    r = c.post(f"{u}/team", headers=H, json={"name": "Meera"})
    assert r.status_code == 400 and "at most 2 teammates" in r.json()["detail"]

    for n in ("one", "two"):
        assert c.put(f"/api/searches/{n}", headers=H, json={"filter": {"themes": ["ai"]}}).status_code == 200
    assert c.put("/api/searches/one", headers=H, json={"filter": {"themes": ["web"]}}).status_code == 200  # replace
    r = c.put("/api/searches/three", headers=H, json={"filter": {"themes": ["ai"]}})
    assert r.status_code == 400 and "at most 2 saved searches" in r.json()["detail"]

    r = c.patch(u, headers=H, json={"repo_url": "https://x.example/" + "r" * limits.URL_CHARS})
    assert r.status_code == 400


def test_size_limits_in_the_cli(tmp_path, capsys, monkeypatch):
    from logr import cli, limits
    monkeypatch.setattr(limits, "TODOS_MAX", 1)
    s = Store(tmp_path / "c.db")
    s.upsert_many([soon()])
    s.close()
    run = lambda *a: cli.main(["--db", str(tmp_path / "c.db"), *a])  # noqa: E731
    assert run("track", "devpost:a") == 0
    assert run("todo", "devpost:a", "add", "deck") == 0
    assert run("todo", "devpost:a", "add", "video") != 0
    assert "at most 1 to-dos" in capsys.readouterr().err


# --- rate limits ---------------------------------------------------------------------------


def test_limiter_allows_a_burst_then_the_steady_rate():
    from logr.api.ratelimit import Limit, RateLimiter
    t = [0.0]
    rl = RateLimiter(clock=lambda: t[0])
    rule = Limit("x", 5, 60)  # 5 a minute
    assert [rl.hit(rule, "a") for _ in range(5)] == [0.0] * 5
    assert rl.hit(rule, "a") == 12.0  # one frees up every 12 s
    assert rl.hit(rule, "b") == 0.0  # keys are separate
    t[0] = 12.0
    assert rl.hit(rule, "a") == 0.0 and rl.hit(rule, "a") > 0


def _app(tmp_path, client=("203.0.113.7", 5000)):
    from fastapi.testclient import TestClient

    from logr.api import create_app
    from logr.auth import AuthConfig
    app = create_app(tmp_path / "r.db", auth=AuthConfig.from_env(
        {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "i",
         "LOGR_GITHUB_CLIENT_SECRET": "s"}))
    return app, lambda ip=client[0]: TestClient(app, client=(ip, 5000), follow_redirects=False)


def test_sign_in_attempts_are_limited_per_address(tmp_path):
    from logr.api import ratelimit
    app, client = _app(tmp_path)
    c = client()
    codes = [c.get("/api/auth/github/login").status_code for _ in range(ratelimit.AUTH.limit + 1)]
    assert codes[:-1] == [302] * ratelimit.AUTH.limit
    r = c.get("/api/auth/github/login")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0 and "too many requests" in r.json()["detail"]
    assert client("198.51.100.1").get("/api/auth/github/login").status_code == 302  # someone else
    # A forged X-Forwarded-For doesn't make a new client: uvicorn alone sets the address, from trusted proxies.
    assert c.get("/api/auth/github/login", headers={"X-Forwarded-For": "192.0.2.99"}).status_code == 429


def test_writes_are_limited_per_session_and_reads_per_address(tmp_path, monkeypatch):
    from logr.api import ratelimit
    monkeypatch.setattr(ratelimit, "WRITE", ratelimit.Limit("write", 3, 60))
    monkeypatch.setattr(ratelimit, "READ", ratelimit.Limit("read", 4, 60))
    app, client = _app(tmp_path)
    a, b = client(), client()
    a.cookies.set("logr_session", "token-a")
    b.cookies.set("logr_session", "token-b")
    H = {"X-Requested-With": "logr"}
    assert [a.post("/api/auth/logout", headers=H).status_code for _ in range(4)] == [204, 204, 204, 429]
    assert b.post("/api/auth/logout", headers=H).status_code == 204  # another session, same address
    assert [a.get("/api/me").status_code for _ in range(5)] == [200] * 4 + [429]
    assert b.get("/api/me").status_code == 429  # reads count per address


def test_test_sends_are_limited_per_user(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from logr.api import create_app, ratelimit
    from logr.auth import AuthConfig
    from logr.searches import Preferences
    s = Store(tmp_path / "n.db")
    Preferences(s.db).set("notify_discord_webhook", "https://discord.com/api/webhooks/12345/" + "a" * 30)
    s.close()
    record_posts(monkeypatch)
    c = TestClient(create_app(tmp_path / "n.db", auth=AuthConfig()))
    H = {"X-Requested-With": "logr"}
    codes = [c.post("/api/notify/test", headers=H).status_code for _ in range(ratelimit.NOTIFY_TEST.limit + 1)]
    assert codes == [200] * ratelimit.NOTIFY_TEST.limit + [429]


def test_trusted_proxies_reach_uvicorn(monkeypatch):
    import uvicorn

    from logr.api import app as app_mod
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    monkeypatch.delenv("LOGR_TRUSTED_PROXIES", raising=False)
    app_mod.run(":memory:")
    assert seen["proxy_headers"] is True and seen["forwarded_allow_ips"] == "127.0.0.1,::1"
    monkeypatch.setenv("LOGR_TRUSTED_PROXIES", "10.0.0.0/8")
    app_mod.run(":memory:")
    assert seen["forwarded_allow_ips"] == "10.0.0.0/8"


# --- email: confirmed addresses only, daily cap, hard bounces -------------------------------


class Sink:
    """Channels that record what they'd send, by destination."""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []  # (channel, destination)
        self.bounce: set[str] = set()

    def factory(self, prefs, config):
        out = []
        for name, key in (("email", "notify_email"), ("discord", "notify_discord_webhook")):
            dest = prefs.get(key)
            if dest:
                out.append(self._ch(name, dest))
        return out

    def _ch(self, name, dest):
        sink = self

        class Ch:
            def send(self, msg):
                if dest in sink.bounce:
                    raise notify.HardBounce("email: refused for good (SMTP 550)")
                sink.sent.append((name, dest))
        Ch.name = name
        Ch.to = dest
        return Ch()


def _tracked_user(s, user_id, email, n=1):
    from logr.searches import Preferences
    s.upsert_many([soon(str(i)) for i in range(n)])
    tr = Tracker(s.db, user_id)
    for i in range(n):
        tr.track(f"devpost:{i}")
    Preferences(s.db, user_id).set("notify_email", email)


def test_reminders_go_only_to_a_confirmed_address(tmp_path):
    from logr import emailconfirm
    s = Store(tmp_path / "e.db")
    _tracked_user(s, "github:7", "victim@example.com")
    sink = Sink()
    rep = notify.run_pass(s, NOW, notify.NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == [] and "github:7: email (address not confirmed)" in rep.skipped_unconfigured
    token = emailconfirm.start(s.db, "github:7", "victim@example.com")
    assert emailconfirm.state(s.db, "github:7", "victim@example.com") == "pending"
    assert emailconfirm.confirm(s.db, token) == ("github:7", "victim@example.com")
    assert emailconfirm.confirm(s.db, token) is None  # a link works once
    notify.run_pass(s, NOW + timedelta(minutes=1), notify.NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == [("email", "victim@example.com")]


def test_the_local_user_needs_no_confirmation(tmp_path):
    s = Store(tmp_path / "e.db")
    _tracked_user(s, "local", "me@example.com")
    sink = Sink()
    notify.run_pass(s, NOW, notify.NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == [("email", "me@example.com")]


def test_confirmation_links_expire_and_a_new_address_needs_its_own(tmp_path, monkeypatch):
    from logr import accounts, emailconfirm
    t = [NOW]
    monkeypatch.setattr(accounts, "utcnow", lambda: t[0])
    monkeypatch.setattr(emailconfirm, "utcnow", lambda: t[0])
    s = Store(tmp_path / "e.db")
    old = emailconfirm.start(s.db, "u", "a@example.com")
    t[0] += emailconfirm.LINK_TTL + timedelta(minutes=1)
    assert emailconfirm.confirm(s.db, old) is None
    emailconfirm.confirm(s.db, emailconfirm.start(s.db, "u", "a@example.com"))
    assert emailconfirm.usable_prefs(s.db, "u", {"notify_email": "a@example.com"}) == {"notify_email": "a@example.com"}
    assert emailconfirm.usable_prefs(s.db, "u", {"notify_email": "b@example.com"}) == {}


def test_a_hard_bounce_stops_email_until_confirmed_again(tmp_path):
    from logr import emailconfirm
    s = Store(tmp_path / "e.db")
    _tracked_user(s, "github:7", "gone@example.com", n=2)
    emailconfirm.confirm(s.db, emailconfirm.start(s.db, "github:7", "gone@example.com"))
    sink = Sink()
    sink.bounce = {"gone@example.com"}
    rep = notify.run_pass(s, NOW, notify.NotifierConfig(), channel_factory=sink.factory)
    assert rep.bounced == ["github:7: gone@example.com"]
    assert emailconfirm.state(s.db, "github:7", "gone@example.com") == "bounced"
    sink.bounce = set()
    notify.run_pass(s, NOW + timedelta(minutes=5), notify.NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == []  # not tried again


def test_smtp_permanent_refusal_is_a_hard_bounce_and_temporary_is_not(monkeypatch):
    import smtplib

    import pytest

    class FakeSMTP:
        code = 550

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
            raise smtplib.SMTPRecipientsRefused({em["To"]: (FakeSMTP.code, b"no such user")})

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    ch = notify.EmailChannel(notify.NotifierConfig(smtp_host="smtp.example.com", smtp_port=25,
                                                   smtp_from="logr@example.com"), "x@example.com")
    msg = notify.Message(kind="test", key="k", subject="s", text="t")
    with pytest.raises(notify.HardBounce):
        ch.send(msg)
    FakeSMTP.code = 450
    with pytest.raises(notify.ChannelError) as e:
        ch.send(msg)
    assert not isinstance(e.value, notify.HardBounce)


def test_daily_cap_counts_deliveries_not_suppressed_stages(tmp_path, monkeypatch):
    from logr.searches import Preferences
    monkeypatch.setattr(notify, "DAILY_CAP", 3)
    s = Store(tmp_path / "e.db")
    s.upsert_many([Hackathon(source=Source.DEVPOST, source_id=str(i), title=f"H {i}", url=f"https://{i}.example",
                             registration_closes_at=NOW + timedelta(days=3)) for i in range(5)])
    for i in range(5):
        Tracker(s.db).track(f"devpost:{i}")
    Preferences(s.db).set("notify_email", "me@example.com")
    ob = notify.Outbox(s.db)
    for i in range(10):  # stages skipped because they were tracked late: not messages
        ob.mark_sent("local", f"old:{i}", "email", NOW - timedelta(hours=1), suppressed=True)
    sink = Sink()
    rep = notify.run_pass(s, NOW, notify.NotifierConfig(), channel_factory=sink.factory)
    assert len(sink.sent) == 3 and rep.capped == ["local"]
    # still capped within the 24 hours; the rest go out after them
    notify.run_pass(s, NOW + timedelta(hours=23), notify.NotifierConfig(), channel_factory=sink.factory)
    assert len(sink.sent) == 3
    notify.run_pass(s, NOW + timedelta(hours=25), notify.NotifierConfig(), channel_factory=sink.factory)
    assert len(sink.sent) == 5


# --- confirming the address through the API --------------------------------------------------


class FakeSMTP:
    """Stands in for smtplib.SMTP: records each message instead of sending it."""
    outbox: list = []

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
        FakeSMTP.outbox.append(em)


def _oauth_user(tmp_path, monkeypatch):
    """A signed-in GitHub user (id 7) on a server with SMTP."""
    import re

    from fastapi.testclient import TestClient

    from logr import accounts
    from logr.api import create_app
    from logr.auth import AuthConfig
    FakeSMTP.outbox = []
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    db = tmp_path / "o.db"
    s = Store(db)
    s.upsert_many([soon()])
    s.db.execute("INSERT INTO users (id, provider, login, name, created_at)"
                 " VALUES ('github:7','github','ada','Ada','2026-01-01')")
    s.db.commit()
    token = accounts.start_session(s.db, "github:7", "test")
    Tracker(s.db, "github:7").track("devpost:a")
    s.close()
    app = create_app(db, auth=AuthConfig.from_env(
        {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "i",
         "LOGR_GITHUB_CLIENT_SECRET": "s"}),
        notifier=notify.NotifierConfig(smtp_host="smtp.example.com", smtp_port=587, smtp_starttls=True,
                                       smtp_from="logr@example.com", base_url="https://logr.example"))
    c = TestClient(app)
    c.cookies.set("logr_session", token)

    def link_token():
        body = FakeSMTP.outbox[-1].get_content()
        return re.search(r"/confirm-email/\?token=([\w-]+)", body).group(1)
    return c, db, link_token


def test_setting_an_email_sends_a_link_and_only_the_link_confirms_it(tmp_path, monkeypatch):
    c, db, link_token = _oauth_user(tmp_path, monkeypatch)
    H = {"X-Requested-With": "logr"}
    r = c.put("/api/prefs/notify_email", headers=H, json={"value": "ada@example.com"})
    assert r.status_code == 200 and "confirmation link" in r.json()["confirmation"]
    (em,) = FakeSMTP.outbox
    assert em["To"] == "ada@example.com" and "https://logr.example/confirm-email/?token=" in em.get_content()
    assert c.get("/api/notify").json()["channels"]["email"]["confirmation"] == "pending"
    # until confirmed, a test send doesn't go to the address
    res = c.post("/api/notify/test", headers=H).json()["results"]
    assert res == {"email": "not confirmed yet: open the link in the confirmation email"}
    assert len(FakeSMTP.outbox) == 1
    # anyone holding the link (not only the signed-in browser) confirms it, once
    anon = c.__class__(c.app)
    assert anon.post("/api/email/confirm", headers=H, json={"token": "nope"}).status_code == 400
    r = anon.post("/api/email/confirm", headers=H, json={"token": link_token()})
    assert r.status_code == 200 and r.json() == {"address": "ada@example.com"}
    assert anon.post("/api/email/confirm", headers=H, json={"token": link_token()}).status_code == 400
    assert c.get("/api/notify").json()["channels"]["email"]["confirmation"] == "confirmed"
    assert c.post("/api/notify/test", headers=H).json()["results"] == {"email": "ok"}
    # re-saving a confirmed address sends nothing
    r = c.put("/api/prefs/notify_email", headers=H, json={"value": "ada@example.com"})
    assert r.json()["confirmation"] is None and len(FakeSMTP.outbox) == 2
    assert c.post("/api/notify/email/resend", headers=H).status_code == 400


def test_confirmation_emails_are_rate_limited(tmp_path, monkeypatch):
    from logr.api import ratelimit
    c, db, _ = _oauth_user(tmp_path, monkeypatch)
    H = {"X-Requested-With": "logr"}
    assert c.put("/api/prefs/notify_email", headers=H, json={"value": "a@example.com"}).status_code == 200
    codes = [c.post("/api/notify/email/resend", headers=H).status_code for _ in range(ratelimit.EMAIL_CONFIRM.limit)]
    assert codes == [200] * (ratelimit.EMAIL_CONFIRM.limit - 1) + [429]
    assert len(FakeSMTP.outbox) == ratelimit.EMAIL_CONFIRM.limit
    # changing the address doesn't get around it
    assert c.put("/api/prefs/notify_email", headers=H, json={"value": "b@example.com"}).status_code == 429
    assert len(FakeSMTP.outbox) == ratelimit.EMAIL_CONFIRM.limit


def test_export_shows_confirmed_addresses_but_import_does_not_confirm_them(tmp_path):
    from logr import emailconfirm, userdata
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    emailconfirm.confirm(a.db, emailconfirm.start(a.db, "github:7", "ada@example.com"))
    data = userdata.export_user(a.db, "github:7")
    (row,) = data["email_addresses"]
    assert row["address"] == "ada@example.com" and row["confirmed_at"] and "token_hash" not in row
    userdata.import_user(b.db, data, "github:9")
    assert emailconfirm.state(b.db, "github:9", "ada@example.com") == "unconfirmed"


def test_reveals_bug_a_disabled_account_still_gets_reminders(tmp_path):
    from logr import accounts
    from logr.searches import Preferences
    s = Store(tmp_path / "d.db")
    s.upsert_many([soon()])
    s.db.execute("INSERT INTO users (id, provider, login, name, created_at)"
                 " VALUES ('github:7','github','ada','Ada','2026-01-01')")
    s.db.commit()
    Tracker(s.db, "github:7").track("devpost:a")
    Preferences(s.db, "github:7").set("notify_discord_webhook", "https://discord.com/api/webhooks/12345/" + "a" * 30)
    accounts.set_disabled(s.db, "github:7", True)
    sink = Sink()
    rep = notify.run_pass(s, NOW, notify.NotifierConfig(), channel_factory=sink.factory)
    assert sink.sent == [] and rep.users == 0
    accounts.set_disabled(s.db, "github:7", False)  # enabled again: reminders resume
    notify.run_pass(s, NOW + timedelta(minutes=1), notify.NotifierConfig(), channel_factory=sink.factory)
    assert [c for c, _ in sink.sent] == ["discord"]

"""Phase 10.2: hackathons from forwarded email (``logr.mailingest``).

Each user may turn on a private address ``ingest+<token>@<LOGR_INGEST_DOMAIN>``.
A poll reads the IMAP mailbox those addresses deliver to (here a fake server
object: no network), maps each message's plus-address to a user, accepts only
mail From one of that user's confirmed addresses, reads each Message-ID once
per user, turns the body into text (plain text first, else the HTML through
``pagetext``; attachments ignored) and makes a draft for the user to check,
then tells them through their channels for account notices. The message body
is never stored; one bad message never stops the poll.
"""

from __future__ import annotations

import hashlib
import imaplib
import sqlite3
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

import httpx
import pytest
from fastapi.testclient import TestClient

from logr import accounts, cli, extract, ingest, limits, mailingest, notify, scheduler
from logr.api import create_app
from logr.auth import SESSION_COOKIE, AuthConfig
from logr.extract import DateValue, Extraction, FakeExtractor, Value
from logr.searches import Preferences
from logr.store import Store

CSRF = {"X-Requested-With": "logr"}
ENV = {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "id",
       "LOGR_GITHUB_CLIENT_SECRET": "secret"}
MAIL_ENV = {"LOGR_INGEST_DOMAIN": "in.example.org", "LOGR_INGEST_IMAP_HOST": "imap.example.org",
            "LOGR_INGEST_IMAP_USER": "ingest@in.example.org", "LOGR_INGEST_IMAP_PASSWORD": "hunter2"}
ALICE, BOB = "github:1001", "github:1002"
NOW = datetime(2026, 12, 6, 9, tzinfo=UTC)
BODY = ("Hi all! Garage Hack 2026 is on. Registration closes on 10 January 2027 at 18:00 IST.\n"
        "Private line nobody quotes: PRIVATE-BODY-LINE-7731.\nhttps://garage.example.org/")
HOOK = "https://discord.com/api/webhooks/123456/" + "a" * 40


def canned() -> Extraction:
    return Extraction(
        is_hackathon=True, reason="announces a hackathon",
        title=Value[str](value="Garage Hack 2026", confidence="high", evidence="Garage Hack 2026"),
        url=Value[str](value="https://garage.example.org/", confidence="high",
                       evidence="https://garage.example.org/"),
        registration_closes=DateValue(local="2027-01-10 18:00", date_only=False, tz="Asia/Kolkata",
                                      tz_source="stated", confidence="high",
                                      evidence="Registration closes on 10 January 2027 at 18:00 IST"))


class Reader(FakeExtractor):
    """The fake extractor, also keeping the texts it was given (to check what reached it)."""

    def __init__(self, **kw):
        super().__init__({"Garage Hack 2026": canned()}, **kw)
        self.texts: list[str] = []

    def extract(self, text, **kw):
        self.texts.append(text)
        return super().extract(text, **kw)


class FakeImap:
    """The part of ``imaplib.IMAP4_SSL`` a poll uses, over messages in memory."""

    def __init__(self, messages: dict[int, bytes], *, broken: frozenset[int] = frozenset(),
                 can_move: bool = True) -> None:
        self.messages = dict(messages)
        self.flags: dict[int, set[str]] = {u: set() for u in messages}
        self.broken = broken  # fetching these raises, as a dropped connection would
        self.can_move = can_move
        self.moved: dict[int, str] = {}
        self.fetched: list[tuple[int, str]] = []
        self.calls: list[str] = []

    def login(self, user, password):
        self.calls.append(f"login {user}")
        return "OK", [b"logged in"]

    def select(self, mailbox="INBOX", readonly=False):
        self.calls.append(f"select {mailbox}")
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, command, *args):
        command = command.upper()
        if command == "SEARCH":
            unseen = [u for u in sorted(self.messages) if not self.flags[u] & {"\\Seen", "\\Deleted"}]
            return "OK", [" ".join(map(str, unseen)).encode()]
        u = int(args[0])
        if command == "FETCH":
            self.fetched.append((u, args[1]))
            if u in self.broken:
                raise imaplib.IMAP4.error("FETCH failed: the server can't read this message")
            raw = self.messages[u]
            if "RFC822.SIZE" in args[1]:
                return "OK", [f"7 (UID {u} RFC822.SIZE {len(raw)})".encode()]
            return "OK", [(f"7 (UID {u} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        if command == "STORE":
            self.flags[u] |= set(args[2].strip("()").split())
            return "OK", [b""]
        if command == "MOVE":
            if not self.can_move:
                return "NO", [b"MOVE not supported"]
            self.moved[u] = args[1]
            del self.messages[u]
            return "OK", [b""]
        raise AssertionError(f"unexpected command {command}")

    def expunge(self):
        for u in [u for u in self.messages if "\\Deleted" in self.flags[u]]:
            del self.messages[u]
        return "OK", [b""]

    def logout(self):
        self.calls.append("logout")
        return "BYE", [b""]


def mail(to: str, sender: str = "Alice <alice@example.com>", *, body: str = BODY, msgid: str | None = "<m1@mail>",
         html: str | None = None, attachment: bytes | None = None, headers: dict[str, str] | None = None,
         subject: str = "Fwd: Garage Hack 2026") -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, to, subject
    if msgid:
        m["Message-ID"] = msgid
    for k, v in (headers or {}).items():
        m[k] = v
    if html is not None:
        m.set_content(html, subtype="html")
    else:
        m.set_content(body)
    if attachment is not None:
        m.add_attachment(attachment, maintype="application", subtype="octet-stream", filename="rules.txt")
    return m.as_bytes()


@pytest.fixture
def config() -> mailingest.MailConfig:
    cfg = mailingest.MailConfig.from_env(MAIL_ENV)
    assert cfg is not None
    return cfg


@pytest.fixture
def db(tmp_path):
    s = Store(tmp_path / "m.db")
    for uid, login in [(ALICE, "alice"), (BOB, "bob")]:
        s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', ?, ?, ?)",
                     (uid, login, login.title(), "2026-01-01T00:00:00Z"))
    s.db.executemany("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES (?, ?, ?)",
                     [(ALICE, "alice@example.com", "2026-01-02T00:00:00Z"),
                      (BOB, "bob@example.com", "2026-01-02T00:00:00Z")])
    s.db.commit()
    Preferences(s.db, ALICE).set("notify_discord_webhook", HOOK)
    yield s.db
    s.close()


def address(db, user_id: str, config) -> str:
    return config.address(mailingest.enable(db, user_id).address_token)


def poll(db, config, imap: FakeImap, extractor=None, **kw) -> mailingest.PollReport:
    return mailingest.poll(db, config, extractor or Reader(), notify.NotifierConfig(base_url="https://logr.example"),
                           connector=lambda cfg: imap, now=NOW, local=False, **kw)


def drafts(db) -> list[sqlite3.Row]:
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    return cur.execute("SELECT * FROM ingest_drafts ORDER BY id").fetchall()


def rows(db, sql: str, *args) -> list[tuple]:
    return [tuple(r) for r in db.execute(sql, args).fetchall()]


# --- the address --------------------------------------------------------------------------------


def test_an_address_is_the_users_own_until_rotated_or_turned_off(db, config):
    box = mailingest.enable(db, ALICE)
    assert mailingest.enable(db, ALICE) == box  # turning it on again keeps it
    a = config.address(box.address_token)
    assert a.startswith("ingest+") and a.endswith("@in.example.org") and len(box.address_token) >= 20
    assert mailingest.user_for_token(db, box.address_token) == ALICE
    new = mailingest.rotate(db, ALICE)
    assert new is not None and new.address_token != box.address_token
    assert mailingest.user_for_token(db, box.address_token) is None
    assert mailingest.disable(db, ALICE) and mailingest.mailbox_of(db, ALICE) is None
    assert mailingest.rotate(db, ALICE) is None and not mailingest.disable(db, ALICE)


@pytest.mark.parametrize("env,word", [
    ({"LOGR_INGEST_DOMAIN": "in.example.org"}, "LOGR_INGEST_IMAP_HOST"),
    ({**MAIL_ENV, "LOGR_INGEST_IMAP_PASSWORD": ""}, "LOGR_INGEST_IMAP_PASSWORD"),
    ({**MAIL_ENV, "LOGR_INGEST_DOMAIN": "not a domain"}, "LOGR_INGEST_DOMAIN"),
    ({**MAIL_ENV, "LOGR_INGEST_IMAP_PORT": "0"}, "LOGR_INGEST_IMAP_PORT"),
    ({**MAIL_ENV, "LOGR_INGEST_LOCAL_PART": "in+box"}, "LOGR_INGEST_LOCAL_PART"),
])
def test_settings_are_all_or_nothing_and_checked(env, word):
    assert mailingest.MailConfig.from_env({}) is None
    with pytest.raises(ValueError, match=word) as e:
        mailingest.MailConfig.from_env(env)
    assert "hunter2" not in str(e.value)


def test_the_poll_connects_over_tls_only(monkeypatch, config):
    made = []

    class Recorder:
        def __init__(self, host, port, *, ssl_context, timeout):
            made.append((host, port, ssl_context.verify_mode, timeout))

    monkeypatch.setattr(imaplib, "IMAP4_SSL", Recorder)
    mailingest.connect(config)
    import ssl
    assert made == [("imap.example.org", 993, ssl.CERT_REQUIRED, mailingest.IMAP_TIMEOUT)]


# --- a message becomes a draft ------------------------------------------------------------------


def test_a_forwarded_email_becomes_a_draft_and_its_body_is_not_kept(db, config, tmp_path):
    imap = FakeImap({5: mail(address(db, ALICE, config))})
    reader = Reader()
    rep = poll(db, config, imap, reader)
    assert (rep.seen, rep.drafts, rep.failed) == (1, 1, 0)
    (row,) = drafts(db)
    assert (row["user_id"], row["source_kind"], row["status"]) == (ALICE, "email", "pending")
    (text,) = reader.texts
    assert "PRIVATE-BODY-LINE-7731" in text and "Fwd: Garage Hack 2026" in text  # the subject leads
    assert row["input_sha256"] == ingest.input_sha256(text, None)  # ingest.create's fingerprint, never the text
    assert extract.Draft.model_validate_json(row["draft"]).values.title == "Garage Hack 2026"
    assert reader.calls[0]["user_id"] == ALICE and reader.calls[0]["purpose"] == "ingest"
    assert rows(db, "SELECT user_id, message_id, draft_id FROM ingest_messages") == [
        (ALICE, "<m1@mail>", row["id"])]
    # the body is in no table, and the message is gone from the mailbox
    db.commit()
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for r in db.execute(f"SELECT * FROM {table}").fetchall():
            assert "PRIVATE-BODY-LINE-7731" not in repr(tuple(r)), table
    assert imap.messages == {} and "\\Seen" in imap.flags[5] and "\\Deleted" in imap.flags[5]
    assert imap.calls[0] == "login ingest@in.example.org" and imap.calls[-1] == "logout"


def test_the_user_is_told_a_draft_is_waiting_on_their_account_channels(db, config, monkeypatch, tmp_path):
    poll(db, config, FakeImap({5: mail(address(db, ALICE, config))}))
    (draft_id,) = db.execute("SELECT id FROM ingest_drafts").fetchone()
    queued = db.execute("SELECT user_id, channel, message FROM notify_retry").fetchall()
    assert [(u, ch) for u, ch, _ in queued] == [(ALICE, "discord")]
    assert ingest.review_path(draft_id) in queued[0][2] and "Garage Hack 2026" in queued[0][2]
    # the next notification pass delivers it
    posted: list[str] = []
    real = httpx.Client
    monkeypatch.setattr(notify.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(
        lambda req: posted.append(req.content.decode()) or httpx.Response(204))))
    db.commit()
    store = Store(tmp_path / "m.db")
    rep = notify.run_pass(store, NOW, notify.NotifierConfig(base_url="https://logr.example"), admins=[])
    store.close()
    assert rep.sent == 1 and "draft" in posted[0].lower()


def test_a_user_who_routes_account_notices_nowhere_gets_none(db, config):
    Preferences(db, ALICE).set("notify_routes", "account=none")
    rep = poll(db, config, FakeImap({5: mail(address(db, ALICE, config))}))
    assert rep.drafts == 1
    assert rows(db, "SELECT COUNT(*) FROM notify_retry") == [(0,)]


def test_html_is_read_as_text_and_attachments_are_ignored(db, config):
    html = ("<html><body><h1>Garage Hack 2026</h1><p>Registration closes on 10 January 2027 at 18:00 IST.</p>"
            "<script>alert('NO-SCRIPT')</script></body></html>")
    raw = mail(address(db, ALICE, config), html=html, attachment=b"ATTACHED-RULES-99 Garage Hack 2026")
    reader = Reader()
    assert poll(db, config, FakeImap({1: raw}), reader).drafts == 1
    (text,) = reader.texts
    assert "Registration closes on 10 January 2027" in text and "<h1>" not in text and "NO-SCRIPT" not in text
    assert "ATTACHED-RULES-99" not in text


def test_plain_text_is_preferred_to_html(db, config):
    m = EmailMessage()
    m["From"], m["To"], m["Message-ID"] = "alice@example.com", address(db, ALICE, config), "<alt@mail>"
    m.set_content("PLAIN-PART Garage Hack 2026")
    m.add_alternative("<p>HTML-PART Garage Hack 2026</p>", subtype="html")
    reader = Reader()
    poll(db, config, FakeImap({1: m.as_bytes()}), reader)
    assert "PLAIN-PART" in reader.texts[0] and "HTML-PART" not in reader.texts[0]


def test_the_address_may_be_in_delivered_to_or_x_original_to(db, config):
    a = address(db, ALICE, config)
    raws = {1: mail("list@lists.example.net", headers={"Delivered-To": a}, msgid="<d1@mail>"),
            2: mail("list@lists.example.net", headers={"X-Original-To": a.upper()}, msgid="<d2@mail>",
                     subject="Fwd: Another Hack 2027")}
    assert poll(db, config, FakeImap(raws)).drafts == 2


def test_one_email_to_two_users_is_a_draft_for_each(db, config):
    to = f"{address(db, ALICE, config)}, {address(db, BOB, config)}"
    db.execute("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES (?, 'alice@example.com', ?)",
               (BOB, "2026-01-03T00:00:00Z"))  # Bob confirmed the same address (a shared inbox)
    db.commit()
    rep = poll(db, config, FakeImap({1: mail(to)}))
    assert rep.drafts == 2 and sorted(r["user_id"] for r in drafts(db)) == [ALICE, BOB]


# --- what is refused ----------------------------------------------------------------------------


@pytest.mark.parametrize("sender,setup", [
    ("Mallory <mallory@example.net>", None),
    ("bob@example.com", None),  # someone else's confirmed address
    ("Alice <alice@example.com>", "pending"),  # not confirmed (any more)
    ("Alice <alice@example.com>", "bounced"),
    ("Alice <alice@example.com>, Mallory <m@example.net>", None),  # two senders
    ("", None),
])
def test_mail_not_from_one_of_the_users_confirmed_addresses_is_dropped(db, config, sender, setup):
    if setup == "pending":
        db.execute("UPDATE email_addresses SET confirmed_at = NULL, token_hash = 'x' WHERE user_id = ?", (ALICE,))
    elif setup == "bounced":
        db.execute("UPDATE email_addresses SET bounced_at = '2026-02-01T00:00:00Z' WHERE user_id = ?", (ALICE,))
    db.commit()
    imap = FakeImap({1: mail(address(db, ALICE, config), sender)})
    reader = Reader()
    rep = poll(db, config, imap, reader)
    assert (rep.wrong_sender, rep.drafts) == (1, 0)
    assert reader.calls == [] and drafts(db) == []
    assert rows(db, "SELECT COUNT(*) FROM ingest_messages") == [(0,)]
    assert imap.messages == {}  # dropped: not read again
    assert rows(db, "SELECT COUNT(*) FROM notify_retry") == [(0,)]


def test_the_sender_matches_whatever_the_case(db, config):
    assert poll(db, config, FakeImap({1: mail(address(db, ALICE, config), "ALICE@Example.COM")})).drafts == 1


def test_a_receiving_servers_dmarc_failure_drops_the_mail(db, config):
    a = address(db, ALICE, config)
    failed = mail(a, headers={"Authentication-Results": "mx.in.example.org; spf=fail; dmarc=fail (p=none)"})
    rep = poll(db, config, FakeImap({1: failed}))
    assert (rep.wrong_sender, rep.drafts) == (1, 0)
    passed = mail(a, msgid="<m2@mail>",
                  headers={"Authentication-Results": "mx.in.example.org; dkim=pass; dmarc=pass"})
    assert poll(db, config, FakeImap({2: passed})).drafts == 1


def test_mail_to_an_unknown_or_turned_off_address_is_dropped(db, config):
    a = address(db, ALICE, config)
    mailingest.disable(db, ALICE)
    rep = poll(db, config, FakeImap({1: mail(a), 2: mail("ingest+0000000000000000ffff@in.example.org"),
                                     3: mail("someone@in.example.org"),
                                     4: mail(a.replace("in.example.org", "elsewhere.example.org"))}))
    assert (rep.unknown_address, rep.drafts) == (4, 0)


def test_a_disabled_accounts_mail_is_dropped(db, config):
    a = address(db, ALICE, config)
    accounts.set_disabled(db, ALICE, True)
    rep = poll(db, config, FakeImap({1: mail(a)}))
    assert (rep.unknown_address, rep.drafts) == (1, 0)


def test_each_message_id_is_read_once_per_user(db, config):
    a = address(db, ALICE, config)
    reader = Reader()
    rep = poll(db, config, FakeImap({1: mail(a), 2: mail(a)}), reader)  # the same email twice
    assert (rep.drafts, rep.duplicates) == (1, 1) and len(reader.calls) == 1
    rep = poll(db, config, FakeImap({3: mail(a)}), reader)  # and in a later poll
    assert (rep.drafts, rep.duplicates) == (0, 1) and len(drafts(db)) == 1


def test_a_message_without_a_message_id_is_known_by_its_content(db, config):
    a = address(db, ALICE, config)
    raw = mail(a, msgid=None)
    rep = poll(db, config, FakeImap({1: raw, 2: raw}))
    assert (rep.drafts, rep.duplicates) == (1, 1)
    (mid,) = db.execute("SELECT message_id FROM ingest_messages").fetchone()
    assert mid == "sha256:" + hashlib.sha256(raw).hexdigest()


def test_an_email_over_the_size_cap_is_dropped_unread(db, config, monkeypatch):
    monkeypatch.setattr(limits, "INGEST_EMAIL_BYTES", 2_000)
    imap = FakeImap({1: mail(address(db, ALICE, config), body=BODY + "x" * 3_000)})
    rep = poll(db, config, imap)
    assert (rep.too_big, rep.drafts) == (1, 0)
    assert [w for _, w in imap.fetched] == ["(RFC822.SIZE)"] and imap.messages == {}


def test_a_long_body_is_cut_before_it_is_read(db, config):
    reader = Reader()
    poll(db, config, FakeImap({1: mail(address(db, ALICE, config), body=BODY + " word" * 30_000)}), reader)
    assert len(reader.texts[0]) <= limits.INGEST_TEXT_CHARS


def test_when_the_extractor_cant_read_it_the_user_is_told_and_it_is_not_retried(db, config):
    a = address(db, ALICE, config)
    rep = poll(db, config, FakeImap({1: mail(a, body="Lunch on Friday?", subject="Lunch")}))  # ExtractorError
    assert (rep.unreadable, rep.drafts) == (1, 0)
    assert rows(db, "SELECT message_id, draft_id FROM ingest_messages") == [("<m1@mail>", None)]
    (blob,) = db.execute("SELECT message FROM notify_retry").fetchone()
    assert "couldn't" in blob.lower() and "Lunch" not in blob
    rep = poll(db, config, FakeImap({2: mail(a, msgid="<m2@mail>")}), Reader(unavailable="user_cap"))
    assert (rep.unreadable, rep.drafts) == (1, 0)
    assert "today" in db.execute("SELECT message FROM notify_retry ORDER BY rowid DESC").fetchone()[0]


def test_one_bad_message_never_stops_the_poll(db, config, monkeypatch):
    a = address(db, ALICE, config)
    calls = {"n": 0}
    real = ingest.create

    def flaky(*args, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real(*args, **kw)

    monkeypatch.setattr(ingest, "create", flaky)
    imap = FakeImap({1: b"\xff\xfe not an email at all", 2: mail(a, msgid="<a@mail>"), 3: mail(a, msgid="<b@mail>"),
                     4: mail(a, msgid="<c@mail>")}, broken=frozenset({3}))
    rep = poll(db, config, imap)
    assert rep.drafts == 1 and rep.failed == 2 and rep.seen == 4  # 1 unaddressed, 2 and 3 raised, 4 ok
    assert rep.unknown_address == 1
    assert [r["user_id"] for r in drafts(db)] == [ALICE]
    assert imap.calls[-1] == "logout"


def test_processed_mail_can_be_moved_to_a_folder_instead(db, config):
    from dataclasses import replace
    cfg = replace(config, done_folder="Logr/Done")
    imap = FakeImap({1: mail(address(db, ALICE, config))})
    assert poll(db, cfg, imap).drafts == 1
    assert imap.moved == {1: "Logr/Done"} and "\\Seen" in imap.flags[1]


def test_the_same_text_forwarded_twice_is_one_draft_and_one_notice(db, config):
    """Mail goes through ingest.create like every input, so its fingerprint check applies."""
    a = address(db, ALICE, config)
    imap = FakeImap({1: mail(a, msgid="<x1@mail>"), 2: mail(a, msgid="<x2@mail>")})
    rep = poll(db, config, imap)
    assert (rep.drafts, rep.duplicates) == (1, 1) and len(drafts(db)) == 1
    assert len(rows(db, "SELECT message_id FROM ingest_messages")) == 2


def test_drafts_per_user_are_capped_oldest_first(db, config, monkeypatch):
    monkeypatch.setattr(limits, "INGEST_DRAFTS_MAX", 2)
    a = address(db, ALICE, config)
    poll(db, config, FakeImap({i: mail(a, msgid=f"<n{i}@mail>", subject=f"Fwd: Hack {i}") for i in range(1, 5)}))
    assert len(drafts(db)) == 2 and [r["id"] for r in drafts(db)] == [3, 4]


def test_a_poll_runs_once_at_a_time(db, config):
    from logr import locks
    lease = locks.acquire(db, mailingest.LOCK, "test", timedelta(minutes=5))
    assert lease is not None
    imap = FakeImap({1: mail(address(db, ALICE, config))})
    rep = poll(db, config, imap)
    assert rep.busy and imap.calls == []


# --- the API ------------------------------------------------------------------------------------


@pytest.fixture
def api(tmp_path, monkeypatch):
    for k, v in MAIL_ENV.items():
        monkeypatch.setenv(k, v)
    db = tmp_path / "a.db"
    s = Store(db)
    s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES (?, 'github', 'alice', 'A', ?)",
                 (ALICE, "2026-01-01T00:00:00Z"))
    s.db.execute("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES (?, 'alice@example.com', ?)",
                 (ALICE, "2026-01-02T00:00:00Z"))
    s.db.commit()
    cookie = accounts.start_session(s.db, ALICE)
    s.close()
    return TestClient(create_app(db, auth=AuthConfig.from_env(ENV)), cookies={SESSION_COOKIE: cookie})


def test_the_address_through_the_api(api, monkeypatch):
    got = api.get("/api/mailbox").json()
    assert got == {"available": True, "address": None, "created_at": None, "senders": ["alice@example.com"]}
    on = api.post("/api/mailbox", headers=CSRF).json()
    assert on["address"].startswith("ingest+") and on["address"].endswith("@in.example.org")
    assert api.post("/api/mailbox", headers=CSRF).json()["address"] == on["address"]
    rotated = api.post("/api/mailbox/rotate", headers=CSRF).json()
    assert rotated["address"] != on["address"]
    assert api.delete("/api/mailbox", headers=CSRF).status_code == 204
    assert api.get("/api/mailbox").json()["address"] is None
    assert api.post("/api/mailbox/rotate", headers=CSRF).status_code == 404
    monkeypatch.delenv("LOGR_INGEST_DOMAIN")
    for k in MAIL_ENV:
        monkeypatch.delenv(k, raising=False)
    assert api.get("/api/mailbox").json()["available"] is False
    r = api.post("/api/mailbox", headers=CSRF)
    assert r.status_code == 409 and "isn't set up" in r.json()["detail"]


# --- the CLI and the scheduler ------------------------------------------------------------------


def test_logr_ingest_mail_needs_both_settings(tmp_path, monkeypatch, capsys):
    for k in (*MAIL_ENV, "LOGR_LLM_MODEL", "LOGR_LLM_BASE_URL", "LOGR_LLM_PROVIDER", "LOGR_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    db = str(tmp_path / "c.db")
    assert cli.main(["--db", db, "ingest-mail"]) == 2
    assert "LOGR_INGEST_" in capsys.readouterr().err
    for k, v in MAIL_ENV.items():
        monkeypatch.setenv(k, v)
    assert cli.main(["--db", db, "ingest-mail"]) == 2
    assert "LOGR_LLM_" in capsys.readouterr().err


def test_logr_ingest_mail_polls_and_reports(tmp_path, monkeypatch, capsys):
    for k, v in MAIL_ENV.items():
        monkeypatch.setenv(k, v)
    db = tmp_path / "c.db"
    s = Store(db)
    s.db.execute("INSERT INTO email_addresses (user_id, address, confirmed_at) VALUES ('local', 'me@example.com', ?)",
                 ("2026-01-02T00:00:00Z",))
    s.db.commit()
    a = mailingest.MailConfig.from_env(MAIL_ENV).address(mailingest.enable(s.db, "local").address_token)
    s.close()
    imap = FakeImap({1: mail(a, "me@example.com"), 2: mail(a, "stranger@example.net", msgid="<x@mail>")})
    monkeypatch.setattr(mailingest, "connect", lambda cfg: imap)
    monkeypatch.setattr(extract, "get_extractor", lambda db, config=None: Reader())
    assert cli.main(["--db", str(db), "ingest-mail"]) == 0
    out = capsys.readouterr().out
    assert "2 message(s)" in out and "1 draft(s)" in out and "1 not from" in out
    assert "hunter2" not in out


def test_the_scheduler_polls_the_mailbox_only_when_it_is_set_up(tmp_path):
    db = tmp_path / "s.db"
    assert [j.name for j in scheduler.Scheduler(db).jobs] == ["notify", "sync"]
    ran = []
    s = scheduler.Scheduler(db, ingest_mail_fn=lambda now: ran.append(now) or 0,
                            sync_fn=lambda now: None, notify_fn=lambda now: None)
    assert [j.name for j in s.jobs] == ["notify", "sync", "ingest-mail"]
    t0 = datetime(2027, 1, 1, tzinfo=UTC)
    assert "ingest-mail" in s.tick(t0)
    assert "ingest-mail" not in s.tick(t0 + timedelta(minutes=1))
    assert "ingest-mail" in s.tick(t0 + scheduler.DEFAULT_INGEST_MAIL_EVERY)
    # a poll that made drafts sends their notices at once
    s2 = scheduler.Scheduler(tmp_path / "s2.db", ingest_mail_fn=lambda now: 2, sync_fn=lambda now: None,
                             notify_fn=lambda now: None)
    s2.tick(t0)
    notify_job = next(j for j in s2.jobs if j.name == "notify")
    notify_job.next_at = t0 + timedelta(minutes=10)
    s2.jobs[-1].next_at = t0 + timedelta(minutes=1)
    s2.tick(t0 + timedelta(minutes=1))
    assert notify_job.next_at == t0 + timedelta(minutes=1)

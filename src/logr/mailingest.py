"""Hackathons from forwarded email (Phase 10.2).

Each user may turn on a private address, ``ingest+<token>@<LOGR_INGEST_DOMAIN>``
(``enable``, ``rotate``, ``disable``; table ``ingest_mailboxes``). The
operator points that domain's mail (or a plus-addressing mailbox) at one IMAP
mailbox, which ``poll`` reads over TLS with the standard library's ``imaplib``:
``logr ingest-mail`` once, or the scheduler every few minutes.

For each unread message, and each user whose address it was sent to (To, Cc,
Delivered-To or X-Original-To):

- the user's account must exist and not be disabled;
- its From must be exactly one address, one the user has confirmed for
  reminders (``email_addresses``; in local mode, also the local user's
  ``notify_email``), unless the receiving server's own Authentication-Results
  says DMARC failed. Anything else is dropped and counted: knowing someone's
  address must not be enough to put drafts in their account;
- its Message-ID (or, without one, the SHA-256 of the message) is read once
  per user (``ingest_messages``);
- the body becomes text: the plain-text part if there is one, else the HTML
  through ``pagetext.html_to_text``; the subject leads. Attachments are
  ignored, except a message attached to this one (a forward "as attachment":
  ``message/rfc822``), whose text follows, up to ``ATTACHED_DEPTH`` levels
  deep, ``ATTACHED_MAX`` of them and ``limits.INGEST_TEXT_CHARS`` characters. A message over
  ``limits.INGEST_EMAIL_BYTES`` is dropped unread;
- ``ingest.create`` makes a draft (``source_kind`` email), storing
  only the text's SHA-256 and the draft, never the message;
- the user is told a draft is waiting (or that the email couldn't be read) on
  the channels they route account notices to (``notify.queue_notice``).

A message is then deleted from the mailbox (or moved to
``LOGR_INGEST_IMAP_DONE_FOLDER``), so the mailbox doesn't keep what Logr
doesn't. One that raises an error is marked read and left there for the
operator, and the poll goes on: one bad message never stops it. A message
whose draft was made is never counted as failed because the mailbox wouldn't
move or delete it (a server without MOVE: COPY and delete; without that: just
marked read): its Message-ID is recorded, so it is never read twice.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import imaplib
import logging
import os
import re
import secrets
import sqlite3
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage, Message
from email.utils import getaddresses
from typing import Any, Protocol

from logr import accounts, emailconfirm, extract, ingest, limits, locks, migrations, notify, pagetext
from logr.searches import Preferences

log = logging.getLogger(__name__)

LOCAL_PART = "ingest"
IMAP_PORT = 993
IMAP_TIMEOUT = 30.0  # seconds for each IMAP command
PER_POLL = 200  # messages one poll reads at most; the rest wait for the next
LOCK = "ingest-mail"  # one poll at a time, whichever process runs it (logr.locks)
LOCK_TTL = timedelta(minutes=30)
RECIPIENT_HEADERS = ("To", "Cc", "Delivered-To", "X-Original-To")
_DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_LOCAL = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,40}[a-z0-9])?")
_TOKEN_BYTES = 10  # 20 hex characters: lower case, so mail servers that fold case can't break it
_DMARC_FAIL = re.compile(r"\bdmarc\s*=\s*fail\b", re.I)


# --- settings -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class MailConfig:
    """``LOGR_INGEST_*``: the domain of the users' addresses and the IMAP mailbox
    their mail reaches."""

    domain: str
    imap_host: str
    imap_user: str
    imap_password: str
    imap_port: int = IMAP_PORT
    folder: str = "INBOX"
    done_folder: str | None = None  # None: delete messages once read
    local_part: str = LOCAL_PART

    def __repr__(self) -> str:  # never the password
        return f"MailConfig(domain={self.domain!r}, imap_host={self.imap_host!r}, imap_user={self.imap_user!r})"

    def address(self, token: str) -> str:
        return f"{self.local_part}+{token}@{self.domain}"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MailConfig | None:
        """None when no ``LOGR_INGEST_*`` variable is set (forwarding is off).
        Setting any turns it on, and then the domain, IMAP host, user and
        password are all required and checked: ValueError naming the variable
        (never showing the password)."""
        env = os.environ if env is None else env

        def get(name: str) -> str:
            return (env.get(name) or "").strip()

        names = ("LOGR_INGEST_DOMAIN", "LOGR_INGEST_IMAP_HOST", "LOGR_INGEST_IMAP_USER", "LOGR_INGEST_IMAP_PASSWORD",
                 "LOGR_INGEST_IMAP_PORT", "LOGR_INGEST_IMAP_FOLDER", "LOGR_INGEST_IMAP_DONE_FOLDER",
                 "LOGR_INGEST_LOCAL_PART")
        if not any(get(n) for n in names):
            return None
        for n in names[:4]:
            if not get(n):
                raise ValueError(f"forwarded email needs {n} (set all of LOGR_INGEST_DOMAIN and "
                                 "LOGR_INGEST_IMAP_HOST/USER/PASSWORD, or none)")
        domain = get("LOGR_INGEST_DOMAIN").lower()
        if not _DOMAIN.fullmatch(domain):
            raise ValueError(f"LOGR_INGEST_DOMAIN must be a domain name such as in.example.org, not {domain!r}")
        local = get("LOGR_INGEST_LOCAL_PART").lower() or LOCAL_PART
        if not _LOCAL.fullmatch(local):
            raise ValueError("LOGR_INGEST_LOCAL_PART must be letters, digits, dots, dashes or underscores "
                             f"(no +), not {local!r}")
        port_text = get("LOGR_INGEST_IMAP_PORT") or str(IMAP_PORT)
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"LOGR_INGEST_IMAP_PORT must be a port number, not {port_text!r}")
        return cls(domain=domain, imap_host=get("LOGR_INGEST_IMAP_HOST"), imap_user=get("LOGR_INGEST_IMAP_USER"),
                   imap_password=get("LOGR_INGEST_IMAP_PASSWORD"), imap_port=int(port_text),
                   folder=get("LOGR_INGEST_IMAP_FOLDER") or "INBOX",
                   done_folder=get("LOGR_INGEST_IMAP_DONE_FOLDER") or None, local_part=local)


def local_mode(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return (env.get("LOGR_AUTH") or "local").strip().lower() == "local"


# --- each user's address ------------------------------------------------------------------------


@dataclass(frozen=True)
class Mailbox:
    user_id: str
    address_token: str
    created_at: str


def mailbox_of(db: sqlite3.Connection, user_id: str) -> Mailbox | None:
    migrations.migrate(db)
    row = db.execute("SELECT user_id, address_token, created_at FROM ingest_mailboxes WHERE user_id = ?",
                     (user_id,)).fetchone()
    return Mailbox(*row) if row else None


def _new_token() -> str:
    return secrets.token_hex(_TOKEN_BYTES)


def enable(db: sqlite3.Connection, user_id: str) -> Mailbox:
    """Turn the user's address on; the one they have if it's on already."""
    migrations.migrate(db)
    with db:
        db.execute("INSERT OR IGNORE INTO ingest_mailboxes (user_id, address_token, created_at) VALUES (?,?,?)",
                   (user_id, _new_token(), accounts.iso(accounts.utcnow())))
    box = mailbox_of(db, user_id)
    assert box is not None
    return box


def rotate(db: sqlite3.Connection, user_id: str) -> Mailbox | None:
    """A new address; the old one stops working at once. None if it's off."""
    migrations.migrate(db)
    with db:
        n = db.execute("UPDATE ingest_mailboxes SET address_token = ?, created_at = ? WHERE user_id = ?",
                       (_new_token(), accounts.iso(accounts.utcnow()), user_id)).rowcount
    return mailbox_of(db, user_id) if n else None


def disable(db: sqlite3.Connection, user_id: str) -> bool:
    migrations.migrate(db)
    with db:
        return db.execute("DELETE FROM ingest_mailboxes WHERE user_id = ?", (user_id,)).rowcount > 0


def user_for_token(db: sqlite3.Connection, token: str) -> str | None:
    row = db.execute("SELECT user_id FROM ingest_mailboxes WHERE address_token = ?", (token.lower(),)).fetchone()
    return row[0] if row else None


def senders(db: sqlite3.Connection, user_id: str) -> list[str]:
    """The addresses mail to the user's forwarding address must come from:
    those they confirmed and that haven't bounced (in local mode the local
    user, who confirms nothing, also their ``notify_email``), lower case."""
    out = [r[0].strip().lower() for r in db.execute(
        "SELECT address FROM email_addresses WHERE user_id = ? AND confirmed_at IS NOT NULL AND bounced_at IS NULL"
        " ORDER BY address", (user_id,))]
    if not emailconfirm.needs_confirmation(user_id):
        own = (Preferences(db, user_id).get("notify_email") or "").strip().lower()
        if own and own not in out:
            out.append(own)
    return out


# --- reading one message ------------------------------------------------------------------------


@dataclass
class PollReport:
    seen: int = 0  # messages looked at
    drafts: int = 0
    duplicates: int = 0  # already read for that user
    unknown_address: int = 0  # to no address that's on (or the account is disabled)
    wrong_sender: int = 0  # not from one of that user's confirmed addresses
    too_big: int = 0
    unreadable: int = 0  # the extractor couldn't read it now: the user is told
    failed: int = 0  # an error: the message is marked read and left in the mailbox
    busy: bool = False  # another poll is running


def _recipient_tokens(msg: Message, config: MailConfig) -> list[str]:
    """The address tokens of every ``<local>+<token>@<domain>`` the message went to."""
    values = [str(v) for h in RECIPIENT_HEADERS for v in (msg.get_all(h) or [])]
    want = re.compile(rf"{re.escape(config.local_part)}\+([a-z0-9]+)@{re.escape(config.domain)}")
    out: list[str] = []
    for _, addr in getaddresses(values):
        m = want.fullmatch(addr.strip().lower())
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def _sender(msg: Message) -> str | None:
    """The one From address, lower case; None for none or several."""
    found = [a.strip().lower() for _, a in getaddresses([str(v) for v in (msg.get_all("From") or [])]) if a.strip()]
    return found[0] if len(found) == 1 and "@" in found[0] else None


def _dmarc_failed(msg: Message) -> bool:
    """The receiving server's verdict: the topmost Authentication-Results
    (servers add theirs above what the sender wrote) says DMARC failed."""
    results = msg.get_all("Authentication-Results") or []
    return bool(results) and bool(_DMARC_FAIL.search(str(results[0])))


def _part_text(part: Message) -> str:
    try:
        content = part.get_content()  # type: ignore[attr-defined]  # EmailMessage under policy.default
    except (LookupError, ValueError):  # an unknown charset: decode what can be
        payload = part.get_payload(decode=True)
        content = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""
    return content if isinstance(content, str) else ""


ATTACHED_DEPTH = 2  # messages attached to messages attached to the forward
ATTACHED_MAX = 5  # attached messages read from one email


def body_text(msg: EmailMessage, _depth: int = 0) -> str:
    """The subject, then the plain-text body, else the HTML body as text; then
    the same of each message attached to it (``message/rfc822``: a forward "as
    attachment"), within the limits in the module docstring. Other
    attachments are never read."""
    subject = str(msg.get("Subject") or "").strip()
    part = msg.get_body(preferencelist=("plain",))
    text = _part_text(part) if part is not None else ""
    if not text.strip():
        html = msg.get_body(preferencelist=("html",))
        text = pagetext.html_to_text(_part_text(html)) if html is not None else ""
    out = (f"Subject: {subject}\n\n" if subject else "") + text.strip()
    if _depth < ATTACHED_DEPTH:
        attached = [p for p in msg.iter_attachments() if p.get_content_type() == "message/rfc822"]
        for part in attached[:ATTACHED_MAX]:
            if len(out) >= limits.INGEST_TEXT_CHARS:
                break
            inner = part.get_payload()
            if isinstance(inner, list) and inner and isinstance(inner[0], EmailMessage):
                more = body_text(inner[0], _depth + 1)
                out = f"{out}\n\n{more}".strip() if more.strip() else out
    return out


def _message_id(msg: Message, raw: bytes) -> str:
    mid = " ".join(str(msg.get("Message-ID") or "").split())[:300]
    return mid or "sha256:" + hashlib.sha256(raw).hexdigest()


def _account_ok(db: sqlite3.Connection, user_id: str, local: bool) -> bool:
    """In local mode only the local user's address works; in OAuth mode an
    account that exists and isn't disabled."""
    if local:
        return user_id == emailconfirm.LOCAL_USER
    row = db.execute("SELECT disabled_at FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is not None and not row[0]


def _notice(kind: str, key: str, subject: str, text: str, url: str | None) -> notify.Message:
    return notify.Message(kind="account", key=f"{kind}:{key}", subject=subject, text=text, url=url)


def _tell(db: sqlite3.Connection, user_id: str, msg: notify.Message, notifier: notify.NotifierConfig,
          now: datetime) -> None:
    try:
        notify.queue_notice(db, user_id, msg, notifier, now)
    except Exception as exc:  # noqa: BLE001 - a notice that can't be queued mustn't lose the draft
        log.warning("could not queue a notice about a forwarded email (%s)", type(exc).__name__)


def _handle_for(db: sqlite3.Connection, user_id: str, raw: bytes, msg: EmailMessage, text: str,
                extractor: extract.Extractor, notifier: notify.NotifierConfig, now: datetime,
                rep: PollReport) -> None:
    mid = _message_id(msg, raw)
    if db.execute("SELECT 1 FROM ingest_messages WHERE user_id = ? AND message_id = ?", (user_id, mid)).fetchone():
        rep.duplicates += 1
        return
    base = (notifier.base_url or "").rstrip("/")
    tz = Preferences(db, user_id).get("tz") or "UTC"
    try:
        rec, is_new = ingest.create(db, user_id, text, source_kind="email", extractor=extractor, user_tz=tz,
                                    now=now)
        draft_id, draft = rec.id, rec.draft
    except (extract.ExtractorUnavailable, extract.ExtractorError, ingest.NeedsVerifiedEmail, ValueError) as exc:
        draft_id = None
        rep.unreadable += 1
        # ValueError: ingest.create found no text at all (an image or a file only)
        why = "it has no text Logr can read." if type(exc) is ValueError else str(exc)
        _tell(db, user_id, _notice("ingest-failed", hashlib.sha256(mid.encode()).hexdigest()[:24],
                                   "Logr couldn't read an email you forwarded",
                                   f"Logr couldn't read a hackathon from an email you forwarded: {why} "
                                   "You can paste its text on the Add page instead.",
                                   f"{base}/add/" if base else None), notifier, now)
    else:
        rep.drafts += is_new  # the same text again finds the pending draft: no new draft, no second notice
        rep.duplicates += not is_new
        title = draft.values.title or "a hackathon"
        link = f"{base}{ingest.review_path(draft_id)}" if base else None
        _tell(db, user_id, _notice("draft", str(draft_id), f"A draft is waiting in Logr: {title}"[:200],
                                   f"Logr read the email you forwarded and made a draft of {title}. Nothing is "
                                   "saved until you check it and press Save" + (f": {link}" if link else
                                                                               " (Add page in Logr)."),
                                   link), notifier, now)
    with db:
        db.execute("INSERT OR IGNORE INTO ingest_messages (user_id, message_id, received_at, draft_id)"
                   " VALUES (?,?,?,?)", (user_id, mid, accounts.iso(now), draft_id))


def handle(db: sqlite3.Connection, raw: bytes, config: MailConfig, extractor: extract.Extractor,
           notifier: notify.NotifierConfig, now: datetime, rep: PollReport, *, local: bool) -> None:
    """Read one message (``raw``, as received) for every user it's for."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    users = [u for u in (user_for_token(db, t) for t in _recipient_tokens(msg, config)) if u is not None]
    users = [u for u in dict.fromkeys(users) if _account_ok(db, u, local)]
    if not users:
        rep.unknown_address += 1
        return
    sender = _sender(msg)
    allowed = [u for u in users if sender is not None and not _dmarc_failed(msg) and sender in senders(db, u)]
    if not allowed:
        rep.wrong_sender += 1
        return
    text = body_text(msg)  # ingest.create shortens it to INGEST_TEXT_CHARS
    for user_id in allowed:
        _handle_for(db, user_id, raw, msg, text, extractor, notifier, now, rep)


# --- the mailbox --------------------------------------------------------------------------------


class Imap(Protocol):
    """What a poll uses of ``imaplib.IMAP4_SSL`` (tests pass a fake)."""

    def login(self, user: str, password: str) -> Any: ...
    def select(self, mailbox: str = ..., readonly: bool = ...) -> Any: ...
    def uid(self, command: str, *args: Any) -> Any: ...
    def expunge(self) -> Any: ...
    def logout(self) -> Any: ...


def connect(config: MailConfig) -> Imap:
    """IMAP over TLS (port 993), the certificate and host name checked."""
    return imaplib.IMAP4_SSL(config.imap_host, config.imap_port, ssl_context=ssl.create_default_context(),
                             timeout=IMAP_TIMEOUT)


def _ok(result: Any, what: str) -> list[Any]:
    typ, data = result
    if typ != "OK":
        raise imaplib.IMAP4.error(f"{what}: the server answered {typ}")
    return list(data or [])


_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")


def _size(imap: Imap, uid: bytes) -> int:
    for item in _ok(imap.uid("FETCH", uid, "(RFC822.SIZE)"), "FETCH size"):
        head = item[0] if isinstance(item, tuple) else item
        m = _SIZE.search(head if isinstance(head, bytes) else b"")
        if m:
            return int(m.group(1))
    raise imaplib.IMAP4.error("FETCH size: no size in the answer")


def _raw(imap: Imap, uid: bytes) -> bytes:
    for item in _ok(imap.uid("FETCH", uid, "(BODY.PEEK[])"), "FETCH message"):
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes):
            return item[1]
    raise imaplib.IMAP4.error("FETCH message: no message in the answer")


def _try(imap: Imap, *args: Any) -> bool:
    """One UID command; whether the server said OK. ``imaplib`` raises
    ``IMAP4.error`` for a BAD or NO answer (a server without MOVE): that is
    "no" here. ``IMAP4.abort`` (the connection is gone) goes on up."""
    try:
        typ, _ = imap.uid(*args)
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error:
        return False
    return typ == "OK"


def _done(imap: Imap, uid: bytes, config: MailConfig) -> None:
    """Marked read, then moved to the done folder (MOVE, else COPY and delete),
    or deleted. A server that can't copy it leaves it, marked read, where it
    is: it is never deleted unless it was copied first."""
    _try(imap, "STORE", uid, "+FLAGS", "(\\Seen)")
    if config.done_folder:
        if _try(imap, "MOVE", uid, config.done_folder):
            return
        if not _try(imap, "COPY", uid, config.done_folder):
            log.warning("the mailbox can't move a read message to %r: it stays, marked read", config.done_folder)
            return
    _try(imap, "STORE", uid, "+FLAGS", "(\\Deleted)")


def poll(db: sqlite3.Connection, config: MailConfig, extractor: extract.Extractor, notifier: notify.NotifierConfig,
         *, connector: Callable[[MailConfig], Imap] | None = None, now: datetime | None = None,
         local: bool | None = None) -> PollReport:
    """Read the unread messages in the mailbox (at most ``PER_POLL``), as the
    module docstring says. Never two at once (``LOCK``). ``connector``:
    how to reach the mailbox (default ``connect``; tests pass a fake)."""
    migrations.migrate(db)
    now = now or accounts.utcnow()
    local = local_mode() if local is None else local
    rep = PollReport()
    with locks.held(db, LOCK, "ingest-mail", LOCK_TTL) as lease:
        if lease is None:
            rep.busy = True
            return rep
        imap = (connector or connect)(config)
        try:
            _ok(imap.login(config.imap_user, config.imap_password), "LOGIN")
            _ok(imap.select(config.folder), f"SELECT {config.folder}")
            uids = b" ".join(x for x in _ok(imap.uid("SEARCH", None, "UNSEEN"), "SEARCH") if x).split()
            for uid in uids[:PER_POLL]:
                rep.seen += 1
                _one(db, imap, uid, config, extractor, notifier, now, rep, local)
            imap.expunge()  # what _done marked deleted
        finally:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001 - the connection may be gone already
                pass
    return rep


def _one(db: sqlite3.Connection, imap: Imap, uid: bytes, config: MailConfig, extractor: extract.Extractor,
         notifier: notify.NotifierConfig, now: datetime, rep: PollReport, local: bool) -> None:
    try:
        if _size(imap, uid) > limits.INGEST_EMAIL_BYTES:
            rep.too_big += 1
        else:
            handle(db, _raw(imap, uid), config, extractor, notifier, now, rep, local=local)
    except imaplib.IMAP4.abort:
        raise  # the connection is gone: the rest waits for the next poll
    except Exception as exc:  # noqa: BLE001 - one bad message never stops the poll
        rep.failed += 1
        # the type only: an error's text may quote the message, and logs never hold user data
        log.warning("a forwarded email couldn't be read (%s); it is marked read and left in the mailbox",
                    type(exc).__name__)
        if db.in_transaction:
            db.rollback()
        try:
            _try(imap, "STORE", uid, "+FLAGS", "(\\Seen)")
        except imaplib.IMAP4.abort:
            raise
        except Exception:  # noqa: BLE001
            pass
        return
    try:  # the message was read (its Message-ID is recorded): the mailbox failing to tidy it is not a failure
        _done(imap, uid, config)
    except imaplib.IMAP4.abort:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("a read message couldn't be moved or deleted (%s); it stays in the mailbox", type(exc).__name__)

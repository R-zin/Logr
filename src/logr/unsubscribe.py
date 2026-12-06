"""One-click unsubscribe tokens for email (RFC 8058), per user and message kind.

An email Logr sends about a reminder, a digest, a moved deadline or an account
notice carries ``List-Unsubscribe: <https://…/api/unsubscribe?token=…>`` and
``List-Unsubscribe-Post: List-Unsubscribe=One-Click``. A mail program POSTs to
that address when its user presses "Unsubscribe", without a session, so the
token itself is the proof. It must therefore be impossible to guess or forge,
and it must not show who it is for: the address ends up in mail logs and
forwarded mail, and a user id such as ``github:12345`` names an account.

So a token is the kind and the user id, encrypted and signed with a key derived
from the server's ``LOGR_SESSION_SECRET``: an HMAC-SHA256 keystream over a
random 96-bit nonce (counter mode), then an HMAC-SHA256 tag over the version,
nonce and ciphertext (encrypt-then-MAC, separate keys for each). Only the
server can make one or read one, and changing the secret retires them all.
No table is needed: nothing is stored.

The plaintext is padded to ``_PAD`` bytes before it's encrypted (version 2,
Phase 9 review), so every token has the same length and says nothing about
the kind or the length of the user id. Version 1 tokens, in emails already
sent, still work.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets

KINDS = ("reminder", "moved", "digest", "account")  # notify.ROUTE_KINDS
_VERSION = b"\x02"  # padded; b"\x01" (unpadded) is still read
_OLD_VERSION = b"\x01"
_PAD = 160  # bytes of plaintext in every token (a longer one, never made by Logr, to a multiple of this)
_NONCE = 12
_TAG = 16
MAX_TOKEN = 512  # characters; a longer one is refused before any work


def _keys(secret: str) -> tuple[bytes, bytes]:
    root = secret.encode("utf-8")
    return (hmac.new(root, b"logr unsubscribe: encrypt", hashlib.sha256).digest(),
            hmac.new(root, b"logr unsubscribe: sign", hashlib.sha256).digest())


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < n:
        out += hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:n])


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


def make(secret: str, user_id: str, kind: str) -> str:
    """A token that ``read`` turns back into (user_id, kind). Each call gives a
    different token (a fresh nonce)."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    enc, mac = _keys(secret)
    plain = f"{kind}\n{user_id}".encode()
    plain += b"\x00" * (-len(plain) % _PAD or (0 if plain else _PAD))  # user ids never hold a NUL
    nonce = secrets.token_bytes(_NONCE)
    body = _VERSION + nonce + _xor(plain, _stream(enc, nonce, len(plain)))
    tag = hmac.new(mac, body, hashlib.sha256).digest()[:_TAG]
    return base64.urlsafe_b64encode(body + tag).decode("ascii").rstrip("=")


def read(secret: str, token: str) -> tuple[str, str] | None:
    """(user_id, kind) of a token this server made, or None for anything else
    (made with another secret, altered, cut short, not a token at all)."""
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN:
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError):
        return None
    if len(raw) < 1 + _NONCE + 3 + _TAG or raw[:1] not in (_VERSION, _OLD_VERSION):
        return None
    body, tag = raw[:-_TAG], raw[-_TAG:]
    enc, mac = _keys(secret)
    if not hmac.compare_digest(hmac.new(mac, body, hashlib.sha256).digest()[:_TAG], tag):
        return None
    nonce, ct = body[1:1 + _NONCE], body[1 + _NONCE:]
    try:
        plain = _xor(ct, _stream(enc, nonce, len(ct)))
        if raw[:1] == _VERSION:
            plain = plain.rstrip(b"\x00")
        kind, sep, user_id = plain.decode("utf-8").partition("\n")
    except UnicodeDecodeError:
        return None
    if not sep or kind not in KINDS or not user_id:
        return None
    return user_id, kind

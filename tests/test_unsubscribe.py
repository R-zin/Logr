"""One-click unsubscribe tokens (logr.unsubscribe): per user and kind, not
guessable, and no user id in clear."""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from logr import unsubscribe

SECRET = "k" * 40
USER = "github:12345"


def raw(token: str) -> bytes:
    return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))


@pytest.mark.parametrize("kind", unsubscribe.KINDS)
def test_round_trip_per_kind(kind):
    assert unsubscribe.read(SECRET, unsubscribe.make(SECRET, USER, kind)) == (USER, kind)


def test_the_user_id_is_not_in_the_token():
    t = unsubscribe.make(SECRET, USER, "digest")
    assert "github" not in t and "12345" not in t
    assert b"github" not in raw(t) and b"12345" not in raw(t) and b"digest" not in raw(t)
    assert unsubscribe.make(SECRET, USER, "digest") != t  # a fresh nonce each time


def test_another_secret_cannot_read_or_make_one():
    t = unsubscribe.make(SECRET, USER, "reminder")
    assert unsubscribe.read("x" * 40, t) is None
    assert unsubscribe.read(SECRET, unsubscribe.make("x" * 40, USER, "reminder")) is None


def test_any_change_to_a_token_is_refused():
    t = unsubscribe.make(SECRET, USER, "reminder")
    data = raw(t)
    for i in range(len(data)):
        bad = bytearray(data)
        bad[i] ^= 0x01
        forged = base64.urlsafe_b64encode(bytes(bad)).decode().rstrip("=")
        assert unsubscribe.read(SECRET, forged) is None, i
    assert unsubscribe.read(SECRET, t[:-2]) is None


def test_the_kind_cannot_be_swapped():
    """Flipping ciphertext bits to turn "reminder" into another kind breaks the tag."""
    t = raw(unsubscribe.make(SECRET, USER, "moved"))
    swap = bytes(a ^ b for a, b in zip(b"moved", b"diges", strict=True))
    body = bytearray(t)
    for i, x in enumerate(swap):
        body[13 + i] ^= x
    forged = base64.urlsafe_b64encode(bytes(body)).decode().rstrip("=")
    assert unsubscribe.read(SECRET, forged) is None


@pytest.mark.parametrize("token", ["", "abc", "!!!!", "A" * 600, None, 42])
def test_garbage_is_refused(token):
    assert unsubscribe.read(SECRET, token) is None  # type: ignore[arg-type]


def _signed(plain: bytes) -> str:
    """What ``make`` does, for contents ``make`` itself would refuse."""
    enc, mac = unsubscribe._keys(SECRET)
    nonce = bytes(12)
    body = b"\x01" + nonce + bytes(a ^ b for a, b in zip(plain, unsubscribe._stream(enc, nonce, len(plain)),
                                                          strict=True))
    return base64.urlsafe_b64encode(body + hmac.new(mac, body, hashlib.sha256).digest()[:16]).decode().rstrip("=")


def test_a_signed_token_must_still_hold_a_known_kind_and_a_user():
    assert unsubscribe.read(SECRET, _signed(b"reminder\ngithub:1")) == ("github:1", "reminder")
    for plain in (b"everything\ngithub:1", b"reminder github:1", b"reminder\n", b"\xff\xfe\ngithub:1"):
        assert unsubscribe.read(SECRET, _signed(plain)) is None, plain


def test_overlong_tokens_are_refused_before_any_work(monkeypatch):
    t = unsubscribe.make(SECRET, USER, "reminder")
    monkeypatch.setattr(unsubscribe, "MAX_TOKEN", len(t) - 1)
    assert unsubscribe.read(SECRET, t) is None


def test_encryption_and_signing_use_separate_keys():
    enc, mac = unsubscribe._keys(SECRET)
    assert enc != mac and len(enc) == len(mac) == 32


def test_unknown_kind_cannot_be_made():
    with pytest.raises(ValueError):
        unsubscribe.make(SECRET, USER, "everything")

"""One-click unsubscribe tokens (logr.unsubscribe): per user and kind, not
guessable, and no user id in clear."""

from __future__ import annotations

import base64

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


def test_unknown_kind_cannot_be_made():
    with pytest.raises(ValueError):
        unsubscribe.make(SECRET, USER, "everything")

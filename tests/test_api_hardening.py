"""Found by fuzzing the API (hostile ids, text and numbers on every route):
a refusal must never be a 500, and a stored value must never break a page."""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from logr.api import create_app
from logr.api.app import MAX_ERRORS
from logr.auth import AuthConfig
from logr.searches import MAX_WITHIN_DAYS, Filter, Preferences, SavedSearches, within_window
from logr.store import Store

H = {"X-Requested-With": "logr", "content-type": "application/json"}


@pytest.fixture
def client(tmp_path):
    Store(tmp_path / "h.db").close()
    return TestClient(create_app(tmp_path / "h.db", auth=AuthConfig(mode="local")), raise_server_exceptions=False)


# --- a rejected request is a 422, whatever was sent ----------------------------------------------


def test_lone_surrogate_is_a_422_not_a_500(client):
    # "\ud800" is valid JSON text that UTF-8 can't encode: FastAPI's default 422 echoed it and crashed
    r = client.patch("/api/tracked/devpost:1", headers=H, content=b'{"status": "\\ud800"}')
    assert r.status_code == 422
    r = client.post("/api/admin/invites", headers=H, content=b'{"note": "\\ud800", "days": 1}')
    assert r.status_code == 422
    r = client.post("/api/email/confirm", headers=H, content=b'{"token": "\\ud800"}')
    assert r.status_code == 422


def test_a_surrogate_in_a_plain_string_field_is_a_422(client):
    # `uid: str` has no validator, so the surrogate reached SQLite, which can't bind it
    r = client.post("/api/tracked", headers=H, content=b'{"uid": "\\ud800", "status": "interested"}')
    assert r.status_code == 422 and "unpaired surrogate" in r.text


def test_other_encoding_errors_stay_500s(client, monkeypatch):
    """Only the surrogate case is the caller's fault; an encoding bug of ours must still be reported."""
    def boom(*a, **k):
        raise UnicodeEncodeError("ascii", "é", 0, 1, "ordinal not in range(128)")

    monkeypatch.setattr(Store, "get", boom)
    assert client.post("/api/tracked", headers=H, json={"uid": "devpost:1"}).status_code == 500


def test_validation_errors_do_not_echo_what_was_sent(client):
    secret = "tok_live_0123456789abcdef"
    r = client.post("/api/tracked", headers=H, json={"uid": secret, "status": secret})
    assert r.status_code == 422
    assert secret not in r.text
    for e in r.json()["detail"]:
        assert set(e) == {"type", "loc", "msg"}  # where and why; no "input", no "ctx"


def test_a_field_name_with_a_surrogate_is_encodable(client):
    r = client.post("/api/tracked", headers=H, content=b'{"uid": "devpost:1", "\\ud800": 1}')
    assert r.status_code in (404, 422)  # not 500; either way the body must render
    r.json()


def test_errors_are_capped(client):
    # 5000 wrong-typed list items is 5000 validation errors; the answer lists at most MAX_ERRORS
    r = client.post("/api/hackathons", headers=H, json={"title": "x", "url": "https://x.example", "themes": [1] * 5000})
    assert r.status_code == 422
    assert len(r.json()["detail"]) == MAX_ERRORS


def test_dashboard_can_still_read_the_message(client):
    # web/lib/api.ts joins each error's `msg`
    r = client.get("/api/hackathons", params={"limit": 0})
    assert r.status_code == 422
    assert all(isinstance(e["msg"], str) and e["msg"] for e in r.json()["detail"])


# --- numbers that would overflow a date calculation ----------------------------------------------


@pytest.mark.parametrize("within", ["9" * 400, "1e999", "inf", "nan", "-1", str(MAX_WITHIN_DAYS + 1)])
def test_within_query_is_bounded(client, within):
    assert client.get("/api/hackathons", params={"within": within}).status_code == 422


def test_within_query_accepts_the_range(client):
    for ok in ("0", "0.5", "14", str(MAX_WITHIN_DAYS)):
        assert client.get("/api/hackathons", params={"within": ok}).status_code == 200


@pytest.mark.parametrize("days", [1e308, 1e30, float("inf"), float("nan"), -5.0, MAX_WITHIN_DAYS + 1])
def test_saving_an_impossible_window_is_a_400(client, days):
    body = json.dumps({"filter": {"within_days": days}}, allow_nan=True)
    r = client.put("/api/searches/bad", headers=H, content=body)
    assert r.status_code == 400, r.text
    assert "within_days" in r.text, r.text
    assert client.get("/api/searches").json() == []  # nothing was stored


def test_a_window_stored_before_the_fix_cannot_break_discover(client, tmp_path):
    """Searches saved with 1e308 days made the default search raise OverflowError: Discover answered 500 on
    every load. Already-stored values must keep working, so ``matches`` clamps instead of trusting them."""
    db = sqlite3.connect(tmp_path / "h.db")
    SavedSearches(db)  # creates the table
    blob = json.dumps({"within_days": 1e308, "modes": ["online"]})
    db.execute("INSERT INTO saved_searches (user_id, name, filter, updated_at) VALUES (?,?,?,?)",
               ("local", "legacy", blob, "2026-01-01T00:00:00Z"))
    db.commit()
    Preferences(db).set("default_search", "legacy")
    db.close()
    assert client.get("/api/hackathons").status_code == 200  # the default search applies
    assert client.get("/api/hackathons", params={"saved": "legacy"}).status_code == 200
    assert client.get("/api/searches").status_code == 200


def test_within_window_never_raises():
    from datetime import timedelta

    assert within_window(1e308) == timedelta(days=MAX_WITHIN_DAYS)
    assert within_window(float("inf")) == timedelta(0)
    assert within_window(float("nan")) == timedelta(0)
    assert within_window(-3) == timedelta(0)
    assert within_window(2.5) == timedelta(days=2.5)
    assert Filter(within_days=1e308).matches is not None


# --- sign-in needs the server's real address -----------------------------------------------------


@pytest.mark.parametrize("url", ["", "logr.example.org", "ftp://logr.example.org", "http://logr.example.org",
                                 "http://127.0.0.1.evil.example", "https://"])
def test_oauth_serving_needs_an_https_base_url(url):
    from logr.auth import check_public_base_url

    with pytest.raises(ValueError, match="LOGR_BASE_URL"):
        check_public_base_url(url)


@pytest.mark.parametrize("url", ["https://logr.example.org", "https://logr.example.org/", "http://localhost:8000",
                                 "http://127.0.0.1:8000", "http://[::1]:8000"])
def test_oauth_serving_accepts_https_or_loopback(url):
    from logr.auth import check_public_base_url

    check_public_base_url(url)


def test_run_refuses_oauth_without_a_base_url(monkeypatch, tmp_path):
    from logr.api import app as app_mod

    for k, v in {"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "s" * 40, "LOGR_GITHUB_CLIENT_ID": "i",
                 "LOGR_GITHUB_CLIENT_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("LOGR_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="LOGR_BASE_URL"):
        app_mod.run(tmp_path / "x.db")

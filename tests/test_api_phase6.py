from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from logr import extract
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider
from logr.models import Hackathon, Mode, Source
from logr.notify import NotifierConfig
from logr.store import Store
from test_extract import POST, FakeClient, answer

UTC = timezone.utc
H = {"X-Requested-With": "logr"}


def make(tmp_path, fake=None, **kw):
    ex = extract.Extractor(fake or FakeClient(answer()))
    app = create_app(tmp_path / "a.db", auth=kw.get("auth", AuthConfig(mode="local")),
                     notifier=NotifierConfig(), extractor=ex)
    return TestClient(app), tmp_path / "a.db"


def test_import_lifecycle(tmp_path):
    c, db = make(tmp_path)
    r = c.post("/api/imports", json={"text": POST, "url": "https://www.linkedin.com/posts/acm-123"}, headers=H)
    assert r.status_code == 201, r.text
    imp = r.json()
    cand = imp["candidate"]
    assert imp["status"] == "pending" and imp["confidence"] == "high"
    assert cand["source"] == "linkedin" and cand["title"] == "HackNova 2026"
    assert cand["registration_closes_at"] == "2026-12-12T18:29:00Z"
    assert "submission_deadline" in cand["approx_fields"]
    assert imp["evidence"]["registration_closes_at"].startswith("Registrations close")
    assert Store(db).all() == []

    assert [i["id"] for i in c.get("/api/imports").json()] == [imp["id"]]
    r = c.post(f"/api/imports/{imp['id']}/confirm", headers=H,
               json={"edits": {"prize": "₹2,50,000"}, "track": "registered"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["listing"]["prize"] == "₹2,50,000" and out["listing"]["tracked_status"] == "registered"
    assert c.get("/api/imports").json() == []
    assert c.get("/api/imports", params={"status": "all"}).json()[0]["saved_uid"] == out["uid"]
    assert c.post(f"/api/imports/{imp['id']}/confirm", json={}, headers=H).status_code == 400


def test_import_errors(tmp_path):
    c, _ = make(tmp_path, FakeClient(answer(is_hackathon=False)))
    assert c.post("/api/imports", json={"text": "hiring!"}, headers=H).status_code == 400
    assert c.post("/api/imports", json={}, headers=H).status_code == 400
    r = c.post("/api/imports", json={"url": "https://www.linkedin.com/posts/x"}, headers=H)
    assert r.status_code == 400 and "paste" in r.json()["detail"]
    assert c.post("/api/imports", json={"text": POST}).status_code == 403  # CSRF
    assert c.get("/api/imports/999").status_code == 404
    assert c.delete("/api/imports/999", headers=H).status_code == 404


def test_unavailable_is_503(tmp_path, monkeypatch):
    def boom(self):
        raise extract.ExtractionUnavailable("reading posts needs an Anthropic API key on the server")
    monkeypatch.setattr(extract.Extractor, "client", property(boom))
    c, _ = make(tmp_path)
    r = c.post("/api/imports", json={"text": POST}, headers=H)
    assert r.status_code == 503 and "API key" in r.json()["detail"]


def test_status_and_hourly_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("logr.api.imports.HOURLY_LIMIT", 1)
    c, _ = make(tmp_path)
    st = c.get("/api/extract/status").json()
    assert st["available"] is True and st["used_last_hour"] == 0
    assert c.post("/api/imports", json={"text": POST}, headers=H).status_code == 201
    r = c.post("/api/imports", json={"text": POST}, headers=H)
    assert r.status_code == 429


def test_status_without_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    app = create_app(tmp_path / "b.db", auth=AuthConfig(mode="local"), notifier=NotifierConfig())
    st = TestClient(app).get("/api/extract/status").json()
    assert st["available"] is False and "ANTHROPIC_API_KEY" in st["reason"]


def test_manual_import_and_attach(tmp_path):
    c, db = make(tmp_path)
    s = Store(db)
    s.upsert_many([Hackathon(source=Source.HACK2SKILL, source_id="b", title="Build 2036",
                             url="https://hack2skill.com/event/b")])
    s.close()
    r = c.post("/api/imports/manual", headers=H, json={
        "title": "Club Hack", "url": "https://club.example.edu/hack",
        "deadline": "2026-12-20T17:00:00+05:30"})
    assert r.status_code == 201, r.text
    assert r.json()["candidate"]["registration_closes_at"] == "2026-12-20T11:30:00Z"
    assert c.post("/api/imports/manual", headers=H, json={"title": "x", "deadline": "2026-12-20T17:00:00"}).status_code == 400

    imp = c.post("/api/imports", json={"text": POST}, headers=H).json()
    r = c.post(f"/api/imports/{imp['id']}/confirm", headers=H, json={"attach_to": "hack2skill:b"})
    assert r.status_code == 200 and r.json()["uid"] == "hack2skill:b"
    assert r.json()["listing"]["submission_deadline"] == "2026-12-15T18:29:00Z"


def test_confirm_rejects_bad_edits(tmp_path):
    c, _ = make(tmp_path)
    imp = c.post("/api/imports", json={"text": POST}, headers=H).json()
    assert c.post(f"/api/imports/{imp['id']}/confirm", headers=H, json={"edits": {"source": "devpost"}}).status_code == 400
    assert c.post(f"/api/imports/{imp['id']}/confirm", headers=H,
                  json={"edits": {"registration_closes_at": "tomorrow"}}).status_code == 400
    assert c.delete(f"/api/imports/{imp['id']}", headers=H).status_code == 204


def test_recommendations(tmp_path):
    c, db = make(tmp_path)
    now = datetime.now(UTC)
    s = Store(db)
    s.upsert_many([
        Hackathon(source=Source.DEVPOST, source_id="1", title="Health AI Sprint", url="https://1.example",
                  themes=["Healthcare"], mode=Mode.ONLINE, registration_closes_at=now + timedelta(days=5)),
        Hackathon(source=Source.DEVPOST, source_id="2", title="Pixel Jam", url="https://2.example",
                  themes=["Gaming"], mode=Mode.ONLINE, registration_closes_at=now + timedelta(days=5)),
    ])
    s.close()
    body = c.get("/api/recommendations").json()
    assert body["needs_skills"] is True and len(body["items"]) == 2
    assert c.put("/api/prefs/skills", json={"value": "healthcare,  healthcare "}, headers=H).json()["value"] == "healthcare"
    assert c.put("/api/prefs/skills", json={"value": " , "}, headers=H).status_code == 400
    body = c.get("/api/recommendations", params={"limit": 1}).json()
    assert body["skills"] == ["healthcare"] and len(body["items"]) == 1
    top = body["items"][0]
    assert top["listing"]["title"] == "Health AI Sprint" and "matches your skills: healthcare" in top["reasons"]


def test_oauth_mode_requires_login(tmp_path):
    auth = AuthConfig(mode="oauth", session_secret="s" * 32,
                      providers={"github": OAuthProvider("github", "id", "sec", "https://a", "https://t", "https://u", "x")})
    c, _ = make(tmp_path, auth=auth)
    for method, path in [("get", "/api/imports"), ("get", "/api/recommendations"), ("get", "/api/extract/status")]:
        assert getattr(c, method)(path).status_code == 401
    assert c.post("/api/imports", json={"text": POST}, headers=H).status_code == 401

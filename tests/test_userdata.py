"""Backups, per-user export/import, account deletion (logr.userdata, CLI, API)."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import logr.auth
from logr import cli, migrations, userdata
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider, User
from logr.ics import FeedTokens
from logr.models import Hackathon, Source
from logr.notify import Outbox
from logr.searches import Filter, Preferences, SavedSearches
from logr.store import Store
from logr.tracking import Status, Tracker

H = {"X-Requested-With": "logr"}
SOON = datetime.now(UTC) + timedelta(days=10)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("LOGR_TZ", "LOGR_LUMA_NEAR", "LOGR_AUTH", "LOGR_ADMINS"):
        monkeypatch.delenv(var, raising=False)


def fill(db, user_id):
    """Tracking with history, team and todos; a saved search; prefs; plus state
    that isn't exported (feed token, notification bookkeeping)."""
    tr = Tracker(db, user_id)
    tr.track("devfolio:a")
    tr.set_status("devfolio:a", Status.REGISTERED, note="paid")
    tr.add_member("devfolio:a", "Asha")
    tr.add_member("devfolio:a", "Ravi")
    tr.add_todo("devfolio:a", "deck", due_at=SOON)
    tr.add_todo("devfolio:a", "video")
    tr.append_note("devfolio:a", "kickoff call")
    tr.track("devpost:b", Status.INTERESTED)
    SavedSearches(db, user_id).save("online", Filter(themes=["ai"]))
    Preferences(db, user_id).set("tz", "Asia/Kolkata")
    FeedTokens(db).get_or_create(user_id)
    Outbox(db).mark_sent(user_id, "rem:x", "email", datetime.now(UTC))


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "logr.db"
    s = Store(path)
    s.upsert_many([
        Hackathon(source=Source.DEVFOLIO, source_id="a", title="Alpha", url="https://a.example",
                  submission_deadline=SOON),
        Hackathon(source=Source.DEVPOST, source_id="b", title="Beta", url="https://b.example",
                  registration_closes_at=SOON + timedelta(days=2)),
    ])
    fill(s.db, "local")
    fill(s.db, "github:2")  # someone else
    s.close()
    return path


def run(db, *argv):
    return cli.main(["--db", str(db), *argv])


def user_rows(db, user_id):
    out = {}
    for t in migrations.USER_TABLES:
        cols = [c for c in (r[1] for r in db.execute(f"PRAGMA table_info({t})")) if c not in ("id", "user_id")]
        out[t] = [tuple(r) for r in db.execute(f"SELECT {', '.join(cols)} FROM {t} WHERE user_id=? ORDER BY rowid",
                                                 (user_id,))]
    return out


# --- backup -----------------------------------------------------------------------


def test_backup_restores_to_the_same_mine_output(db_path, tmp_path, capsys):
    assert run(db_path, "mine") == 0
    before = capsys.readouterr().out
    assert "Alpha" in before and "Beta" in before
    assert run(db_path, "backup", str(tmp_path / "copy.db")) == 0
    out = capsys.readouterr().out
    assert "integrity ok" in out and f"schema v{migrations.latest()}" in out
    restored = tmp_path / "restored.db"
    restored.write_bytes((tmp_path / "copy.db").read_bytes())  # "restore" = copy the file back
    assert run(restored, "mine") == 0
    assert capsys.readouterr().out == before


def test_backup_default_path_and_no_overwrite(db_path, capsys):
    assert run(db_path, "backup") == 0
    [made] = (db_path.parent / "backups").glob("logr-*.db")
    assert made.stat().st_size > 0
    assert run(db_path, "backup", str(made)) == 2
    assert "already exists" in capsys.readouterr().err


def test_backup_includes_commits_still_in_the_wal(db_path, tmp_path):
    # Copying logr.db while the server runs would miss commits not yet
    # checkpointed from logr.db-wal; VACUUM INTO reads them.
    writer = Store(db_path)  # stays open, so nothing is checkpointed on close
    Tracker(writer.db).set_status("devpost:b", Status.SUBMITTED)
    assert (tmp_path / "logr.db-wal").stat().st_size > 0
    dest = userdata.backup(writer.db, tmp_path / "b.db")
    copy = sqlite3.connect(dest)
    assert copy.execute("SELECT status FROM tracked WHERE user_id='local' AND uid='devpost:b'").fetchone() == (
        "submitted",)
    writer.close()


# --- export / import --------------------------------------------------------------


def test_export_import_round_trip_into_another_database(db_path, tmp_path):
    src = Store(db_path)
    data = userdata.export_user(src.db, "local")
    assert data["format"] == "logr-export" and data["version"] == 1 and data["user_id"] == "local"
    assert set(data["tables"]) == set(userdata.EXPORT_TABLES)
    assert [r["new_status"] for r in data["tables"]["tracked_status_history"]] == ["interested", "registered",
                                                                                  "interested"]
    dst = Store(tmp_path / "other.db")
    counts = userdata.import_user(dst.db, json.loads(json.dumps(data)), "github:9")
    assert counts == {"tracked": 2, "tracked_status_history": 3, "tracked_team": 2, "tracked_checklist": 2,
                      "saved_searches": 1, "preferences": 1, "not_interested": 0, "hackathons": 0}
    again = userdata.export_user(dst.db, "github:9")
    assert again["tables"] == data["tables"]
    t = Tracker(dst.db, "github:9").get("devfolio:a")
    assert t.status is Status.REGISTERED and t.team == ["Asha", "Ravi"]
    assert [c.text for c in t.checklist] == ["deck", "video"] and "kickoff call" in t.notes


def test_export_leaves_out_credentials_and_notification_state(db_path):
    s = Store(db_path)
    text = json.dumps(userdata.export_user(s.db, "local"))
    assert FeedTokens(s.db).get_or_create("local") not in text
    assert "rem:x" not in text and "notify" not in text
    assert "github:2" not in text  # nobody else's rows


def test_import_refuses_a_user_with_data_unless_replace(db_path, tmp_path, capsys):
    out = tmp_path / "me.json"
    assert run(db_path, "export", "-o", str(out)) == 0
    assert "Exported local (2 tracked" in capsys.readouterr().out
    assert run(db_path, "import", str(out)) == 2
    assert "already has data" in capsys.readouterr().err
    s = Store(db_path)
    Tracker(s.db).track("devpost:extra")
    s.close()
    assert run(db_path, "import", str(out), "--replace") == 0
    assert "Imported into local: 2 tracked" in capsys.readouterr().out
    s = Store(db_path)
    assert [t.uid for t in Tracker(s.db).all()] == ["devfolio:a", "devpost:b"]
    assert user_rows(s.db, "github:2")["tracked"]  # the other user is untouched


@pytest.mark.parametrize("mutate,error", [
    (lambda d: d.update(format="something"), "not a Logr export"),
    (lambda d: d.update(version=2), "isn't supported"),
    (lambda d: d["tables"].update(users=[]), "unknown table"),
    (lambda d: d["tables"]["tracked"][0].update(is_admin=1), "unknown column"),
    (lambda d: d["tables"]["tracked"][0].update(status="winning"), "unknown status"),
    (lambda d: d["tables"]["tracked_team"].append(dict(d["tables"]["tracked_team"][0])), "conflict"),
])
def test_bad_exports_are_rejected_and_nothing_is_written(db_path, tmp_path, mutate, error):
    s = Store(db_path)
    data = userdata.export_user(s.db, "local")
    mutate(data)
    dst = Store(tmp_path / "other.db")
    with pytest.raises(userdata.BadExport, match=error):
        userdata.import_user(dst.db, data, "local")
    assert all(not rows for rows in user_rows(dst.db, "local").values())


def test_cli_import_of_a_non_json_file(db_path, tmp_path, capsys):
    bad = tmp_path / "x.json"
    bad.write_text("not json")
    assert run(db_path, "import", str(bad)) == 2
    assert "isn't JSON" in capsys.readouterr().err


# --- delete -----------------------------------------------------------------------


def test_every_table_with_user_data_is_covered():
    # A new per-user table must be added to USER_TABLES, or deleting an account
    # would leave its rows behind.
    db = sqlite3.connect(":memory:")
    migrations.migrate(db)
    with_user = {t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                 if "user_id" in {r[1] for r in db.execute(f"PRAGMA table_info({t})")}}
    assert with_user == set(migrations.USER_TABLES)
    assert set(userdata.EXPORT_TABLES) <= with_user


def test_delete_user_removes_every_row_and_nobody_elses(db_path):
    s = Store(db_path)
    s.db.execute("INSERT INTO users (id, provider, login, name, created_at) VALUES ('github:2','github','b','B','t')")
    s.db.commit()
    other_before = user_rows(s.db, "local")
    deleted = userdata.delete_user(s.db, "github:2")
    assert deleted["tracked"] == 2 and deleted["users"] == 1 and deleted["feed_tokens"] == 1
    assert all(not rows for rows in user_rows(s.db, "github:2").values())
    assert user_rows(s.db, "local") == other_before


def _oauth_app(db_path, monkeypatch):
    gh = OAuthProvider(name="github", client_id="id", client_secret="secret",
                       authorize_url="https://github.com/login/oauth/authorize",
                       token_url="https://github.com/login/oauth/access_token",
                       userinfo_url="https://api.github.com/user", scope="read:user")
    cfg = AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh}, admins=frozenset())
    bob = User(id="github:2", provider="github", login="bob", name="Bob")
    monkeypatch.setattr(logr.auth, "_resolve_user",
                        lambda request: bob if request.headers.get("X-Test-User") == "bob" else None)
    return TestClient(create_app(db_path, auth=cfg)), {**H, "X-Test-User": "bob"}


def test_api_export_and_delete_account(db_path, monkeypatch):
    c, bob = _oauth_app(db_path, monkeypatch)
    r = c.get("/api/me/export", headers=bob)
    assert r.status_code == 200 and r.json()["user_id"] == "github:2"
    assert "attachment" in r.headers["content-disposition"]
    assert len(r.json()["tables"]["tracked"]) == 2
    assert c.get("/api/me/export").status_code == 401
    assert c.delete("/api/me", headers={"X-Test-User": "bob"}).status_code == 403  # CSRF header required
    r = c.delete("/api/me", headers=bob)
    assert r.status_code == 204 and "logr_session=" in r.headers["set-cookie"]
    s = Store(db_path)
    assert all(not rows for rows in user_rows(s.db, "github:2").values())
    assert user_rows(s.db, "local")["tracked"]


def test_api_delete_account_refused_in_local_mode(db_path):
    c = TestClient(create_app(db_path, auth=AuthConfig(mode="local")))
    assert c.delete("/api/me", headers=H).status_code == 409
    assert c.get("/api/tracked", headers=H).json()  # still there

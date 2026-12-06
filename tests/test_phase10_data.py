"""Phase 10's tables as a user's data (migration step 8): what the export holds,
what account deletion removes, and what retention prunes and when."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from logr import limits, migrations, retention, userdata
from logr.models import Hackathon, Source
from logr.store import Store

NOW = datetime(2027, 6, 1, 12, tzinfo=UTC)
DRAFT = {"is_hackathon": True, "values": {"title": "Garage Hack", "url": "https://garage.example.org/"},
         "warnings": ["the page was shortened"]}


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def fill10(db, user_id: str, at: datetime = NOW) -> None:
    """One row of each Phase 10 table for ``user_id``."""
    db.execute("INSERT INTO api_tokens (user_id, name, token_hash, prefix, created_at, last_used_at)"
               " VALUES (?, 'laptop', ?, ?, ?, ?)", (user_id, f"HASH-{user_id}", f"PFX-{user_id}", iso(at), iso(at)))
    db.execute("INSERT INTO ingest_drafts (user_id, created_at, source_kind, source_url, input_sha256, draft)"
               " VALUES (?, ?, 'url', 'https://garage.example.org/', ?, ?)",
               (user_id, iso(at), f"SHA-{user_id}", json.dumps(DRAFT)))
    db.execute("INSERT INTO ingest_mailboxes VALUES (?, ?, ?)", (user_id, f"BOX-{user_id}", iso(at)))
    db.execute("INSERT INTO ingest_messages VALUES (?, ?, ?, 1)", (user_id, f"<MSG-{user_id}@mail>", iso(at)))
    db.execute("INSERT INTO llm_usage (user_id, at, purpose, base_url, model, json_mode, input_tokens,"
               " output_tokens, cost_usd, cached, outcome) VALUES (?, ?, 'ingest', 'https://llm.example/v1', 'm',"
               " 'json_schema', 3500, 800, 0.0125, 0, 'ok')", (user_id, iso(at)))
    db.commit()


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "p10.db")
    fill10(s.db, "local")
    fill10(s.db, "github:2")
    yield s
    s.close()


# --- export and import ---------------------------------------------------------------------------


def test_export_has_drafts_and_token_names_but_no_secret_or_bookkeeping(store):
    data = userdata.export_user(store.db, "local")
    assert data["version"] == 2  # additions import ignores: still version 2
    assert data["ingest_drafts"] == [{"created_at": iso(NOW), "source_kind": "url",
                                      "source_url": "https://garage.example.org/", "status": "pending",
                                      "saved_uid": None, "draft": DRAFT}]
    assert data["api_tokens"] == [{"name": "laptop", "created_at": iso(NOW), "last_used_at": iso(NOW),
                                   "expires_at": None, "revoked_at": None}]
    text = json.dumps(data)
    # a token's hash or prefix, the mailbox's address token: credentials, never in a file
    for secret in ("HASH-", "PFX-", "BOX-", "SHA-", "<MSG-"):
        assert secret not in text, secret
    assert "github:2" not in text
    assert "llm_usage" not in text and "ingest_messages" not in text  # bookkeeping, like notify_sent


def test_import_of_such_a_file_works_and_brings_no_token_or_draft(store, tmp_path):
    data = json.loads(json.dumps(userdata.export_user(store.db, "local")))
    dst = Store(tmp_path / "other.db")
    counts = userdata.import_user(dst.db, data, "github:9")
    assert counts["tracked"] == 0 and counts["hackathons"] == 0
    for t in ("api_tokens", "ingest_drafts", "ingest_mailboxes", "ingest_messages", "llm_usage"):
        assert dst.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t
    # version 1 still imports
    v1 = {"format": "logr-export", "version": 1, "tables": {"tracked": [
        {"uid": "devpost:a", "status": "interested", "added_at": "t", "updated_at": "2026-01-01T00:00:00Z",
         "repo_url": None, "notes": "[2026-01-01 10:00 UTC] hi"}]}}
    assert userdata.import_user(dst.db, v1, "github:10")["tracked_notes"] == 1


# --- account deletion ----------------------------------------------------------------------------


def test_deleting_an_account_removes_its_phase10_rows_and_forgets_whose_usage_it_was(store):
    cost = store.db.execute("SELECT SUM(cost_usd), COUNT(*) FROM llm_usage").fetchone()
    deleted = userdata.delete_user(store.db, "github:2")
    for t in ("api_tokens", "ingest_drafts", "ingest_mailboxes", "ingest_messages", "llm_usage"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id = 'github:2'").fetchone()[0] == 0, t
        assert store.db.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id = 'local'").fetchone()[0] == 1, t
    assert deleted["api_tokens"] == deleted["ingest_drafts"] == deleted["llm_usage"] == 1
    # the month's spending still counts: the row stays, without the account
    assert tuple(store.db.execute("SELECT SUM(cost_usd), COUNT(*) FROM llm_usage").fetchone()) == tuple(cost)
    assert store.db.execute("SELECT COUNT(*) FROM llm_usage WHERE user_id IS NULL").fetchone()[0] == 1
    assert set(migrations.USER_FORGOTTEN) <= set(migrations.USER_TABLES)


# --- retention -----------------------------------------------------------------------------------


def ages(db, table: str, col: str = "created_at") -> list[str]:
    return sorted(r[0] for r in db.execute(f"SELECT {col} FROM {table}"))


def test_retention_ages_suit_what_each_record_is_for():
    assert limits.LLM_USAGE_DAYS > 62  # this month's and last month's spending, for the budget and the admin
    assert 1 < limits.LLM_USAGE_USER_DAYS < limits.LLM_USAGE_DAYS  # the daily cap needs a day
    assert limits.INGEST_MESSAGE_DAYS >= 7  # an email left in the mailbox isn't processed twice
    assert limits.LLM_CACHE_DAYS >= 7  # a weekly round check of an unchanged page costs nothing


def test_old_drafts_go_whatever_their_status(tmp_path):
    s = Store(tmp_path / "r.db")
    days = limits.INGEST_DRAFT_DAYS
    for i, (age, status) in enumerate([(days + 1, "pending"), (days + 1, "saved"), (days + 1, "discarded"),
                                       (days - 1, "pending"), (days - 1, "saved")]):
        s.db.execute("INSERT INTO ingest_drafts (user_id, created_at, source_kind, input_sha256, draft, status)"
                     " VALUES ('u', ?, 'text', ?, '{}', ?)", (iso(NOW - timedelta(days=age)), str(i), status))
    s.db.commit()
    assert retention.prune(s.db, NOW).drafts == 3
    assert [r[0] for r in s.db.execute("SELECT status FROM ingest_drafts ORDER BY id")] == ["pending", "saved"]


def test_usage_records_forget_whose_they_were_then_go(tmp_path):
    s = Store(tmp_path / "r.db")
    for age in (1, limits.LLM_USAGE_USER_DAYS + 1, limits.LLM_USAGE_DAYS + 1):
        s.db.execute("INSERT INTO llm_usage (user_id, at, purpose, base_url, model, cost_usd, outcome)"
                     " VALUES ('u', ?, 'ingest', 'b', 'm', 0.01, 'ok')", (iso(NOW - timedelta(days=age)),))
    s.db.commit()
    got = retention.prune(s.db, NOW)
    assert (got.llm_usage, got.llm_usage_forgotten) == (1, 1)
    assert [r[0] for r in s.db.execute("SELECT user_id FROM llm_usage ORDER BY at DESC")] == ["u", None]
    assert retention.prune(s.db, NOW).llm_usage_forgotten == 0  # once


def test_cache_entries_and_processed_message_ids_go_after_their_ages(tmp_path):
    s = Store(tmp_path / "r.db")
    for age in (limits.LLM_CACHE_DAYS - 1, limits.LLM_CACHE_DAYS + 1):
        s.db.execute("INSERT INTO llm_cache VALUES (?, '{}', ?)", (f"k{age}", iso(NOW - timedelta(days=age))))
    for age in (limits.INGEST_MESSAGE_DAYS - 1, limits.INGEST_MESSAGE_DAYS + 1):
        s.db.execute("INSERT INTO ingest_messages VALUES ('u', ?, ?, NULL)",
                     (f"<{age}@m>", iso(NOW - timedelta(days=age))))
    s.db.commit()
    got = retention.prune(s.db, NOW)
    assert (got.llm_cache, got.ingest_messages) == (1, 1)
    assert [r[0] for r in s.db.execute("SELECT key FROM llm_cache")] == [f"k{limits.LLM_CACHE_DAYS - 1}"]
    assert [r[0] for r in s.db.execute("SELECT message_id FROM ingest_messages")] == [
        f"<{limits.INGEST_MESSAGE_DAYS - 1}@m>"]


def test_revoked_and_expired_tokens_go_a_while_after(tmp_path):
    s = Store(tmp_path / "r.db")
    gone = iso(NOW - timedelta(days=limits.API_TOKEN_GONE_DAYS + 1))
    recent = iso(NOW - timedelta(days=limits.API_TOKEN_GONE_DAYS - 1))
    rows = [("active", None, None), ("expires later", iso(NOW + timedelta(days=5)), None),
            ("revoked long ago", None, gone), ("revoked lately", None, recent),
            ("expired long ago", gone, None), ("expired lately", recent, None)]
    for i, (name, expires, revoked) in enumerate(rows):
        s.db.execute("INSERT INTO api_tokens (user_id, name, token_hash, prefix, created_at, expires_at, revoked_at)"
                     " VALUES ('u', ?, ?, 'p', ?, ?, ?)", (name, f"h{i}", iso(NOW - timedelta(days=400)), expires,
                                                           revoked))
    s.db.commit()
    assert retention.prune(s.db, NOW).api_tokens == 2
    assert [r[0] for r in s.db.execute("SELECT name FROM api_tokens ORDER BY id")] == [
        "active", "expires later", "revoked lately", "expired lately"]


def test_round_checks_of_listings_that_no_longer_exist_go(tmp_path):
    s = Store(tmp_path / "r.db")
    s.upsert_many([Hackathon(source=Source.HACK2SKILL, source_id="a", title="A", url="https://a.example")])
    s.db.execute("INSERT INTO round_checks (uid, next_check_at) VALUES ('hack2skill:a', 't'), ('hack2skill:b', 't')")
    s.db.commit()
    assert retention.prune(s.db, NOW).round_checks == 1
    assert [r[0] for r in s.db.execute("SELECT uid FROM round_checks")] == ["hack2skill:a"]


def test_dry_run_counts_phase10_rows_and_changes_nothing(tmp_path):
    s = Store(tmp_path / "r.db")
    fill10(s.db, "u", at=NOW - timedelta(days=500))
    got = retention.prune(s.db, NOW, dry_run=True)
    assert (got.drafts, got.llm_usage, got.ingest_messages) == (1, 1, 1)
    assert got.total >= 3
    for t in ("ingest_drafts", "llm_usage", "ingest_messages"):
        assert s.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 1, t


def test_timestamps_with_an_offset_are_compared_as_utc(tmp_path):
    # Logr writes ...Z, but +00:00 has been written too (retention._ts)
    s = Store(tmp_path / "r.db")
    s.db.execute("INSERT INTO llm_cache VALUES ('k', '{}', ?)",
                 ((NOW - timedelta(days=limits.LLM_CACHE_DAYS + 1)).isoformat(),))
    s.db.commit()
    assert retention.prune(s.db, NOW).llm_cache == 1


def test_logr_prune_reports_phase10_records(tmp_path, capsys):
    from logr import cli
    db = tmp_path / "c.db"
    s = Store(db)
    fill10(s.db, "local", at=datetime.now(UTC) - timedelta(days=500))
    s.close()
    assert cli.main(["--db", str(db), "prune", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"1 drafts (> {limits.INGEST_DRAFT_DAYS} days)" in out
    assert f"1 extraction usage records (> {limits.LLM_USAGE_DAYS} days;" in out

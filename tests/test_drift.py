"""Drift detection: coverage per sync run, and the admin alert when it collapses."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from logr import notify
from logr.http import Http
from logr.models import Hackathon, Mode, Source
from logr.store import Store
from logr.sync import SyncOptions, coverage, sync

T = datetime(2027, 3, 1, 12, tzinfo=UTC)


def hk(i, **kw):
    return Hackathon(source=Source.DEVPOST, source_id=str(i), title=f"H{i}", url=f"https://{i}.example", **kw)


def test_coverage_counts_each_field():
    items = [hk(1, submission_deadline=T, location="Pune", prize="$1k"), hk(2, mode=Mode.ONLINE),
             hk(3, registration_closes_at=T), hk(4)]
    assert coverage(items) == {"deadline": 0.5, "location": 0.5, "prize": 0.25}
    assert coverage([]) is None


def test_sync_records_coverage_and_not_for_failed_runs(tmp_path):
    entries = [{"event": {"api_id": f"e{i}", "name": f"E{i} Hackathon", "url": f"e{i}", "location_type": "online",
                          "start_at": "2027-04-01T10:00:00Z"}} for i in range(4)]
    ok = Http(httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"entries": entries, "has_more": False}))), min_interval=0)
    s = Store(tmp_path / "d.db")
    sync(s, [Source.LUMA], http=ok, options=SyncOptions(enrich=False))
    rows = s.db.execute("SELECT cov_deadline, cov_location, cov_prize FROM sync_runs").fetchall()
    assert [tuple(r) for r in rows] == [(1.0, 1.0, 0.0)]
    bad = Http(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))), min_interval=0,
               retries=0)
    sync(s, [Source.LUMA], http=bad, options=SyncOptions(enrich=False))
    last = s.db.execute("SELECT error, cov_deadline FROM sync_runs ORDER BY id DESC").fetchone()
    assert last[0] and last[1] is None


def run_at(store, at, cov, source=Source.DEVPOST, error=None):
    rid = store.start_run(source)
    store.finish_run(rid, fetched=0 if error else 40, result=None, error=error, coverage=None if error else cov)
    store.db.execute("UPDATE sync_runs SET started_at=?, finished_at=? WHERE id=?",
                     (at.isoformat(), (at + timedelta(minutes=2)).isoformat(), rid))
    store.db.commit()
    return rid


GOOD = {"deadline": 0.9, "location": 0.8, "prize": 0.1}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "d.db")
    yield s
    s.close()


def drift(store, now):
    return [m for m in notify.health_messages(store, now) if m.key.startswith("health:drift:")]


def test_deadlines_vanishing_raise_one_alert(store):
    for d in (4, 3, 2, 1):
        run_at(store, T - timedelta(days=d), GOOD)
    rid = run_at(store, T, {"deadline": 0.05, "location": 0.75, "prize": 0.0})
    [msg] = drift(store, T)
    assert msg.key == f"health:drift:devpost:{rid}"
    assert "deadline: 5% of listings (usually 90%)" in msg.text
    assert "location" not in msg.text  # 75% vs 80%: fine
    assert "prize" not in msg.text  # usually 10%: under the floor, too noisy to alert on


def test_no_alert_without_enough_history_or_for_old_runs(store):
    run_at(store, T - timedelta(days=20), GOOD)  # outside the 7-day window
    run_at(store, T - timedelta(days=10), GOOD)
    run_at(store, T - timedelta(days=1), GOOD)
    run_at(store, T, {"deadline": 0.0, "location": 0.0, "prize": 0.0})
    assert drift(store, T) == []


def test_a_field_that_is_always_low_is_not_a_drop(store):
    # (a failed run in between records no coverage, so it can't lift the baseline)
    for d in (4, 3, 2):
        run_at(store, T - timedelta(days=d), {"deadline": 0.0, "location": 0.0, "prize": 0.0})
    run_at(store, T - timedelta(days=1), GOOD, error="HTTP 500")
    run_at(store, T, {"deadline": 0.0, "location": 0.0, "prize": 0.0})
    assert drift(store, T) == []


# --- logr check-sources (the weekly live check) -----------------------------------


def _http(handler):
    return Http(httpx.Client(transport=httpx.MockTransport(handler)), min_interval=0, retries=0)


def test_check_sources_parses_one_page_and_reports_failures():
    import json
    from pathlib import Path

    from logr.cli import check_sources

    luma = json.loads((Path(__file__).parent / "fixtures" / "luma.json").read_text())
    [ok] = check_sources([Source.LUMA], http=_http(lambda r: httpx.Response(200, json=luma)))
    assert ok["error"] is None and ok["listings"] > 0 and set(ok["coverage"]) == {"deadline", "location", "prize"}
    [empty] = check_sources([Source.LUMA], http=_http(lambda r: httpx.Response(200, json={"entries": []})))
    assert empty["listings"] == 0 and "no listings parsed" in empty["error"]
    [down] = check_sources([Source.DEVPOST], http=_http(lambda r: httpx.Response(503)))
    assert down["error"].startswith("HTTPStatusError")


def test_check_sources_cli_output_and_exit_code(tmp_path, monkeypatch, capsys):
    from logr import cli

    rows = [{"source": "luma", "listings": 12, "coverage": {"deadline": 1.0, "location": 0.5, "prize": 0.0},
             "error": None},
            {"source": "devpost", "listings": 0, "coverage": None, "error": "HTTPStatusError: 503 | busy"}]
    monkeypatch.setattr(cli, "check_sources", lambda sources, http=None: rows)
    assert cli.main(["--db", str(tmp_path / "x.db"), "check-sources", "--format", "markdown"]) == 1
    out = capsys.readouterr().out
    assert "| luma | 12 | 100% | 50% | 0% | ✅ |" in out
    assert "| devpost | 0 | — | — | — | ❌ HTTPStatusError: 503 / busy |" in out
    monkeypatch.setattr(cli, "check_sources", lambda sources, http=None: rows[:1])
    assert cli.main(["--db", str(tmp_path / "x.db"), "check-sources", "-s", "luma"]) == 0
    assert "✓ luma" in capsys.readouterr().out

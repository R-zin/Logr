"""scripts/restore_drill.sh: restore a copy, then prove it's usable (integrity,
row counts, fresh data, the app's own health check), exiting non-zero on any
failure. Litestream isn't needed here: a fake ``litestream`` on PATH stands in
for the restore step, and ``--from FILE`` checks an existing copy."""

import os
import runpy
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from logr.models import Source  # noqa: E402
from logr.store import Store  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "restore_drill.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def make_db(path: Path, synced_hours_ago: float | None = 2) -> Path:
    runpy.run_path(str(ROOT / "scripts" / "seed_demo.py"))["main"](str(path))
    if synced_hours_ago is not None:
        s = Store(path)
        run = s.start_run(Source.DEVPOST)
        s.finish_run(run, fetched=3, result=None, error=None)
        at = (datetime.now(UTC) - timedelta(hours=synced_hours_ago)).isoformat()
        s.db.execute("UPDATE sync_runs SET started_at=?, finished_at=? WHERE id=?", (at, at, run))
        s.db.commit()
        s.close()
    return path


def drill(tmp_path, *args: str, path_dirs: tuple[Path, ...] = ()) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.pathsep.join([*map(str, path_dirs), os.environ.get("PATH", "")]),
        "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(ROOT / "src"), "LOGR_DRILL_PYTHON": sys.executable,
        "LITESTREAM_CONFIG": "/etc/litestream.yml", "LOGR_DB": "/data/logr.db",
    }
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=120)


def fake_litestream(tmp_path, source: Path | None, exit_code: int = 0) -> Path:
    """A ``litestream`` that records its arguments and "restores" ``source``
    to the path after ``-o``."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "litestream"
    exe.write_text(f"""#!/usr/bin/env bash
printf '%s\\n' "$@" > {tmp_path / 'litestream.args'}
[ {exit_code} -eq 0 ] || {{ echo "cannot find replica" >&2; exit {exit_code}; }}
while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done
cp {source} "$out"
""")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return bindir


def test_restores_the_latest_replica_and_passes(tmp_path):
    bindir = fake_litestream(tmp_path, make_db(tmp_path / "replica.db"))
    r = drill(tmp_path, path_dirs=(bindir,))
    assert r.returncode == 0, r.stdout + r.stderr
    args = (tmp_path / "litestream.args").read_text().split("\n")
    assert args[:3] == ["restore", "-config", "/etc/litestream.yml"]
    assert args[args.index("-o") + 1].endswith("/logr.db") and args[-2] == "/data/logr.db"
    out = r.stdout
    assert "integrity: ok" in out and "hackathons" in out and "health: ok" in out
    assert out.rstrip().endswith("Restore drill passed.")
    assert not list(tmp_path.glob("logr-drill.*"))  # the restored copy is removed afterwards


def test_fails_when_the_restore_fails(tmp_path):
    bindir = fake_litestream(tmp_path, None, exit_code=1)
    r = drill(tmp_path, path_dirs=(bindir,))
    assert r.returncode != 0 and "litestream restore failed" in r.stdout + r.stderr


def test_fails_on_a_corrupt_copy(tmp_path):
    db = make_db(tmp_path / "c.db")
    conn = sqlite3.connect(db)
    root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='hackathons'").fetchone()[0]
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.execute("PRAGMA wal_checkpoint")  # test fixture only: put every page in the main file
    conn.close()
    with db.open("r+b") as f:  # scribble over the table's b-tree page
        f.seek((root - 1) * page + 8)
        f.write(b"\xff" * 64)
    r = drill(tmp_path, "--from", str(db))
    assert r.returncode != 0 and "FAIL: can't read the copy" in r.stdout


def test_integrity_check_catches_damage_that_reads_miss(tmp_path):
    # A damaged index: every row still reads, so only integrity_check notices.
    db = make_db(tmp_path / "i.db")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=DELETE")  # test fixture only: every page in the main file
    root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='sqlite_autoindex_hackathons_1'").fetchone()[0]
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    with db.open("r+b") as f:  # flip a bit in the index keys at the end of its page
        f.seek(root * page - 40)
        chunk = f.read(30)
        f.seek(root * page - 40)
        f.write(bytes(b ^ 0x01 if 0x30 <= b <= 0x7A else b for b in chunk))
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM hackathons").fetchone()[0] > 0
    conn.close()
    r = drill(tmp_path, "--from", str(db))
    assert r.returncode != 0 and "FAIL: integrity check failed" in r.stdout
    assert "missing from index" in r.stdout


def test_fails_when_the_data_is_stale(tmp_path):
    # a replica that stopped updating weeks ago still passes an integrity check
    r = drill(tmp_path, "--from", str(make_db(tmp_path / "old.db", synced_hours_ago=24 * 10)))
    assert r.returncode != 0 and "FAIL: newest successful sync is 240 hours old" in r.stdout
    ok = drill(tmp_path, "--from", str(tmp_path / "old.db"), "--max-age", "300")
    assert ok.returncode == 0, ok.stdout + ok.stderr


def test_fails_on_an_empty_database_unless_allowed(tmp_path):
    Store(tmp_path / "empty.db").close()
    r = drill(tmp_path, "--from", str(tmp_path / "empty.db"))
    assert r.returncode != 0 and "FAIL: no hackathons" in r.stdout
    assert drill(tmp_path, "--from", str(tmp_path / "empty.db"), "--allow-empty").returncode == 0


def test_fails_when_the_copy_is_newer_than_this_logr(tmp_path):
    db = make_db(tmp_path / "new.db")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 999")
    conn.commit()
    conn.close()
    r = drill(tmp_path, "--from", str(db))
    assert r.returncode != 0 and "schema version 999" in r.stdout


def test_fails_when_logr_cannot_use_the_copy(tmp_path):
    # Intact, recent and full of rows, but missing a table Logr needs: only
    # asking Logr itself (/api/health) shows the copy can't be served.
    db = make_db(tmp_path / "broken.db")
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE scheduler_state")
    conn.commit()
    conn.close()
    r = drill(tmp_path, "--from", str(db))
    assert "integrity: ok" in r.stdout
    assert r.returncode != 0 and "FAIL: /api/health answered 503" in r.stdout


def test_compares_with_the_live_database(tmp_path):
    live = make_db(tmp_path / "live.db")
    Store(tmp_path / "blank.db").close()
    r = drill(tmp_path, "--from", str(tmp_path / "blank.db"), "--allow-empty", "--compare", str(live))
    assert r.returncode != 0 and "FAIL: hackathons is empty in the copy" in r.stdout
    assert drill(tmp_path, "--from", str(live), "--compare", str(live)).returncode == 0


def test_rejects_unknown_options(tmp_path):
    r = drill(tmp_path, "--frm", "x")
    assert r.returncode == 2 and "usage" in r.stderr.lower()

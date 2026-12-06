"""The container deployment (Dockerfile, compose.yaml, deploy/): checked without
Docker, which CI runs separately. Also what Litestream needs from Logr's SQLite
use, and that the sync/notify leases hold between separate processes (the web
and scheduler containers)."""

import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from logr import locks
from logr.store import Store

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
DB_PATH = "/data/logr.db"


def load_yaml(text: str):
    """YAML via PyYAML (in the dev extra); only the tests that read YAML need it."""
    return pytest.importorskip("yaml").safe_load(text)


def example_env() -> dict[str, str]:
    env = {}
    for line in (ROOT / "deploy" / ".env.example").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


def interpolate(text: str, env: dict[str, str]) -> str:
    """Compose's ``${VAR}``, ``${VAR:-default}`` and ``${VAR:?error}``."""
    def sub(m: re.Match) -> str:
        name, op, arg = m.group(1), m.group(2), m.group(3) or ""
        value = env.get(name, "")
        if op == ":-":
            return value or arg
        if op == ":?" and not value:
            raise AssertionError(f"{name} is required: {arg}")
        return value
    return re.sub(r"\$\{([A-Z0-9_]+)(?:(:-|:\?)([^}]*))?\}", sub, text)


def compose(env: dict[str, str] | None = None) -> dict:
    env = {**example_env(), "LOGR_DOMAIN": "logr.example.org", **(env or {})}
    return load_yaml(interpolate((ROOT / "compose.yaml").read_text(), env))


def env_names_in_code() -> set[str]:
    names = set()
    for path in (SRC / "logr").rglob("*.py"):
        names |= set(re.findall(r"[\"'](LOGR_[A-Z0-9_]*[A-Z0-9])[\"']", path.read_text()))
    # built with f"LOGR_{name.upper()}_CLIENT_ID" / _SECRET in auth.py
    return names | {f"LOGR_{p}_CLIENT_{k}" for p in ("GITHUB", "GOOGLE") for k in ("ID", "SECRET")}


# --- compose.yaml ------------------------------------------------------------------


def test_web_is_reachable_only_through_caddy():
    c = compose()
    web, caddy = c["services"]["web"], c["services"]["caddy"]
    assert "ports" not in web and "network_mode" not in web
    cmd = web["command"]
    assert cmd[:2] == ["logr", "serve"] and cmd[cmd.index("--host") + 1] == "0.0.0.0"
    assert "--schedule" not in cmd and "--allow-remote" not in cmd
    assert {"80:80", "443:443"} <= set(caddy["ports"])
    caddy_ip = caddy["networks"]["logr"]["ipv4_address"]
    # X-Forwarded-For is believed from Caddy and nothing else
    assert web["environment"]["LOGR_TRUSTED_PROXIES"] == caddy_ip
    assert web["environment"]["LOGR_BASE_URL"] == "https://logr.example.org"
    assert web["environment"]["LOGR_AUTH"] == "oauth"


def test_scheduler_runs_the_daemon_and_nothing_else_serves():
    s = compose()["services"]
    assert s["scheduler"]["command"][:2] == ["logr", "daemon"] and "ports" not in s["scheduler"]
    assert [name for name, svc in s.items() if "ports" in svc] == ["caddy"]


def test_one_volume_holds_the_database():
    c = compose()
    s = c["services"]
    for name in ("web", "scheduler", "litestream", "restore"):
        assert "data:/data" in s[name]["volumes"], name
        assert s[name]["environment"]["LOGR_DB"] == DB_PATH, name
    assert "data" in c["volumes"]
    dbs = load_yaml((ROOT / "deploy" / "litestream.yml").read_text())["dbs"]
    assert [d["path"] for d in dbs] == [DB_PATH]
    assert dbs[0]["replica"]["type"] == "s3"


def test_litestream_replicates_and_restores_before_logr_starts():
    s = compose()["services"]
    assert s["litestream"]["command"][:2] == ["litestream", "replicate"]
    restore = s["restore"]["command"]
    assert restore[:2] == ["litestream", "restore"] and restore[-1] == DB_PATH
    assert {"-if-db-not-exists", "-if-replica-exists"} <= set(restore)
    for name in ("web", "scheduler"):
        assert s[name]["depends_on"]["restore"]["condition"] == "service_completed_successfully"
    # only the replication services see the bucket credentials (and no service
    # takes a whole env file, which would hand every secret to every container)
    assert [name for name, svc in s.items() if "env_file" in svc] == []
    for name, svc in s.items():
        has_keys = "LITESTREAM_SECRET_ACCESS_KEY" in (svc.get("environment") or {})
        assert has_keys == (name in ("litestream", "restore")), name


def test_every_setting_the_code_reads_reaches_the_containers():
    names = env_names_in_code()
    s = compose()["services"]
    fixed = {"LOGR_DB", "LOGR_TRUSTED_PROXIES", "LOGR_BASE_URL"}  # set by compose.yaml itself
    for svc in ("web", "scheduler"):
        missing = names - set(s[svc]["environment"])
        assert not missing, f"{svc} doesn't get {sorted(missing)}"
    undocumented = names - fixed - set(example_env())
    assert not undocumented, f"add {sorted(undocumented)} to deploy/.env.example"


def test_example_env_has_no_secrets_and_nothing_unused():
    env = example_env()
    for key, value in env.items():
        if re.search(r"SECRET|PASSWORD|TOKEN|DSN|ACCESS_KEY", key):
            assert value == "", f"{key} must be empty in the example"
    used = (ROOT / "compose.yaml").read_text() + (ROOT / "deploy" / "Caddyfile").read_text()
    assert [k for k in env if k not in used] == []


def test_caddy_proxies_the_domain_to_web():
    text = (ROOT / "deploy" / "Caddyfile").read_text()
    assert "{$LOGR_DOMAIN}" in text
    assert re.search(r"reverse_proxy\s+web:8000", text)


# --- Dockerfile ----------------------------------------------------------------------


def dockerfile() -> str:
    return (ROOT / "Dockerfile").read_text()


def healthcheck_cmd() -> list[str]:
    m = re.search(r"^HEALTHCHECK\b.*?\bCMD\s+(\[.*\])\s*$", dockerfile().replace("\\\n", " "), re.M)
    assert m, "no HEALTHCHECK ... CMD [...] in the Dockerfile"
    return json.loads(m.group(1))


def test_image_builds_the_dashboard_and_runs_as_non_root():
    text = dockerfile()
    stages = re.findall(r"^FROM\s+(\S+)", text, re.M)
    assert any(s.startswith("node:") for s in stages) and stages[-1].startswith("python:")
    assert all(":" in s and not s.endswith(":latest") for s in stages)  # pinned
    assert "npm ci" in text and "npm run build" in text
    assert re.search(r"pip install .*\.\[\$\{LOGR_EXTRAS\}\]", text) and re.search(r"ARG LOGR_EXTRAS=web\b", text)
    users = re.findall(r"^USER\s+(\S+)", text, re.M)
    assert users and users[-1] not in ("root", "0", "0:0")
    assert re.search(r"^ENV\s.*LOGR_DB=/data/logr\.db", text, re.M)
    assert healthcheck_cmd()[0] == "python"


def test_build_context_leaves_out_secrets_and_databases():
    ignored = (ROOT / ".dockerignore").read_text().split()
    for pattern in (".git", "deploy", ".env", "**/*.db", "**/node_modules", ".venv"):
        assert pattern in ignored, pattern


def _serve(tmp_path) -> tuple[subprocess.Popen, int]:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONPATH": str(SRC),
           "PYTHONUNBUFFERED": "1", "LOGR_AUTH": "local"}
    err = tmp_path / "err.log"
    proc = subprocess.Popen([sys.executable, "-m", "logr.cli", "--db", str(tmp_path / "h.db"), "serve",
                             "--port", "0", "--static", str(tmp_path / "none")],
                            env=env, stdout=subprocess.DEVNULL, stderr=err.open("w"), cwd=tmp_path)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        m = re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)", err.read_text())
        if m:
            return proc, int(m.group(1))
        time.sleep(0.05)
    proc.kill()
    raise AssertionError(err.read_text())


def test_healthcheck_command_passes_on_a_live_server_and_fails_without_one(tmp_path):
    cmd = healthcheck_cmd()
    assert "/api/health" in cmd[-1] and "127.0.0.1:8000" in cmd[-1]
    proc, port = _serve(tmp_path)
    try:
        live = [sys.executable, *cmd[1:-1], cmd[-1].replace(":8000", f":{port}")]
        assert subprocess.run(live, timeout=30).returncode == 0
    finally:
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=30)
    dead = subprocess.run([sys.executable, *cmd[1:-1], cmd[-1].replace(":8000", f":{port}")],
                          capture_output=True, timeout=30)
    assert dead.returncode != 0


# --- empty variables -----------------------------------------------------------------


def test_compose_passes_unset_settings_as_empty_strings_and_they_mean_unset():
    pytest.importorskip("fastapi")
    from logr import error_reporting, llmconfig, logging_config
    from logr.api.app import trusted_proxies
    from logr.auth import AuthConfig
    from logr.notify import NotifierConfig
    from logr.scheduler import resolve_admins

    empty = {name: "" for name in env_names_in_code()}
    assert AuthConfig.from_env(empty) == AuthConfig.from_env({})
    assert NotifierConfig.from_env(empty) == NotifierConfig.from_env({})
    assert trusted_proxies(empty) == trusted_proxies({}) == "127.0.0.1,::1"
    assert resolve_admins(empty) == resolve_admins({}) == ["local"]
    assert logging_config.log_format(empty) == "text"
    assert logging_config.log_level(empty) == logging_config.log_level({})
    assert error_reporting.init("web", env=empty) is False
    assert llmconfig.load(empty) is None  # extraction stays off


# --- SQLite and Litestream -----------------------------------------------------------


def busy_ms(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA busy_timeout").fetchone()[0]


def test_every_connection_waits_out_litestream_checkpoints(tmp_path):
    # Litestream checkpoints the WAL itself, briefly locking writers out; a
    # connection without a busy timeout fails with "database is locked" instead
    # of waiting. Litestream's docs ask for at least 5 seconds.
    pytest.importorskip("fastapi")
    from logr import auth
    from logr.scheduler import SchedulerState

    db = tmp_path / "w.db"
    store = Store(db)
    assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert busy_ms(store.db) >= 5000
    store.close()
    with auth._connect(str(db)) as conn:
        assert busy_ms(conn) >= 5000
    conn = SchedulerState(db)._connect()
    assert busy_ms(conn) >= 5000
    conn.close()


def test_nothing_fights_litestream_for_the_wal():
    # Litestream must be the only one that checkpoints with TRUNCATE/RESTART,
    # the journal must stay WAL, and an in-place VACUUM rewrites the whole file.
    for path in (SRC / "logr").rglob("*.py"):
        text = path.read_text()
        assert not re.search(r"wal_checkpoint", text, re.I), path
        assert all(m.upper() == "WAL" for m in re.findall(r"journal_mode\s*=\s*(\w+)", text, re.I)), path
        assert not re.search(r"\bVACUUM\b(?!\s+INTO)", text), path


_RACER = """
import pathlib, sqlite3, sys, time
from datetime import timedelta
from logr import locks
db, go, me = sys.argv[1], pathlib.Path(sys.argv[2]), sys.argv[3]
(go.parent / f"ready-{me}").touch()
while not go.exists():
    time.sleep(0.002)
lease = locks.acquire(sqlite3.connect(db, timeout=30), locks.SYNC, me, timedelta(hours=2))
print("won" if lease else "busy")
"""


def test_sync_lease_holds_between_processes(tmp_path):
    # web ("Sync now") and scheduler run in separate containers on one volume:
    # the lease must hold between OS processes, not only between connections.
    db = tmp_path / "l.db"
    Store(db).close()
    go = tmp_path / "go"
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    procs = [subprocess.Popen([sys.executable, "-c", _RACER, str(db), str(go), f"p{i}"], env=env,
                              stdout=subprocess.PIPE, text=True) for i in range(6)]
    deadline = time.monotonic() + 60
    while len(list(tmp_path.glob("ready-*"))) < len(procs) and time.monotonic() < deadline:
        time.sleep(0.01)
    go.touch()
    results = sorted(p.communicate(timeout=60)[0].strip() for p in procs)
    assert results == ["busy"] * 5 + ["won"]
    holder = locks.holder(sqlite3.connect(db), locks.SYNC)
    assert holder is not None and holder.owner.startswith("p")


def test_one_image_runs_logr_litestream_and_the_drill():
    # Litestream ships inside the Logr image: one pinned version, one non-root
    # user owning /data, and the restore drill can restore and check in one place.
    text = dockerfile()
    assert re.search(r"^ARG LITESTREAM_VERSION=\d+\.\d+\.\d+$", text, re.M)
    assert re.search(r"^FROM litestream/litestream:\$\{LITESTREAM_VERSION\} AS litestream$", text, re.M)
    assert re.search(r"^COPY --from=litestream /usr/local/bin/litestream /usr/local/bin/litestream$", text, re.M)
    assert re.search(r"^COPY .*scripts/restore_drill\.sh .*scripts/restore_check\.py .*/app/scripts/", text, re.M)
    s = compose()["services"]
    assert len({s[n]["image"] for n in ("web", "scheduler", "litestream", "restore")}) == 1

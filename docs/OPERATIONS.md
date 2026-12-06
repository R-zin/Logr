# Operating Logr

The runbook for a Logr server run with Docker Compose (`compose.yaml`; setting it
up is in [DEPLOY.md](DEPLOY.md#docker-compose-a-public-server)): what to watch,
the monthly restore drill, restoring for real, upgrades, rollbacks and rotating
secrets.

Commands run on the server, in the checkout, with the settings file named once:

```sh
cd /opt/logr                          # wherever the checkout is
export COMPOSE_ENV_FILES=deploy/.env  # Compose 2.24+; otherwise add --env-file deploy/.env to each command
```

## What to watch

| Signal | Where | Act when |
|---|---|---|
| Uptime | an external monitor on `https://<domain>/api/health` ([DEPLOY.md](DEPLOY.md#uptime-checks)) | not 200: now. `"degraded"`: within hours; "reminders last went out ..." is urgent, reminders are what Logr is for |
| Errors | `docker compose logs --since 1h web scheduler`, or Sentry if `LOGR_SENTRY_DSN` is set | any `"level": "ERROR"` line |
| Backups | `docker compose logs --since 1h litestream` | errors there mean the copy in the bucket is going stale |
| Sources | the Admin page (last sync per source) and the admins' health alerts | a source failing for a day, or a drift alert |
| Disk | `df -h`, `docker system df -v` | under 20% free. Docker keeps 5 × 10 MB of logs per container |
| Certificates | the uptime monitor's TLS expiry warning | under 14 days left: Caddy renews at about 30, so renewal is failing (check `docker compose logs caddy`) |

Logs are one JSON object per line (`LOGR_LOG_FORMAT=json`, the default in
`compose.yaml`), so `jq` can filter them:

```sh
docker compose logs --no-log-prefix web scheduler | jq -c 'select(.level == "ERROR" or .level == "WARNING")'
docker compose logs --no-log-prefix web | jq -c 'select(.logger == "uvicorn.access" and .status >= 500)'
docker compose logs --no-log-prefix web | jq -c 'select(.duration_ms > 500) | {path, status, duration_ms}'
```

Access lines carry `method`, `path`, `status` and `duration_ms` (time until the
response headers). Calendar-feed tokens, OAuth codes and invite codes in URLs
are logged as `[redacted]`. Caddy writes no access log of its own on purpose; if
you add `log` to `deploy/Caddyfile`, first strip `token`, `code` and `invite`
from the query with Caddy's `filter` log encoder.

## Monthly restore drill

A backup nobody has restored isn't a backup. Once a month (and once before
launch: it's on the launch checklist), restore the latest copy from the bucket
and prove it's usable:

```sh
scripts/restore_drill.sh --from compose
```

It runs inside a throwaway container of the `litestream` service (the same image,
the same bucket settings and the live database's volume, which it only reads) and:

1. restores the latest replica into a temporary folder (`litestream restore -o`);
2. runs `PRAGMA integrity_check`, which must say `ok`;
3. checks the schema version isn't newer than this Logr understands;
4. counts rows in the main tables (listings, syncs, users, sessions, tracked
   hackathons, saved searches, preferences, sent reminders) next to the live
   database's counts; a table that's empty in the copy but not in the live
   database fails;
5. checks the newest successful sync in the copy is at most 30 hours old
   (`--max-age HOURS`): a replica that silently stopped updating still passes an
   integrity check;
6. opens the copy with Logr itself (migrating it if needed) and asks
   `/api/health`, which must answer 200 with the database readable;
7. deletes the copy (`--keep` keeps it and prints where).

It prints what it found and ends with `Restore drill passed.` (exit 0) or the
reasons it failed (exit 1). Record the date, the result and how long the restore
took.

To run it monthly from cron, with mail on failure:

```cron
# m h dom mon dow
0 9 1 * *  cd /opt/logr && COMPOSE_ENV_FILES=deploy/.env scripts/restore_drill.sh --from compose > /var/log/logr-drill.log 2>&1 || mail -s "Logr restore drill FAILED" you@example.org < /var/log/logr-drill.log
```

If it fails, the live database is untouched. Look at `docker compose logs
litestream` (credentials, bucket name, network), then run the drill again with
`--keep` and inspect the copy. The same checks work on any copy:
`scripts/restore_drill.sh --from FILE` checks a `logr backup` file, and without
`--from` the script restores with a `litestream` binary on the machine
(`LITESTREAM_CONFIG`, `LOGR_DB`).

## Restoring for real

**The machine or the volume is gone.** On a new machine, check out Logr, put the
same `deploy/.env` in place and `docker compose up -d --build`. The `restore`
service finds no database on the empty volume and restores the latest copy before
`web` and `scheduler` start.

**Go back to a moment before something went wrong** (bad data written at 14:05 UTC):

```sh
docker compose stop web scheduler litestream
# restore 14:00 into a new file next to the database
docker compose run --rm --no-deps -T litestream litestream restore -config /etc/litestream.yml \
  -timestamp 2026-12-03T14:00:00Z -o /data/restored.db /data/logr.db
# check it (an old copy is expected to be stale, hence --max-age)
docker compose run --rm --no-deps -T --entrypoint /app/scripts/restore_drill.sh litestream \
  --from /data/restored.db --max-age 100000
# swap it in; the old WAL must go too, or SQLite replays it onto the restored file
docker compose run --rm --no-deps -T --entrypoint sh litestream -c '
  cd /data && mkdir -p bad && mv logr.db logr.db-wal logr.db-shm bad/ 2>/dev/null;
  mv restored.db logr.db && rm -rf .logr.db-litestream'
docker compose up -d
```

Removing `.logr.db-litestream` (Litestream's bookkeeping) makes it start a fresh
copy of the restored file. Everything written after the restore point is lost,
and reminders sent after it may be sent again, since their record is gone too.

## Upgrading

1. Read what changed: new settings (compare `deploy/.env.example` with your
   `deploy/.env`) and schema changes (`src/logr/migrations.py`).
2. Keep the running image for a rollback: `docker tag logr:local logr:previous`.
3. Take a plain backup: `docker compose exec web logr backup` (writes
   `/data/backups/logr-<time>.db` after an integrity check). Litestream has a
   copy too, but a file is the quickest way back across a schema change.
4. `git pull && docker compose build && docker compose up -d`. Compose recreates
   `web`, `scheduler` and `litestream`; the database is migrated on first open
   (one process migrates, the other waits). The site is down for a few seconds.
5. Check: `docker compose ps`, `curl -s https://<domain>/api/health | jq`, the
   logs, and the dashboard.

## Rolling back

**No schema change since the previous version:**

```sh
LOGR_IMAGE=logr:previous docker compose up -d --no-build
```

(Unset `LOGR_IMAGE` and rebuild to go forward again.)

**Across a schema change:** an older Logr refuses a database a newer one has
migrated (`/api/health` answers 503). Stop `web`, `scheduler` and `litestream`;
swap in the backup from step 3 of the upgrade the same way as a point-in-time
restore above (move the WAL and `-shm` files away, delete `.logr.db-litestream`);
then start the previous image as above. Changes made since the upgrade are lost.

## Rotating secrets

Change the value in `deploy/.env`, then `docker compose up -d`: Compose recreates
the services whose settings changed. Then check `/api/health` and the logs.

| Secret | How | Effect on users |
|---|---|---|
| `LOGR_SESSION_SECRET` | any new 32+ character value (`openssl rand -base64 48`) | it only signs the short-lived sign-in cookie: a sign-in in progress has to start again. Sessions are kept |
| GitHub / Google client secret | create a second secret in the provider's console, deploy it, then delete the old one | none |
| `LOGR_SMTP_PASSWORD` | new SMTP credentials at the provider, deploy, Settings "Send test", revoke the old ones | none |
| `LOGR_TELEGRAM_BOT_TOKEN` | `/revoke` in @BotFather gives a new token; the old one stops at once | Telegram reminders fail until it's deployed: do it in one go |
| `LITESTREAM_ACCESS_KEY_ID` / `_SECRET_ACCESS_KEY` | new key for the bucket, deploy, check `docker compose logs litestream`, delete the old key | none |
| `LOGR_SENTRY_DSN` | new client key in the Sentry project, deploy, disable the old key | none |

To sign everyone out (for example if session tokens may have leaked), end every
session in the database:

```sh
docker compose exec web python -c "import sqlite3; c = sqlite3.connect('/data/logr.db', timeout=30); print(c.execute('DELETE FROM sessions').rowcount, 'sessions ended'); c.commit()"
```

Calendar-feed URLs and Discord webhooks belong to each user: they rotate them in
Settings (or `logr feed-url --rotate`). If `deploy/.env` itself leaks, rotate
everything in it.

## Updating Litestream and Caddy

Dependabot proposes new Python and Node base images. Litestream and Caddy are
updated by hand:

- **Litestream:** `LITESTREAM_VERSION` at the top of the `Dockerfile`. Read the
  release notes first (0.5 changed the config format from 0.3), rebuild, and run
  the restore drill.
- **Caddy:** the `caddy:` image tag in `compose.yaml`, then
  `docker compose pull caddy && docker compose up -d caddy`.

## SQLite and Litestream: the rules Logr keeps

- The database is in WAL mode (Logr sets it on open; Litestream needs it).
- Every connection waits up to 30 seconds for a lock (Litestream asks for at
  least 5), so Litestream's brief checkpoints never surface as "database is
  locked".
- Logr never checkpoints the WAL itself (beyond SQLite's automatic passive
  checkpoint), never changes the journal mode and never runs an in-place
  `VACUUM`: the WAL is Litestream's to manage. `logr backup` uses `VACUUM INTO`,
  which writes a new file. `tests/test_deploy.py` fails if code breaks these rules.
- `web` and `scheduler` both write to the one file. SQLite locks work between
  containers on one machine; syncs and reminder passes also take a lease in the
  `locks` table, so "Sync now" and the scheduler's sync never overlap (tested
  with separate processes).
- Litestream's tips suggest turning off SQLite's automatic checkpoint under
  heavy write load. Logr writes little (a sync every few hours, plus what users
  do), and with it off the WAL would grow without limit wherever Litestream isn't
  running (the systemd setup), so it stays on.
- Use a Linux host: on Docker Desktop (macOS, Windows) shared volumes can corrupt
  WAL databases, and network filesystems aren't supported.

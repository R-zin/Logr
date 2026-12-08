# Running Logr unattended

Phase 5 adds work that has to happen on a schedule: syncing the sources, sending
deadline reminders (email, Telegram, Discord) and keeping the calendar feed fresh.
The calendar feed is served by the web server on request; the other two need a
long-running process or a scheduler.

| What | Default interval | Notes |
|---|---|---|
| Sync all sources | every 6 hours | the first sync waits 1 minute after start-up |
| Notification pass | every 15 minutes | runs immediately at start-up |
| Hack2skill rounds (Phase 10.3) | every hour | first run 5 minutes after start-up; does nothing until the LLM extractor is set up (`LOGR_LLM_*`). Reads at most 10 event pages a run (`limits.ROUND_CHECKS_PER_RUN`), each tracked Hack2skill event weekly; `logr rounds check [UID]` runs it by hand |

Both jobs remember when they last succeeded (table `scheduler_state` in the
database), so restarting the process does not re-sync if a sync ran recently.
A failure in one run is logged and retried at the next interval; it never stops
the other job.

## Option 1: one process for everything (recommended)

```sh
logr serve --schedule                      # dashboard + API + scheduled jobs
LOGR_AUTH=oauth logr serve --schedule --sync-every 4 --notify-every 10 --host 0.0.0.0 --port 8000
```

`--sync-every` is in hours, `--notify-every` in minutes. Logs go to stderr
(`$LOGR_LOG_LEVEL`, default INFO; `LOGR_LOG_FORMAT=json` for one JSON object per
line); the calendar-feed `token=`, OAuth `code=` and invite codes are blanked in
logged URLs.

Local auth mode has no sign-in, so `serve` refuses a non-loopback `--host` in
that mode unless you pass `--allow-remote` (only on a network that is yours
alone). For anything shared, use `LOGR_AUTH=oauth`.

## Option 2: scheduler without the web server

```sh
logr daemon                                # Ctrl-C or SIGTERM to stop cleanly
logr daemon --sync-every 6 --notify-every 15
```

Use this if you only use the CLI, or run the web server as a separate process.
Syncs and notification passes take a lease in the database (`logr/locks.py`),
so even if two processes run the scheduler, each job runs once at a time.

## Backups, health and old data

- `logr backup [FILE]` makes a consistent copy while Logr runs (`VACUUM INTO`,
  then an integrity check). Run it from cron and keep the copies off the
  machine. To restore: stop Logr, copy the file over the database, start Logr.
  The Docker Compose setup also copies the database continuously with
  Litestream; restoring and the monthly restore drill are in
  [OPERATIONS.md](OPERATIONS.md).
- `GET /api/health` is for uptime monitors and load balancers: 200 with
  `"status": "ok"` or `"degraded"` (and why), 503 if the database can't be read.
- Old data is pruned after every scheduled sync (`logr prune --dry-run` shows
  what would go).
- Upgrades migrate the database on first open. Take a backup first; an older
  Logr refuses a database a newer one has migrated.
- Upgrading from Phase 6 or earlier signs everyone out once: sessions moved
  from signed cookies to the database (schema v3).
- Upgrading to schema v4 (Phase 7.2): reminder emails go only to confirmed
  addresses. Users who had set `notify_email` see "Not confirmed" in Settings
  and get no email reminders until they send themselves a link and open it.
  The single user of local mode (`LOGR_AUTH=local`) is exempt.
- Schema v5 (Phase 7.7) adds `catalog_version`. Its triggers tell the web
  server's listings cache when another process, such as `logr daemon`, changed
  the listings. Nothing to do. Restore a backup only while Logr is stopped (as
  above), so the cache starts empty.

## Performance

One `logr serve` process keeps the merged listings in memory and answers
repeat requests from browsers with `304 Not Modified`. How to load-test a
server, the numbers measured so far, and when to move to Postgres are all in
`docs/PERFORMANCE.md`.

## systemd

`/etc/systemd/system/logr.service`:

```ini
[Unit]
Description=Logr hackathon tracker (web + scheduled syncs and reminders)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=logr
WorkingDirectory=/opt/logr
EnvironmentFile=/etc/logr/logr.env
ExecStart=/opt/logr/.venv/bin/logr serve --schedule --host 127.0.0.1 --port 8000
# or: ExecStart=/opt/logr/.venv/bin/logr daemon
Restart=on-failure
RestartSec=30
# SIGTERM stops the scheduler and the server cleanly
KillSignal=SIGTERM
TimeoutStopSec=40

[Install]
WantedBy=multi-user.target
```

`/etc/logr/logr.env` (mode `0600`, owned by root or `logr`: it holds secrets):

```sh
LOGR_DB=/var/lib/logr/logr.db
LOGR_BASE_URL=https://logr.example.org
LOGR_SMTP_HOST=smtp.example.org
LOGR_SMTP_USER=logr@example.org
LOGR_SMTP_PASSWORD=...
LOGR_TELEGRAM_BOT_TOKEN=...
```

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now logr
journalctl -u logr -f
```

Put a TLS-terminating reverse proxy (Caddy, nginx) in front if the server is
reachable from the internet; calendar apps fetch the feed from their own servers,
so a feed for Google Calendar must be reachable publicly over HTTPS.

Rate limits key on the client's address. Logr takes it from `X-Forwarded-For`
only on connections from `LOGR_TRUSTED_PROXIES` (default: the same machine), so
a proxy on another host or in another container must be listed there, and
clients can't pick an address by sending the header themselves. The proxy must
set the header, overwriting any the client sent (Caddy and nginx's
`proxy_set_header X-Forwarded-For $remote_addr` do). An IPv6 client is keyed by
its /64 network, so one machine can't dodge a limit by changing addresses.

Logr refuses request bodies over 1 MiB (413). A proxy in front should refuse
them too, before passing them on: `deploy/Caddyfile` has
`request_body { max_size 1MiB }`; for nginx, `client_max_body_size 1m;`.

## Docker Compose (a public server)

`compose.yaml` runs Logr on one Linux machine (a small VM is plenty) as five
containers from one image (the `Dockerfile`: the built dashboard, Logr, and
Litestream, running as a non-root user):

| Service | What it runs |
|---|---|
| `web` | `logr serve` on port 8000: dashboard and API. Publishes no port; only Caddy reaches it |
| `scheduler` | `logr daemon`: syncs every 6 hours, reminder passes every 15 minutes |
| `caddy` | HTTPS for `LOGR_DOMAIN`, certificates from Let's Encrypt (ports 80 and 443) |
| `litestream` | copies every change to the database to S3-compatible storage, within about a second |
| `restore` | at start-up only: on an empty volume, restores the latest copy before Logr starts |

The database is one SQLite file on the named volume `data` (`/data/logr.db`),
shared by `web`, `scheduler` and `litestream`. That is safe: SQLite locks work
between containers on one machine, and syncs and reminder passes take a lease in
the database, so "Sync now" and the scheduler's sync never overlap. Use a Linux
host; Docker Desktop's shared volumes can corrupt WAL databases.

1. A Linux machine with Docker Engine and the Compose plugin, ports 80 and 443
   open, and DNS A/AAAA records for your domain pointing at it.
2. A bucket at an S3-compatible provider (AWS S3, Backblaze B2, Cloudflare R2...)
   and an access key that can only use that bucket.
3. A GitHub and/or Google OAuth app (callbacks below), and an email provider
   (see [Email deliverability](#email-deliverability)).
4. Settings: `cp deploy/.env.example deploy/.env && chmod 600 deploy/.env`, then
   fill it in. `openssl rand -base64 48` makes a session secret.
5. Start: `docker compose --env-file deploy/.env up -d --build`.
6. Check: `docker compose --env-file deploy/.env ps` and
   `curl https://<domain>/api/health`. Admins (`LOGR_ADMINS`) can sign in
   without an invite; create invites on the Admin page.
7. Run the restore drill once ([OPERATIONS.md](OPERATIONS.md#monthly-restore-drill)):
   the launch checklist needs a verified restore.

Notes:
- `export COMPOSE_ENV_FILES=deploy/.env` (Compose 2.24+) saves typing
  `--env-file` on every command.
- Logr believes `X-Forwarded-For` only from Caddy's fixed address on the
  internal network (`LOGR_CADDY_IP`, default `172.30.0.10`), and Caddy ignores a
  client's own `X-Forwarded-For`, so rate limits see real addresses. With a CDN in
  front of Caddy, set Caddy's `trusted_proxies` to the CDN's ranges.
- Compose sets `LOGR_AUTH=oauth` and JSON logs by default (`docker compose logs -f
  web scheduler`). The image refuses local mode on `0.0.0.0` unless told
  `--allow-remote`.
- For Sentry, build with `LOGR_EXTRAS=web,sentry` and set `LOGR_SENTRY_DSN`.
- Running it, upgrading, rolling back and rotating secrets:
  [OPERATIONS.md](OPERATIONS.md).

## Uptime checks

Point an external monitor (UptimeRobot, Better Stack, Healthchecks.io, or a cron
job on another machine) at `https://<domain>/api/health` every 1 to 5 minutes.
From outside, it also covers DNS, the certificate and Caddy; Docker's own health
check only sees the `web` container. The response is public and holds no error
texts, URLs or user data.

| Answer | Meaning | Alert |
|---|---|---|
| 200, `"status": "ok"` | the database reads, a source synced in the last 24 hours, reminders went out within the hour | no |
| 200, `"status": "degraded"` | Logr is serving, but `problems` says what's behind (below) | yes, but not at night |
| 503, `"status": "down"` | the database can't be read (or is newer than this Logr) | at once |
| no answer, TLS error | `web` or Caddy is down, or the certificate didn't renew | at once |

`"degraded"` problems:
- `no successful sync yet`: a new instance before its first sync (the first
  runs a minute after the scheduler starts).
- `no successful sync for N hours`: no source synced in 24 hours. The scheduler
  is stopped, or every source is failing (see the Admin page).
- `reminders last went out N hours ago`: the reminder pass hasn't run for over
  an hour. The `scheduler` container is down or stuck: reminders aren't being
  sent, so treat it as urgent.

Degraded still answers 200, so load balancers keep sending traffic. To be told
about it, use a keyword check for `"status":"ok"`. The target is 99.5% a month
(docs/PLAN.md §6).

## Email deliverability

Mail from a personal account (Gmail with an app password, say) hits sending
limits, lands in spam, and puts that account at risk. Use a transactional
provider over SMTP (Postmark, Amazon SES, Mailgun, Resend, Brevo, SendGrid...).
Logr only needs SMTP, so any of them works, and switching is a settings change.

1. **Sender.** Send from a domain you control, e.g.
   `LOGR_SMTP_FROM=Logr <reminders@logr.example.org>`. Verify the domain with the
   provider.
2. **SPF.** One TXT record on the domain that appears as the envelope sender
   (Return-Path), listing the provider: `v=spf1 include:<provider's domain>
   ~all`. Many providers use their own bounce subdomain; set up their "custom
   Return-Path" (a CNAME) so SPF aligns with your domain. Keep a single SPF record
   per name.
3. **DKIM.** Add the CNAME or TXT records the provider gives
   (`<selector>._domainkey.<domain>`) and wait for its dashboard to show them as
   verified. Mail signed with your domain, not the provider's, is what DMARC
   counts.
4. **DMARC.** A TXT record at `_dmarc.<domain>`. Start with
   `v=DMARC1; p=none; rua=mailto:dmarc-reports@<domain>` to collect reports;
   once they show SPF or DKIM passing and aligned for all your mail (a couple of
   weeks), move to `p=quarantine`, then `p=reject`.
5. **Logr's settings.** `LOGR_SMTP_HOST` (e.g. `smtp.postmarkapp.com`,
   `email-smtp.<region>.amazonaws.com`), port 587 with STARTTLS (the default) or
   465 with `LOGR_SMTP_STARTTLS=false`, and the provider's SMTP user name and
   password (for SES, its SMTP credentials, not IAM access keys).
6. **Check.** Send yourself a test from Settings, open the message's headers
   ("Show original" in Gmail) and look for `spf=pass`, `dkim=pass` and
   `dmarc=pass`.
7. **Bounces.** Logr stops email to an address when the server refuses it
   outright (SMTP 5xx). Bounces that come back later go to the provider: turn on
   its suppression list, so it refuses suppressed addresses and Logr sees the
   5xx. Watch its bounce and complaint rates.

## Alternative: cron

If you'd rather not run a long-lived process, call the one-shot commands. Each
`logr notify` is idempotent (it records what it has sent), so running it often
is safe.

```cron
# m   h    dom mon dow  command
17    */6  *   *   *    . /etc/logr/logr.env; /opt/logr/.venv/bin/logr sync    >> /var/log/logr.log 2>&1
*/15  *    *   *   *    . /etc/logr/logr.env; /opt/logr/.venv/bin/logr notify  >> /var/log/logr.log 2>&1
```

(For `. file` to work in cron, write the env file as `export VAR=value` lines.)
`logr notify` exits 1 when a delivery failed, so cron's mail-on-output or your
log monitoring will notice. You still need `logr serve` running somewhere for the
calendar feed URL to work.

## Alternative: GitHub Actions (sketch only; not recommended)

> **Warning:** Logr keeps everything in one SQLite file: tracked hackathons,
> preferences, *and the record of which reminders were already sent*. GitHub
> runners are thrown away after each job, so the database does not persist
> between runs. Without extra work every run starts empty (nothing tracked, so
> nothing to remind about), or, if you restore an old copy, it re-sends
> reminders. You would have to download and upload the database every run
> (e.g. to object storage) and make sure two runs never overlap. Prefer a small
> VM or a home server with `logr serve --schedule`.

```yaml
# .github/workflows/logr.yml: illustration only, see the warning above
on:
  schedule:
    - cron: "*/30 * * * *"
concurrency: logr            # never run two passes at once
jobs:
  notify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.13" }
      - run: pip install .
      # - fetch logr.db from persistent storage here (REQUIRED)
      - run: logr --db logr.db sync && logr --db logr.db notify
        env:
          LOGR_SMTP_HOST: ${{ secrets.LOGR_SMTP_HOST }}
          LOGR_SMTP_USER: ${{ secrets.LOGR_SMTP_USER }}
          LOGR_SMTP_PASSWORD: ${{ secrets.LOGR_SMTP_PASSWORD }}
          LOGR_TELEGRAM_BOT_TOKEN: ${{ secrets.LOGR_TELEGRAM_BOT_TOKEN }}
      # - upload logr.db back to persistent storage here (REQUIRED)
```

## Environment variables

Server-wide settings and secrets come from the environment. Per-user
destinations (which email address, which Telegram chat, which Discord webhook)
are preferences (`logr prefs set ...`, or the dashboard's Settings page).

### General

| Variable | What it does |
|---|---|
| `LOGR_DB` | Path of the SQLite database (default `~/.local/share/logr/logr.db`; `--db` overrides). |
| `LOGR_TZ` | Display timezone for the CLI (IANA name, e.g. `Asia/Kolkata`). Reminder texts use each user's `tz` pref, else UTC. |
| `LOGR_LUMA_NEAR` | `;`-separated Luma places to search when syncing (overrides the `luma_near` pref). |
| `LOGR_BASE_URL` | Public URL of the web server, e.g. `https://logr.example.org`. Used for the calendar feed URL (`logr feed-url`), dashboard links in reminders, confirmation links, and OAuth redirect URLs. Default `http://127.0.0.1:8000`. With `LOGR_AUTH=oauth`, `logr serve` refuses to start unless it is set to an `https://` address (`http://` only for localhost). |
| `LOGR_TRUSTED_PROXIES` | Comma-separated IPs or CIDRs of reverse proxies whose `X-Forwarded-For` is believed (e.g. `10.0.0.0/8`, or `*` only if nothing else can reach the server). Default `127.0.0.1,::1`. |
| `LOGR_API_DOCS` | `on` or `off`: serve the interactive API docs page at `/api/docs`. Default on in local mode, off with `LOGR_AUTH=oauth`, because the page runs Swagger UI's scripts from a CDN on the same origin as signed-in users. `/api/openapi.json` is always served. |
| `LOGR_WORKSPACES` | `on` or `off`: shared workspaces (Phase 9). Default on with `LOGR_AUTH=oauth`, off in local mode, which has one user. When off, workspaces and everything in them are hidden (not deleted), and their members get no reminders for them. `logr serve` and `logr daemon` refuse any other value. |
| `LOGR_WORKSPACES_PER_USER` | How many workspaces one user may be in (Phase 9.2). Default 10. |
| `LOGR_WORKSPACE_MEMBERS` | How many members one workspace may have (Phase 9.2). Default 20. `logr serve` and `logr daemon` refuse anything but a whole number of at least 1 for either. |

### Email (SMTP)

Email is enabled when `LOGR_SMTP_HOST` and a sender (`LOGR_SMTP_FROM` or `LOGR_SMTP_USER`) are set.

| Variable | What it does |
|---|---|
| `LOGR_SMTP_HOST` | SMTP server host name. |
| `LOGR_SMTP_PORT` | Port (default `587`). A non-number is a start-up error. |
| `LOGR_SMTP_USER` | Login user name (also the default sender). |
| `LOGR_SMTP_PASSWORD` | Login password or app password. Secret. |
| `LOGR_SMTP_FROM` | Sender address (default `LOGR_SMTP_USER`). |
| `LOGR_SMTP_STARTTLS` | `true` (default): STARTTLS. `false`: implicit TLS on port 465, plain SMTP on any other port. |
| `LOGR_SMTP_BATCH` | Emails sent over one SMTP connection before it is reopened (default `50`). Each notification pass shares one connection for all its email. Lower it if your provider limits messages per connection. A non-number or a value under 1 is a start-up error. |

With `LOGR_BASE_URL` and `LOGR_SESSION_SECRET` set, every reminder, digest,
moved-deadline and account email carries a one-click unsubscribe link and the
`List-Unsubscribe` headers that Gmail and Yahoo expect from bulk senders. The
link's token is derived from `LOGR_SESSION_SECRET`: changing the secret makes
the links in emails already sent stop working (people can still change their
settings in Logr). The scheduler and the web server must have the same secret.

### Telegram

| Variable | What it does |
|---|---|
| `LOGR_TELEGRAM_BOT_TOKEN` | Token of your bot from [@BotFather](https://t.me/BotFather). Secret. Without it, Telegram destinations are reported as "not configured". |

### Discord

No server setting: each user stores their own webhook URL in the
`notify_discord_webhook` pref.

### ntfy and webhooks (Phase 9.3)

Users store a ntfy topic address (`notify_ntfy`) or any webhook URL
(`notify_webhook`). Logr refuses addresses that lead into the server's own
network (see `logr.netguard`: private, loopback, link-local, metadata, CGNAT
and reserved addresses, checked again on every send).

| Variable | What it does |
|---|---|
| `LOGR_NOTIFY_ALLOW_HTTP` | `on`: ntfy and webhook addresses may use `http://` (a self-hosted ntfy without TLS). Default `off`: https only. Addresses on private or local networks stay refused either way, so a ntfy server on your LAN needs a public https name. |

### Authentication (web server)

| Variable | What it does |
|---|---|
| `LOGR_AUTH` | `local` (default; single user, no login, that user is the admin) or `oauth`. |
| `LOGR_SESSION_SECRET` | Signs the short-lived login-state cookie; required in `oauth` mode, at least 32 characters. Secret. (Sessions themselves are random tokens checked against the database.) |
| `LOGR_SIGNUP` | Who may create an account in `oauth` mode: `invite` (default: needs an invite link from an admin; see `logr invite create` or the Admin page), `allowlist`, `open` or `closed`. Admins and existing users can always sign in. |
| `LOGR_SIGNUP_ALLOW` | For `LOGR_SIGNUP=allowlist`: comma-separated user ids (`github:12345`; find the number at `https://api.github.com/users/<login>`), verified Google emails, or `@domain` for every verified Google address there. |
| `LOGR_GITHUB_CLIENT_ID` / `LOGR_GITHUB_CLIENT_SECRET` | GitHub OAuth app (callback `<LOGR_BASE_URL>/api/auth/github/callback`). |
| `LOGR_GOOGLE_CLIENT_ID` / `LOGR_GOOGLE_CLIENT_SECRET` | Google OAuth client (callback `<LOGR_BASE_URL>/api/auth/google/callback`). |
| `LOGR_ADMINS` | Comma-separated user ids (e.g. `github:12345`) who can trigger syncs and **receive sync-health alerts** (failed or empty sources, no successful sync in 24h). In `local` mode the local user gets them. |

### Operator, legal pages and sources (Phase 7.4-7.5)

The dashboard's Privacy, Terms and Contact pages (`/privacy/`, `/terms/`,
`/contact/`) show who runs the server; they read it from `GET /api/site` at run
time. They are **drafts**: before opening a server to other people, read all
three, fill in the parts marked `[Operator: ...]` (hosting and email providers,
log and backup retention, governing law), and have them checked. A malformed
address in these variables, or an unknown source name, stops `logr serve` at
start-up with a message.

| Variable | What it does |
|---|---|
| `LOGR_OPERATOR_NAME` | The person or organisation running this server and responsible for its data. Shown on the legal pages. |
| `LOGR_CONTACT_EMAIL` | Where people send privacy requests, questions and takedown requests. Must be an email address. |
| `LOGR_GRIEVANCE_NAME` / `LOGR_GRIEVANCE_EMAIL` | The grievance officer India's DPDP Act asks you to publish. Default: `LOGR_OPERATOR_NAME` and `LOGR_CONTACT_EMAIL`. |
| `LOGR_SOURCES` | Comma-separated sources to use: `devpost,devfolio,unstop,hack2skill,luma,hackclub,mlh,hackquest,hackerearth`, or `none`. Default (unset or empty): `devpost,devfolio,unstop,hack2skill,luma`. `hackclub`, `mlh`, `hackquest` and `hackerearth` are off until named here, because their owners haven't agreed yet (MLH's terms allow only non-commercial use: ask first). A misspelled name stops start-up. A source left out is not synced (scheduler, `logr sync`), its listings disappear from every public list, search and calendar at once, and health checks ignore it. Hackathons users already track stay visible to them. Untracked listings of the source are deleted at the next prune (after every scheduled sync, or `logr prune`). See [SOURCES.md](SOURCES.md) for takedown requests. |

### Reading hackathons from text: the LLM extractor (Phase 10)

Off unless set. With it, users can paste a post, give a page's address or
forward an email, and Logr proposes a listing for them to check and save. Any
OpenAI-compatible Chat Completions API works. Setting any of the provider,
base URL, model or key switches it on; then every value is checked when
`logr serve` and `logr daemon` start, and a wrong one stops them with a message
naming the variable (never showing the key). `GET /api/site` says only whether
extraction is available (`extraction: true|false`). What users paste is sent
to the provider you choose: name it on the privacy page (the sentence marked
`[Operator: ...]`), and prefer one that doesn't keep or train on requests.

| Variable | What it does |
|---|---|
| `LOGR_LLM_PROVIDER` | `openrouter`, `nim` (NVIDIA NIM) or `custom` (default when only a base URL is set). OpenRouter is asked to route only to endpoints that honour the JSON schema and don't collect data, and reports each request's cost. |
| `LOGR_LLM_BASE_URL` | The API's address, up to `/v1` (e.g. `https://api.openai.com/v1`). Required with `custom`; defaults to the preset's otherwise (a self-hosted NIM: set it). https, or http only to this machine, a private address or a container name. |
| `LOGR_LLM_API_KEY` | The provider's key. Secret: never logged or shown. Required for OpenRouter and NVIDIA's hosted NIM. |
| `LOGR_LLM_MODEL` | The model id, e.g. `meta-llama/llama-3.3-70b-instruct`. Required. |
| `LOGR_LLM_FALLBACK_MODEL` | Optional: a second model tried when the first fails or answers badly. |
| `LOGR_LLM_JSON_MODE` | How the answer's format is asked for: `auto` (default: tried in order and remembered per model), `json_schema`, `guided_json` (vLLM, NIM), `json_object` or `prompt`. |
| `LOGR_LLM_EXTRA_BODY` | Optional JSON object merged into every request (e.g. `{"reasoning": {"effort": "low"}}`), over the preset's. It can't set the model, messages, tools or output format. |
| `LOGR_LLM_PRICE_IN_PER_M` / `LOGR_LLM_PRICE_OUT_PER_M` | US dollars per million input / output tokens, to count the budget. Required except with OpenRouter, which reports the cost (0 for a model you host). An answer that reports no usage at all is counted as an estimate (characters / 3 tokens) at these prices, or at 0.005 USD a request when none are set, so the budget always grows. |
| `LOGR_LLM_BUDGET_USD` | The most spent in a calendar month, over all users (default `10`). When it is reached, extraction pauses until the next month. |
| `LOGR_LLM_USER_DAILY` | Extractions one user may start in a day (default `10`). It and the budget are checked in the same database transaction that records the request, so simultaneous requests can't pass together; a request that never finished (the process died) stops counting after 10 minutes and is marked `error` in `llm_usage`. |
| `LOGR_LLM_MAX_INPUT_TOKENS` | The most text sent per request, in tokens (default `24000`). Longer pages are shortened, keeping the beginning and the parts with dates, and the user is told. |
| `LOGR_LLM_MAX_OUTPUT_TOKENS` | The longest answer, in tokens (default `2000`; raise it for reasoning models). |

`LOGR_LLM_EXTRA_BODY` can also remove one of Logr's defaults by setting it to
`null` (e.g. `{"temperature": null}` for a model that refuses a temperature).
Requests use temperature 0, a 60-second timeout, and are retried after a 429
or 5xx (honouring `Retry-After`); a timeout is not retried. The provider's
address is trusted (it is not checked like the pages users ask Logr to read)
and is sent no user id or email. Only users with a confirmed email address may
extract. Answers are cached for `llm_cache_days` by the text, the source and
the day in the user's timezone, so the same text the same day costs nothing.
When the monthly budget or a user's daily cap would be passed, the request is
refused before it is sent; on the budget, the admins are told once, in the
health messages. `GET /api/site` names the provider's preset and host
(`extraction_provider`, never the model or key; no host for a local or private
address) for the privacy page.

```sh
logr llm status            # settings (never the key), this month's cost, usage per day, JSON formats found
logr llm status --json
logr llm test              # one tiny canned extraction (costs one request; exit 2 when off, 1 on failure)
```

To choose a model, run `scripts/eval_extractor.py` with `LOGR_LLM_*` set for
each candidate: it sends the 32 invented samples in `tests/fixtures/eval/`
and reports dates right to the minute and timezone, absent dates left null,
title and link exact, cost and time per sample (targets 95%, 98%, 95%, 95%).
It costs money and is never run in CI.

### Forwarded email (Phase 10.2)

Off unless set; it also needs the LLM extractor above. Users get a private
address `ingest+<token>@LOGR_INGEST_DOMAIN` in Settings and forward
announcements to it. Route all mail for that domain (or at least for
`ingest+*`, i.e. plus-addressing / subaddressing) to **one mailbox used only by
Logr**, reachable over IMAP with TLS (port 993; plain IMAP and STARTTLS aren't
supported). `logr serve` and `logr daemon` poll it every 5 minutes; `logr
ingest-mail` does one poll by hand. Set all four of the domain, host, user and
password, or none: a partial or wrong value stops `logr serve` at start with a
message naming the variable (the password is never shown).

| Variable | What it does |
|---|---|
| `LOGR_INGEST_DOMAIN` | The domain of users' addresses, e.g. `in.logr.example.org`. Give it MX records pointing at your mail host, and make sure that host checks SPF/DKIM/DMARC and adds an `Authentication-Results` header: Logr drops mail whose topmost header says `dmarc=fail`. |
| `LOGR_INGEST_LOCAL_PART` | The part before the `+` (default `ingest`). |
| `LOGR_INGEST_IMAP_HOST` / `LOGR_INGEST_IMAP_PORT` | The IMAP server (port default `993`, TLS, certificate checked). |
| `LOGR_INGEST_IMAP_USER` / `LOGR_INGEST_IMAP_PASSWORD` | The mailbox's login. Secret: never logged. Use an app password. |
| `LOGR_INGEST_IMAP_FOLDER` | The folder read (default `INBOX`). Only unread mail is looked at. |
| `LOGR_INGEST_IMAP_DONE_FOLDER` | Optional: move read mail here instead of deleting it. The privacy page says forwarded mail is deleted once read: if you set this, empty the folder regularly and change that sentence. |

Logr reads a message only if it is from one of the addressee's confirmed email
addresses, so users must confirm an address under Notifications first. Mail it
won't read (unknown address, another sender, over 1 MB) is deleted unread.

### Logs and error reporting

| Variable | What it does |
|---|---|
| `LOGR_LOG_LEVEL` | `DEBUG`, `INFO` (default), `WARNING` or `ERROR`, for Logr's own messages. |
| `LOGR_LOG_FORMAT` | `text` (default) or `json`: `serve` and `daemon` then write one JSON object per line (`time`, `level`, `logger`, `message`; access lines add `method`, `path`, `status`, `duration_ms`). Credentials in URLs are blanked either way. Anything else is a start-up error. `compose.yaml` defaults to `json`. |
| `LOGR_SENTRY_DSN` | Report errors to Sentry (or GlitchTip). Needs the `sentry-sdk` package (`pip install 'logr[sentry]'`, or the image built with `LOGR_EXTRAS=web,sentry`); without it Logr logs one warning and runs on. Sends no user details, request bodies, cookies, credential headers, client addresses or local variables, and blanks URL credentials everywhere in the report. The DSN is a credential. |
| `LOGR_SENTRY_ENVIRONMENT` | Environment name shown in Sentry (default `production`). |

## Setting up your channels

```sh
logr prefs set notify_email you@example.com
logr prefs set notify_telegram_chat 123456789
logr prefs set notify_discord_webhook https://discord.com/api/webhooks/<id>/<token>
logr prefs set remind_offsets 7d,1d,3h      # default; units m, h, d, w
logr prefs set notify_ntfy https://ntfy.sh/<a-hard-to-guess-topic>
logr prefs set notify_webhook https://hooks.slack.com/services/...
logr prefs set notify_webhook_format slack  # or json (default)
logr prefs set quiet_hours 22:00-07:00      # in your tz; deadlines still win
logr prefs set notify_routes "reminder=telegram,ntfy;digest=email"
logr search save ai --theme ai --alert daily   # digests of new matches
logr search alert ai weekly                 # off, instant, daily or weekly
logr mute devpost:some-hackathon            # no reminders about one (--undo)
logr notify --test                          # sends a test message to each channel
logr notify --dry-run                       # what the next pass would send
```

### Your Telegram chat id

1. Open a chat with the server's bot and send it any message (bots can't
   message you first).
2. Open `https://api.telegram.org/bot<token>/getUpdates` in a browser
   (`<token>` is `LOGR_TELEGRAM_BOT_TOKEN`; only the server admin has it).
3. Find `"chat":{"id": ...}` in the response. That number is your chat id
   (group chats have negative ids). For a public channel you can use
   `@channelname` instead, after adding the bot as an admin of the channel.

If someone else runs the server, ask them for the id or use a helper bot such
as @userinfobot to see your numeric id.

### A Discord webhook

In Discord: Server Settings, then Integrations, then Webhooks, then New Webhook.
Pick the channel, then **Copy Webhook URL**. It looks like
`https://discord.com/api/webhooks/<id>/<token>`.

### The calendar feed

```sh
logr feed-url                 # prints the https:// URL and a webcal:// variant
logr feed-url --rotate        # new secret URL; the old one stops working
logr ics -o deadlines.ics     # a one-off file to import instead
```

Google Calendar: Settings, then Other calendars (+), then **From URL**, and
paste the `https://` URL. Google refreshes subscribed calendars on its own
schedule (often every few hours), so the reminders are the timely channel.

## Security notes

- **The feed URL is a password.** Anyone with it can read your tracked
  hackathons and deadlines; calendar apps can't log in, so the token in the URL
  is the only credential. Don't paste it into shared documents. If it leaks,
  run `logr feed-url --rotate` (or rotate it in the dashboard) and re-subscribe.
- **A Discord webhook URL is a secret.** Anyone with it can post to that
  channel. Logr shows it masked (`logr prefs`) and never logs it. If it leaks,
  delete the webhook in Discord and create a new one.
- The SMTP password, Telegram bot token and session secret belong in the
  environment file (mode `0600`), not in the database, a shell history or a
  repository.
- Serve over HTTPS whenever the server is reachable beyond localhost; feed
  tokens and session cookies travel in every request.
- Back up the database file: it holds your tracking data and the sent-reminder
  log (restoring an old copy can re-send some reminders).
- **Limits on what users can make Logr do.** Email goes only to confirmed
  addresses; a permanent refusal (SMTP 5xx) stops email to that address until
  it's confirmed again. One user gets at most 100 messages in 24 hours (the
  rest waits for the next passes). Discord webhooks must be on discord.com.
  Size and rate limits are listed in `docs/API.md`.

### Security headers and HTTPS

Logr sends its security headers itself (listed under "Security headers" in
`docs/API.md`). There are two things to get right when you deploy it.

- **HSTS needs HTTPS through your proxy.**
  - Logr sends `Strict-Transport-Security` only on requests that arrived over
    HTTPS, never over plain http.
  - Behind a reverse proxy that ends TLS (Caddy, nginx), Logr sees plain http,
    so the proxy must send `X-Forwarded-Proto: https`. Caddy does this by
    default.
  - Logr believes that header only from `LOGR_TRUSTED_PROXIES` (default: the
    same machine). If the proxy runs on another host or container, set it to
    the proxy's address, or HSTS (and the right client address) won't reach
    users.
  - Set `LOGR_BASE_URL` to the `https://` address too: that's what makes the
    session cookie `Secure`.
  - HSTS tells browsers to use HTTPS on the domain and every subdomain for a
    year, so serve all of them over HTTPS before going live.
- **The dashboard's Content Security Policy comes from the web build.**
  - `npm run build` (in `web/`) writes `web/out/csp.json`: the hashes of each
    page's inline scripts. `logr serve` reads it at start-up.
  - Deploy the whole `web/out` directory from one build, and restart
    `logr serve` after replacing it.
  - Running `next build` by itself, or copying pages from another build, leaves
    pages whose scripts aren't in the manifest. The browser blocks them, the
    dashboard stays blank, and the log says "rebuild the dashboard with `npm
    run build`".
- **The installable app needs HTTPS (Phase 9.5).**
  - Browsers run the service worker (`/sw.js`, which makes My hackathons
    readable offline) and offer "Install" only over HTTPS, or on localhost.
    Over plain http the dashboard works as before, without them.
  - `npm run build` writes `web/out/sw.js` with the list of the build's files;
    deploy it with the rest of `web/out`. Proxies must pass `/sw.js` through
    with Logr's own headers: don't cache it (Logr sends `Cache-Control:
    no-cache`) or add a CSP of their own.
  - Check a deployment with `node scripts/pwa-check.mjs https://your.domain`
    (in `web/`): the manifest, the icons, the worker and the CSPs.

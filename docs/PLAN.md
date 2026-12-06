# Logr: feature research and plan for Phases 6–10

Researched 3 Dec 2026 in three parallel streams:
1. new hackathon sources, probed live;
2. participant pain points and competing tools;
3. an audit of this codebase (466 tests pass).

Section 1 is the evidence. Section 2 ranks every candidate feature. Sections 3–5 are the build plan. Once this plan is accepted, it replaces the Phase 6 section of [`ROADMAP.md`](ROADMAP.md).

**Owner decisions (3 Dec 2026):**
1. **Logr will be hosted publicly.**
   - Launch readiness (security, abuse limits, legal, operations) is now its own phase, Phase 7. It used to be an optional Phase 10.
   - Source terms of service now decide which sources can be enabled.
2. **The LLM provider is any OpenAI-compatible endpoint** (OpenRouter, NVIDIA NIM, or any other server that speaks the same API). The extractor works with any provider; nothing is tied to one vendor's SDK (§5).
3. **Shared workspaces are a supported option.** A deployment can turn them on or off, and each user chooses per hackathon whether to track it privately or in a workspace (§4).

**Assumptions** (correct these if they're wrong):
- **Hosting:** one virtual machine (about 2 vCPU and 4 GB), with the web app and scheduler as two containers sharing the database. SQLite stays until a second app instance is needed (§3, 7.7).
- **Build process:** a solo developer with coding agents. Each phase ships as PRs built by parallel agents against contracts written first, as in Phases 3–5.
- **Running cost:** about $15–30 a month for the VM, backups and transactional email, plus LLM spend under a configurable cap.
- **Effort sizes:** S is half a day or less, M is 1–3 days, L is about a week.

---

## 1. What the research found

### 1.1 Where Logr stands

Tools that promise you'll "never miss a hackathon" are common: at least six have launched, including Hackathon Radar, HackRadar, HackBot, HackathonFeed, Hack/Alert and DevPulse. Logr does four things none of them combines: exact multi-round deadlines, alerts when a deadline moves, an iCal feed, and a personal pipeline. Competitors have three things Logr lacks:

| Missing in Logr | Who has it |
|---|---|
| Alerts when a new listing matches your saved filters | Most aggregators and Discord bots |
| Eligibility and entry fee shown and filterable | Unstop (structured), Devpost (invite-only flag), MLH (high-school tag) |
| Adding any hackathon by hand | Every Notion or Sheets tracker |

A public instance adds one thing a self-hosted copy can't: one shared catalog that everyone improves, plus team workspaces.

### 1.2 Participant pain points (strongest first)

1. **Missing events and too many sources to watch.** Strong evidence: "keeping up feels like a full-time job" ([DevPulse, dev.to](https://dev.to/imkarthikeyan/i-missed-3-hackathons-this-year-so-i-built-devpulse-to-fix-that-260e)).
2. **Confusion about which timezone a deadline is in.** Strong evidence:
   - A Devpost user's feedback document ([14 Ideas, #8](https://docs.google.com/document/d/17traCHUp2P4fWMFrJQRSjokDZw63qPP6)).
   - A participant asking "11:59 pm PT or UTC?" ([dev.to](https://dev.to/geekysrm/comment/1l886)).
   - A forum thread titled ["Submission late by 1 minute"](https://community.atlassian.com/t5/App-Central/Submission-late-by-1-minute/td-p/2242130).
3. **Unclear eligibility** (students only, country, invite-only). Medium evidence: 14 Ideas #9, and Reddit reports of people barred because of their country.
4. **Prizes listed as "TBA" or $0, and prizes that are never paid.** Medium to strong evidence:
   - 14 Ideas #4 asks to be notified when a prize is updated.
   - Payout complaints on the [monday.com forum](https://community.monday.com/t/hackathon-prizes/13240) and [Teamblind](https://www.teamblind.com/post/databricks-hackathon-prizes-not-received-expypkyv).
5. **Coordinating a team, and teams falling apart** ("half of my team dropped off the face of the Earth", [dev.to](https://dev.to/veekhuu/i-assembled-the-avengers-for-a-hackathon-and-we-didnt-even-ship-2ep8)). Shared workspaces address the coordination part (§4). Matching strangers into teams is still out of scope.
6. **Entry fees and scams.** Weak evidence on these platforms. Still, about 1 in 5 Unstop listings sampled charges a fee (₹599 in that sample), and Logr already receives that field without showing it.

### 1.3 Bugs found in the audit

Each of these was confirmed by reading the code, and most were also reproduced with a script. Each will be fixed test-first (Phase 6).

| Bug | Where | Effect |
|---|---|---|
| Theme filter matches substrings | `searches.py:220-223` | `--theme ai` matches "Blockch**ai**n", "Sust**ai**nability" and "Ret**ai**l" |
| Text search matches the raw substring | `searches.py:216-219` | "ai hackathon" misses "AI Agents Hackathon", and `q=bengaluru` misses "Bangalore" |
| Moved-deadline alerts ignore merged twins | `notify.py:776-781` | If you track `luma:B` and `devfolio:A` moves its date, you get no alert |
| Registered events get no event-start reminder | `models.py:175-197`, `tracking.py:379-380` | A registered Luma event gets **zero** reminders |
| Two sync locks that don't know about each other | `api/sync.py:24`, `scheduler.py:176` | Two syncs can run at once, which counts double misses and delists listings early |
| Luma city scope differs between the API and the scheduler | `api/sync.py:32` vs `scheduler.py:64-91` | City listings get delisted, then reappear. In OAuth mode, scheduled syncs ignore `luma_near` |
| `GET /api/tracked` makes O(N²) queries | `api/deps.py:150`, `tracking.py:221-228` | 3,461 SQL statements for 40 tracked hackathons |
| Every listing request loads and merges the whole table in Python | `api/hackathons.py:87-91` | Fine for one user. With many users it costs CPU on every request (fixed in 7.7) |
| Suspected: check-then-insert race | `tracking.py:192`, `:300` | A double-click on Track can return a 500 |
| Suspected: a refined date re-sends reminders | `notify.py:699` | When an approximate time is replaced by the exact one, the same reminder can go out again |
| Suspected: two processes upgrading the schema at once | `store.py:126-129` | Both run `ALTER TABLE` and collide |

**Abuse problems that block a public launch** (all fixed in Phase 7):
- Anyone with a GitHub or Google account can sign up (`auth.py:395-428`).
- `notify_email` is never verified, and `POST /api/notify/test` has no rate limit (`api/feeds.py:100-106`). Together they let anyone use the server to send email to any address.
- Sessions are stateless and last 30 days. Logging out only clears the cookie (`auth.py:32`, `431-435`).
- The API has no rate limits and no security headers.

### 1.4 Data Logr downloads and then throws away

The parsers drop fields that the sources already send:

- **Unstop:**
  - eligibility: `filters[type=eligible]` and `regnRequirements.eligibility`;
  - entry fee: `isPaid` and `payment_services[].amount`;
  - per-rank `prizes[]`;
  - `address.country`;
  - `required_skills`;
  - `subtype`, which tells quizzes and ideathons apart from hackathons.
- **Devpost:**
  - `invite_only`: these events are skipped entirely (`devpost.py:134`);
  - the eligibility description;
  - `winners_announced`, `start_a_submission_url` and `submission_gallery_url`.
- **Hack2skill:**
  - age range (`tags.age`);
  - entry fee (`tags.ticket`);
  - `tags.finale`;
  - registration count.
- **Luma:**
  - `country`, `country_code`, `region` and the event's timezone.
  - Because of this, `region="united states"` doesn't match events in SF.
- **Devfolio:** the event's timezone, `tagline`, `site`, and whether a prize is a sponsor prize.

### 1.5 New sources (probed live, 3 Dec 2026), judged for a public deployment

| Source | How | Dates | For a public deployment |
|---|---|---|---|
| **MLH** | `GET www.mlh.com/seasons/2027/events?region=AMER\|EMEA\|APAC`. The listing is embedded as JSON in `<script data-page="app">` | Exact UTC start and end. Times like `01:11:11Z` mean the date only. No registration cutoff | ⚠️ The best value (47 student hackathons), but MLH's ToS forbids commercial use. **Ask MLH for permission first.** Build it, but leave it off until they agree |
| **Hack Club** | `GET hackathons.hackclub.com/api/events/upcoming/` (open source, JSON) | Exact | ✅ High-school events; the project is open source |
| **HackQuest** (includes BuidlBox) | Server-rendered `/hackathons` page. robots.txt disallows `/api/`, so the API is not used | Registration and submission windows, plus an IANA timezone | ⚠️ Its ToS couldn't be checked automatically. Review it before enabling |
| **HackerEarth** | `GET /chrome-extension/events/` | Exact | ⚠️ Optional; usually about one real hackathon at a time |
| **TAIKAI** | `__NEXT_DATA__` | Exact | ❌ **Dropped.** Its ToS forbids extracting "a substantial part" of its data, which a public aggregator would do |
| DoraHacks, ETHGlobal | Bot walls | — | ❌ Never get around these. Users can paste a link instead (Phase 10) |
| Starfield Labs (formerly lablab.ai), GDG, Encode, Meetup, Hackathon.com, AngelHack | ToS, robots.txt, client-side apps, or nothing upcoming | — | ❌ |

The five existing sources also need a ToS review before launch (7.5). Running one public instance doesn't add load on the sources: a single sync serves every user.

---

## 2. Feature ranking

**Tier definitions:**
- **Core:** a hackathon tracker is incomplete or wrong without it.
- **Launch:** must be in place before public signups open.
- **High:** clear evidence of demand, and it fits the architecture.
- **Later:** weak evidence, or it depends on something else first.

| # | Feature | Tier | Effort | Phase |
|---|---|---|---|---|
| 1 | Fix the reminder, search and sync bugs in §1.3 | Core | S–M | 6 |
| 2 | Versioned migrations, backup, export and import, account deletion | Core | M | 6 |
| 3 | Source drift detection and a weekly live contract check | Core | M | 6 |
| 4 | Server-side sessions, a sign-up policy, an admin user list | Launch | M | 7 |
| 5 | Email verification, limits on outgoing messages, API rate limits | Launch | M | 7 |
| 6 | Security headers, a vulnerability scan and access-control tests in CI | Launch | S–M | 7 |
| 7 | Privacy policy, terms, a takedown process, source ToS review and permissions | Launch | M (mostly writing and email) | 7 |
| 8 | Docker deployment, continuous backups, uptime and error monitoring | Launch | M | 7 |
| 9 | Listings cache, load test, a rule for when to move to Postgres | Launch | M | 7 |
| 10 | Model v3: eligibility, fee, structured location and timezone, prize breakdown, listing kind | Core | M | 8 |
| 11 | Eligibility and fee filters, and a "may not be eligible" badge | Core | S–M | 8 |
| 12 | Add a hackathon by hand, and "suggest it for everyone" with admin review | Core | M | 8 |
| 13 | "Not interested", "new since last visit", original time shown next to converted | Core | S | 8 |
| 14 | New sources: Hack Club and HackQuest; MLH once permitted | High | M | 8 |
| 15 | Alerts for changes to prize, mode and location | High | S | 8 |
| 16 | Saved-search alerts with a daily or weekly digest | Core | M | 9 |
| 17 | **Shared workspaces** (§4) | High (owner request) | L | 9 |
| 18 | Quiet hours, mute, per-channel routing, ntfy and webhook channels | High | S–M | 9 |
| 19 | Application statuses, submission links, outcome and payout tracking, archive and undo | High | M | 9 |
| 20 | Portfolio export, personal stats, installable web app (PWA) | High | M | 9 |
| 21 | LLM extractor through any OpenAI-compatible provider (§5): paste text or a URL, forwarded email, browser button | High | L | 10 |
| 22 | Recommendations, without an LLM | Later | M | 10 |
| 23 | Postgres backend | Later (only when the rule in 7.7 is met) | L | — |

**Deliberately not building:**
- **Matching strangers into teams.** Devpost, Devfolio and TAIKAI already have this.
- **Getting around bot walls or ToS** (DoraHacks, ETHGlobal, TAIKAI, Starfield Labs, GDG).
- **"Scam" labels.** Logr shows neutral facts instead.
- **Kaggle.**

---

## 3. Phases

**Launch path:**
1. Phase 6.
2. Phase 7.
3. **Invite-only beta**, with the launch checklist from Phase 7 complete.
4. Phase 8.
5. **Open signups.**
6. Phase 9.
7. Phase 10.

The LLM extractor comes last on purpose. It has the highest abuse and cost risk, and it needs every guardrail from Phase 7.

### Phase 6: Correctness and foundations

**Why first:** Logr's promise is that you never miss a deadline, and four bugs break it. Every later phase also changes the schema, which isn't safe until migrations are versioned.

**6.1 Reminder and search fixes.** Each fix starts with a test that fails on today's code.

- **Event-start milestone.**
  - For `registered`, `team_formed` and `shortlisted`, `tracking.upcoming()` also returns "event starts", from `starts_at` and the start of each future `event`-kind round.
  - The new `Hackathon.milestones()` is separate from `deadlines()`, so the order of listings doesn't change.
- **Moved alerts across the merged group.**
  - `dedupe.group_of(uid)` returns every listing merged with this one.
  - `notify.py` reads `date_changes` for all of them.
  - A move reported by two sources is collapsed into one alert, keyed by field and new value.
- **Refined dates (suspected bug).**
  - First write a test that proves it.
  - If it's real, the "already sent" check matches on (uid, label, offset) whenever the new time falls inside the old approximation window.
- **Theme filter.** Themes are split into normalized tokens and phrases, and a match must be the whole token: `ai` matches "AI", "AI/ML" and "Generative AI", but not "Blockchain".
- **Text search.** Every word must match (tokenized AND), and city aliases are reused from `region_matches`. Logr has about 500 listings; SQLite FTS5 is only worth it past about 10k.

**6.2 Sync correctness**
- **One sync lock.** A lease row in a `locks` table, taken with `BEGIN IMMEDIATE`, shared by the CLI, the scheduler and "Sync now". It also guarantees one scheduler even if several web workers start.
- **One Luma scope function.**
  - Precedence: `$LOGR_LUMA_NEAR`, then an instance-level `settings` table, then the admin's pref.
  - Misses only count toward delisting when the same scope was fetched.
- **Duplicate inserts:** use `INSERT … ON CONFLICT DO NOTHING` in `track` and `add_member`.
- **Tracked list speed:** batch-load notes, team and checklist. Target: 10 SQL statements or fewer for `GET /api/tracked`.

**Status of 6.1–6.2 (3 Dec 2026): done, committed as 81d0587 (not pushed).** Every item has a `test_reveals_bug_*` test that failed on the old code, passes now, and fails again when its fix is reverted. 516 tests pass. Where the work differs from the plan above:
- The refined-date bug was real. A reminder stage already sent is skipped when the deadline moves later by at most 36 hours (`notify.REFINE_WINDOW`). Moves earlier, or by more than 36 hours, still restart the schedule. The reminder key format is unchanged.
- Notification passes take a lease too (`locks.NOTIFY`). Without it, two web workers running the scheduler could each send the same reminder.
- The scope rule is enforced per listing: each row records the scope it was last seen under (`hackathons.fetch_scope`), and misses only count for rows from the same scope. Luma's scope key comes from the resolved coordinates, so it doesn't depend on order or spelling.
- There's no instance `settings` table yet. Order: `$LOGR_LUMA_NEAR`, then the admins' merged `luma_near` prefs. The table comes with the admin UI.
- `resolve_admins` falls back to reading `LOGR_AUTH` and `LOGR_ADMINS` directly when the full OAuth config is missing, so `logr sync` from cron doesn't need the web server's secrets.
- `GET /api/tracked` now runs 5 SQL statements at any size; before: 82 at 5 tracked, 922 at 20, 3,442 at 40.

**6.3 Foundations**
- **Versioned migrations.**
  - `logr/migrations.py` holds numbered steps tracked by `PRAGMA user_version`.
  - They run once at startup inside `BEGIN IMMEDIATE`, not on every request.
  - Migration 001 is today's schema.
- **Data safety.**
  - `logr backup` uses `VACUUM INTO`.
  - `logr export` and `logr import` handle per-user JSON.
  - `DELETE /api/me` deletes an account and all its data, which is needed for privacy law.
- **Retention.** Prune `notify_sent` after 90 days, enrichments of delisted listings after 30 days, and untracked delisted listings after 1 year.
- **Operations.**
  - `/api/health`: database reachable, last successful sync per source, scheduler heartbeat.
  - Logging is always configured.
  - The calendar-feed `token=` is removed from access logs.
  - `serve --host 0.0.0.0` with `LOGR_AUTH=local` refuses to start without `--allow-remote`.
- **Drift detection.**
  - Each `sync_runs` row records field coverage: the share of listings with a deadline, a location and a prize.
  - An admin alert fires when coverage falls below half the 7-day median.
  - A weekly GitHub Actions job runs one live request per source and opens an issue if it fails.
- **CI:** ruff, pyright, eslint, `pip-audit`, Dependabot.

**Status of 6.3 (3 Dec 2026): done, not yet committed.** 564 tests pass on Python 3.11, 3.12 and 3.13; ruff, pyright (basic) and eslint report nothing; `pip-audit` and `npm audit` find no known vulnerabilities; the browser smoke test passes against a real `logr serve`. Where the work differs from the plan above:
- Migrations run on first open of a connection, not only at startup: the CLI, the scheduler and every request open the database separately. When the database is current that's one `PRAGMA user_version` read. Migration 001 creates every table; it also adds the columns older databases lack, so any earlier database upgrades in place. Migration 002 adds the coverage columns. A database newer than the code is refused (`SchemaTooNew`); `/api/health` reports it as 503.
- Export leaves out the calendar-feed token (a credential) and notification bookkeeping. Import refuses a user who already has data unless `--replace`, and writes all or nothing. `DELETE /api/me` returns 409 in local mode, where there's no account to delete.
- `logr backup` refuses to overwrite a file and runs `PRAGMA integrity_check` on the copy. A test checks that commits still in the WAL are in the backup, which copying the file would miss.
- Retention keeps the `health:*` keys of each source's latest run, or the next pass would repeat an old alert. Pruning runs after every scheduled sync, inside the sync lease.
- Access logs blank both `token=` (calendar feed) and `code=` (OAuth callback). Checked live: `GET /api/calendar.ics?token=[redacted]`.
- The drift alert ignores fields whose median coverage is under 20% (`DRIFT_FLOOR`), and needs 3 earlier successful runs in the window before it judges anything.
- The weekly job is `logr check-sources`: one page per source, parsed and not stored. It fails on an error or on zero listings, and comments on an open `source-check` issue rather than opening a new one each week.
- `pip-audit` found 7 advisories in starlette 0.48, pinned by the `fastapi<0.120` cap from Phase 4, including a Range-header DoS on `StaticFiles` (which serves the dashboard) and URL spoofing via the Host header. The cap is now `fastapi<1` with `starlette>=1.3.1`. All tests and the smoke test pass on FastAPI 0.165 / starlette 1.10.
- Still to come: the instance `settings` table (with the admin UI, Phase 7), and the export/delete buttons in the dashboard (Phase 7 settings).

**Contracts first:** the migration interface, the export JSON schema, the lock API and `/api/health`.
**Agents:**
- (a) reminder and search fixes;
- (b) sync and tracking performance;
- (c) migrations and data safety;
- (d) operations, CI and drift detection.

**Done when:**
- Every bug in §1.3 has a test that failed before its fix and passes after.
- The suite passes on Python 3.11 and 3.13.
- A backup restores and `logr mine` shows the same output.
- A test that starts a manual and a scheduled sync together shows only one runs.

### Phase 7: Public launch readiness

**7.1 Accounts and sessions**
- **Server-side sessions.**
  - A `sessions` table stores a hash of the session id, the user, created and last-seen times, and the user agent.
  - Sessions expire after 14 days without use and are revoked on logout.
  - Settings lists your sessions and has "sign out everywhere".
  - The id is rotated at login.
- **Sign-up policy.** `LOGR_SIGNUP=invite|allowlist|open|closed`. Start with `invite`: an admin creates invite codes, which become workspace invites in Phase 9.
- **Admin page.** Lists users and sync health. An admin can disable a user, which revokes all their sessions.

**Status of 7.1 (3 Dec 2026): done.** Every behaviour has a test, and 17 deliberately broken versions of the code (logout keeping the session, no idle or absolute limit, no new token at sign-in, reusable or never-expiring invites, disabled users signing in, unverified Google emails counting, ending another user's session, tokens stored raw, and others) each made a test fail. The flaw that motivated it is proven: on the old code a copied cookie still worked after logout (`test_reveals_bug_a_copied_session_cookie_still_works_after_logout`). A browser test (`web/scripts/e2e-oauth.mjs`, run in CI against a real server with a fake GitHub) covers sign-in, invites, the session list and disabling. Where the work differs from the plan above:
- Sessions also end 90 days after sign-in however much they're used, and `last_seen_at` is written at most every 10 minutes, not on every request.
- `allowlist` matches user ids, Google emails the provider marks verified, and `@domain`; GitHub logins aren't accepted because they can be renamed and re-registered.
- Admins (`LOGR_ADMINS`) can't be disabled from the dashboard, and nobody can disable themselves.
- Invites the deleted user created or used keep their record with the id replaced by `(deleted)`.
- The Admin page also has the sync table, which moved out of Settings into a shared component.

**7.2 Abuse limits**
- **Email.** Logr sends nothing to an address until the user clicks a confirmation link.
- **Outgoing messages.**
  - At most 100 a day per user, and 5 test sends an hour.
  - A hard bounce turns off that email channel.
- **Discord webhooks.** Only `discord.com` and `discordapp.com` are accepted as hosts.
- **Rate limits.**
  - Kept in memory, which is enough for one instance, per IP and per user.
  - Tighter limits on login callbacks, test sends, ingestion and invites.
  - `X-Forwarded-For` is only trusted from `LOGR_TRUSTED_PROXIES`.
- **Size limits per user.** Note length, number of to-dos, saved searches, workspaces, and members per workspace.

Status of 7.2: done. Deviations and notes:
- The test-send limit is per user, and the sign-in limit (30 per 10 minutes) per address; there's no ingestion endpoint yet, so no limit for it. Workspace limits wait for Phase 9's workspaces; teammates per tracked hackathon are capped at 50.
- Confirmation is a table of addresses per user (schema v4), not a flag on the pref, so switching back to an address confirmed earlier needs no new link. The link page asks for a click (a POST) so mail scanners that open links don't confirm.
- The daily cap counts deliveries only: stages skipped because a hackathon was tracked late were stored like sends before, and are now marked `suppressed` so they don't count.
- Found on the way: imported preferences weren't validated, so an import could set a Discord webhook to any URL and the server would POST to it (a request-forgery hole). Imports now check every preference, and the sender checks destinations again before using them.

**7.3 Web security**
- **Headers.** HSTS, `frame-ancestors 'none'`, `Referrer-Policy` and `Permissions-Policy`. Cookies are Secure, HttpOnly and SameSite=Lax. CSRF protection already exists.
- **Content Security Policy.**
  - `script-src 'self'` plus hashes of the inline hydration scripts that the static Next.js export emits.
  - The hashes are computed at build time, and the smoke test confirms nothing is blocked.
- **CI checks.**
  - An OWASP ZAP baseline scan.
  - An **access-control test suite**: every per-user and per-workspace endpoint, called as a different user, must return 404.

Status of 7.3: done. Deviations and notes:
- Headers come from one middleware (`logr.api.security`). HSTS is sent only on HTTPS requests. The API's policy also sets `base-uri` and `form-action` to `'none'`.
- Each dashboard page's CSP allows only its own inline scripts, hashed by `npm run build` into `web/out/csp.json`. Without that file, pages run no inline script (failing closed) and the server logs a warning once.
- The access-control suite classifies every route; an unclassified route fails it. Non-admins get 403 on admin routes.
- Found on the way: a disabled account's calendar feed kept working, and a disabled account still got reminders. Both stop now.
- `/api/docs` loads Swagger UI from a CDN, so it's off on hosted servers unless `LOGR_API_DOCS=on`.
- The ZAP job has not run yet: there's no Docker locally, so its first run is in CI.

**7.4 Privacy and legal**
- **Pages:**
  - a privacy policy listing the data stored (email, OAuth id, tracking data, notification destinations) and every third party it goes to (OAuth providers, the email provider, Telegram, Discord, the LLM provider);
  - terms of use;
  - a contact and takedown page.
- **Settings:** export your data and delete your account (from 6.3).
- **Law and consent:**
  - GDPR basics, plus India's DPDP Act, since many users come through Unstop and Devfolio;
  - reminders and digests are opt-in.

Status of 7.4: done as drafts. Deviations and notes:
- The legal pages read the operator's details from `GET /api/site` at run time.
- A test keeps the privacy policy true to the code: what's stored, retention periods, third parties.
- The operator must fill in the `[Operator: …]` parts and have the pages reviewed.
- Accounts are 18+ (DPDP parental consent): stated but not enforced.

**7.5 Source terms and permissions**
- **Review.** Read the ToS of each enabled source. Write to Devpost, Devfolio, Unstop, Hack2skill, Luma, MLH and HackQuest with a short description of Logr:
  - it is free;
  - it links back to the original page;
  - it syncs a few times a day;
  - one sync serves all users.
- **What's stored:** facts and links only (title, dates, mode, location, prize, link). No copied descriptions.
- **Banner images:** shown only where a source allows it.
- **Turning a source off:** `LOGR_SOURCES` lets the admin disable one at once if asked, and the takedown process is documented.

Status of 7.5: done, except the permission requests, which are the owner's to send (drafts in docs/SOURCES.md). Deviations and notes:
- **Source terms.** Devpost's terms ban automated access and using its content without written consent. Luma's allow only its public interfaces and ban republishing. Ask both before a public launch, or run with `LOGR_SOURCES=devfolio,unstop,hack2skill`. Unstop's and Hack2skill's terms pages need JavaScript and weren't read.
- **Turning a source off.** Its listings disappear at once, but users keep the listings they already track.
- **Images.** The API serves no images (the dashboard never showed them) until a source allows them.
- **No per-listing block list yet.** A row deleted by hand comes back at the next sync.

**7.6 Deployment and operations**
- **Containers.** A Docker image and compose file:
  - `web` runs `logr serve` without the scheduler;
  - `scheduler` runs `logr daemon`;
  - both use one SQLite volume.
- **Server.** Caddy provides TLS.
- **Backups.** Litestream copies the database continuously to S3-compatible storage. A restore drill runs monthly and the steps are written down.
- **Monitoring.**
  - An external uptime check on `/api/health`.
  - Optional error tracking (Sentry, via a DSN environment variable).
  - JSON logs.
- **Email.** A transactional provider with SPF, DKIM and DMARC set up, instead of personal SMTP.

Status of 7.6: done; Docker, compose and a real Litestream restore are first run by CI or the owner (no Docker locally). Deviations and notes:
- Litestream ships inside the Logr image, with a one-shot `restore` service that refills an empty volume.
- sentry-sdk 3.x and 2.x are both handled. 3.x rejected the old settings and would have crashed start-up.
- No SQLite change was needed; tests guard the rules Litestream relies on.
- Caddy compresses dashboard files only, not API responses.
- Still the owner's: choose an S3-compatible provider and an email provider, and run the first drill (`scripts/restore_drill.sh --from compose`).

**7.7 Performance with many users**
- **Listings cache.** The merged, enriched listing set is kept in memory and rebuilt once per sync, since listings only change then. Each user's tracked flags are applied on top, and `/api/hackathons` returns an `ETag`.
- **Load test.** k6 or locust, measured against the targets in §6.
- **When to move to Postgres.** Move when a second app instance is needed (for high availability, or CPU saturation after the cache), or when write latency at p95 goes over 100 ms. Until then SQLite with WAL on one VM is simpler and cheaper. Keep the `Store` and `Tracker` interfaces clean now, so the swap stays contained.

Status of 7.7: done; measured on an Apple M2, not yet on a 2-vCPU server. Deviations and notes:
- **Cache invalidation.** A `catalog_version` (schema v5), bumped by triggers on listing changes in the writer's own transaction, tells every process when to rebuild the cached set.
- **Cache key.** The set is keyed by the enabled sources as well. A tracked listing from a turned-off source is read by itself.
- **ETags** on listings, detail and tracked: `private, no-cache` when signed in, with `Vary: Cookie`.
- **Results at 50 requests a second, merged code with the security middleware.** Listings: p50 7 ms, p95 11 ms, p99 15 ms. Tracked: p95 8 ms. No failures.
- **Before the cache**, at the same rate, listings p50 was 42 s, with drops and timeouts.
- **Statement count.** The tracked list runs exactly 10 statements.

Review of Phase 7 (two adversarial reviewers, security and correctness): 15 findings, each proven by a test that failed on the code, then fixed. Each fix was checked by reverting it and watching its test fail again.
- **Rate limits.**
  - Writes count per address (600 a minute), and per session only when the session exists, using the cookie the server signs in with. Made-up or decoy cookies dodged the write limit before.
  - IPv6 clients are keyed by their /64.
  - The limiter drops its least recently used keys past its cap, and counts in integer nanoseconds, so a full burst is no longer one short.
- **Bodies and sizes.**
  - Request bodies are capped at 1 MiB, in the app and in Caddy.
  - A preference value is capped at 1,000 characters.
  - A tracked hackathon keeps its latest 100 status changes.
- **Headers.**
  - 500 responses carry the security headers too.
  - Every `/api` response is `private, no-store` unless the route chose its own caching.
  - A time off the end of the calendar is now a 400, not a 500.
- **Logs.**
  - Exception text is redacted.
  - A bounced address no longer reaches the logs or error reports; only the user id does.
- **Reminders.**
  - The daily cap compares times, not text.
  - A disabled admin gets no reminders or health alerts.
- **Owner's call:** the numbers above (600 writes a minute per address, 1 MiB, 1,000 characters, 100 history rows).

**Agents:**
- (a) accounts, sessions and abuse limits;
- (b) web security and the access-control suite;
- (c) deployment, backups and monitoring;
- (d) cache and load test.

Privacy texts and source emails are the owner's work, with help from Claude.

**Done when (launch checklist):**
- The ZAP scan reports no high findings, and the access-control suite passes.
- The load test meets §6.
- A Litestream restore has been verified.
- The privacy policy and terms are published.
- Every enabled source has given permission or been reviewed with no prohibition found.

Then run an invite-only beta of at least 10 users for 2 weeks, with no missed reminders.

### Phase 8: Richer data and discovery

**8.1 Model v3** (the contract comes first). Fields are added to `Hackathon`, all optional, defaulting to None, and stored in the JSON `data` column.

```
kind: hackathon | ideathon | quiz | case_study | other     # Unstop subtype
eligibility: {invite_only, students_only, levels[high_school|undergrad|grad|professional],
              min_age, max_age, countries[ISO-2], raw_text}
entry_fee: {amount, currency} | None                       # None = unknown; amount 0 = free
place: {venue, city, region, country_code, lat, lng}       # `location` kept as the display string
event_tz: IANA zone | None
prizes: [{rank, amount, currency, non_cash, sponsor}]      # `prize` kept as the summary string
application_required: bool | None
links: {submission, gallery, participants}
winners_announced: bool | None
```

- The parsers map the fields listed in §1.4.
- Devpost's invite-only events are kept, flagged, and hidden by default.
- Indexed columns: `country_code` and `kind`.

Contract, written first (`tests/test_model_v3.py`). Every rule below was checked by reverting it and watching a test fail.
- **Model.** `logr.models`: `Kind`, `Level`, `Eligibility`, `Money`, `Place`, `Prize`, `Links`.
  - Country and currency codes are checked. Text copied from a source is capped at 200 characters on one line.
  - `owner` is set exactly when the source is `manual`; `owner_key(user_id)` gives `"u:<id>"`. A community listing carries `suggested_by` instead.
- **Schema step 6.** Adds the `owner`, `kind` and `country_code` columns, written by `upsert_many`, plus the `suggestions` and `not_interested` tables (both user data).
  - The catalog-version triggers ignore private listings, so adding one never rebuilds the public cache.
- **Privacy.** `Store.all()` returns only public listings (`owner IS NULL`); `Store.owned(owner)` returns a user's own.
  - Code that shows one listing by uid goes through `View.visible` (API) or `Store.get_for(uid, user_id)` (calendar, reminders).
  - Found while writing it: the detail endpoint showed anyone a hand-added listing by uid. That is fixed and tested.
- **Sources.**
  - `USER_SOURCES` (LinkedIn, manual, community) are never turned off.
  - Connectors in `DEFAULT_OFF` (MLH, Hack Club, HackQuest, HackerEarth) stay off unless `LOGR_SOURCES` names them.
  - A source without a registered connector is off.
- **API and web.** `ListingOut` carries the v3 fields, plus `eligibility_warnings`, `owned` and `suggested_by`, filled in by 8.2 and 8.4. `web/lib/api.ts` has the matching types.

**8.2 Filters and profile**
- **New filters:** `--free`, `--kind`, `--country`, `--open-to student|professional|high_school` and `--include-invite-only`, in the CLI, the API and saved searches.
- **Profile prefs:** `profile_student`, `profile_country`, `profile_age` and `skills`.
- **"May not be eligible" badge:** a mismatch shows a badge rather than hiding the listing, because eligibility data is incomplete.

**8.3 Discovery**
- **Sorting:** add newest, starts soonest and most participants.
- **"New since last visit"** and **"Not interested"** (with undo).
- **Original time:** shown next to the converted one.
- **Field changes:** `date_changes` also records prize, mode, location and team size, so "Prize TBA → $5,000" becomes an alert in Phase 9.
- **Participants link:** each event's participants page is linked from the detail page.

**8.4 Hackathons added by hand, and community suggestions**
- **Private by default:** `source=manual`, owned by a user or a workspace, visible only to that owner.
- **Ways to add one:** `logr add …` and a dashboard form.
- **"Suggest for everyone":** puts a hackathon in an admin review queue. Once approved, it joins the public catalog as `source=community`, credited to whoever suggested it.
- **Reviewing:** suggestions are limited per user, and an admin can edit or reject them.

**8.5 New sources** (one module each in `sources/`, with recorded fixtures and pure-parse tests)
- **Hack Club** and **HackQuest:** enabled once the 7.5 review clears them.
- **MLH:**
  - built now and left disabled until MLH agrees;
  - `01:11:11Z` times are treated as date-only and approximate;
  - the start is used as an approximate cutoff.
- **HackerEarth:** optional.
- **Dedupe:** fixture cases check that MLH and Hack Club events merge with their Devpost and Devfolio twins.

Status of Phase 8: built by four agents in parallel on the 8.1 contract, then merged and tested together. Each test was seen failing before its fix and checked by reverting the fix.
- **8.1 parsers.**
  - Unstop: kind, eligibility, entry fee, prizes by rank, place.
  - Devpost: invite-only events kept and flagged, winners announced, submission and gallery links.
  - Devfolio: time zone, place, prizes by name.
  - Hack2skill: age range, free tickets, registrations.
  - Luma: place, time zone.
  - A malformed value becomes unknown instead of losing the listing. Old time-zone names are stored under their current names (Asia/Calcutta → Asia/Kolkata).
- **8.2–8.3 discovery.**
  - Filters `free`, `kind`, `country`, `open_to` and `include_invite_only` work in the CLI, the API, saved searches and the dashboard. A country can be a code or a name.
  - Profile preferences produce "may not be eligible" badges; they never hide a listing.
  - Sorting by newest, starts soonest and most participants.
  - "New since last visit" moves only when the dashboard or `logr list --mark-seen` says the user looked.
  - "Not interested", with undo.
  - Changes to prize, mode, location and team size are recorded; alerts stay about dates.
  - The organizer's time is shown next to the converted one.
- **8.4 added by hand and suggestions.**
  - Hand-added listings are private (`logr add`, the API, the dashboard) and get reminders, the calendar and the feed.
  - Suggestions are capped per user and go to an admin queue with duplicate warnings, approve, reject with a reason, and take-down.
  - Export, import and account deletion cover both.
  - Two leaks were found and fixed: a "deadline moved" alert about someone else's private listing, and `logr show` reading another owner's listing.
- **8.5 sources.** Hack Club, MLH, HackQuest and HackerEarth are built from pages recorded once on 4 December 2026 (robots.txt checked) and stay off until `LOGR_SOURCES` names them. HackQuest reads only its first page of 9, because robots.txt disallows `/api/`.
- **Tests.**
  - The browser test now waits for lists that reload instead of racing them (its steps 4 and 27).
  - The signed-in listings request stays at 9 SQL statements; the tracked list stays at 10 or fewer.
- **Not verified:** v3 data on a live sync (only on recorded payloads), and `--free --open-to student` on real data, since `demo.db` has no v3 facts.
- **Review.** Two adversarial reviewers (security, correctness) proved 16 bugs, each with a test that failed first; a fixer agent fixed them, and each fix was checked by reverting it (the fixer's 52 reverts, and 9 more by the lead). The ones that mattered:
  - A Google account's login is its email address, and approving its suggestion published that address. Credit is now off unless asked for, shows only a GitHub user name, and can be withdrawn after approval; the model drops anything that isn't a user name.
  - One malformed event failed its whole source's sync. Each event is now read on its own; one that can't be read is skipped, logged by source and id, and counted.
  - Two page patterns took time growing with the square of the page (2.8 s for 144 KB). They are linear now, and a response over 10 MiB is refused.
  - An old time-zone name (HackerEarth's `Canada/Pacific`) could stop the whole catalog loading on a machine without the legacy names. Old names are stored under current ones, and an unknown zone becomes "not stated".
  - An invite-only event showed by default when its twin from another source was the merged listing's main copy. A merged listing now takes the facts its main copy lacks from its twins, and is invite-only if any copy is.
  - Also fixed: Unstop "students and freshers" read as professionals only; MLH undergraduate-only also counted graduates; HackerEarth raised a "source broken" alert on days with no hackathon; your own listing sorted last under "newest"; dates at the calendar's ends gave 500s; source text wasn't capped; import kept fields `logr add` refuses and unchecked profile values; the data download left out hidden listings.
  - `logr.catalog` didn't import on Python 3.11 (a dataclass default 3.11 refuses). The lead's earlier suite runs were on 3.12 and missed it; the suite now runs on 3.11, 3.12 and 3.13.
- **Owner decisions:** whether a Google user can ever be credited (by display name); a one-off scrub of `suggested_by` if Phase 8.4 ran anywhere before this fix (stored emails are hidden on read but stay in the stored JSON); the 10 MiB response cap and 20 themes per listing.

**Agents:**
- (a) model v3 and parsers;
- (b) new sources;
- (c) filters and discovery in the API and CLI;
- (d) dashboard, including the suggestion review queue.

**Done when:**
- On live data, Unstop listings show eligibility and fees.
- `--free --open-to student` returns a plausible set.
- A suggestion moves through review into the catalog.
- A hackathon added by hand gets reminders.

### Phase 9: Alerts, tracking depth and shared workspaces

**9.1 Saved-search alerts and digests**
- Each saved search gets an `alert` setting: `off`, `instant`, `daily` or `weekly`.
- New listings that match are sent as one digest per user per period.
- The notification pass must also visit users who track nothing (`notify.py:404`).
- Emails in a pass share one SMTP connection, and large instances send in batches.

**9.2 Shared workspaces:** see §4.

**9.3 Notification controls and channels**
- **Controls:**
  - quiet hours, which never hold a reminder past its deadline;
  - per-hackathon mute;
  - routing by message kind;
  - HTML email with `List-Unsubscribe`;
  - calendar alarms built from `remind_offsets` (`ics.py:29`).
- **New channels:** ntfy and a generic or Slack-compatible webhook. Web push comes after 9.5.

**9.4 Tracking depth**
- **New statuses:** `applied`, `accepted`, `waitlisted` and `rejected`.
- **Submission links:** demo, deck and submission URL.
- **Outcome:** placement, prize won and payout status.
  - A reminder fires when a prize hasn't arrived 30 days after results.
  - A "results are out" alert comes from Devpost's `winners_announced`.
- **Housekeeping:**
  - archive finished hackathons;
  - untrack moves a hackathon to the trash for 30 days, with undo;
  - notes and to-dos can be edited.
- **Two small fixes:**
  - multi-line notes rendering as extra entries (`TrackingPanel.tsx:20-30`);
  - teammate names containing "/" (`api/tracking.py:86`).

**9.5 Portfolio, stats and the installable web app**
- `logr portfolio -f md|json`.
- A Stats page.
- PWA: a manifest and a service worker for reading "My hackathons" offline.

**Phase 9 contract** (built first; the four agents build on it and add no migration step):
- **Migration step 7** holds all of Phase 9's schema.
  - The tracking tables (`tracked`, `tracked_status_history`, `tracked_team`, `tracked_checklist`) are keyed by `scope_id` instead of `user_id`: `u:<user_id>` or `w:<workspace_id>`, the same form as `hackathons.owner`. Existing rows became `u:<their user_id>`; ids and order are kept.
  - Notes are rows: `tracked_notes(id, scope_id, uid, author_id, text, created_at, edited_at)`. The old `tracked.notes` text was split into one row per `[YYYY-MM-DD HH:MM UTC]` entry (a note with line breaks stays one entry), and the column is gone. `Tracked.notes` still renders the same text, so the API is unchanged.
  - New columns, all NULL until set: `tracked.demo_url, deck_url, submission_url, placement, prize_won, payout_status ('pending'|'paid'), results_at, archived_at, deleted_at`; `tracked_checklist.assignee_id`; `saved_searches.alert` (`off` by default, or `instant`, `daily`, `weekly`) and `alert_sent_at`.
  - New tables: `workspaces`, `workspace_members` (role `owner`, `editor` or `viewer`), `workspace_invites` (only the token's hash; `max_uses` NULL means unlimited), `workspace_events`, and `tracked_mutes(user_id, scope_id, uid)`.
- **`logr.scopes`**:
  - `Scope.user(id)`, `Scope.workspace(id)` and `Scope.parse(key)`, with `.key` giving the `scope_id`.
  - `Role` is ordered viewer < editor < owner.
  - `scope_for(db, user_id, workspace_id, need)` is the one authorization check. `None` means the user's own board. For a workspace, a non-member (or workspaces turned off) gets `NotFound`, answered with 404; a member below `need` gets `Forbidden` (403).
  - Also `members_of`, `workspaces_of`, `scopes_of` (own board first, then workspaces) and `recipients(scope)` (who hears about a scope).
  - `workspaces_enabled()` reads `LOGR_WORKSPACES`. `logr serve` and `logr daemon` refuse a bad value.
- **Tracker**: `Tracker(db, scope, *, actor_id=None, migrate=True)`. The actor defaults to a personal scope's user. A workspace tracker needs an actor to write notes, which record their author.
- **Reminders and the calendar feed** go over `scopes_of(user)`. Every member collects a workspace's reminders; a hackathon on two of a user's boards gives one message and one set of events. Agent (a) adds mutes and quiet hours on top.
- **Export** is format version 2 (notes as rows, the new columns). Import still reads version 1. Only the user's own board is exported.
- **Account deletion**:
  - removes memberships and mutes;
  - sets the user's notes in workspaces to author `(deleted)` and unassigns their to-dos;
  - deletes a workspace left with no members (`userdata.delete_workspace`);
  - makes someone owner of a workspace left without one: the remaining member with the highest role who joined first.

**Agents:**
- (a) digests, controls and channels;
- (b) workspaces: back end and authorization;
- (c) tracking depth and portfolio;
- (d) dashboard: workspace switcher, sharing UI and PWA.

**Done when:**
- A daily-alert search sends exactly one digest after a sync that adds matches, and none otherwise.
- The workspace checks in §4 pass.
- The 30-day payout reminder fires.
- Lighthouse reports the dashboard as installable.

**Status of Phase 9:** built by a contract agent, then four agents in parallel, then a merge agent that wired the parts together; reviewed by two adversarial reviewers, whose findings a fixer agent fixed. Every test was seen failing before its fix and checked by reverting the fix (the agents' own reverts, and 21 more by the lead).
- **9.0 contract:** migration step 7 holds all of Phase 9's schema; tracking rows belong to a scope (`u:<user>` or `w:<workspace>`); `scopes.scope_for` is the one authorization check (a non-member gets 404, never 403). The export format is version 2, and version 1 files still import.
- **9.1 + 9.3 alerts and channels:**
  - saved-search alerts off/instant/daily/weekly, sent as one digest per period (08:00 local time; weekly on Monday), none when nothing matches;
  - quiet hours that never hold a reminder past its deadline, per-member mute, routing by kind;
  - HTML email with one-click unsubscribe (RFC 8058);
  - ntfy and webhooks through `logr.netguard`, an SSRF guard Phase 10 reuses.
- **9.2 workspaces:** owner/editor/viewer roles, invites by link or email, "Move to workspace…", to-do assignees, an activity log, the switcher, `logr ws` and `--ws` on every tracking command.
- **9.4 tracking depth:** statuses applied/waitlisted/accepted/rejected, submission links, outcome, archive, a 30-day trash with restore, editable notes and to-dos, payout and "results are out" alerts (each once), `logr portfolio`.
- **9.5:** a Stats page and `logr stats`; an installable app whose service worker keeps each user's "My hackathons" for offline reading and deletes it on sign-out, on a change of user, or when the server refuses the board.
- **Merging found:**
  - muted hackathons still sent payout alerts;
  - a removed member kept a board's offline copy;
  - an empty cache left after sign-out made the browser test fail 1 run in 3;
  - the offline loader ignored the switcher.
- **The review found (proved, then fixed):**
  - one member could wipe a workspace's tracking of a listing they had added by hand. Such a listing now belongs to the workspace once it tracks it, and deleting a listing never deletes another board's tracking;
  - a slow server could hold a webhook request for hours: there is now a hard deadline over the whole request, including DNS and TLS;
  - owner checks ran outside their transaction;
  - a removed member could rejoin through an old link;
  - queued alerts went out after a mute, untrack or removal;
  - editors could delete a hackathon for good: that now needs the workspace's owner;
  - invitation emails had no per-recipient cap;
  - unsubscribe tokens leaked their kind by length;
  - the calendar feed dropped a workspace's copy of a hackathon also tracked personally;
  - the feed alarmed for other members' to-dos;
  - new members got "moved" alerts from before they joined;
  - "results are out" missed non-Devpost copies;
  - editing a to-do re-sent its reminder;
  - quiet hours ended early in a repeated DST hour;
  - a workspace board went over its statement budget;
  - the portfolio's Markdown let GitHub auto-link titles;
  - a digest that couldn't be delivered still used up its period.
- **Budgets:** a personal tracked list is 9 statements and a workspace board 10 (limit 10); stats are 7 (8 for a workspace).
- **Not verified:**
  - real SMTP, ntfy, Slack and DNS (all mocked);
  - how mail clients render the HTML part or act on the unsubscribe headers;
  - Lighthouse (not installed; `web/scripts/pwa-check.mjs` checks the installable criteria instead);
  - mobile layout.
- **Owner decisions:**
  - digest time (08:00, Monday);
  - private addresses are refused for ntfy and webhooks even with `LOGR_NOTIFY_ALLOW_HTTP`;
  - a hand-added listing becomes the workspace's once it tracks it (the person who added it loses it from their own board if they leave);
  - one owner per workspace;
  - the activity log is never pruned;
  - payout and results alerts still come for archived hackathons;
  - results alerts rarely fire because Devpost is synced only for open and upcoming events;
  - no dashboard editor yet for workspace-owned listings (API and CLI only);
  - rate-limit counters stay in memory.

### Phase 10: Ingestion and recommendations

**10.1 Extractor** (design in §5)
- `POST /api/ingest {text | url}` returns a draft with a confidence level and quoted evidence for each field.
- The user confirms or edits the draft, and it is saved as a hackathon added by hand (8.4). From there the user can suggest it for everyone.
- CLI: `logr add --from URL` or `--from -`.

**10.2 Inputs**
- **Pasted text:** for LinkedIn. Logr never fetches LinkedIn.
- **URL:** fetched by Logr itself, with an **SSRF guard**, which is critical on a public server:
  - http(s) only;
  - private, loopback, link-local and metadata IPs refused after DNS resolution and again after every redirect;
  - 2 MB and 10 seconds at most.
- **Forwarded email:** IMAP polling with the stdlib, using a per-user plus-address.
- **Browser "save to Logr" button:** an MV3 extension that uses personal access tokens (`api_tokens` table, `Authorization: Bearer`, revocable in Settings).

**10.3 Hack2skill rounds.** When a Hack2skill event is tracked, the extractor reads its public page and re-checks it weekly.

**10.4 Recommendations without an LLM.** A "For you" sort scores listings on:
- your skills;
- themes you engaged with before;
- eligibility fit;
- prize;
- mode and region;
- minus similarity to listings you dismissed.

Evaluation: hold out your last 10 tracked hackathons and see how many land in the top 10, against a sort by deadline.

**Done when:**
- The extractor meets §6 on the chosen provider and model.
- Nothing is saved without the user's confirmation.
- Every SSRF test case is refused.
- Budget limits stop extraction when they are reached.
- Recommendations beat the deadline sort.

**Status of Phase 10:** built by a contract agent, then four agents in parallel (the AI-model client and extractor; the ingestion API, CLI and dashboard; tokens, forwarded email and the browser extension; Hack2skill rounds and "For you"), then a merge agent for the one clash between two of them. Two adversarial reviewers (security, correctness) found 15 problems, each proven by a failing test; a fixer fixed them, and every fix was checked by reverting it (the agents' 40+ reverts, and 4 more by the lead).
- **10.1 extractor:**
  - an OpenAI-compatible client (OpenRouter, NVIDIA NIM, any other) that finds the strictest JSON mode the server accepts and remembers it;
  - Logr, not the model, converts every date to UTC;
  - every quoted piece of evidence is checked against the text, and a missing one drops that field to low confidence;
  - a monthly budget and a daily cap per user, checked and reserved in one transaction;
  - `logr llm status|test`, an admin section, and the provider named on the privacy page.
- **10.2 inputs:** pasted text or a link becomes a draft you review (each field shows its confidence and quote); nothing is saved without a confirming call. Forwarded email (a personal address, only from your confirmed addresses). Personal access tokens, allowed on four routes only. The "Save to Logr" extension (it never fetches LinkedIn; it sends only selected text).
- **10.3 Hack2skill rounds:** read weekly from tracked events' pages through the extractor, with back-off; a moved round alerts, a first appearance doesn't.
- **10.4 "For you":** no AI model; explainable (1 to 3 reasons per listing).
- **Merging found:** the extension's review link opened nothing (now it opens its draft); two agents had each written their own draft step (now one).
- **The review found (proved, then fixed):**
  - a hostile page or robots.txt could freeze the server: quadratic HTML parsing, a robots.txt wildcard pattern that took minutes, deeply nested JSON that caused errors;
  - two concurrent requests could both pass the daily cap;
  - a one-character quote counted as evidence;
  - part of an API key could reach the logs;
  - page shortening could drop the real date line; an over-large robots.txt made Logr refuse a whole site;
  - drafts ignored a changed timezone; email forwarded as an attachment gave no text; a mail server without MOVE failed the message;
  - a link with a password in it was stored and sent to the provider;
  - a provider answer without token counts cost nothing; a reworded and moved round was kept twice.
- **Not verified:**
  - any real AI provider (none was called; model quality against the targets in §6 needs the evaluation run on candidate models, which costs money);
  - a real Hack2skill page (it may need JavaScript);
  - a real IMAP server, and the extension in a real browser.
- **Evaluation:** "For you" put the held-out hackathons in the top 10 for 47 of 80 on 8 made-up users, against 29 of 80 for the deadline order; the demo database has too little history to evaluate.
- **Owner decisions:**
  - which model to use (run `scripts/eval_extractor.py` on 2 or 3 candidates);
  - Hack2skill's permission is still not asked, and its rounds default to Asia/Kolkata;
  - a user at their daily cap can tell whether someone else submitted the same text (cache hits skip the cap);
  - cached results keep a deleted user's quoted text up to 14 days;
  - "For you" with a workspace selected may use the workspace's tracking;
  - the email "move to folder" option keeps mail the privacy page says is deleted;
  - local mode also accepts mail from your own notification address;
  - 30 page fetches per user per hour;
  - drafts kept 30 days, even if discarded;
  - robots.txt answering 401 or 403 refuses the site (stricter than RFC 9309 on purpose).

**Phase 10 contract** (the shared foundation; the four parts below build on it in parallel and add no migration step):
- **Schema, migration step 8** (all of Phase 10's):
  - `api_tokens(id, user_id, name, token_hash UNIQUE, prefix, created_at, last_used_at, expires_at, revoked_at)`;
  - `llm_usage(id, user_id NULL, at, purpose, base_url, model, json_mode, input_tokens, output_tokens, cost_usd, cached 0|1, outcome)`;
  - `llm_cache(key PK, result, created_at)`, keyed by `extract.cache_key`;
  - `llm_formats(base_url, model, json_mode, recorded_at, PK(base_url, model))`;
  - `ingest_drafts(id, user_id, created_at, source_kind text|url|email|extension, source_url, input_sha256, draft, status pending|saved|discarded, saved_uid)`;
  - `ingest_mailboxes(user_id PK, address_token UNIQUE, created_at)`;
  - `ingest_messages(user_id, message_id, received_at, draft_id, PK(user_id, message_id))`;
  - `round_checks(uid PK, last_checked_at, next_check_at, last_outcome)`.

  Account deletion deletes a user's tokens, drafts, mailbox and message ids, and sets `llm_usage.user_id` to NULL (`migrations.USER_FORGOTTEN`), so the monthly budget still counts the cost. The export (still version 2) adds `ingest_drafts` and `api_tokens` (names and dates, never hashes) for the user to read. `logr prune` applies the ages in `limits.py`: drafts and message ids 30 days, cache 14 days, usage anonymized after 35 days and deleted after 400, revoked or expired tokens 30 days after, and `round_checks` of listings that no longer exist.
- **Extraction** (`logr.extract`):
  - `Extraction` is the model's answer (flat, every field nullable, `Value[T]` with confidence and evidence, `DateValue` in the event's local time);
  - `strict_schema()`; `cache_key(model, text)`;
  - `to_draft(extraction, input_text, user_tz, now, *, source_url, truncated) -> Draft` converts dates with `zoneinfo`, checks every quote, and maps to `manual.ListingFields`;
  - `Draft.listing_fields(**edits)` is what a confirmed draft saves with `manual.add`;
  - the `Extractor` protocol is `extract(text, *, source_url, user_tz, now, purpose, user_id) -> Draft`, raising `ExtractorUnavailable(reason)` or `ExtractorError`;
  - `get_extractor(db, config=None)`; `FakeExtractor` for tests.
- **Inputs:**
  - `pagetext.page_text` / `html_to_text` turn a page into text;
  - `pagetext.cap_input(text, max_tokens)` returns `(text, truncated)`;
  - `netguard.fetch(url, *, max_bytes, timeout, accept, check) -> Page` is the SSRF-guarded GET, re-checking every hop;
  - `ingest_policy.fetch_text(url) -> (final_url, text)` adds LinkedIn refused, robots.txt and bot walls, and raises `CantFetch` / `PasteInstead` with a message for the user.
- **Settings:** `llmconfig.load() -> LLMConfig | None` (checked at start); limits are in `logr.limits` (`INGEST_*`, `API_TOKEN*`, `LLM_*`).
- **Who builds what:**
  - (a) builds the OpenAI-compatible client behind `get_extractor`, recording `llm_usage`, `llm_cache` and `llm_formats`;
  - (b) builds `POST /api/ingest`, confirming a draft, and `logr add --from`;
  - (c) builds IMAP plus-addresses (`ingest_mailboxes`, `ingest_messages`), personal access tokens (`api_tokens`, stored only as a hash) and the extension;
  - (d) builds Hack2skill rounds (`round_checks`, purpose `round_check`, `user_id` None) and "For you".
- **Rules for all four:**
  - never store the input text, only `input_sha256` and the draft;
  - never send a user id to the provider;
  - fetch only through `ingest_policy`;
  - nothing is saved until the user confirms.

---

## 4. Shared workspaces (Phase 9.2)

**The option, at two levels:**
- **Deployment:** `LOGR_WORKSPACES=on|off`. On by default in OAuth mode; off in local mode, which has one user.
- **User:** each user has a personal board ("Just me") and can join any number of workspaces. When you track a hackathon you choose where it goes. A personal hackathon can later be moved into a workspace, taking its notes and to-dos with it.

**What a workspace is:** a shared board for a team that may enter many hackathons together. It has a name, members, and the hackathons it tracks.

| | Shared by the workspace | Kept per member |
|---|---|---|
| Status (registered, submitted…) | ✓ (the team's status) | |
| Notes (with author), to-dos (with assignee and due date), repo, demo and submission links, outcome | ✓ | |
| Notification channels, quiet hours, mute | | ✓ |
| Reminders | Deadlines go to every member who hasn't muted them. A to-do reminder goes to its assignee, or to everyone if it's unassigned | |
| Calendar feed | | ✓ (each member's feed includes their workspaces; this can be turned off) |

**Roles:**
- **owner:** members, invites, renaming, deletion, and transferring ownership;
- **editor:** status, notes and to-dos;
- **viewer:** read-only.

An owner can't leave without handing ownership to someone else.

**Invites:**
- **By link:** the link expires after 7 days, can be single-use or multi-use, and the owner can revoke it.
- **By email:** the inviter must have a verified email and is rate-limited (7.2).
- **On joining:** a new member's account becomes visible to the other members, so a teammate name can point at a real user.

**Activity log:** a `workspace_events` table records who changed a status, added a note or completed a to-do. It appears on the hackathon page and can be included in digests.

**Schema** (a migration from 6.3):
- **Owner scope:** tracking tables replace `user_id` with `scope_id`, which is either `u:<user_id>` or `w:<workspace_id>`. A one-line backfill handles existing rows.
- **New columns:** notes get `author_id`; to-dos get `assignee_id`.
- **New tables:** `workspaces`, `workspace_members(workspace_id, user_id, role)`, `workspace_invites` and `workspace_events`.
- **Code:** `Tracker` takes a `Scope` object instead of `user_id`.

**Authorization:**
- Every tracking query is filtered through one function, `scope_for(user, workspace_id, need=role)`.
- A workspace the user isn't a member of returns **404, not 403**, so its existence isn't revealed.
- The access-control suite from 7.3 is extended to every workspace endpoint.
- Removing a member cuts their access at once, because sessions are checked on the server (7.1).

**API, CLI and dashboard:**
- **API:** `/api/workspaces`, `/api/workspaces/{id}/members`, `/api/workspaces/{id}/invites` and `/api/invites/{token}/accept`. Tracking endpoints take an optional `workspace_id`.
- **CLI:** `logr ws ls|create|invite|join|leave`, plus `--ws NAME` on `track`, `mine`, `mark` and `todo`.
- **Dashboard:**
  - a workspace switcher in the navigation;
  - member avatars on board cards;
  - a "Move to workspace…" action;
  - a Members tab.

**Limits:** 20 members per workspace and 10 workspaces per user, both configurable.

**Done when:**
- Two users in a workspace see the same board, and a status change by one appears for the other.
- Both get the deadline reminders, and only the assignee gets the to-do reminder.
- A viewer's edit is refused.
- A non-member gets 404 on every workspace endpoint.
- A removed member loses access immediately.
- Moving a personal hackathon into a workspace keeps its notes and to-dos.

---

## 5. LLM extractor that works with any provider (Phase 10.1)

**Client**
- **Protocol:** plain OpenAI-compatible Chat Completions (`POST {base_url}/chat/completions`), called through Logr's existing `httpx`. This adds no dependency, so Logr still depends only on httpx and pydantic.
- **Providers it covers:** OpenRouter, NVIDIA NIM (hosted or self-hosted), OpenAI, vLLM and Ollama.

**Configuration** (Settings → Admin, or environment variables)

| Variable | Purpose |
|---|---|
| `LOGR_LLM_PROVIDER` | `openrouter`, `nim` or `custom`. A preset that fills in the defaults below |
| `LOGR_LLM_BASE_URL`, `LOGR_LLM_API_KEY`, `LOGR_LLM_MODEL` | The endpoint, its key and the model |
| `LOGR_LLM_JSON_MODE` | `auto` (default), `json_schema`, `guided_json`, `json_object` or `prompt` |
| `LOGR_LLM_EXTRA_BODY` | JSON merged into every request, for provider-specific options |
| `LOGR_LLM_PRICE_IN_PER_M`, `LOGR_LLM_PRICE_OUT_PER_M` | Used for budget accounting when the provider doesn't return a cost |
| `LOGR_LLM_BUDGET_USD` (monthly), `LOGR_LLM_USER_DAILY` | Spending caps (default $10 a month, 10 extractions per user per day) |

**What the presets set:**
- **openrouter:**
  - `response_format: {type: "json_schema", json_schema: {name, strict: true, schema}}`;
  - `provider: {require_parameters: true, data_collection: "deny"}`, so requests never go to an endpoint that would ignore the schema or keep user data;
  - spending is read from `usage.cost`.
- **nim:**
  - first `response_format` with `json_schema`;
  - if the server rejects that, `guided_json`: top-level on current NIM, under `nvext` on older versions.

  The format that works is recorded for each (base URL, model) pair.

**Structured output, in auto mode.** Logr tries each format in turn and remembers the first that works:
1. `json_schema` (strict);
2. `guided_json`;
3. `json_object` with the schema in the prompt;
4. prompt only, taking the first JSON object in the reply.

Whichever format succeeds:
- **Logr validates the reply with pydantic.** OpenRouter's docs say strict mode isn't enforced by every endpoint.
- **One repair attempt** sends the validation errors back to the model.
- **Reasoning text is removed** before parsing: `<think>…</think>` blocks and `reasoning` fields.

**Schema.** Generated from pydantic, then adjusted for strict mode:
- every property is required;
- a field that may be missing is typed as either its value or null;
- `additionalProperties: false`;
- no `format` or minimum/maximum keywords, which some providers reject.

Keep it flat, at most about 40 fields and 3 levels deep. Smaller open models get worse with deeper schemas.

**Model output (`Extraction`), mapped to `Hackathon` by Logr's code**
- **Validity check:** an `is_hackathon` flag plus a reason.
- **Nullable fields:** every field can be null, and null is required when the text doesn't state the value.
- **Each date** carries:
  - `local` (`YYYY-MM-DD HH:MM` or a date);
  - `date_only`;
  - `tz` (IANA);
  - `tz_source` (`stated`, `inferred_from_location` or `unknown`);
  - `evidence` (a verbatim quote).
- **Confidence:** `high`, `medium` or `low` per field.
- **Logr's own checks:**
  - It converts each date to UTC with `zoneinfo`; a date-only value or an inferred zone is marked approximate.
  - It checks every evidence quote against the input. If the quote isn't found, the field drops to `low` confidence.
  - The model never decides the final UTC time. This guard matters even more with smaller open models.

**Prompt.**
- **System prompt:** fixed instructions and 3–4 short examples, identical on every request. Providers that cache repeated prompt beginnings (vLLM and NIM do) can then reuse it. Nothing relies on that caching.
- **User message:** today's date, the user's timezone, the source URL, and the content inside delimiters labelled as untrusted data.
- **Request settings:** temperature 0. `max_tokens` is 2,000, and can be raised for reasoning models. Timeout is 60 seconds. 429 and 5xx responses are retried with backoff, as in `logr/http.py`.

**Input.**
- HTML is converted to text, keeping JSON-LD and `<time datetime>` values, which often hold exact dates.
- Input is capped at `LOGR_LLM_MAX_INPUT_TOKENS` (default 24k). Never truncate silently: keep the sections around the dates and say in the draft that the page was shortened.

**Choosing a model.** This is the owner's call and should be made with the evaluation set. Run the same 30–50 labelled samples (LinkedIn posts, club pages, Hack2skill pages and emails, including Hindi and other non-English posts) against 2–3 candidates, and record accuracy, cost and response time.

A candidate must:
- **Structured output:** support it on the chosen endpoint (OpenRouter shows this per provider endpoint on each model page).
- **Context:** handle at least 32k tokens.
- **Accuracy:** meet the targets in §6.

An optional `LOGR_LLM_FALLBACK_MODEL` takes over when validation fails twice, or when every date comes back with low confidence.

**Cost.** Input tokens × input price plus output tokens × output price.

| Input | Typical input tokens | Typical output tokens |
|---|---|---|
| LinkedIn post | ~3.5k | ~0.8k |
| Event page | ~12k | ~1.2k |

Reasoning models add their reasoning tokens to the output. Cost is recorded per request (from OpenRouter's `usage.cost`, or tokens × the configured prices) and shown on the admin page.

**Guardrails for a public deployment.**
- **Who can use it:** only users with a verified email.
- **Caps:** per-user daily caps and the monthly budget. When the budget runs out, the feature pauses and tells the admin.
- **Cache:** results are cached by the SHA-256 of the input, so repeating an extraction is free.
- **Other limits:** the model gets no tools. Output must match the schema, and the user confirms before anything is saved.
- **Disclosure:** the privacy policy names the LLM provider, and the paste box says the content is sent to it.

**Tests.** Recorded provider responses for each JSON mode:
- the fallback after a 400 "unsupported";
- removing reasoning text;
- a repair after invalid JSON;
- a missing evidence quote;
- the budget being reached;
- every SSRF case.

---

## 6. Measurable success criteria

| Area | Target | How it's measured |
|---|---|---|
| Availability | 99.5% a month for the web app and API | External uptime check on `/api/health` |
| Listings API | `GET /api/hackathons` (cached, 1,000 listings) at 50 requests per second on 2 vCPU: p50 ≤ 40 ms, p95 ≤ 120 ms, p99 ≤ 250 ms | k6 or locust (7.7) |
| Tracked API | `GET /api/tracked` with 50 tracked: p95 ≤ 100 ms, ≤ 10 SQL statements | Statement-count test |
| Dashboard | LCP ≤ 2.5 s, INP ≤ 200 ms, CLS ≤ 0.1 on mobile with 4G throttling | Lighthouse CI in the e2e job |
| Reminders | 99% sent within 15 min of their scheduled time. No tracked deadline goes without a reminder in the regression suite | `notify_sent` compared with scheduled times |
| Freshness | Each enabled source synced within 24 h on 99% of days. A shape change is detected within one sync | `sync_runs` plus field coverage |
| Security | ZAP baseline: 0 high findings. Access-control suite: 0 failures. SSRF suite: 0 failures | CI |
| Extractor | ≥ 95% of dates correct to the minute and timezone. ≥ 98% of absent dates returned as null. Title and URL exact ≥ 95%. Monthly budget never exceeded | Labelled evaluation set (§5) |

---

## 7. Open questions for the owner

1. **Launch size and budget.** How many users do you expect, and what monthly hosting budget? The single-VM SQLite plan holds until the rule in 7.7 is met.
2. **Free or commercial?** MLH's ToS forbids commercial use, and every permission request (7.5) should say which Logr is.
3. **Sign-up at launch.** The plan starts invite-only and opens after Phase 8. Is that acceptable?
4. **Which provider and models to evaluate first** (for example, two OpenRouter models and one NIM model). The evaluation in §5 picks among them.

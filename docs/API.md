# Logr HTTP API (Phase 4 contract)

The web dashboard and any other client talk to this API. `logr serve` runs it with FastAPI. The JSON API lives under `/api`, and the built dashboard (`web/out`) is served at `/`.

## Conventions
- **JSON everywhere.** Timestamps are ISO-8601 UTC with a `Z` suffix, e.g. `"2026-12-04T22:00:00Z"`.
- **Errors** look like `{"detail": "message"}`. The status codes are 400 (bad input, or a size limit reached), 401 (login needed), 403 (forbidden), 404 (unknown uid, search or todo), 413 (request body over 1 MiB), 422 (validation: `{"detail": [{"type", "loc", "msg"}]}`, at most 25 entries, and never the rejected value; ids in a URL must be 1 to 2^53, and `within` 0 to 36500 days) and 429 (rate limited, with `Retry-After` in seconds). A date off either end of the calendar (say `0001-01-01T00:00:00+23:59`, which is in year 0 in UTC) is a 400, like any bad date.
- **Rate limits** (`logr.api.ratelimit`, in memory). Per client address: sign-in redirects and callbacks (`GET /api/auth/*`) 30 per 10 minutes, other reads 1200 a minute, writes 600 a minute (everyone behind one address together, signed in or not). Per session (per address when signed out): writes 120 a minute. Per user: test notifications 5 an hour, confirmation emails 3 an hour, invites 50 an hour, emailed invites 10 an hour. Per address invited by email: 3 a day from all inviters together.
  - The client address comes from `X-Forwarded-For` only when the connection is from `LOGR_TRUSTED_PROXIES`. An IPv6 client counts by its /64 network (one home connection or server has all of those addresses); an IPv4-mapped IPv6 address counts as its IPv4 address.
  - The session is the `logr_session` cookie the request is signed in with (the last one, if a request sends several), and only if it is a real session: a made-up cookie counts as signed out.
  - At most 50,000 keys are kept; past that the least recently used are forgotten.
- **Size limits** (`logr.limits`, per user; 400 with the limit in the message): 500 tracked hackathons; per tracked hackathon, notes up to 2000 characters each and 50000 in all, 100 to-dos of up to 500 characters, 50 teammates; 50 saved searches; repo URL 500 characters; a preference value 1000 characters; 20 profile skills of up to 40 characters; 2000 hidden ("not interested") listings. Each tracked hackathon keeps its latest 100 status changes; older ones are dropped.
- **Request bodies** are at most 1 MiB (`logr.api.bodylimit`); a bigger one gets 413 before the route runs (by `Content-Length`, or as soon as a chunked body passes the limit). `deploy/Caddyfile` sets the same limit.
- **Caching.** Every `/api` response is `Cache-Control: private, no-store` unless the route sets its own: most answers are someone's own data, and no shared cache may keep them. The routes with their own are the conditional GETs below, `GET /api/calendar.ics` (`private, max-age=300`), and the export and health checks (`no-store`).
- **A uid contains a colon**, e.g. `unstop:1794479`. In paths it is URL-encoded (`unstop%3A1794479`); the server accepts the raw colon too.
- **CSRF.** Every non-GET request must carry the header `X-Requested-With: logr`; without it the server returns 403. Browsers can't add this header cross-site without CORS, and the API sends no CORS headers.
- **Times are UTC.** The API never formats dates for display. The client renders them in the user's `tz` preference, falling back to the browser's timezone.
- **Conditional GETs** (Phase 7.7, `logr.api.etag`).
  - `GET /api/hackathons`, `GET /api/hackathons/{uid}` and `GET /api/tracked` send a weak `ETag`: a hash of the body, leaving out the listing's `now`. Sending it back in `If-None-Match` gets `304` with no body if nothing changed.
  - `Cache-Control` is `private, no-cache` when signed in and `no-cache` when signed out, always with `Vary: Cookie`.
  - Browsers do all this on their own. See `docs/PERFORMANCE.md`.

## Auth
Two modes, chosen by `LOGR_AUTH`:
- **`local`** (default). There is no login; every request acts as user `local`. This is the same user the CLI uses, so CLI and web share tracking data. `GET /api/me` returns that user.
- **`oauth`.** Users sign in with GitHub and/or Google. These are configured with `LOGR_GITHUB_CLIENT_ID`/`LOGR_GITHUB_CLIENT_SECRET` and `LOGR_GOOGLE_CLIENT_ID`/`LOGR_GOOGLE_CLIENT_SECRET`, plus `LOGR_SESSION_SECRET` (required) and `LOGR_BASE_URL` (e.g. `https://logr.example.com`, used to build callback URLs). User ids are `github:<numeric id>` and `google:<sub>`.
  - The session cookie `logr_session` is HttpOnly, SameSite=Lax, and Secure when `LOGR_BASE_URL` is https. It holds a random token; the server stores only its SHA-256 (`sessions` table, `logr/accounts.py`). A session ends after 14 days without use, after 90 days in any case, at logout, when the user signs out everywhere, or when an admin disables the user. Each sign-in issues a new token and ends any session the browser already had.
  - **Sign-up policy** (`LOGR_SIGNUP`) decides who may create an account: `invite` (default; needs an admin's invite code), `allowlist` (`LOGR_SIGNUP_ALLOW`: user ids, verified Google emails, or `@domain`), `open`, or `closed`. Admins and existing users can always sign in, unless disabled.
  - Hackathon browsing is public. Tracking, saved searches and preferences need a signed-in user and return 401 otherwise.
  - Admins are the comma-separated user ids in `LOGR_ADMINS`. In `local` mode the local user is an admin.

| Method & path | Body | Response |
|---|---|---|
| `GET /api/me` | — | `{"user": User \| null, "auth_mode": "local"\|"oauth", "providers": ["github", ...], "is_admin": bool, "signup": "invite"\|"allowlist"\|"open"\|"closed"\|null}` (`signup` is null in local mode) |
| `GET /api/auth/{provider}/login?next=/path&invite=CODE` | — | 302 to the provider. It stores a random `state`, `next` (which must be a relative path) and the optional invite code in a short-lived signed cookie. Unknown or unconfigured provider → 404. |
| `GET /api/auth/{provider}/callback?code=&state=` | — | Checks `state`, exchanges the code, fetches the profile and applies the sign-up policy. Admitted: creates or updates the user, starts a session and returns 302 to `next` (default `/`). Refused: 302 to `/?login_error=R` with no session, where R is `invite_required`, `invite_invalid`, `not_allowed`, `signup_closed` or `account_disabled`. A bad state → 400. |
| `POST /api/auth/logout` | — | 204: ends this session and clears the cookie |
| `POST /api/auth/logout-everywhere` | — | 204: ends every session of the signed-in user, this one included |
| `GET /api/me/sessions` | — | `{"sessions": [{"id", "created_at", "last_seen_at", "user_agent", "current": bool}]}`, most recently used first; empty in local mode. `last_seen_at` is updated at most every 10 minutes. |
| `DELETE /api/me/sessions/{id}` | — | 204: ends that session (and clears the cookie if it's this one). Another user's session id → 404. |

`User` = `{"id": str, "provider": "local"|"github"|"google", "login": str, "name": str, "avatar_url": str|null}`

### Personal access tokens (Phase 10.2)
For the "Save to Logr" browser extension (`extension/`) and scripts. Send `Authorization: Bearer logr_pat_...`.
- A token is checked in the database on every request: revoked, expired, unknown, or its account disabled (or, in local mode, any user but `local`) → **401** with `WWW-Authenticate: Bearer`. A request with a Bearer header never falls back to the session cookie.
- **It works only on these routes** (`logr.apitokens.TOKEN_ROUTES`): `GET /api/me`, `POST /api/ingest`, `GET /api/ingest/drafts`, `GET /api/ingest/drafts/{draft_id}`. Every other route answers **403** ("an access token can't be used for this: ..."), so a token can't read tracking, change settings, make more tokens or delete anything.
- Bearer requests need no `X-Requested-With` header (CSRF can't forge an Authorization header); the cookie still needs it.
- Writes are rate-limited per token user, like a session. `last_used_at` is updated at most once a minute.
- The server keeps the token's SHA-256 and its first 13 characters (`prefix`), never the token. Tokens are blanked in logs. At most 10 working tokens per user; expiry 1 to 366 days or none. Deleted with the account; revoked or expired ones are pruned 30 days later.

| Method & path | Body | Response |
|---|---|---|
| `GET /api/tokens` | — | `{"tokens": [ApiToken]}`, newest first; revoked ones aren't listed |
| `POST /api/tokens` | `{"name": str (1-60 chars, one line), "expires_days": int 1-366 \| null}` | 201 `{"token": "logr_pat_...", "api_token": ApiToken}`; the token is shown only here. 400 for an empty or multi-line name, a bad expiry, or past 10 working tokens. |
| `DELETE /api/tokens/{id}` | — | 204: revoked at once. Another user's or an unknown id → 404. |

`ApiToken` = `{"id", "name", "prefix", "created_at", "last_used_at": str|null, "expires_at": str|null, "expired": bool}`.
CLI: `logr tokens create NAME [--days N] [--user ID]`, `logr tokens ls`, `logr tokens revoke ID`.

### Forwarded email (Phase 10.2)
When the operator sets `LOGR_INGEST_*` (docs/DEPLOY.md), each user may turn on a private address `ingest+<20 hex>@<LOGR_INGEST_DOMAIN>`. `logr ingest-mail` (and the scheduler every 5 minutes, when the LLM is also set up) reads the mailbox over IMAP with TLS. An email is read only if: it was sent to a user's address (To, Cc, Delivered-To or X-Original-To); its `From` is exactly one address and it is one of that user's confirmed, not bounced, email addresses (in local mode also `notify_email`); the receiving server's topmost `Authentication-Results` doesn't say `dmarc=fail`; it is at most 1 MB; and its `Message-ID` hasn't been read for that user. Plain text is preferred, else the HTML as text; attachments are ignored. It becomes a draft (`source_kind` `email`) and the user gets an account notice on their routed channels; if it can't be read, a notice says so. Only the message id and the draft are kept, never the email. Each message is then marked read and deleted (or moved to `LOGR_INGEST_IMAP_DONE_FOLDER`); one bad message never stops the poll.

| Method & path | Body | Response |
|---|---|---|
| `GET /api/mailbox` | — | `{"available": bool, "address": str \| null, "created_at": str \| null, "senders": [str]}`; `available` false when the server doesn't read email; `senders` are the addresses mail must come from |
| `POST /api/mailbox` | — | Turns it on (idempotent): `Mailbox`. 409 when the server doesn't read email. |
| `POST /api/mailbox/rotate` | — | A new address; the old one stops working at once. 404 when off. |
| `DELETE /api/mailbox` | — | 204: off. Message ids already read stay until pruned. |

## Hackathons (public)
`ListingOut` is one hackathon as shown in a list, after cross-source merging:
```json
{
  "uid": "unstop:1794479", "title": "Inceptrix 3.0", "url": "https://...",
  "organizer": "…" , "mode": "online|offline|hybrid|unknown", "location": "Bangalore, Karnataka",
  "themes": ["AI"], "prize": "₹250,000", "prize_usd": 3000.0,
  "participants": 82, "team_size_min": 4, "team_size_max": 5, "image_url": "https://...",
  "source": "unstop", "sources": ["unstop", "devpost"],
  "also_listed": [{"uid": "devpost:32017", "source": "devpost", "url": "https://..."}],
  "registration_opens_at": "…Z", "registration_closes_at": "…Z", "submission_deadline": "…Z",
  "starts_at": "…Z", "ends_at": "…Z", "approx_fields": ["submission_deadline"],
  "next_deadline": {"label": "registration closes", "at": "…Z", "approximate": false} ,
  "tracked_status": "registered"
}
```
`next_deadline` is null when nothing is ahead. `tracked_status` is the current user's status for any uid in the merged group, or null when the hackathon isn't tracked or nobody is signed in.

| Method & path | Response |
|---|---|
| `GET /api/hackathons` | `{"items": [ListingOut], "total": int, "filter": Filter.to_dict(), "saved": str\|null, "now": "…Z"}` |
| `GET /api/hackathons/{uid}` | `HackathonDetail` or 404 |
| `GET /api/calendar?from=…Z&to=…Z&scope=tracked\|all` | `{"events": [CalendarEvent]}` |
| `GET /api/sync/status` | `{"runs": [{"source", "started_at", "finished_at", "fetched", "created", "updated", "enriched", "enrich_errors", "delisted", "error"}], "running": bool}` |
| `POST /api/sync` | Admin only (403 otherwise). Starts `logr sync` in a background thread and returns 202 `{"started": true}`, or 409 if one is already running. |

**Query parameters for `GET /api/hackathons`**
- Repeatable: `source`, `mode`, `theme`
- Single: `within` (days, float), `q`, `region`, `min_prize` (USD), `team_size`, `include_closed` (bool), `merge` (bool, default true), `saved` (name of a saved search, which the other params override), `sort` (`deadline`, `prize`, `newest`, `starts`, `participants` or `for_you`; default `deadline`), `limit` (default 50, max 500), `offset`
- Applying preferences: if the user has a `default_search` pref and the request has no filter params and no `saved` or `no_prefs=1`, it is applied, and `"saved"` in the response names it.
- `region` matches the location text (with city aliases: `bengaluru` finds "Bangalore"), the structured `place` (city or region), or a two-letter code for the place's country (`region=us` finds a San Francisco event).
- Phase 8.2-8.3 parameters are described in [Discovery](#discovery-phase-82-83) below.

**`HackathonDetail`** is `ListingOut` plus:
- `rounds`: `[{"name", "kind", "starts_at", "ends_at", "approximate"}]` (`approximate`, Phase 10.3: a Hack2skill round read from the event page without a time or a stated zone; every other source's rounds are exact)
- `date_changes`: `[{"field", "old_value", "new_value", "changed_at"}]`
- `first_seen_at`, `last_seen_at`, `delisted_at`
- `tracking`: `TrackedOut` or null

**`CalendarEvent`** is `{"uid", "title", "label", "at", "approximate", "kind": "deadline"|"round_end"|"start"|"end"|"todo", "tracked_status"}`.
- With `scope=tracked` (the default when signed in), events cover only tracked hackathons. Their deadlines are status-aware (`tracking.upcoming`), and todos are included.
- With `scope=all`, events cover every open listing's deadlines, starts and ends in the range.
- Both `from` and `to` are required, and the range can be at most 100 days.

## Tracking (signed in)
**`TrackedOut`**
```json
{"uid", "status", "added_at", "updated_at", "notes", "repo_url", "team": [str],
 "checklist": [{"id": int, "text": str, "done": bool, "due_at": "…Z"|null}],
 "next_action": {"label", "at", "approximate"}|null,
 "history": [{"old": str|null, "new": str, "changed_at": "…Z", "note": str|null}],
 "hackathon": ListingOut|null}
```
`next_action` is computed from the best record of the uid's merged group (see `logr mine`). `hackathon` is null if the listing has gone from the database.

| Method & path | Body | Response |
|---|---|---|
| `GET /api/tracked?status=…` (repeatable) | — | `[TrackedOut]`, sorted by next action (nulls last). Terminal statuses are included; the client groups them. |
| `POST /api/tracked` | `{"uid", "status"?}` | 201 `TrackedOut`, or 200 if it was already tracked; 404 if the uid isn't in the store |
| `PATCH /api/tracked/{uid}` | `{"status"?, "status_note"?, "repo_url"?}` (`repo_url: null` clears it) | `TrackedOut` |
| `DELETE /api/tracked/{uid}` | — | 204 |
| `POST /api/tracked/{uid}/notes` | `{"text"}` | `TrackedOut` |
| `POST /api/tracked/{uid}/team` | `{"name"}` | `TrackedOut` |
| `DELETE /api/tracked/{uid}/team/{name}` | — | `TrackedOut`, or 404 if that name isn't on the team |
| `POST /api/tracked/{uid}/todos` | `{"text", "due_at"?}` | 201 `TrackedOut` |
| `PATCH /api/tracked/{uid}/todos/{id}` | `{"done": bool}` | `TrackedOut` |
| `DELETE /api/tracked/{uid}/todos/{id}` | — | `TrackedOut` |

Any of these on a uid that isn't tracked returns 404.

### Tracking depth (Phase 9.4) and the portfolio (9.5)

Statuses, in pipeline order: `interested`, `applied`, `waitlisted`, `accepted`, `registered`, `team_formed`, `submitted`, `shortlisted`, then the outcomes `won`, `lost`, `rejected`, `withdrawn` (terminal: no reminders, `next_action` null). `applied`/`waitlisted` still hear about the event's start only once accepted; `accepted` acts like `registered`.

`TrackedOut` gains (all present, null when unset): `demo_url`, `deck_url`, `submission_url` (https only, at most 500 characters, like other user links), `placement`, `prize_won` (one line, at most 200 characters), `payout_status` (`"pending"`|`"paid"`|null), `results_at`, `archived_at`, `deleted_at` (…Z), and `note_entries`: `[{"id", "text", "created_at", "edited_at", "author_id", "can_edit"}]`, the notes one by one (`notes` is the same as one text; a multi-line note is one entry). `next_action` is null for an archived or trashed hackathon.

| Method & path | Body | Response |
|---|---|---|
| `GET /api/tracked?archived=true` | — | archived ones too (by default they're left out) |
| `GET /api/tracked?trash=true` | — | what's in the trash instead, most recently untracked first |
| `PATCH /api/tracked/{uid}` | also `{"demo_url"?, "deck_url"?, "submission_url"?, "placement"?, "prize_won"?, "payout_status"?, "results_at"?, "archived"?: bool}`; null clears a field | `TrackedOut`; 400/422 if any field is bad, and then nothing in the request is saved |
| `DELETE /api/tracked/{uid}` | — | 204: **moved to the trash**, with its notes, team and to-dos; `?forever=true` deletes it now (from the trash too). On a workspace's board `forever` needs the owner role (403 for an editor, who moves it to the trash); `logr untrack --forever --ws` likewise. |
| `POST /api/tracked/{uid}/restore` | — | `TrackedOut`; 404 if it isn't in the trash; 400 if it would go over the tracking limit |
| `POST /api/tracked` | as before | for a uid in the trash: 200, restored as it was (the `status` given is ignored) |
| `POST /api/tracked/archive-finished` | — | `{"archived": [uid]}`: every active one whose status is an outcome or whose hackathon is over (its latest end, start, submission or round date is past) |
| `PATCH /api/tracked/{uid}/notes/{id}` | `{"text"}` | `TrackedOut`; 400 if empty; 404 if that note isn't on this hackathon; 403 in a workspace unless you wrote it or own the workspace |
| `DELETE /api/tracked/{uid}/notes/{id}` | — | `TrackedOut`; 404/403 as above |
| `PATCH /api/tracked/{uid}/todos/{id}` | `{"done"?, "text"?, "due_at"?}` (`due_at: null` clears it) | `TrackedOut`; 400 if `text` is empty |
| `DELETE /api/tracked/{uid}/team?name=…` | — | `TrackedOut`: any name, "AC/DC" included. `DELETE /api/tracked/{uid}/team/{name}` takes a "/" in the name too. |
| `GET /api/portfolio?workspace_id=&format=json\|md` | — | Per board, like the Stats page: your own, or with `workspace_id` a workspace's (any member). `{"items": [{"uid", "title", "url", "organizer", "source", "date", "status", "placement", "prize_won", "payout_status", "results_at", "links": {"repo"?, "demo"?, "deck"?, "submission"?}, "team", "archived"}]}`, newest first: finished hackathons you took part in (archived ones included, the trash not). `format=md`: the same as a Markdown table (`text/markdown`), escaped so it's safe to paste into a README. |

Archived hackathons are left out of the default list, reminders, "moved" alerts, the calendar and the feed; nothing is deleted. The trash keeps a hackathon `retention.trash_days` days (`GET /api/site`), then `logr prune` (run after every scheduled sync) deletes it; it holds at most as many as the tracking limit (the oldest goes first). Hackathons in the trash don't count toward the tracking limit and are left out everywhere, except the data download.

Two reminders (kind `reminder`, to everyone the board reaches): **prize not received** once `payout_status` has been `pending` for 30 days after `results_at` (once; archived hackathons count), and **results are out** when a tracked listing's `winners_announced` turns true within the last 14 days, after you tracked it and before you set a results date (once). Both are sent once per user and hackathon.

**A workspace's board (Phase 9.2).** Every `/api/tracked` route above (Phase 9.4's archive, trash, restore, note and to-do edits included), `GET /api/hackathons`,
`GET /api/hackathons/{uid}`, `GET /api/calendar`, `GET /api/stats` and `GET /api/portfolio` take an optional
`?workspace_id=`: they then act on that workspace's board instead of your own
(reading needs any role; anything else an editor or the owner). It's checked
before the body is read: signed out, 401; not a member (or no such workspace, or
workspaces off), 404 `{"detail": "no such workspace"}`, the same for all three;
a viewer's write, 403. Muting (`/api/tracked/{uid}/mute`) is each member's own, so a viewer may mute
too. A note is changed by its author (an editor) or an owner; `can_edit` says which notes the caller
may change. On a workspace's board, `TrackedOut` has
`"workspace_id": int` (null on your own) and `"note_entries": [{"id", "text",
"created_at", "edited_at", "author_id", "can_edit"}]`, and each to-do an `"assignee_id"`.

| Method & path | Body | Response |
|---|---|---|
| `POST /api/tracked/{uid}/todos` | `{"text", "due_at"?, "assignee_id"?}` | as above; the assignee must be a member (400 otherwise) |
| `PUT /api/tracked/{uid}/todos/{id}/assignee` | `{"assignee_id": str\|null}` | `TrackedOut`; null: for everyone. A to-do reminder goes to its assignee, or to every member if it has none. |

## Stats (Phase 9.5)
`GET /api/stats?workspace_id=&months=12&tz=` (signed in): the record behind the Stats page and `logr stats`. Without `workspace_id` it counts your own board; with it, that workspace's board (any member; anyone else, or `LOGR_WORKSPACES=off`, gets the same 404 `{"detail": "no such workspace"}` as every tracking route). `months` is 1-60; `tz` defaults to your timezone preference, then UTC (an unknown zone is 400). Trashed rows aren't counted.

```json
{"scope": "user"|"workspace", "workspace_id": int|null, "tz": str, "total": int,
 "by_status": [{"status", "count"}], "entered": int, "submitted": int, "finished": int,
 "submission_rate": float|null, "wins": int,
 "months": [{"month": "2026-11", "entered", "submitted", "finished"}],
 "placements": [{"uid", "title"|null, "status", "placement"|null, "prize_won"|null,
                 "payout_status": "pending"|"paid"|null, "results_at": "…Z"|null}],
 "prizes": {"totals": [{"currency", "amount"}], "approx_usd": float|null, "unparsed": int,
            "pending": int, "paid": int},
 "sources": [{"name", "count"}], "themes": [{"name", "count"}]}
```
- **Entered** is registered or further (applied, registered, team formed, submitted, shortlisted, accepted, waitlisted, rejected, won, lost); **submitted** is submitted, shortlisted, won or lost; **finished** is won, lost, withdrawn or rejected. A withdrawn hackathon counts as entered or submitted if its history went through those statuses.
- **Months** (oldest first, `months` of them ending this month in `tz`) date each hackathon by its first status change into that group, or its last update if the history doesn't say.
- **Placements** are hackathons won or with a placement or prize recorded, newest results first. `title` is null when the listing is gone, or is a manual listing someone else owns.
- **Prizes** add up `prize_won` by currency where it parses as an amount ("$1,500", "₹25,000"), with an approximate USD total; `unparsed` counts the rest ("Swag pack").
- **Sources and themes** are those of the hackathons entered, top 10.
- **Cost:** 7 SQL statements whatever the board's size (at most 8 for a workspace), tested in `tests/test_stats.py`.

## Shared workspaces (Phase 9.2)
On by default with `LOGR_AUTH=oauth` (`LOGR_WORKSPACES`). A workspace you can't
see is 404 `{"detail": "no such workspace"}` on every route, whatever the
reason; a role too low for the route is 403. `WorkspaceOut` is `{"id", "name",
"role" (yours), "members", "created_at"}`; `MemberOut` is a public profile,
`{"user_id", "role", "joined_at", "login", "name", "avatar_url"}`, never an
email address (`login` is null for Google accounts).

| Method & path | Role | Body | Response |
|---|---|---|---|
| `GET /api/workspaces` | — | — | `{"enabled": bool, "workspaces": [WorkspaceOut]}` (200 with `enabled: false` when they're off) |
| `POST /api/workspaces` | — | `{"name"}` | 201 `WorkspaceOut` (you're its owner); 400 at `LOGR_WORKSPACES_PER_USER`; 404 when off |
| `GET /api/workspaces/{id}` | viewer | — | `WorkspaceOut` |
| `PATCH /api/workspaces/{id}` | owner | `{"name"}` | `WorkspaceOut` |
| `DELETE /api/workspaces/{id}` | owner | — | 204: with everything on its board |
| `GET /api/workspaces/{id}/members` | viewer | — | `{"members": [MemberOut]}` (owner, editors, viewers) |
| `PATCH /api/workspaces/{id}/members/{user_id}` | owner | `{"role": "editor"\|"viewer"}` | `MemberOut` |
| `DELETE /api/workspaces/{id}/members/{user_id}` | owner | — | 204; they lose access at once, and their to-dos there are unassigned |
| `POST /api/workspaces/{id}/leave` | viewer | — | 204; 409 for the owner, who transfers ownership first |
| `POST /api/workspaces/{id}/transfer` | owner | `{"user_id"}` | `WorkspaceOut` (you're an editor now) |
| `GET /api/workspaces/{id}/invites` | owner | — | `{"invites": [{"id", "role", "created_by", "created_at", "expires_at", "max_uses", "uses", "email", "status": "open"\|"used"\|"expired"\|"revoked"}]}` (never tokens) |
| `POST /api/workspaces/{id}/invites` | owner | `{"role"?: "editor", "max_uses"?: 1 (null: anyone with the link), "email"?}` | 201 `{"invite", "token", "url": "…/join/#TOKEN", "emailed"}`: the token is shown once (only its hash is kept); the link works for 7 days. With `email`: the server must send email and you must have a confirmed address (400 otherwise); at most 10 an hour per inviter, and 3 a day to one address from all inviters together (429). The workspace's name and the inviter's display name are plain text in the email: anything that looks like a link or a host name in them gets look-alike dots and colons, so the only links are Logr's. |
| `DELETE /api/workspaces/{id}/invites/{invite_id}` | owner | — | 204 |
| `POST /api/workspaces/{id}/move` | editor | `{"uid"}` | `TrackedOut`: from your own board onto the workspace's, with its status history, team, to-dos and notes, in one transaction; 404 if it isn't on your board, 409 if the workspace tracks it already |
| `GET /api/workspaces/{id}/events?uid=&limit=50&before=` | viewer | — | `{"events": [{"id", "uid", "actor_id", "kind", "detail", "at"}]}`, newest first. Kinds: `tracked`, `untracked` (into the trash), `restored`, `deleted` (for good), `archived`, `unarchived`, `moved_in`, `status` (detail `old>new`), `note`, `todo_done` (detail: its text), `joined`, `left`, `removed`, `role`, `owner` (detail: the member concerned) |
| `GET /api/invites/{token}` | signed in | — | `{"workspace_id", "workspace_name", "role", "invited_by", "expires_at", "member"}` |
| `POST /api/invites/{token}/accept` | signed in | — | `WorkspaceOut`; 404 `this invite link is unknown, used up, expired or revoked`, also for someone the owner removed after that invite was made (a multi-use link still open): they need a new invite. Invite tokens in paths are redacted from logs. |

A listing you added by hand belongs to the board it is on. Once you put it on a
workspace's board (track it there, or move it), it is the workspace's: its
members see it, its editors edit it (`PUT /api/hackathons/{uid}`), its owner
deletes it (`DELETE /api/hackathons/{uid}`), and it goes when the workspace
deletes it for good from its board (or its trash is emptied) or the workspace
is deleted. It no longer counts as yours (your limit, your export), so leaving
the workspace, being removed, or deleting your account leaves the team's board
as it is. Nobody can put it on another board. Deleting a listing never deletes
another board's tracking of it: one that another board still has passes to
that board instead. The
`feed_workspaces` preference (`yes`/`no`, default yes) says whether your
calendar feed includes your workspaces' boards.

## Saved searches and preferences (signed in)
| Method & path | Body | Response |
|---|---|---|
| `GET /api/searches` | — | `[{"name", "filter": Filter.to_dict(), "description": Filter.describe(), "is_default": bool, "alert": "off"\|"instant"\|"daily"\|"weekly"}]` |
| `PUT /api/searches/{name}` | `{"filter": Filter.to_dict(), "alert"?}` | 200 with the saved search; 400 for a bad name or an empty filter. Saving again changes the filter only: the alert stays as it was unless `alert` is given. |
| `PUT /api/searches/{name}/alert` | `{"alert": "off"\|"instant"\|"daily"\|"weekly"}` | 200 with the saved search (Phase 9.1); 404 for an unknown search, 422 for another value |
| `DELETE /api/searches/{name}` | — | 204. Also unsets `default_search` if it pointed at this search; 404 if the search doesn't exist. |
| `GET /api/prefs` | — | `{"<key>": {"value": str\|null, "description": str}}` for every key in `PREF_KEYS` |
| `PUT /api/prefs/{key}` | `{"value"}` | 200. Validated like `logr prefs set`; 400 if invalid, 404 for an unknown key. |
| `DELETE /api/prefs/{key}` | — | 204 |

**Saved-search alerts (Phase 9.1).** A search with an alert sends its new
matches, public listings first seen since the last digest, without the user's
hidden ones and only from enabled sources, as one digest per user per period
(several searches share it) to the user's notification channels: `instant`
after each sync that adds matches, `daily` at 08:00 in the user's `tz`,
`weekly` on Mondays at 08:00. Nothing is sent when nothing matches. Turning an
alert on starts its window then (no backlog). Each digest lists at most
`limits.DIGEST_ITEMS` hackathons per search (then "…and N more").

## Discovery (Phase 8.2-8.3)
Filters, eligibility badges, sorting, "new since last visit" and "not interested". The filters are `searches.Filter` criteria, so saved searches, `logr list` and `logr search save` have them too. Everything per user (profile, hidden listings, last visit) is applied on top of the shared listings cache and never stored in it.

**More query parameters for `GET /api/hackathons`**
- `free=true`: only listings whose entry fee is known to be zero (`Filter.free`). An unknown fee doesn't match.
- `kind` (repeatable): `hackathon`, `ideathon`, `quiz`, `case_study` or `other` (`Filter.kinds`). A listing that doesn't say doesn't match.
- `country`: a two-letter ISO code, any case (`Filter.country`). Matches a listing held there (`place.country_code`), or open only to people from a list of countries that includes it (`eligibility.countries`). An online event open to everyone isn't in any country. A bad code → 400.
- `open_to`: `student`, `professional` or `high_school` (`Filter.open_to`). Leaves out only listings whose eligibility says that group can't take part (`levels`, and `students_only` for professionals); a listing that says nothing counts as possibly open.
- `include_invite_only=true`: invite-only listings are left out of every list unless this is set (`Filter.include_invite_only`). They still open by uid, and a user who tracks one still sees it in `GET /api/tracked`. A merged group is invite-only if any of its copies is.
- Merged groups: the filters, badges and fields of a group's primary use the facts its twins state when the primary doesn't (`dedupe.FILLED_FROM_TWINS`: kind, eligibility, entry fee, place, event zone, prizes, application, links, winners, participants), so a Luma primary of a free Unstop event matches `free=true`. The stored records are unchanged.
- `sort`: also `newest` (most recently first seen by Logr; a hackathon you added by hand counts from when you added it), `starts` (not started yet, soonest first; then under way, most recently started first; then no start date) and `participants` (most registered first). Unknown values go last; ties keep the deadline order, whose own ties go by uid, so pages never shuffle.
- `sort=for_you` (Phase 10.4): recommendations without an LLM, per user. Each listing is scored on the profile's skills found in its title or themes, its likeness (TF-IDF cosine of title and theme words) to the hackathons the user tracks (weighted by how far they went, more with notes; a tracked listing isn't compared with itself), the Phase 8 eligibility warnings (lower), the prize, the mode they usually pick, an in-person event in the profile's country, how soon its next deadline is, and its likeness to listings they hid (lower); `recommend.py` has the weights. Each listing gets `"reasons"`: 1 to 3 short phrases (`"matches your skill: rust"`, `"like ones you entered: web3"`, `"prize ≈ $10,000"`, `"online, like most you track"`, `"in your country"`, `"like ones you hid"`, `"you may not be eligible"`). Signed out, or with no skills, nothing tracked and nothing hidden, the deadline order is kept and the response's `"sort_note"` says why. Computed on each request from what the request reads anyway: no extra SQL statement once the listings cache is warm, and nothing per user is kept in the cache. Ties keep the deadline order.
- `include_hidden=true`: also return listings the user marked "not interested" (with `"hidden": true`).
- `new_since` (ISO-8601 with a zone): measure `new` from this time instead of the user's `discover_seen_at`. The dashboard sends the marker it got at the start of a visit, so "new" stays put while you browse. A bad time → 400.
- `new_only=true`: only listings that are new.

**More fields.** Each `ListingOut` in this list has `"new": bool` (first seen by Logr after the last visit; for a merged group, its earliest copy counts) and `"hidden": bool`. The response has `"new_since": "…Z"|null` (the time `new` is measured from; null means nothing is new, as on a first visit) and `"new_count": int` (how many of `total` are new).

**`eligibility_warnings`** (on every `ListingOut`: lists, detail and the tracked list) are short reasons the signed-in user may not be able to take part, from their profile and the listing's `eligibility`: `"Invite only"`, `"For students"`, `"For high school students"`, `"For professionals"`, `"Ages 18–25"`, `"Ages 18+"`, `"Up to age 30"`, `"Open to IN, US only"` (three codes at most, then "and N more"). A rule the profile doesn't answer gives no warning, except invite-only. They are a badge: no listing is ever hidden because of them.

**Profile preferences** (set with `PUT /api/prefs/{key}`, validated by `discovery.validate_pref`; 400 with a message if invalid):

| Key | Value stored |
|---|---|
| `profile_student` | `yes`/`no` (also `true`/`false`), stored as `true`/`false` |
| `profile_country` | two-letter ISO code, stored in capitals |
| `profile_age` | whole years, 10 to 100 |
| `skills` | comma-separated, at most 20 of up to 40 characters; duplicates (any case) dropped. Kept with the profile; nothing uses it yet. |
| `discover_seen_at` | an ISO-8601 time with a zone, stored as UTC. Usually set by `POST /api/discover/seen`. |

| Method & path | Auth | Body | Response |
|---|---|---|---|
| `POST /api/discover/seen` | signed in | — | `{"previous": "…Z"\|null, "seen_at": "…Z"}`: records now as the user's last look at Discover and returns the one before. Reading the list never does this; the dashboard calls it once per visit (per browser tab session). |
| `GET /api/not-interested` | signed in | — | `{"items": [{"uid", "at", "hackathon": ListingOut\|null}]}`, most recently hidden first |
| `POST /api/not-interested` | signed in | `{"uid"}` | 201 `{"uid", "at"}`; 200 if it was already hidden; 404 for a uid the user can't see (unknown, someone else's hand-added listing, a turned-off source they don't track); 400 past the limit |
| `DELETE /api/not-interested/{uid}` | signed in | — | 204 (undo); 404 if the user hadn't hidden it |

Hiding one copy hides the hackathon's whole merged group, in `GET /api/hackathons` and in `GET /api/calendar?scope=all`. Hiding doesn't change the catalog version, so the shared cache stays valid. Limit: 2000 hidden listings per user.

**Field changes.** `HackathonDetail.date_changes` also records changes to `prize`, `mode`, `location` and `team_size` (as `"2–4"`, with `?` for an unknown bound), e.g. `{"field": "prize", "old_value": "Prize TBA", "new_value": "$5,000"}`. As with dates, a value published for the first time isn't a change, and a removed one is (`new_value: null`); a mode of `unknown` counts as not published. Reminders and "deadline moved" alerts still use only the date rows (`store.DATE_CHANGE_SQL`).

**Statement budget.** A signed-in `GET /api/hackathons` reads the user's preferences once (default search, profile and last visit together) and the hidden list once, on top of the cached set: 8 SQL statements in all, one fewer than before Phase 8, because the per-user stores no longer re-check the schema the request's `Store` has just checked. The tracked list stays within 10 when it needs the profile (`tests/test_discovery_api.py`).

## Account and operations (Phase 6)

| Method & path | Auth | Response |
|---|---|---|
| `GET /api/health` | public | 200 `{"status": "ok"\|"degraded", "problems": [str], "database": {"ok": true, "schema_version": int}, "sources": [{"source", "last_ok_at", "last_run_at"}], "scheduler": {"notify_last_run_at", "sync_last_run_at"}, "checked_at"}` while the database can be read; 503 `{"status": "down", ...}` when it can't. `degraded` problems: no successful sync yet, none in 24h, or (when the scheduler runs) no notification pass in an hour. No error texts, URLs or user data. |
| `GET /api/me/export` | signed in | The user's data as a download (`Content-Disposition: attachment`), in the export format below. |
| `DELETE /api/me` | signed in, CSRF header | 204: the account and every row of the user's data are deleted (`logr.userdata.delete_user`) and the session cookie is cleared. In workspaces (Phase 9) the user's memberships and mutes go; their notes stay with the author `(deleted)`, to-dos assigned to them become unassigned, a workspace left with no members is deleted, and one left without an owner gets one (the remaining member with the highest role who joined first). 409 in local auth mode, where there is no account (back up and delete the database instead). |

**Export format** (`logr export`, `GET /api/me/export`, read by `logr import`):

```json
{"format": "logr-export", "version": 2, "schema_version": 7, "exported_at": "2026-12-03T10:00:00Z",
 "user_id": "github:123", "user": {"provider": "github", "login": "...", "name": "...", "avatar_url": null, "created_at": "..."},
 "tables": {"tracked": [{"uid": "devfolio:x", "status": "registered", "added_at": "...", "updated_at": "...", "repo_url": null,
                         "demo_url": null, "deck_url": null, "submission_url": null, "placement": null, "prize_won": null,
                         "payout_status": null, "results_at": null, "archived_at": null, "deleted_at": null}],
            "tracked_status_history": [...], "tracked_team": [...], "tracked_checklist": [...],
            "tracked_notes": [{"uid": "devfolio:x", "text": "booked the room", "created_at": "...", "edited_at": null}],
            "saved_searches": [{"name": "ai", "filter": "...", "updated_at": "...", "alert": "off"}],
            "preferences": [...], "not_interested": [{"uid": "devpost:x", "at": "..."}],
            "tracked_mutes": [{"uid": "devfolio:x"}]},
 "email_addresses": [{"address": "you@example.com", "confirmed_at": "...", "bounced_at": null}],
 "hackathons": [{"uid": "manual:…", "source": "manual", "source_id": "…", "title": "...", "url": "https://...", ...}],
 "suggestions": [{"id": 3, "listing": ListingIn, "credit": true, "status": "approved", "created_at": "...", "reviewed_at": "...", "reason": null, "uid": "community:3"}],
 "workspaces": [{"name": "Team", "role": "editor", "joined_at": "...", "muted": ["devpost:y"]}],
 "ingest_drafts": [{"created_at": "...", "source_kind": "url", "source_url": "https://...", "status": "pending", "saved_uid": null, "draft": Draft}],
 "api_tokens": [{"name": "browser", "created_at": "...", "last_used_at": null, "expires_at": null, "revoked_at": null}]}
```

Rows are the table's columns without whose they are (`user_id`, `scope_id`, a note's `author_id`, a to-do's `assignee_id`: on import they're the importer's) and autoincrement `id`, in their original order. Only the user's own board is exported, not the workspaces they're in. Version 2 (Phase 9) has notes as rows (`tracked_notes`) where version 1 had one `tracked.notes` text, plus the tracking-depth columns of `tracked` (a hackathon in the trash or the archive comes back there),
`saved_searches.alert` and `tracked_mutes` (the hackathons muted on the user's own board). `workspaces`
lists the user's memberships with the hackathons they muted on each workspace's board; it is for the user to
read and isn't imported (a membership comes from an invite). Phase 10 adds two lists for the user to read, still version 2 because import ignores them: `ingest_drafts` (drafts read from text, `logr.extract.Draft` as JSON; never the text, which isn't stored) and `api_tokens` (names and dates only, never a token's hash or prefix). Records of the extractor's use (`llm_usage`) aren't exported. Import reads both versions: a version-1 file's notes text is split into entries the way the Phase 9 migration splits it (each `[YYYY-MM-DD HH:MM UTC]` line starts one; text before the first dated line is dated with the row's `updated_at`). The new columns are checked as the app sets them (https links, one-line text, `payout_status` `pending`/`paid`, `alert` `off`/`instant`/`daily`/`weekly`, times with a zone). Not exported: the calendar-feed token (a credential; make a new one after importing) and notification bookkeeping. `email_addresses` is for the user to read and isn't imported: an address is confirmed again on the new server. `hackathons` (Phase 8.4) are the ones the user added by hand, without `owner`: import gives them to the importing user, rebuilt from the fields `POST /api/hackathons` takes and checked the same way (at most `MANUAL_MAX`, under a new uid if theirs is already taken; a listing that sets any other field, such as `links`, `rounds` or `suggested_by`, or a `source_id` Logr wouldn't have made, is refused), and tracking rows follow the new uid; a tracking row naming a hackathon added by hand that isn't in the file is refused. `not_interested` (hidden listings, Phase 8.3) keeps only listings that exist on this server and the importer may see (at most `NOT_INTERESTED_MAX`; each needs a time). `suggestions` are for the user to read and aren't imported. Import validates the format version, table and column names and statuses, and every preference as `PUT /api/prefs/{key}` would (the profile and `discover_seen_at` included), and writes everything in one transaction or nothing; `replace` first deletes the user's rows in every table above, hidden listings included.

## Admin (Phase 7)
Admins only (`LOGR_ADMINS`; 401 signed out, 403 otherwise).

| Method & path | Body | Response |
|---|---|---|
| `GET /api/admin/users` | — | `{"users": [{"id", "provider", "login", "name", "created_at", "last_login_at", "disabled_at", "is_admin", "tracked": int, "sessions": int}]}` |
| `POST /api/admin/users/{id}/disable` | — | The user, now with `disabled_at`. Ends all their sessions and stops their calendar feed (404, as for an unknown token); their sign-ins are refused until enabled, which brings the same feed URL back. Data is kept. 400 for yourself or a `LOGR_ADMINS` admin; 404 unknown. |
| `POST /api/admin/users/{id}/enable` | — | The user, `disabled_at` null |
| `GET /api/admin/invites` | — | `{"invites": [{"id", "note", "created_by", "created_at", "expires_at", "used_by", "used_at", "status": "open"\|"used"\|"expired"}]}` (no codes) |
| `POST /api/admin/invites` | `{"note"?: str ≤200, "days"?: 1–90 (14)}` | 201 `{"invite": Invite, "code": str, "url": "<base>/?invite=<code>"}`. The code is single-use and is shown only here: the server keeps its hash. |
| `DELETE /api/admin/invites/{id}` | — | 204; 404 unknown |
| `GET /api/admin/llm` | — | `{"configured": bool, "settings": {"provider", "base_url", "host", "model", "fallback_model", "json_mode", "api_key": "set"\|"not set", "budget_usd", "user_daily", "max_input_tokens", "max_output_tokens", "price_in_per_m", "price_out_per_m", "cost_from_response"} \| null, "month": {"start", "spent_usd", "budget_usd", "paused", "stopped_this_month"}, "days": [{"day", "requests", "cached", "failed", "input_tokens", "output_tokens", "cost_usd"}] (30 days), "models": [{"model", "requests", "cost_usd"}] (this month, dearest first), "formats": [{"base_url", "model", "json_mode", "recorded_at"}]}`. Never the key (Phase 10.1). |

The dashboard reads `?invite=` from the address bar, removes it, and sends it with the next sign-in. Invite codes, like feed tokens and OAuth codes, are blanked in access logs.

## Hackathons added by hand and suggestions (Phase 8.4)
`ListingIn` is a hackathon as a person types it (unknown keys are refused):
```json
{"title": "Garage Hack", "url": "https://garage.example.org/hack", "organizer": null, "mode": "online|offline|hybrid|unknown",
 "location": null, "prize": null, "themes": ["AI"], "team_size_min": 1, "team_size_max": 4, "kind": "hackathon"|null,
 "registration_opens_at": null, "registration_closes_at": "…Z", "submission_deadline": null, "starts_at": null, "ends_at": null}
```
`title` and `url` are required. The URL must be `https://`, at most 500 characters, with a dotted host and no user name or password. Short text fields are at most 200 characters, with whitespace collapsed (an empty string becomes null). Themes are deduplicated ignoring case, at most 10 of up to 50 characters each. Dates must carry a timezone and are stored in UTC. Team sizes are 1–100 with min ≤ max; `ends_at` ≥ `starts_at`; registration closes ≥ opens. A bad body is 422.

**Added by hand** (signed in, CSRF header). These are `source: "manual"` listings with a random uid. Only their owner sees them: in `GET /api/hackathons` (`"owned": true`, never merged with a public listing of the same event), the detail, tracking, the calendar, the feed and reminders. For anyone else they don't exist (404), and they never count in the catalog version.

| Method & path | Body | Response |
|---|---|---|
| `POST /api/hackathons` | `ListingIn` | 201 `ListingOut`; 400 past `MANUAL_MAX` (200) per user |
| `PUT /api/hackathons/{uid}` | `ListingIn` (replaces every field) | `ListingOut`; date changes are recorded and alert only the board that has it. 404 unless it is yours, or a workspace's you are an editor of (403 for a viewer). |
| `DELETE /api/hackathons/{uid}` | — | 204: the listing, its date history and your tracking of it are deleted. 404 unless it is yours, or a workspace's you own (403 for an editor or viewer); a workspace's goes with the workspace's tracking of it. |

The CLI has the same commands: `logr add TITLE URL [--closes … --due … --mode … --theme …]`, `logr edit UID [...]` (`none` clears a field) and `logr remove UID`.

**Suggestions** (signed in, CSRF header for POST). A suggestion asks the administrators to add a hackathon to the public list.

| Method & path | Body | Response |
|---|---|---|
| `POST /api/suggestions` | `{"listing": ListingIn}` or `{"uid": "<one you added by hand>"}` (exactly one), `"credit"?: bool (false)` | 201 `Suggestion`. 400 past `SUGGESTIONS_PENDING_MAX` (10) waiting for review, or `SUGGESTIONS_DAY_MAX` (20) in any 24 hours, and for `"credit": true` from an account other than GitHub; 404 for a uid that isn't yours. |
| `GET /api/suggestions` | — | `{"suggestions": [Suggestion]}`, your own only, newest first |
| `DELETE /api/suggestions/{id}/credit` | — | 200 `Suggestion` with `"credit": false`; once approved, its public listing no longer shows who suggested it (the catalog version moves). 404 for a suggestion that isn't yours. |

`Suggestion` is `{"id", "listing": ListingIn, "credit", "status": "pending"|"approved"|"rejected", "created_at", "reviewed_at", "reason", "uid"}`: `reason` says why it was rejected or taken down, and `uid` is the public listing once approved. There is no route to withdraw the suggestion itself: it stays until the account is deleted.

**Credit.** A listing shows who suggested it (`suggested_by`) only if they asked (`credit`, off by default) and only as a GitHub login. A Google account's login is its email address, so a Google (or local) account can't ask for credit (400), and an approval never publishes anything from one. `Hackathon.suggested_by` itself keeps only a value shaped like a GitHub login.

**Review** (admins only; 401 signed out, 403 otherwise).

| Method & path | Body | Response |
|---|---|---|
| `GET /api/admin/suggestions?status=pending\|approved\|rejected\|all` | — | `{"suggestions": [AdminSuggestion]}` (default `pending`; pending ones oldest first, reviewed ones latest decision first, `all` newest first) |
| `PUT /api/admin/suggestions/{id}` | `ListingIn` | `AdminSuggestion` with the corrected listing; 409 once reviewed |
| `POST /api/admin/suggestions/{id}/approve` | — | `AdminSuggestion`. Adds a public `source: "community"` listing (uid `community:{id}`, `suggested_by` = the suggester's GitHub login if they asked for credit) in the same transaction as the decision, so the catalog version moves. 409 once reviewed, 404 unknown. |
| `POST /api/admin/suggestions/{id}/reject` | `{"reason": str 1–500}` | `AdminSuggestion`; the suggester sees the reason. 409 once reviewed. |
| `POST /api/admin/hackathons/{uid}/take-down` | `{"reason"?: str ≤500}` | 204: deletes a community listing and its date history (trackers keep their rows; the listing just no longer shows), and marks its suggestion rejected with "Taken down: reason". 404 for any other listing. |

`AdminSuggestion` is `Suggestion` plus `user_id`, `login` (null once the account is deleted), `reviewed_by` (`"(deleted)"` once that admin's account is deleted) and `duplicates`: for pending ones, the public listings it may repeat, `[{"uid", "title", "url", "source", "why": "same link"|"same title and dates"}]`. A link matches ignoring scheme, `www.`, case of the host and a trailing slash; titles and dates match as in cross-source merging. Private listings are never compared.

Deleting an account deletes its hackathons added by hand (with everyone's tracking of them) and its suggestions, and removes its login from the community listings it suggested.

## Hackathons read from text or a link (Phase 10.1-10.2)
Signed in, CSRF header for POST and DELETE. Where the server has extraction set up (`GET /api/site` → `"extraction": true`), Logr's AI provider reads pasted text or a page into a **draft**; a draft becomes a hackathon added by hand (above) only through `.../save`. Only users with a confirmed email address (Settings → Notifications) may ask for a draft; the local user of local mode is exempt. Logr keeps the draft and a SHA-256 fingerprint of the input, never the input itself; drafts are deleted after `INGEST_DRAFT_DAYS` (30), at most `INGEST_DRAFTS_MAX` (100) per user (the oldest go first).

| Method & path | Body | Response |
|---|---|---|
| `POST /api/ingest` | `{"text": str}` or `{"url": str}`, exactly one; with text, optionally `"source_url"` (the http(s) page it came from, never fetched) and `"source_kind": "text"\|"email"\|"extension"` (default `text`); `"tz"?`: IANA zone for dates the text gives without one (default your `tz` preference, then UTC) | 201 `Draft`; 200 with your pending draft of the same input (same fingerprint: spacing ignored) read in the same `tz` by the same extractor prompt, which costs nothing again (the same text with another `tz` is read again: its dates mean another instant). `url` and `source_url` may not contain a user name or password (422), and a `#fragment` is dropped. 400: text over `INGEST_TEXT_CHARS` (100,000) or empty, unknown `tz`, or a page Logr won't or can't read: `{"detail", "paste_instead": bool}` (`true` for LinkedIn, a robots.txt refusal, 401/403/429 or a bot wall: paste the text instead). 403 without a confirmed email. 429 `{"detail", "reason": "user_cap"}` at your daily number (`LOGR_LLM_USER_DAILY`), or past `FETCH_LIMIT` (30 pages an hour). 503 `{"detail", "reason": "budget"\|"not_configured"}`. 502 when the provider failed or answered with something that didn't validate. 422 for a malformed body. |
| `GET /api/ingest/drafts?status=pending\|saved\|discarded` | — | `{"drafts": [Draft]}`, yours, newest first |
| `GET /api/ingest/drafts/{id}` | — | `Draft`; 404 `{"detail": "no such draft"}` unless it is yours |
| `POST /api/ingest/drafts/{id}/save[?workspace_id=]` | `{"listing"?: partial ListingIn (a key left out keeps the draft's value, null clears it), "override_not_hackathon"?: bool, "suggest"?: bool, "credit"?: bool, "track"?: bool}` | 200 `{"draft", "hackathon": ListingOut, "suggestion": Suggestion\|null, "tracked": TrackedOut\|null}`. Saved exactly like `POST /api/hackathons` (same checks and `MANUAL_MAX`). `suggest` also suggests it for everyone (8.4's rules and limits; `credit` needs a GitHub account). `track` tracks it on your board, or on `?workspace_id=`'s (an editor; it becomes the workspace's, as in 9.2); `workspace_id` without `track` is 400. Everything that can refuse is checked first: then nothing is saved and the draft stays pending. 400 for a listing `logr add` would refuse (e.g. no `https://` link yet), a limit, or credit without a GitHub login; 409 once saved or discarded, or when the draft says it isn't a hackathon and `override_not_hackathon` isn't true; 404 unless it is yours. |
| `DELETE /api/ingest/drafts/{id}` | — | 204: discarded (again: still 204); 409 once saved (delete the hackathon instead); 404 unless it is yours |

`Draft` is `logr.extract.Draft` plus `id`, `created_at`, `source_kind`, `status` (`pending`/`saved`/`discarded`) and `saved_uid` (the listing, once saved): `{"is_hackathon", "reason", "values": {ListingIn's fields, title and url possibly null, dates in UTC}, "fields": {name: {"confidence": "high"|"medium"|"low", "evidence": quote|null, "evidence_found": bool|null, "approximate": bool, "tz": zone|null}}, "hints": {"eligibility", "entry_fee"}, "warnings": [str], "source_url", "truncated", "read_tz", "prompt_version"}` (`read_tz`: the zone the dates were read in; `prompt_version`: the extractor prompt it was read with, null for none). A quote that isn't in the text, or is shorter than 4 characters (unless it is the whole text), drops its field to `low` with a warning; a page or text longer than `INGEST_TEXT_CHARS` is shortened (the beginning, then lines with an actual date or time, then lines that only say "deadline" or "registration") and says so, with how many lines with a date did not fit. A page is read up to 3 million characters and JSON-LD blocks up to 400,000 characters each (20 blocks); nothing in a page can make the request fail. An email forwarded as an attachment (`message/rfc822`) is read too, two levels deep.

robots.txt: Logr reads the first 500 KiB (RFC 9309; at most 10,000 lines of 2,000 characters), ignores the rest, and matches `*` and `$` in linear time. A site whose robots.txt answers 401 or 403 (or an error, or times out) is one Logr can't check and is not read: deliberate, because Logr doesn't read a site whose rules it couldn't see. 404 and 410 allow everything.

CLI: `logr add --from URL` or `logr add --from -` (text on stdin) shows the draft with each field's confidence and quoted words, then asks before saving (`--yes` doesn't ask; `--anyway` saves a draft that says it isn't a hackathon); `logr add`'s options (and TITLE, URL) change it first. `logr drafts` lists drafts; `logr drafts show|save|discard ID`.

## Notifications and calendar feed (Phase 5)
Behaviour is defined in `logr/notify.py` and `logr/ics.py`.

| Method & path | Auth | Response |
|---|---|---|
| `GET /api/calendar.ics?token=…` | the token is the credential (no cookie) | `text/calendar; charset=utf-8`, the user's `ics.tracked_events`, with `Cache-Control: private, max-age=300`. A missing or unknown token returns 404 (not 401, so token guessing learns nothing). |
| `GET /api/feed` | signed in | `{"url": "<base>/api/calendar.ics?token=…", "webcal_url": "webcal://…"}`. Creates the token on first call. `<base>` is `LOGR_BASE_URL` if set, else the request's own origin. |
| `POST /api/feed/rotate` | signed in | Same shape as `GET /api/feed`, with a new token; the old URL stops working. |
| `GET /api/notify` | signed in | `{"channels": {"email": Ch, "telegram": Ch, "discord": Ch, "ntfy": Ch, "webhook": Ch}, "remind_offsets": "7d,1d,3h", "last_pass_at": "…Z"\|null, "quiet_hours": "22:00-07:00"\|null, "routes": {"reminder"\|"moved"\|"digest"\|"account": [channel, ...]}, "webhook_format": "json"\|"slack"}`. `routes` lists every kind with the channels that get it (all five unless `notify_routes` says otherwise). The ntfy and webhook addresses are masked like the Discord webhook. `Ch` = `{"configured": bool, "available": bool, "destination": str\|null}`: `configured` means the user set the pref, `available` means the server has the credentials needed (SMTP, bot token; always true for Discord), and `destination` is the address or chat id. The Discord webhook is masked with `notify.mask_secret`. Email also has `confirmation`: `"confirmed"`, `"pending"` (a link is out), `"bounced"` or `"unconfirmed"`, or null where nothing needs confirming (local mode). |
| `POST /api/notify/test` | signed in | `{"results": {"email": "ok" \| "<error>", ...}}` from `notify.send_test`. An email address that isn't confirmed isn't sent to; its result says so. 400 if the user has no channel configured; 429 after 5 in an hour. |
| `POST /api/notify/email/resend` | signed in | 200 `{"detail"}`: a new confirmation link for the current `notify_email`. 400 if there's no address, it's confirmed, or the server has no SMTP; 429 after 3 confirmation emails in an hour. |
| `GET /api/tracked/{uid}/mute?workspace_id=` | signed in | `{"uid", "workspace_id", "muted": bool}` for the caller (Phase 9.3). 404 if the board doesn't track it; a workspace the caller isn't a member of is the same 404 `{"detail": "no such workspace"}` as every tracking route. |
| `PUT /api/tracked/{uid}/mute?workspace_id=` | signed in | Mutes it for the caller only: no reminders or moved alerts about it from that board, and no calendar alarms. Other members of a workspace still get theirs; any member may mute, viewers too. 404 as above; 400 past `limits.MUTES_MAX`. |
| `DELETE /api/tracked/{uid}/mute?workspace_id=` | signed in | Unmutes (also a hackathon no longer tracked there). |
| `POST /api/unsubscribe?token=…` | the token is the credential (no cookie, no CSRF header) | One-click unsubscribe (RFC 8058, Phase 9.3): stops email for the token's kind of message (`reminder`, `moved`, `digest` or `account`) by taking email out of that kind's `notify_routes`; other channels keep it. 200 `{"kind", "done": true}`, also when repeated; 400 for a token this server didn't make. The token is the user id and kind, padded to a fixed size, encrypted and signed with a key derived from `LOGR_SESSION_SECRET` (`logr.unsubscribe`): it can't be guessed or altered, doesn't show the user id, and every token has the same length (tokens from before the padding still work). Mail programs POST the form body `List-Unsubscribe=One-Click`. |
| `GET /api/unsubscribe?token=…` | — | 303 to the `/unsubscribe/` page, which asks for a click before posting (link scanners open every link; a GET changes nothing). |
| `POST /api/email/confirm` | public, CSRF header | `{"token"}` from the confirmation email; 200 `{"address"}`, or 400 for an unknown, used or expired (48 h) token. The link opens `/confirm-email/`, which asks for a click before posting, so link scanners don't confirm. |

**Preferences.** Four new keys are set via the existing `PUT /api/prefs/{key}`: `notify_email`, `notify_telegram_chat`, `notify_discord_webhook` and `remind_offsets`. They are validated with `notify.validate_pref`, and an invalid value returns 400 with its message. Setting `notify_email` on a hosted server (any user but local mode's) emails a confirmation link unless the address is already confirmed; the response's `confirmation` field says what happened (null otherwise), and nothing is sent to the address until the link is opened. `GET /api/prefs` masks any key in `searches.SECRET_PREF_KEYS` (currently the Discord webhook) using `notify.mask_secret`. A masked value is never written back: a `PUT` whose value equals the masked form returns 400 with `{"detail": "enter the full webhook URL"}`.

**Phase 9.3 preferences**, validated by `notify.validate_pref`:

| Key | Value |
|---|---|
| `quiet_hours` | `22:00-07:00` (24-hour times in the user's `tz`; may cross midnight). Messages wait until the hours end, except a reminder or moved alert whose deadline comes less than `notify.QUIET_MARGIN` (1 hour) after they end: that goes at once. Digests wait too. |
| `notify_routes` | `kind=channels;...`, kinds `reminder`, `moved`, `digest`, `account` (health alerts for admins), channels `email`, `telegram`, `discord`, `ntfy`, `webhook`, `all` or `none`. Stored normalized; kinds not named go to every channel. Tests and confirmation emails ignore it. |
| `notify_ntfy` | A ntfy topic address, `https://ntfy.sh/<topic>` or a self-hosted server's (a topic is letters, digits, `-`, `_`). Secret: masked. Published as JSON to the server's root. |
| `notify_webhook` | Any https URL; gets a JSON POST per message. Secret: masked. |
| `notify_webhook_format` | `json` (default): `{"kind", "subject", "text", "url", "hackathon_uid"}`. `slack`: `{"text": "*subject*\nbody"}` (Slack, Mattermost, Rocket.Chat and other Slack-compatible incoming webhooks). |

ntfy and webhook addresses go through `logr.netguard` when saved and again
when sent: https only (http only with `LOGR_NOTIFY_ALLOW_HTTP=on`), no user
name or password, and every address the name resolves to must be public (no
private, loopback, link-local, cloud-metadata, CGNAT, multicast or reserved
address, IPv4 or IPv6, including IPv4-mapped forms). The request goes to the
address that was checked (no second lookup), follows no redirect, takes at
most 5 seconds and reads at most 64 KiB of the answer. A failure is retried on
the next pass and never holds up other users; after one failure in a pass,
that user's other messages for the channel wait for the next pass.

**Email (Phase 9.3)** is `multipart/alternative`: the plain text and an HTML
version of it (escaped; only `http(s)` addresses become links), with a footer
linking the settings page and, when the server has `LOGR_BASE_URL` and
`LOGR_SESSION_SECRET`, a one-click unsubscribe link plus the
`List-Unsubscribe` and `List-Unsubscribe-Post: List-Unsubscribe=One-Click`
headers. Every email of a notification pass goes over one SMTP connection,
reopened every `LOGR_SMTP_BATCH` messages.

**Calendar alarms (Phase 9.3).** Deadline events get alarms at the user's
`remind_offsets` when set (else 1 day and 3 hours before); a muted
hackathon's events have none.

## Site and sources (Phase 7.4-7.5)

| Method & path | Auth | Response |
|---|---|---|
| `GET /api/site` | public | `{"operator": {"name", "contact_email", "grievance_name", "grievance_email"}, "sources": [str], "sign_in": [str], "channels": {"email": bool, "telegram": bool, "discord": bool}, "extraction": bool, "extraction_provider": {"preset", "host"} \| null, "retention": {"session_idle_days", "session_max_days", "sent_log_days", "detail_cache_days", "delisted_listing_days", "email_link_hours", "retry_days", "invite_days", "trash_days", "draft_days", "ingest_message_days", "llm_cache_days", "llm_usage_user_days", "llm_usage_days", "api_token_gone_days"}}`. The Privacy, Terms and Contact pages read it. `operator` comes from `LOGR_OPERATOR_NAME`, `LOGR_CONTACT_EMAIL` and `LOGR_GRIEVANCE_*` (null when unset; grievance defaults to the operator); `sources` are the enabled sources; `sign_in` the configured providers (empty in local mode); `channels` whether the server can send email and Telegram messages; `extraction` whether reading hackathons from text is set up (`LOGR_LLM_*`); `extraction_provider` `{"preset": "openrouter"\|"nim"\|"custom", "host": str\|null}`, null when off: who the text goes to, for the privacy page (no host for a local or private address; never the model or key); `retention` the periods the code uses, read on every request. Nothing in it is secret. |

**Turned-off sources (`LOGR_SOURCES`).** The filter is one function, `logr.store.source_enabled` (`Store.is_enabled`); `Store.all()` applies it in SQL, so every list built from it (`GET /api/hackathons`, `GET /api/calendar?scope=all`, the CLI's `list` and `search`) leaves the source out. Cross-source merging runs after the filter: a hackathon listed on a turned-off source and an enabled one shows only the enabled listing, and one listed only on turned-off sources disappears. `GET /api/hackathons/{uid}` and `POST /api/track` return 404 for a turned-off source's listing unless the user already tracks it; tracked ones stay visible to that user, with their reminders and calendar feed. `GET /api/sync/status`, `GET /api/health` and the admins' sync alerts leave turned-off sources out, so they never count as stale.

**Images.** `image_url` is null unless the listing's source allows hotlinking its images (`Connector.images_allowed`, off for every source until the source agrees; see `docs/SOURCES.md`). The dashboard doesn't show listing images today.

## Security headers (Phase 7.3)
Every response carries these headers (`logr.api.security`): the API, the calendar feed, dashboard pages and files, redirects, errors, 413s, 429s and 500s (the middleware wraps everything, Starlette's error handler included).

| Header | Value | Why |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | A response is only ever read as the type it says it is. |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Another site never sees more of a Logr URL than its origin, so a token in a URL (the calendar feed, an email confirmation link) stays on Logr. |
| `Permissions-Policy` | `accelerometer=(), autoplay=(), camera=(), …, usb=(), xr-spatial-tracking=()` | Turns off 20 browser features Logr doesn't use. Clipboard writes stay allowed for the Copy buttons. |
| `Cross-Origin-Opener-Policy` | `same-origin` | Another site that opens Logr in a window gets no handle on it. |
| `X-Frame-Options` | `DENY` | No site may frame Logr; for old browsers, alongside CSP `frame-ancestors 'none'`. |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` | Sent only when the request came over HTTPS: directly, or with `X-Forwarded-Proto: https` from a proxy in `LOGR_TRUSTED_PROXIES`. Never sent over plain http. |
| `Content-Security-Policy` | see below | |

**Content Security Policy.**
- **API responses, the calendar feed, static files, redirects and errors:** `default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`. They load nothing and can't be framed.
- **Dashboard pages:** `default-src 'self'; script-src 'self' 'sha256-…'; style-src 'self'; img-src 'self' https://avatars.githubusercontent.com https://lh3.googleusercontent.com; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'`.
  - The `sha256-…` sources are that page's inline scripts (the static export's hydration data, which differs per page) and nothing else.
  - The image hosts are GitHub's and Google's profile pictures in the navigation. A picture from any other host isn't shown.
- **Where the hashes come from:** `npm run build` runs `web/scripts/csp-manifest.mjs` after `next build`. It writes `web/out/csp.json`, a map from each page's file to its hashes, and `logr serve` reads that file at start-up.
  - **Missing manifest:** if the file is missing or unreadable (an old build, or `next build` run on its own), pages allow no inline script, so the dashboard won't start. The server logs a warning once, saying to rebuild.
  - **Page not in the manifest:** that page allows no inline script either, with its own warning.
  - **Untrusted entries:** an entry that isn't a plain `sha256-…` hash is ignored.
  - **Inline styles:** a `<style>` element or a `style=""` attribute in a page is allowed by its hash too (attributes need `'unsafe-hashes'`), and the build prints a warning. A class is better: the dashboard has none today.
- **The service worker (Phase 9.5):** dashboard pages also have `worker-src 'self'; manifest-src 'self'`, so they can load `/sw.js` and `/manifest.webmanifest` from this origin only. `/sw.js` itself is served with `default-src 'none'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'` (a worker runs under its own script's policy and needs to fetch from this origin) and `Cache-Control: no-cache`, so browsers see a new build's worker at once. It keeps the dashboard's files and, for the signed-in user only, their `GET /api/tracked` answers, to show My hackathons offline (marked `X-Logr-Saved-At`); no other API answer is kept. See `web/sw/sw.js` and `web/README.md`.
- **`/api/docs`:** Swagger UI's script and styles come from `https://cdn.jsdelivr.net`, plus that page's own inline script by hash. The page is served only in local mode, or when `LOGR_API_DOCS=on`.
- **The smoke test:** `web/scripts/smoke.mjs` fails if a page arrives without its policy, or if the browser blocks anything on it.

**Cookies.** The session cookie is `HttpOnly; SameSite=Lax; Path=/`, and also `Secure` when `LOGR_BASE_URL` starts with `https://`.

**Who may call what.** `tests/test_access_control.py` lists every route with who may call it: public, per-user, admin, the sign-in flow, a token in the request, docs or the dashboard. A new route fails that test until it is added to the list. For a per-user route:
- someone signed out gets 401;
- another user who names your hackathon, to-do, teammate, saved search or session gets 404, not 403, so its existence isn't revealed, and your data doesn't change;
- nothing another user can read contains your data.

On admin routes, other users get 403 and someone signed out gets 401. Every POST, PUT, PATCH and DELETE without `X-Requested-With: logr` gets 403.

**The ZAP scan.** CI runs an OWASP ZAP baseline scan (the `zap` job) against `logr serve` on a demo database. The job fails on any High-risk alert. The only exceptions are rules that `.zap/rules.tsv` ignores, each with a comment saying why.

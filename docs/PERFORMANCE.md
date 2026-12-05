# Performance with many users

The targets are in `docs/PLAN.md` §6:

- **Listings API.** `GET /api/hackathons` with 1,000 listings, at 50 requests a second on 2 vCPU: p50 ≤ 40 ms, p95 ≤ 120 ms, p99 ≤ 250 ms.
- **Tracked API.** `GET /api/tracked` with 50 tracked hackathons: p95 ≤ 100 ms and at most 10 SQL statements.

This page explains what makes those numbers possible, how to measure them, and when SQLite stops being enough.

## The listings cache

Showing the listings means parsing every stored record and merging the same hackathon across sources (`logr.dedupe`). For 1,000 listings that costs about 80 ms of CPU, and before Phase 7.7 it ran on every request to the listings, tracked list, detail and calendar-feed endpoints. Listings only change when a sync writes them, a few times a day.

`logr.catalog.ListingsCache` keeps the merged sets in memory and rebuilds a set only after the catalog has changed:

- **Noticing a change in another process.** The web server (`logr serve`) and the scheduler (`logr daemon`) are separate processes, and every request opens its own SQLite connection. So the database keeps a counter, `catalog_version` (schema step 5). SQLite triggers bump it inside the writer's own transaction whenever a listing is added, deleted, changed, delisted or listed again. Each request reads that one row. A cached set is used only while the counter still has the value it was built at.
- **What doesn't count as a change.** A sync that only confirms listings are still there (it updates `last_seen_at`) doesn't bump the counter, so it doesn't throw the cache away. Enrichment patches reach listings only through the stored record. Date-change history isn't cached.
- **What's in the cache.** Only what is the same for everyone: the records and their cross-source groups, one set per source filter, with or without delisted listings. Each request applies its own filter, sort and paging on top, then the user's tracked flags, saved searches and preferences. User data is never cached. The cached objects are shared between threads and must be treated as read-only.
- **Threads.** Uvicorn runs requests in a thread pool. Lookups take a small lock. Rebuilds run one at a time, so requests that arrive together after a sync wait for a single rebuild instead of each doing their own.

A new rule follows for anyone adding a way to hide listings, such as switching a source off. The filter must sit in `Store.all` or in `catalog.load_listings`, the one function the cache builds from. If the setting can change while the server runs (it's stored in the database rather than read from the environment at start), the change must also bump `catalog_version`.

## ETags

`GET /api/hackathons`, `GET /api/hackathons/{uid}` and `GET /api/tracked` send a weak `ETag`, which is a hash of the response body. For the listings, the hash leaves out the `now` field, which differs on every request. A request whose `If-None-Match` holds the current tag gets `304 Not Modified` with no body.

Browsers do this on their own, so the dashboard needed no change. Signed-in responses are `Cache-Control: private, no-cache` and signed-out ones `no-cache`. Both carry `Vary: Cookie`, so one account's copy is never reused for another.

Middleware that sets headers on every response, such as security headers, must leave `Cache-Control` alone where a route already set it. `Cache-Control: no-store` on these routes would turn the revalidation off.

## Running the load test

You need [k6](https://k6.io) and a Logr checkout with the `web` extra installed. Nothing here touches the network beyond localhost.

```sh
# 1. A synthetic database: 1,000 listings across five sources (about 1 in 8 also
#    listed on a second source, so dedupe has merging to do; some closed, some
#    delisted, some with moved dates), 200 users each tracking 50 with history,
#    teammates and to-dos, some with a default saved search. It also writes
#    load.db.users.json with a session token per user.
python scripts/load/make_db.py /tmp/load.db

# 2. The server as in production: OAuth mode, so requests can be signed in or
#    out. The client ids are never used; nobody signs in during the test.
LOGR_AUTH=oauth LOGR_SESSION_SECRET=$(python -c 'import secrets; print(secrets.token_hex(24))') \
LOGR_GITHUB_CLIENT_ID=load LOGR_GITHUB_CLIENT_SECRET=load \
  logr --db /tmp/load.db serve --port 8000 2> /tmp/serve.log

# 3. 50 requests a second for 60 s against each endpoint.
USERS=/tmp/load.db.users.json BASE_URL=http://127.0.0.1:8000 k6 run scripts/load/listings.js
USERS=/tmp/load.db.users.json BASE_URL=http://127.0.0.1:8000 k6 run scripts/load/tracked.js
```

Build the database shortly before a run, because its dates are relative to when it was built. Each script fails (non-zero exit) when a §6 threshold is missed.

- `listings.js` sends half its traffic signed in and half signed out. Its filters follow what the dashboard sends: mostly the first page unfiltered, then "load more", search, mode, deadline window, themes, sources, prize sort and minimum prize.
- `tracked.js` loads `/api/tracked` for random users.
- **Variables:** `RATE` (requests a second, default 50), `DURATION` (default `60s`), `SIGNED_IN_SHARE` (listings only, default 0.5), and `REVALIDATE=1`, which sends `If-None-Match` like a browser and so measures with 304s.
- **Client addresses.** Each k6 virtual user sends its own `X-Forwarded-For`, which uvicorn trusts from loopback as it would from a local Caddy. The per-address read limit (1,200 a minute) then applies to each simulated client, as in production, not to the whole test.
- **Statement count.** The §6 statement budget isn't a load-test number. `tests/test_perf.py::test_tracked_list_with_50_tracked_runs_at_most_10_statements` counts every statement on every connection for one request, the session lookup included.

To find the ceiling, raise `RATE` (for example `RATE=200 DURATION=30s`) until `dropped_iterations` appears. The server then runs flat out and latencies climb into seconds.

## Results

These were measured on 3 to 4 December 2026 on an Apple M2 laptop (8 cores, one `logr serve` process, k6 on the same machine), with the database from `make_db.py` (1,000 listings: 960 listed, 854 after dedupe; 200 users with 50 tracked each).

**This is not the 2-vCPU target machine.** A Python process uses about one core, and an M2 core is faster than a typical cloud vCPU. Treat the headroom column as the margin to spend there, and repeat the run on the real server before launch.

| Run (60 s, 50 req/s unless noted) | p50 | p95 | p99 | Served | Failed or dropped |
|---|---|---|---|---|---|
| Listings, before | 42.2 s | 58.2 s | 59.1 s | 7.3 req/s | 2,079 dropped, 5.6% timed out |
| Listings, before, at 5 req/s (30 s) | 101 ms | 121 ms | 134 ms | 5 req/s | 0 |
| Listings, after | 6.4 ms | 12.0 ms | 55.1 ms | 50 req/s | 0 |
| Listings, after, browsers revalidating (`REVALIDATE=1`) | 5.2 ms | 20.8 ms | 25.6 ms | 50 req/s | 0 |
| Listings, after, at 100 req/s (30 s) | 4.8 ms | 7.3 ms | 8.6 ms | 100 req/s | 0 |
| Listings, after, at 200 req/s (30 s): the ceiling | 2.1 s | 3.8 s | 3.9 s | about 150 req/s | 1,037 dropped |
| Tracked, before | 31.0 s | 56.5 s | 59.1 s | 7.4 req/s | 46.8% timed out |
| Tracked, before, at 5 req/s (30 s) | 106 ms | 125 ms | 136 ms | 5 req/s | 0 |
| Tracked, after | 6.4 ms | 8.0 ms | 8.7 ms | 50 req/s | 0 |

"Before" is the code as of Phase 7.2. It parsed and merged the whole catalog on every request, and saturated one core at about 7 requests a second. "After" includes the cache, ETags, and one more fix found by profiling: a search or region filter recompiled the city-alias patterns for every listing it looked at, and now does that once per search.

The p99 of the listings run includes the first requests after start, which build the cache (about 100 ms each); the slowest single request was 259 ms.

On a cache hit, `GET /api/tracked` with 50 tracked runs 10 statements in all, exactly the §6 limit:

- the WAL and schema checks when the request's connection opens;
- the session lookup and its own schema check, on a separate connection;
- the tracker's schema check;
- the tracked rows, teammates, to-dos and history;
- the catalog version.

A shared workspace's board (`?workspace_id=`, Phase 9.2) with 50 tracked runs 10 too: the membership check (`scopes.scope_for`, one statement) takes the place of the tracker's schema check, and the notes come with their authors in the tracked rows' query. `tests/test_workspaces_api.py::test_a_workspace_board_with_50_tracked_runs_at_most_10_statements` holds it there.

The old code ran the same 10 when every tracked hackathon still had its listing, plus two more for each one whose listing was gone (after an import, for example). The test now covers that case.

## When to move to Postgres

From `docs/PLAN.md` §7.7, move when either of these happens:

1. **A second app instance is needed.** That could be for high availability, or because one instance's CPU is saturated even with the cache. Check by raising `RATE` as above on the production machine: when real peak traffic comes near the ceiling, one instance is no longer enough.
2. **Write latency at p95 goes over 100 ms.** Writes are tracking changes, notes, preferences and syncs, and SQLite allows one writer at a time.

Until then, SQLite with WAL on one VM is simpler and cheaper. The cache already covers the read side, so reads alone are not a reason to move.

The swap is meant to stay contained. Listings go through `Store` (`logr.store`) and `catalog.load_listings`, and per-user data through `Tracker`, `SavedSearches`, `Preferences` and the account modules. The catalog version can stay a one-row table bumped by triggers in Postgres too. With several instances, each keeps its own cache and reads the same counter, so nothing else has to change.

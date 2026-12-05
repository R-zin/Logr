// Logr's service worker (Phase 9.5): the dashboard opens without a network,
// and "My hackathons" shows your list as it was when you last loaded it.
// `npm run build` writes it to out/sw.js (scripts/sw-build.mjs fills in BUILD);
// the dashboard registers it in production builds only (components/Offline.tsx).
//
// What it keeps, in this browser's Cache Storage:
// - logr-shell-<version>: the dashboard's own files (the static export), fetched
//   at install without cookies. They are the same for everyone. Each build has
//   its own version, and activating one deletes the others.
// - logr-tracked-v1-<user>: your answers to GET /api/tracked (one per board
//   address), the only API data it keeps. <user> is a hash of your user id.
// - logr-meta-v1: whose list that is, as /api/me last said.
//
// The rules (tested in scripts/sw.test.mjs and in the browser by e2e-oauth.mjs):
// - A kept list is served only when the network fails, and only from the cache
//   of the user /api/me last named. Whenever /api/me answers, every other
//   user's copy is deleted; when it names nobody (signed out), all of them.
// - A list is kept only if /api/me named the same user before the request and
//   after its answer arrived: an answer that raced a sign-in elsewhere is dropped.
// - A 403 or 404 for one board (removed from a workspace) deletes that board's copy.
// - A 401 from /api/tracked deletes the copies too. The dashboard deletes them
//   itself when you sign out (lib/offline.ts), without waiting for any of this.
// - Nothing else under /api is touched: those requests, every write and every
//   other site go to the network as if this worker weren't there.

const BUILD = /*LOGR_BUILD*/ { version: "dev", precache: [] } /*LOGR_BUILD_END*/;
const SHELL = `logr-shell-${BUILD.version}`;
const DATA_PREFIX = "logr-tracked-v1-";
const META = "logr-meta-v1";
const USER_KEY = "/__logr/user";
const SAVED_AT = "X-Logr-Saved-At";
const PRECACHED = new Set(BUILD.precache);

// Every read and change of whose data is kept runs one at a time, so a check
// and the write that depends on it can't interleave with a sign-out.
let queue = Promise.resolve();
function serial(fn) {
  const run = queue.then(fn, fn);
  queue = run.catch(() => {});
  return run;
}

async function hashUser(id) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(id));
  return [...new Uint8Array(digest)].slice(0, 16).map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** The hash of the user /api/me last named, or null. */
async function currentUser() {
  const hit = await caches.match(USER_KEY, { cacheName: META });
  return hit ? (await hit.text()) || null : null;
}

/** Make `hash` (or nobody) the current user and delete every other user's copy. */
async function setUser(hash) {
  const keep = hash ? DATA_PREFIX + hash : null;
  for (const name of await caches.keys()) {
    if (name.startsWith(DATA_PREFIX) && name !== keep) await caches.delete(name);
  }
  if (hash) await (await caches.open(META)).put(USER_KEY, new Response(hash));
  else await caches.delete(META); // signed out: no record of who it was, not even an empty one
}

async function onMe(request) {
  const response = await fetch(request);
  if (response.ok) {
    let id = null;
    try {
      const body = await response.clone().json();
      id = body && body.user && typeof body.user.id === "string" ? body.user.id : null;
    } catch {
      return response; // not the answer we know: change nothing
    }
    const hash = id ? await hashUser(id) : null;
    await serial(() => setUser(hash));
  }
  return response;
}

async function onTracked(request) {
  const before = await serial(currentUser);
  let response;
  try {
    response = await fetch(request);
  } catch (err) {
    const copy = await serial(async () => {
      const user = await currentUser();
      return user ? caches.match(request.url, { cacheName: DATA_PREFIX + user }) : undefined;
    });
    if (copy) return copy;
    throw err;
  }
  if (response.status === 401) {
    await serial(() => setUser(null));
  } else if (response.status === 403 || response.status === 404) {
    // this board isn't yours to read any more (removed from a workspace, or it's gone)
    await serial(async () => {
      for (const name of await caches.keys()) {
        if (name.startsWith(DATA_PREFIX)) await (await caches.open(name)).delete(request.url);
      }
    });
  } else if (response.status === 200 && before) {
    const body = await response.clone().arrayBuffer();
    await serial(async () => {
      if ((await currentUser()) !== before) return; // the user changed while it was on its way
      const cache = await caches.open(DATA_PREFIX + before);
      await cache.put(request.url, new Response(body, {
        status: 200,
        headers: { "Content-Type": "application/json", [SAVED_AT]: new Date().toISOString() },
      }));
    });
  }
  return response;
}

/** The network, else the kept copy at `key` (the page's address). */
async function networkFirst(request, key) {
  try {
    return await fetch(request);
  } catch (err) {
    const hit = await caches.match(key, { cacheName: SHELL });
    if (hit) return hit;
    throw err;
  }
}

/** Build files whose names carry their hash: the kept copy, else the network. */
async function cacheFirst(request) {
  return (await caches.match(request.url, { cacheName: SHELL, ignoreSearch: true })) || fetch(request);
}

/** `/mine` and `/mine/?x=1` are the page `/mine/`. */
function pageKey(url) {
  const path = url.pathname;
  return path.endsWith("/") || path.includes(".") ? path : `${path}/`;
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(SHELL);
      await cache.addAll(BUILD.precache.map((u) => new Request(u, { credentials: "omit", cache: "reload" })));
    })(),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      for (const name of await caches.keys()) {
        const ours = name.startsWith("logr-");
        const current = name === SHELL || name === META || name.startsWith(DATA_PREFIX);
        if (ours && !current) await caches.delete(name); // older builds and older formats
      }
      await self.clients.claim();
    })(),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  const path = url.pathname;
  if (path === "/api/me") return event.respondWith(onMe(request));
  if (path === "/api/tracked") return event.respondWith(onTracked(request));
  if (path === "/api" || path.startsWith("/api/") || path === "/sw.js") return;
  if (request.mode === "navigate") return event.respondWith(networkFirst(request, pageKey(url)));
  if (path.startsWith("/_next/static/")) return event.respondWith(cacheFirst(request));
  if (PRECACHED.has(path)) return event.respondWith(networkFirst(request, path));
});

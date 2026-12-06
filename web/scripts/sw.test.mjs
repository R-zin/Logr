// Tests of the service worker (web/sw/sw.js) and its build step
// (scripts/sw-build.mjs), run in Node against fake Cache Storage and a fake
// network: `node --test scripts/sw.test.mjs` (npm run test:sw).
//
// The rules that matter most: one user's tracked list is never served to
// another; signing out (or /api/me naming someone else) deletes it; nothing
// else under /api is kept. The browser test (e2e-oauth.mjs) checks the same in
// Chromium.
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import vm from "node:vm";
import ts from "typescript";
import { buildServiceWorker, inject, precacheList } from "./sw-build.mjs";

const ORIGIN = "https://logr.test";
const SOURCE = readFileSync(new URL("../sw/sw.js", import.meta.url), "utf8");
const BUILD = { version: "v2", precache: ["/", "/mine/", "/hackathon/", "/mine/index.txt", "/_next/static/chunks/a.js", "/manifest.webmanifest"] };

const abs = (u) => new URL(typeof u === "string" ? u : u.url, ORIGIN);
const keyOf = (u, ignoreSearch) => {
  const url = abs(u);
  return ignoreSearch ? url.origin + url.pathname : url.href;
};

class FakeCache {
  constructor(storage) {
    this.storage = storage;
    this.entries = new Map(); // url -> { body, init }
  }
  async put(req, res) {
    const body = await res.arrayBuffer();
    this.entries.set(keyOf(req), { body, init: { status: res.status, headers: [...res.headers] } });
  }
  async match(req, opts = {}) {
    for (const [k, v] of this.entries) {
      if (keyOf(k, opts.ignoreSearch) === keyOf(req, opts.ignoreSearch)) return new Response(v.body.slice(0), v.init);
    }
    return undefined;
  }
  async delete(req) {
    return this.entries.delete(keyOf(req));
  }
  async addAll(requests) {
    const got = [];
    for (const r of requests) {
      const res = await this.storage.world.fetch(r);
      if (!res.ok) throw new TypeError(`addAll: ${r.url} gave ${res.status}`);
      got.push([r, res]);
    }
    for (const [r, res] of got) await this.put(r, res);
  }
  async keys() {
    return [...this.entries.keys()].map((u) => ({ url: u }));
  }
}

class FakeCacheStorage {
  constructor(world) {
    this.world = world;
    this.caches = new Map();
  }
  async open(name) {
    if (!this.caches.has(name)) this.caches.set(name, new FakeCache(this));
    return this.caches.get(name);
  }
  async has(name) {
    return this.caches.has(name);
  }
  async delete(name) {
    return this.caches.delete(name);
  }
  async keys() {
    return [...this.caches.keys()];
  }
  async match(req, opts = {}) {
    const names = opts.cacheName ? [opts.cacheName] : [...this.caches.keys()];
    for (const n of names) {
      const c = this.caches.get(n);
      const hit = c && (await c.match(req, opts));
      if (hit) return hit;
    }
    return undefined;
  }
}

/** A service worker with its own caches and network. `world.net` answers
 *  fetches: (url, request) => Response | Promise<Response>, or throws (offline). */
function boot({ build = BUILD, caches } = {}) {
  const handlers = {};
  const world = {
    requests: [],
    net: () => {
      throw new TypeError("Failed to fetch");
    },
    async fetch(req) {
      const url = abs(req).href;
      world.requests.push({ url, credentials: req.credentials, mode: req.mode, cache: req.cache });
      return world.net(url, req);
    },
  };
  world.caches = caches ?? new FakeCacheStorage(world);
  world.caches.world = world;
  const self = {
    location: { origin: ORIGIN, href: ORIGIN + "/sw.js" },
    addEventListener: (type, fn) => (handlers[type] = fn),
    skipWaiting: async () => {},
    clients: { claim: async () => {} },
  };
  // In a worker, a relative URL is resolved against the worker's own address.
  class WorkerRequest extends Request {
    constructor(input, init) {
      super(typeof input === "string" ? new URL(input, ORIGIN).href : input, init);
    }
  }
  const ctx = vm.createContext({
    self, caches: world.caches, fetch: (r) => world.fetch(r), Response, Request: WorkerRequest, Headers, URL, TextEncoder, crypto,
    console, Promise, Date, Uint8Array, Error, TypeError, JSON,
  });
  vm.runInContext(inject(SOURCE, build), ctx, { filename: "sw.js" });

  world.request = (path, { mode = "cors", method = "GET", credentials = "same-origin" } = {}) =>
    ({ url: abs(path).href, method, mode, credentials, cache: "default" });
  /** Dispatch a fetch event: { handled, response } (response: the worker's answer, or "network error"). */
  world.dispatch = async (path, opts) => {
    let answer = null;
    const waits = [];
    handlers.fetch({ request: world.request(path, opts), respondWith: (p) => (answer = p), waitUntil: (p) => waits.push(p) });
    if (answer === null) return { handled: false };
    try {
      const response = await answer;
      await Promise.all(waits);
      return { handled: true, response };
    } catch (e) {
      return { handled: true, response: "network error", error: e };
    }
  };
  world.lifecycle = async (type) => {
    const waits = [];
    handlers[type]({ waitUntil: (p) => waits.push(p) });
    await Promise.all(waits);
  };
  return world;
}

const json = (body, status = 200, headers = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
const meIs = (id) => json({ user: id ? { id, login: id } : null, auth_mode: "oauth", providers: ["github"], is_admin: false });

/** A server with one signed-in user at a time (`world.who`): /api/me and /api/tracked answer for them. */
function server(world, who) {
  world.who = who;
  world.net = (url) => {
    const u = new URL(url);
    if (u.pathname === "/api/me") return meIs(world.who);
    if (u.pathname === "/api/tracked") {
      if (!world.who) return json({ detail: "login required" }, 401);
      return json([{ uid: `devpost:${world.who}-only`, owner: world.who, query: u.search }]);
    }
    return new Response(`network ${u.pathname}`, { status: 200, headers: { "Content-Type": "text/html" } });
  };
}
const offline = (world) => {
  world.net = () => {
    throw new TypeError("Failed to fetch");
  };
};
const dataCaches = async (world) => (await world.caches.keys()).filter((k) => k.startsWith("logr-tracked-"));
const bodyOf = async (r) => (r && r !== "network error" ? JSON.parse(await r.text()) : r);

test("keeps the signed-in user's tracked list and shows it offline, with when it was saved", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  const online = await w.dispatch("/api/tracked");
  assert.equal(online.handled, true);
  assert.equal(online.response.headers.get("X-Logr-Saved-At"), null, "a network answer is passed through as it is");
  assert.equal((await bodyOf(online.response))[0].owner, "alice");
  offline(w);
  const off = await w.dispatch("/api/tracked");
  assert.equal((await bodyOf(off.response))[0].owner, "alice");
  const saved = off.response.headers.get("X-Logr-Saved-At");
  assert.ok(saved && !Number.isNaN(Date.parse(saved)), `saved-at: ${saved}`);
  assert.equal((await dataCaches(w)).length, 1);
  assert.ok(!(await dataCaches(w))[0].includes("alice"), "the cache name holds a hash, not the user id");
});

test("never serves one user's list to another", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  await w.dispatch("/api/tracked");
  server(w, "bob"); // Bob signs in on the same browser
  await w.dispatch("/api/me");
  offline(w);
  const off = await w.dispatch("/api/tracked");
  assert.equal(off.response, "network error", "Bob gets no copy: he never loaded his list here");
  assert.deepEqual(await dataCaches(w), [], "Alice's copy was deleted when /api/me named Bob");
  // and once Bob loads his own list, only his is there
  server(w, "bob");
  await w.dispatch("/api/tracked");
  offline(w);
  assert.equal((await bodyOf((await w.dispatch("/api/tracked")).response))[0].owner, "bob");
  assert.equal((await dataCaches(w)).length, 1);
});

test("signing out deletes every copy", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  await w.dispatch("/api/tracked");
  server(w, null); // /api/me now says nobody is signed in
  await w.dispatch("/api/me");
  assert.deepEqual(await dataCaches(w), []);
  // nothing of the user's is left, not even an empty record of who it was
  // (the browser test checks every logr-tracked-/logr-meta- cache is gone)
  assert.deepEqual((await w.caches.keys()).filter((k) => k.startsWith("logr-meta-")), []);
  await w.dispatch("/api/me"); // and a page loaded signed out doesn't make one
  assert.deepEqual((await w.caches.keys()).filter((k) => k.startsWith("logr-meta-")), []);
  offline(w);
  assert.equal((await w.dispatch("/api/tracked")).response, "network error");
});

test("a 401 from /api/tracked deletes the copies", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  await w.dispatch("/api/tracked");
  w.who = null; // the session ended on the server (signed out elsewhere, expired)
  const r = await w.dispatch("/api/tracked");
  assert.equal(r.response.status, 401);
  assert.deepEqual(await dataCaches(w), []);
  offline(w);
  assert.equal((await w.dispatch("/api/tracked")).response, "network error");
});

test("an answer that raced a change of user is dropped", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  let release;
  const slow = new Promise((r) => (release = r));
  const base = w.net;
  w.net = (url, req) => (new URL(url).pathname === "/api/tracked" ? slow.then(() => json([{ owner: "alice" }])) : base(url, req));
  const pending = w.dispatch("/api/tracked"); // Alice's list is on its way...
  w.who = "bob"; // ...when Bob signs in, in another tab
  await w.dispatch("/api/me");
  release();
  await pending;
  offline(w);
  assert.equal((await w.dispatch("/api/tracked")).response, "network error");
  assert.deepEqual(await dataCaches(w), []);
});

test("a copy left without its owner is never served", async () => {
  // e.g. the worker finished writing Alice's list just after the dashboard
  // cleared everything on sign-out: the list exists, but nobody is current.
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  await w.dispatch("/api/tracked");
  await w.caches.delete("logr-meta-v1");
  offline(w);
  assert.equal((await w.dispatch("/api/tracked")).response, "network error");
  // nor while another user is current
  server(w, "bob");
  await w.dispatch("/api/me");
  const orphan = await w.caches.open("logr-tracked-v1-0123456789abcdef0123456789abcdef");
  await orphan.put("/api/tracked", json([{ owner: "mallory" }]));
  offline(w);
  assert.equal((await w.dispatch("/api/tracked")).response, "network error");
});

test("nothing is kept before /api/me has named a user", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/tracked"); // a page that was open before the worker started
  assert.deepEqual(await dataCaches(w), []);
  offline(w);
  assert.equal((await w.dispatch("/api/tracked")).response, "network error");
});

test("a board the server no longer shows you (removed from a workspace) loses its copy", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  await w.dispatch("/api/tracked");
  await w.dispatch("/api/tracked?workspace_id=3");
  const net = w.net;
  for (const status of [403, 404]) {
    w.net = (url) => (new URL(url).search === "?workspace_id=3" ? json({ detail: "not found" }, status) : net(url));
    assert.equal((await w.dispatch("/api/tracked?workspace_id=3")).response.status, status);
    offline(w);
    assert.equal((await w.dispatch("/api/tracked?workspace_id=3")).response, "network error", `after a ${status}`);
    assert.equal((await bodyOf((await w.dispatch("/api/tracked")).response))[0].query, "", "the own board stays");
    w.net = net;
    await w.dispatch("/api/tracked?workspace_id=3");
  }
});

test("each board's list is kept under its own address", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  await w.dispatch("/api/tracked");
  await w.dispatch("/api/tracked?workspace_id=3");
  offline(w);
  assert.equal((await bodyOf((await w.dispatch("/api/tracked?workspace_id=3")).response))[0].query, "?workspace_id=3");
  assert.equal((await bodyOf((await w.dispatch("/api/tracked")).response))[0].query, "");
  assert.equal((await w.dispatch("/api/tracked?workspace_id=4")).response, "network error");
});

test("other API calls, writes and other sites go straight to the network", async () => {
  const w = boot();
  server(w, "alice");
  await w.dispatch("/api/me");
  for (const [path, opts] of [
    ["/api/hackathons"], ["/api/me/export"], ["/api/calendar.ics?token=secret"], ["/api/prefs"], ["/api/stats"],
    ["/api/tracked", { method: "POST" }], ["/api/tracked/devpost:1", { method: "PATCH" }],
    ["/api/auth/github/login?next=/", { mode: "navigate" }], ["/api/me", { method: "DELETE" }],
    ["https://avatars.githubusercontent.com/u/1"], ["https://elsewhere.example/mine/", { mode: "navigate" }],
    ["/sw.js"],
  ]) {
    assert.equal((await w.dispatch(path, opts)).handled, false, `${opts?.method || "GET"} ${path}`);
  }
  const kept = [];
  for (const name of await w.caches.keys()) for (const r of await (await w.caches.open(name)).keys()) kept.push(r.url);
  assert.ok(kept.every((u) => !u.includes("/api/") || u.endsWith("/__logr/user")), kept.join(", "));
});

test("install keeps the dashboard's files, fetched without cookies; activate deletes older versions", async () => {
  const caches = new FakeCacheStorage(null);
  for (const name of ["logr-shell-v1", "logr-tracked-v0-abc", "logr-tracked-v1-abc", "logr-meta-v1", "someone-elses-cache"])
    await caches.open(name);
  const w = boot({ caches });
  server(w, null);
  await w.lifecycle("install");
  const shell = await w.caches.open("logr-shell-v2");
  assert.deepEqual((await shell.keys()).map((r) => new URL(r.url).pathname).sort(), [...BUILD.precache].sort());
  const installs = w.requests.filter((r) => BUILD.precache.includes(new URL(r.url).pathname));
  assert.equal(installs.length, BUILD.precache.length);
  assert.ok(installs.every((r) => r.credentials === "omit"), "the shell is fetched without cookies");
  await w.lifecycle("activate");
  assert.deepEqual((await w.caches.keys()).sort(), ["logr-meta-v1", "logr-shell-v2", "logr-tracked-v1-abc", "someone-elses-cache"]);
});

test("pages: the network first, the kept copy when offline", async () => {
  const w = boot();
  server(w, null);
  await w.lifecycle("install");
  const online = await w.dispatch("/mine/", { mode: "navigate" });
  assert.equal(await online.response.text(), "network /mine/");
  w.net = (url) => {
    if (new URL(url).pathname.startsWith("/_next/")) throw new Error("static files must come from the cache");
    throw new TypeError("Failed to fetch");
  };
  for (const [path, page] of [["/mine/", "/mine/"], ["/mine", "/mine/"], ["/hackathon/?uid=devpost%3A1", "/hackathon/"], ["/", "/"]]) {
    const r = await w.dispatch(path, { mode: "navigate" });
    assert.equal(await r.response.text(), `network ${page}`, path); // what install fetched
  }
  assert.equal((await w.dispatch("/nowhere/", { mode: "navigate" })).response, "network error");
  assert.equal(await (await w.dispatch("/_next/static/chunks/a.js")).response.text(), "network /_next/static/chunks/a.js");
  assert.equal(await (await w.dispatch("/mine/index.txt?_rsc=x1")).response.text(), "network /mine/index.txt");
  assert.equal((await w.dispatch("/_next/static/chunks/other.js")).response, "network error");
});

// --- the build step -------------------------------------------------------------

function fakeExport() {
  const out = mkdtempSync(join(tmpdir(), "logr-out-"));
  for (const [p, body] of [
    ["index.html", "<html>home</html>"], ["index.txt", "rsc"], ["mine/index.html", "mine"], ["mine/index.txt", "rsc"],
    ["404.html", "404"], ["404/index.html", "404 again"], ["csp.json", "{}"], ["_next/static/chunks/a.js", "a"],
    ["icons/icon-192.png", "png"], ["manifest.webmanifest", "{}"],
  ]) {
    mkdirSync(join(out, p, ".."), { recursive: true });
    writeFileSync(join(out, p), body);
  }
  return out;
}

test("the build lists the export's files by the address they're served at", () => {
  const out = fakeExport();
  assert.deepEqual(precacheList(out), [
    "/", "/404.html", "/_next/static/chunks/a.js", "/icons/icon-192.png", "/index.txt", "/manifest.webmanifest",
    "/mine/", "/mine/index.txt",
  ]);
});

test("the build writes out/sw.js with a version that changes with the files", () => {
  const out = fakeExport();
  const first = buildServiceWorker(out, SOURCE);
  const sw = readFileSync(join(out, "sw.js"), "utf8");
  assert.ok(sw.includes(`"version":"${first.version}"`) && sw.includes('"/mine/"'));
  assert.ok(!/version: "dev"/.test(sw), "the placeholder is replaced");
  assert.equal(buildServiceWorker(out, SOURCE).version, first.version, "same files, same version (sw.js itself isn't listed)");
  writeFileSync(join(out, "mine/index.html"), "mine, changed");
  assert.notEqual(buildServiceWorker(out, SOURCE).version, first.version);
  assert.throws(() => inject("no marker here", first), /marker/);
});

// --- the page's side: which board's list it asks for (lib/offline.ts) -----------------------------
// lib/api.ts and lib/offline.ts, compiled as they are (types stripped) into a
// fresh folder, so each test gets its own module state; fetch and
// sessionStorage are stand-ins for the browser's.

async function pageLib() {
  const dir = mkdtempSync(join(tmpdir(), "logr-lib-"));
  for (const name of ["api", "offline"]) {
    const src = readFileSync(new URL(`../lib/${name}.ts`, import.meta.url), "utf8");
    const { outputText } = ts.transpileModule(src, {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    });
    writeFileSync(join(dir, `${name}.mjs`), outputText.replaceAll('from "./api"', 'from "./api.mjs"'));
  }
  const offline = await import(pathToFileURL(join(dir, "offline.mjs")).href);
  return { ...offline, lib: await import(pathToFileURL(join(dir, "api.mjs")).href) };
}

async function asPage({ picked, mine = [5], online = true }, fn) {
  const store = new Map(picked ? [["logr_ws", String(picked)]] : []);
  const asked = [];
  const saved = { fetch: globalThis.fetch, sessionStorage: globalThis.sessionStorage };
  globalThis.sessionStorage = {
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => void store.set(k, String(v)),
    removeItem: (k) => void store.delete(k),
  };
  globalThis.fetch = async (url) => {
    asked.push(String(url));
    if (url === "/api/workspaces") {
      if (!online) throw new TypeError("Failed to fetch");
      return json({ enabled: true, workspaces: mine.map((id) => ({ id, name: `ws ${id}`, role: "viewer", members: 2, created_at: "" })) });
    }
    // the worker answers /api/tracked offline from the copy it kept for that address
    return json([{ uid: `devpost:${url}` }], 200, online ? {} : { "X-Logr-Saved-At": "2026-12-01T00:00:00Z" });
  };
  try {
    await fn(await pageLib(), asked, store);
  } finally {
    globalThis.fetch = saved.fetch;
    if (saved.sessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = saved.sessionStorage;
  }
}

test("My hackathons asks for the board picked in the switcher, so the copy kept is that board's", async () => {
  await asPage({ picked: 5 }, async ({ loadTracked }, asked) => {
    const got = await loadTracked();
    assert.deepEqual(asked, ["/api/workspaces", "/api/tracked?workspace_id=5"]);
    assert.equal(got.items[0].uid, "devpost:/api/tracked?workspace_id=5");
    assert.equal(got.savedAt, null);
    await loadTracked({ archived: true });
    assert.equal(asked.at(-1), "/api/tracked?archived=true&workspace_id=5", "checked once per page load");
    assert.equal(asked.length, 3);
  });
  await asPage({ picked: null }, async ({ loadTracked }, asked) => {
    await loadTracked();
    assert.deepEqual(asked, ["/api/tracked"], "your own board: no workspace to check");
  });
});

test("offline, the picked board's kept copy is asked for; a board you left falls back to your own", async () => {
  await asPage({ picked: 5, online: false }, async ({ loadTracked }, asked) => {
    const got = await loadTracked();
    assert.deepEqual(asked, ["/api/workspaces", "/api/tracked?workspace_id=5"]);
    assert.equal(got.savedAt, "2026-12-01T00:00:00Z");
  });
  await asPage({ picked: 5, mine: [6] }, async ({ loadTracked }, asked, store) => {
    await loadTracked();
    assert.deepEqual(asked, ["/api/workspaces", "/api/tracked"]);
    assert.equal(store.has("logr_ws"), false, "the stale choice is forgotten");
  });
});

test("Stats, the portfolio and your mute are the picked board's too (Phase 9.5 and 9.3 on 9.2's switcher)", async () => {
  await asPage({ picked: 5 }, async ({ lib }, asked) => {
    await lib.stats.get({ tz: "UTC" });
    await lib.api.portfolio();
    assert.deepEqual(asked, ["/api/workspaces", "/api/stats?tz=UTC&workspace_id=5", "/api/portfolio?workspace_id=5"]);
    await lib.stats.get({ tz: "UTC", workspace_id: undefined });
    assert.equal(asked.at(-1), "/api/stats?tz=UTC", "a query that names its board keeps it");
    await lib.api.muted("devpost:x", 5);
    await lib.api.muted("devpost:x", null);
    assert.deepEqual(asked.slice(-2), ["/api/tracked/devpost%3Ax/mute?workspace_id=5", "/api/tracked/devpost%3Ax/mute"]);
  });
});

test("the copies of workspace boards you're no longer in go when your workspaces load", async () => {
  const storage = new FakeCacheStorage({ fetch: async () => { throw new TypeError("offline"); } });
  const kept = await storage.open("logr-tracked-v1-abc");
  for (const q of ["", "?workspace_id=5", "?workspace_id=6", "?archived=true&workspace_id=6"]) {
    await kept.put(`${ORIGIN}/api/tracked${q}`, json([{ uid: "devpost:x" }]));
  }
  const shell = await storage.open("logr-shell-v2");
  await shell.put(`${ORIGIN}/mine/?workspace_id=6`, new Response("the page"));
  const saved = globalThis.caches;
  globalThis.caches = storage;
  try {
    const { forgetOtherBoards } = await pageLib();
    await forgetOtherBoards([5]); // removed from 6
  } finally {
    if (saved === undefined) delete globalThis.caches;
    else globalThis.caches = saved;
  }
  assert.deepEqual((await kept.keys()).map((r) => r.url), [`${ORIGIN}/api/tracked`, `${ORIGIN}/api/tracked?workspace_id=5`]);
  assert.equal((await shell.keys()).length, 1, "the dashboard's own files stay");
});

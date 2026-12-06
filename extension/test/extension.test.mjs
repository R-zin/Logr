// node --test extension/test/extension.test.mjs  (no browser; chrome.* is faked)
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import {
  buildRequest,
  chooseInput,
  draftId,
  errorMessage,
  hostPermission,
  isLinkedIn,
  isToken,
  meRequest,
  reviewUrl,
  serverOrigin,
} from "../lib.js";

const EXT = join(dirname(fileURLToPath(import.meta.url)), "..");
const read = (f) => readFileSync(join(EXT, f), "utf8");
const TOKEN = "logr_pat_" + "a".repeat(40);
const LINKEDIN_PAGES = [
  "https://www.linkedin.com/posts/someone_hackathon-activity-1",
  "https://linkedin.com/feed/",
  "https://in.linkedin.com/in/x",
  "https://WWW.LinkedIn.COM./posts/x",
  "https://lnkd.in/abc",
  "https://www.linkedin.cn/x",
  "http://linkedin.com:8080/x",
];

test("LinkedIn and its subdomains and shortener are recognised, look-alikes are not", () => {
  for (const u of LINKEDIN_PAGES) assert.equal(isLinkedIn(u), true, u);
  for (const u of ["https://notlinkedin.com/x", "https://linkedin.com.evil.example/x", "https://devpost.com/?u=linkedin.com", "", "nonsense"]) {
    assert.equal(isLinkedIn(u), false, u);
  }
});

test("the LinkedIn list is the server's (ingest_policy.NEVER_FETCH)", () => {
  const py = readFileSync(join(EXT, "..", "src", "logr", "ingest_policy.py"), "utf8");
  const server = py.match(/NEVER_FETCH = frozenset\(\{([^}]*)\}\)/)[1].match(/"([^"]+)"/g).map((s) => s.slice(1, -1));
  const ours = read("lib.js").match(/const LINKEDIN = \[([^\]]*)\]/)[1].match(/"([^"]+)"/g).map((s) => s.slice(1, -1));
  assert.deepEqual(ours.sort(), server.sort());
});

test("on LinkedIn only the selection is sent, never the address", () => {
  for (const u of LINKEDIN_PAGES) {
    assert.ok(chooseInput(u, "").error, u);
    assert.ok(chooseInput(u, "   \n").error, u);
    const input = chooseInput(u, "  Garage Hack 2026, apply by May 1  ");
    assert.deepEqual(input, { text: "Garage Hack 2026, apply by May 1" }, u);
    const req = buildRequest("https://logr.example.org", TOKEN, input);
    assert.doesNotMatch(req.init.body, /linkedin|lnkd/i, u);
  }
});

test("buildRequest refuses a LinkedIn address even if asked to send one", () => {
  assert.throws(() => buildRequest("https://logr.example.org", TOKEN, { url: LINKEDIN_PAGES[0] }));
  assert.throws(() => buildRequest("https://logr.example.org", TOKEN, {}));
});

test("elsewhere: the selection if there is one, else the page's address without its fragment", () => {
  assert.deepEqual(chooseInput("https://devpost.com/h#rules", ""), { url: "https://devpost.com/h" });
  assert.deepEqual(chooseInput("https://devpost.com/h#rules", " picked text "),
    { text: "picked text", sourceUrl: "https://devpost.com/h" });
  assert.ok(chooseInput("chrome://extensions/", "").error);
  assert.ok(chooseInput("file:///etc/passwd", "").error);
  assert.ok(chooseInput("", "").error);
  assert.equal(chooseInput("https://x.example", "y".repeat(60_000)).text.length, 50_000);
});

test("a user name or password in a tab's address never leaves the browser", () => {
  const tab = "https://alice:hunter2@intranet.example.org/hack?x=1#frag";
  assert.deepEqual(chooseInput(tab, ""), { url: "https://intranet.example.org/hack?x=1" });
  assert.deepEqual(chooseInput(tab, "picked"), { text: "picked", sourceUrl: "https://intranet.example.org/hack?x=1" });
  const body = buildRequest("https://logr.example.org", TOKEN, chooseInput(tab, "picked")).init.body;
  assert.doesNotMatch(body, /hunter2|alice/);
});

test("selected text goes as an extension draft with the page it came from, never LinkedIn's", () => {
  const sent = (u, sel) => JSON.parse(buildRequest("https://logr.example.org", TOKEN, chooseInput(u, sel)).init.body);
  assert.deepEqual(sent("https://devpost.com/h#x", "picked"),
    { text: "picked", source_kind: "extension", source_url: "https://devpost.com/h" });
  assert.deepEqual(sent(LINKEDIN_PAGES[0], "picked"), { text: "picked", source_kind: "extension" });
  assert.deepEqual(sent("https://devpost.com/h", ""), { url: "https://devpost.com/h" });
  const forced = buildRequest("https://logr.example.org", TOKEN, { text: "t", sourceUrl: LINKEDIN_PAGES[0] });
  assert.doesNotMatch(forced.init.body, /linkedin|lnkd/i);
});

test("the request: Bearer token, JSON, no cookies, no redirects", () => {
  const req = buildRequest("https://logr.example.org", TOKEN, { url: "https://devpost.com/h" });
  assert.equal(req.url, "https://logr.example.org/api/ingest");
  assert.equal(req.init.method, "POST");
  assert.equal(req.init.headers.Authorization, `Bearer ${TOKEN}`);
  assert.equal(req.init.headers["Content-Type"], "application/json");
  assert.equal(req.init.credentials, "omit");
  assert.equal(req.init.redirect, "error");
  assert.deepEqual(JSON.parse(req.init.body), { url: "https://devpost.com/h" });
  const me = meRequest("https://logr.example.org", TOKEN);
  assert.equal(me.url, "https://logr.example.org/api/me");
  assert.equal(me.init.credentials, "omit");
});

test("server address: https, or http only on this computer; tokens look right", () => {
  assert.equal(serverOrigin(" https://logr.example.org/settings/ "), "https://logr.example.org");
  assert.equal(serverOrigin("http://127.0.0.1:8000"), "http://127.0.0.1:8000");
  assert.equal(serverOrigin("http://localhost:3000/x"), "http://localhost:3000");
  for (const bad of ["http://logr.example.org", "ftp://x", "logr.example.org", "", "https://u:p@logr.example.org"]) {
    assert.throws(() => serverOrigin(bad), bad);
  }
  assert.equal(hostPermission("http://127.0.0.1:8000"), "http://127.0.0.1/*");
  assert.equal(hostPermission("https://logr.example.org"), "https://logr.example.org/*");
  assert.equal(isToken(TOKEN), true);
  for (const bad of ["", "abc", "logr_pat_", "logr_pat_ has spaces in it here", `x${TOKEN}`, null]) assert.equal(isToken(bad), false);
});

test("the draft is opened on the add page", () => {
  assert.equal(draftId({ id: 7 }), 7);
  assert.equal(draftId({ draft_id: 8 }), 8);
  assert.equal(draftId({ id: "7" }), null);
  assert.equal(draftId(null), null);
  assert.equal(reviewUrl("https://logr.example.org", 7), "https://logr.example.org/add/?draft=7");
  assert.match(errorMessage(401, null), /revoked or expired/);
  assert.equal(errorMessage(422, { detail: { message: "Paste the text instead" } }), "Paste the text instead");
});

test("manifest: MV3, the least permissions, host access only at runtime, strict CSP", () => {
  const m = JSON.parse(read("manifest.json"));
  assert.equal(m.manifest_version, 3);
  assert.deepEqual(m.permissions.sort(), ["activeTab", "scripting", "storage"]);
  assert.equal(m.host_permissions, undefined);
  assert.equal(m.content_scripts, undefined);
  assert.equal(m.externally_connectable, undefined);
  assert.equal(m.web_accessible_resources, undefined);
  for (const p of m.optional_host_permissions) assert.ok(p.startsWith("https://") || /^http:\/\/(localhost|127\.0\.0\.1)\//.test(p), p);
  const csp = m.content_security_policy.extension_pages;
  assert.match(csp, /script-src 'self';/);
  assert.match(csp, /object-src 'none'/);
  assert.doesNotMatch(csp, /unsafe|https?:|\*/);
});

test("no remote code, no analytics, nothing kept but in chrome.storage.local", () => {
  const files = readdirSync(EXT).filter((f) => /\.(js|html|css)$/.test(f));
  for (const f of files) {
    const src = read(f);
    assert.doesNotMatch(src, /<script[^>]+src=["']https?:/i, f);
    assert.doesNotMatch(src, /\beval\(|new Function\(|importScripts\(|import\(\s*["'`]https?:/, f);
    assert.doesNotMatch(src, /analytics|gtag|sentry|localStorage|sessionStorage|indexedDB|storage\.sync/i, f);
    assert.doesNotMatch(src, /@import|url\(\s*["']?https?:/i, f);
  }
  assert.doesNotMatch(read("options.html"), /<script(?![^>]*src="options\.js")/);
});

// --- the service worker itself, with chrome.* faked ----------------------------

async function clickOn(tab, { selection = "", stored = { server: "https://logr.example.org", token: TOKEN }, granted = true, answer } = {}) {
  const calls = { fetch: [], tabs: [], options: 0, badge: [] };
  let onClicked;
  globalThis.chrome = {
    storage: { local: { get: async () => ({ ...stored }) } },
    permissions: { contains: async () => granted },
    scripting: { executeScript: async () => [{ result: selection }] },
    action: {
      onClicked: { addListener: (fn) => (onClicked = fn) },
      setBadgeText: async (x) => calls.badge.push(x.text),
      setTitle: async () => {},
    },
    runtime: { openOptionsPage: async () => calls.options++ },
    tabs: { create: async (x) => calls.tabs.push(x.url) },
  };
  globalThis.fetch = async (url, init) => {
    calls.fetch.push({ url, init });
    const a = answer ?? { status: 201, body: { id: 42 } };
    return { ok: a.status < 300, status: a.status, json: async () => a.body };
  };
  await import(`../background.js?${Math.random()}`);
  onClicked({ id: 1, index: 0, ...tab });
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
  return calls;
}

test("clicking on a page sends its address and opens the draft", async () => {
  const c = await clickOn({ url: "https://devpost.com/h" });
  assert.equal(c.fetch.length, 1);
  assert.deepEqual(JSON.parse(c.fetch[0].init.body), { url: "https://devpost.com/h" });
  assert.deepEqual(c.tabs, ["https://logr.example.org/add/?draft=42"]);
});

test("clicking on LinkedIn with nothing selected sends nothing; with a selection, only the text", async () => {
  for (const url of LINKEDIN_PAGES) {
    const none = await clickOn({ url });
    assert.equal(none.fetch.length, 0, url);
    assert.deepEqual(none.badge, ["!"]);
    const some = await clickOn({ url }, { selection: "Garage Hack, apply by May 1" });
    assert.equal(some.fetch.length, 1);
    assert.deepEqual(JSON.parse(some.fetch[0].init.body), { text: "Garage Hack, apply by May 1", source_kind: "extension" });
    assert.doesNotMatch(JSON.stringify(some.fetch[0]), /linkedin|lnkd/i);
  }
});

test("not set up, or no permission for the server: the options page, and nothing sent", async () => {
  const a = await clickOn({ url: "https://devpost.com/h" }, { stored: {} });
  const b = await clickOn({ url: "https://devpost.com/h" }, { granted: false });
  for (const c of [a, b]) {
    assert.equal(c.fetch.length, 0);
    assert.equal(c.options, 1);
  }
});

test("a refused token opens nothing", async () => {
  const c = await clickOn({ url: "https://devpost.com/h" }, { answer: { status: 401, body: { id: 42, detail: "no" } } });
  assert.equal(c.fetch.length, 1);
  assert.deepEqual(c.tabs, []);
  assert.equal(c.badge.at(-1), "!");
});

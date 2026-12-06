// End-to-end smoke test against a running `logr serve` (real API + built dashboard).
// Usage: node scripts/smoke.mjs [base-url=http://127.0.0.1:8000]
// It loads every page and checks for content, console errors, failed /api
// calls and the Content Security Policy (each page must carry one, and nothing
// on it may be blocked). Almost read-only: opening Discover records the local
// user's last look at it (the discover_seen_at preference), as any visit does,
// and the Discover check hides one listing and undoes it.
import { createRequire } from "node:module";
const { chromium } = createRequire(import.meta.url)("playwright");

const B = process.argv[2] || "http://127.0.0.1:8000";
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
page.setDefaultTimeout(10_000); // a broken page should fail fast, not hang for 30s
const problems = [];
// "status path" of an error response a check provokes on purpose
let expected = null;
const isExpected = (status, url) => expected === `${status} ${new URL(url).pathname}`;
// Anything the page's CSP blocks fails the run: the browser reports it in the
// console ("Refused to ...") and as a securitypolicyviolation event.
await page.exposeBinding("__logrCspViolation", (_source, v) => problems.push("CSP violation: " + v));
await page.addInitScript(() => {
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__logrCspViolation(`${e.effectiveDirective} blocked ${e.blockedURI || "inline"} on ${location.pathname}`);
  });
});
page.on("console", (m) => {
  if (/Refused to|Content Security Policy/i.test(m.text())) problems.push("CSP console: " + m.text());
  if (m.type() !== "error") return;
  const at = m.location()?.url;
  const status = Number(/status of (\d{3})/.exec(m.text())?.[1]);
  if (!(at && status && isExpected(status, at))) problems.push("console: " + m.text());
});
page.on("response", (r) => {
  if (r.url().includes("/api/") && r.status() >= 400 && !isExpected(r.status(), r.url()))
    problems.push(`HTTP ${r.status()} ${r.request().method()} ${r.url()}`);
});
let failed = 0;
async function check(name, path, test) {
  try {
    const res = await page.goto(B + path);
    const csp = res?.headers()["content-security-policy"] ?? "";
    if (!/script-src 'self' 'sha256-/.test(csp) || !/frame-ancestors 'none'/.test(csp))
      throw new Error(`no per-page CSP with script hashes (got ${JSON.stringify(csp)})`);
    await page.waitForLoadState("networkidle");
    const text = await page.locator("main").innerText();
    if (!(await test(text))) throw new Error("expected content missing");
    console.log("ok  ", name);
  } catch (e) {
    failed++;
    console.log("FAIL", name, "-", e.message.split("\n")[0]);
  }
}
await check("discover", "/?no_prefs=1", (t) => /\d+ hackathons?/.test(t));
// Phase 8.2-8.3: the sort menu, the new filters, "not interested" and its undo.
const apiGet = (path) => page.evaluate((p) => fetch(p).then((r) => r.json()), path);
await check("discover: sorts, filters, not interested", "/?no_prefs=1", async () => {
  const sorts = await page.getByLabel("Sort by").locator("option").allInnerTexts();
  if (sorts.join("|") !== "Deadline|For you|Prize|Newest|Starts soonest|Most participants") throw new Error(`sort options: ${sorts}`);
  await page.getByRole("button", { name: /More filters/ }).click();
  for (const name of ["Ideathon", "Free to enter", "Include invite-only", "Show hidden"])
    await page.getByText(name, { exact: true }).waitFor();
  await page.getByLabel("Open to", { exact: true }).selectOption("student");
  await page.waitForURL(/open_to=student/);
  await page.getByLabel("Sort by").selectOption("newest");
  await page.waitForURL(/sort=newest/);
  await page.waitForLoadState("networkidle");
  if (!(await apiGet("/api/prefs")).discover_seen_at?.value) throw new Error("the visit wasn't recorded");
  const hide = page.getByRole("button", { name: /^Not interested in / }).first();
  const name = await hide.getAttribute("aria-label");
  await hide.click();
  await page.getByText(/It won.t show in your lists/).waitFor();
  if ((await apiGet("/api/not-interested")).items.length !== 1) throw new Error("not hidden on the server");
  await page.getByRole("button", { name: "Undo" }).click();
  await page.getByRole("button", { name }).waitFor();
  return (await apiGet("/api/not-interested")).items.length === 0;
});
await check("my hackathons", "/mine/", (t) => /Pipeline|not tracking|Track/i.test(t));
await check("calendar", "/calendar/", (t) => /Mon|Tue/.test(t));
await check("stats", "/stats/", (t) => /Stats/.test(t) && (/Month by month/.test(t) || /Nothing to count yet/.test(t))); // Phase 9.5
await check("saved searches", "/searches/", (t) => t.length > 0);
await check("settings", "/settings/", (t) => /sync|timezone/i.test(t) && /Download your data/.test(t) && /Are you a student\?/.test(t));
await check("admin", "/admin/", (t) => /Admin/.test(t) && /Sync/.test(t));
await check("add a hackathon", "/add/", (t) => /Only me/.test(t) && /Added by you/.test(t) && /Your suggestions/.test(t));
await check("suggestion review", "/admin/suggestions/", (t) => /Suggested hackathons/.test(t) && /Waiting/.test(t));
await check("refused sign-in notice", "/?login_error=invite_required&no_prefs=1",
  (t) => /invite-only/.test(t) && !page.url().includes("login_error"));
await check("email confirmation, bad link", "/confirm-email/?token=not-a-real-token", async (t) => {
  if (page.url().includes("token=") || !/Press Confirm/.test(t)) return false;
  expected = "400 /api/email/confirm";
  await page.getByRole("button", { name: "Confirm" }).click();
  const shown = await page.getByText(/unknown, already used or expired/).waitFor().then(() => true, () => false);
  await page.waitForLoadState("networkidle");
  expected = null;
  return shown;
});
// Phase 9.3: the one-click unsubscribe page asks for a click, and a bad token changes nothing
await check("unsubscribe, bad link", "/unsubscribe/?token=not-a-real-token", async (t) => {
  if (page.url().includes("token=") || !/Press Stop/.test(t)) return false;
  expected = "400 /api/unsubscribe";
  await page.getByRole("button", { name: "Stop these emails" }).click();
  const shown = await page.getByText(/isn't valid/).waitFor().then(() => true, () => false);
  await page.waitForLoadState("networkidle");
  expected = null;
  return shown;
});
// Phase 7.4 legal pages: the draft notice, the operator's details from /api/site
// (loaded, not stuck on a skeleton), and the footer linking all three.
const site = await (await fetch(B + "/api/site")).json();
const legal = async (t, words) => {
  if (!/Draft: the operator must review this; not legal advice\./.test(t) || !words.test(t)) return false;
  if (await page.locator("main [aria-label=loading]").count()) return false;
  const operator = site.operator?.name;
  if (operator && !t.includes(operator)) return false;
  const footer = await page.locator("footer").innerText();
  return ["Privacy", "Terms", "Contact and takedown"].every((w) => footer.includes(w));
};
await check("privacy policy", "/privacy/", (t) => legal(t, /What Logr stores about you[\s\S]*logr_session[\s\S]*opt-in/));
await check("terms of use", "/terms/", (t) => legal(t, /Always check the deadline/));
await check("contact and takedown", "/contact/", (t) => legal(t, /If you run a site Logr lists hackathons from/));
// Phase 9.2: shared workspaces are off in local mode, and say so; a join link without its token
await check("workspaces", "/workspace/", (t) => /Workspaces are off on this server/.test(t));
await check("join a workspace", "/join/", (t) => /This invite link doesn't work/.test(t));
const first = await (await fetch(B + "/api/hackathons?limit=1&no_prefs=1")).json();
if (first.items?.length) {
  await check("detail", "/hackathon/?uid=" + encodeURIComponent(first.items[0].uid), (t) => t.includes(first.items[0].title));
}
await browser.close();
if (problems.length) { console.log("problems:\n  " + [...new Set(problems)].join("\n  ")); failed++; }
console.log(failed ? `${failed} problem(s)` : "all good");
process.exit(failed ? 1 : 0);

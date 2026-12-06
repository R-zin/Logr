// Browser test of the OAuth-mode dashboard: sign-in, invites, sessions,
// hackathons added by hand and suggestions, disabling a user, and per-user discovery (hidden listings, profile).
// Run against scripts/e2e_oauth_server.py on a fresh copy
// of a database (it creates accounts):
//   node scripts/e2e-oauth.mjs http://127.0.0.1:8001
import { createRequire } from "node:module";
const { chromium } = createRequire(import.meta.url)("playwright");
const B = process.argv[2] || "http://127.0.0.1:8001";
const browser = await chromium.launch();
const problems = [];
let step = 0;
const ok = (msg) => console.log(`ok   ${++step}. ${msg}`);
function fail(msg) { console.log(`FAIL ${++step}. ${msg}`); process.exitCode = 1; }
const expect = (cond, msg) => (cond ? ok(msg) : fail(msg));

async function as(who, ua) {
  const ctx = await browser.newContext({ userAgent: ua });
  // The server's fake GitHub approves as whoever this cookie names.
  await ctx.addCookies([{ name: "fake_who", value: who, url: B }]);
  // Belt and braces: nothing may leave the machine.
  await ctx.route((url) => !url.href.startsWith(B), (route) => { problems.push("external request: " + route.request().url()); route.abort(); });
  const page = await ctx.newPage();
  page.setDefaultTimeout(10_000);
  page.on("console", (m) => m.type() === "error" && problems.push(`${who}: console: ${m.text()}`));
  page.on("response", (r) => r.url().includes("/api/") && r.status() >= 500 && problems.push(`${who}: HTTP ${r.status()} ${r.url()}`));
  page.on("dialog", (d) => d.accept());
  return page;
}
const signIn = async (page) => {
  await page.getByRole("link", { name: "GitHub" }).first().click();
  await page.waitForLoadState("networkidle");
};
const main = (page) => page.locator("main").innerText();
// Wait (up to 10 s) until the page's main text matches: after an action a list
// reloads on its own, and waitForLoadState("networkidle") returns at once on a
// page that has already loaded, so a read right after it can race the reload.
const until = (page, re) =>
  page
    .waitForFunction(([src, flags]) => new RegExp(src, flags).test(document.querySelector("main")?.innerText || ""), [re.source, re.flags], { timeout: 10_000 })
    .catch(() => {});

// 1. The admin signs in (no invite needed) and makes an invite link.
const admin = await as("admin", "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Version/17.0 Safari/605.1.15");
await admin.goto(B + "/?no_prefs=1");
await signIn(admin);
expect(await admin.getByRole("link", { name: "Admin" }).count() > 0, "admin signed in; Admin link in the nav");
await admin.goto(B + "/admin/");
await admin.waitForLoadState("networkidle");
expect(/@admin · github:42/.test(await main(admin)), "admin page lists the admin");
await admin.getByLabel(/Who it/).fill("Ada");
await admin.getByRole("button", { name: "Create invite link" }).click();
const link = await admin.getByLabel("Invite link").inputValue();
expect(/\/\?invite=[\w-]{10,}$/.test(link), `invite link made: ${link.replace(/invite=.*/, "invite=…")}`);
await until(admin, /Ada\s*open/);
expect(/Ada\s*open/.test(await main(admin)), "invite listed as open");

// 2. Ada without the invite is refused, with an explanation.
const ada = await as("ada", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36");
await ada.goto(B + "/?no_prefs=1");
await signIn(ada);
expect(/invite-only/.test(await main(ada)) && !ada.url().includes("login_error"), "no invite: refused, banner shown, URL cleaned");

// 3. Ada opens the invite link and signs in.
await ada.goto(link);
await ada.waitForLoadState("networkidle");
expect(!ada.url().includes("invite="), "invite code taken out of the address bar");
expect(/been invited/.test(await main(ada)) && /Invite applied/.test(await main(ada)), "invite welcome shown");
await signIn(ada);
const me = await ada.evaluate(() => fetch("/api/me").then((r) => r.json()));
expect(me.user?.id === "github:7" && !me.is_admin, "Ada signed in with the invite");
expect(!(await ada.getByRole("link", { name: "Admin" }).count()), "no Admin link for Ada");

// 3b. Phase 8.3: Ada hides a listing on Discover and undoes it; her profile and
// her hidden listings are hers alone.
const getJson = (page, path) => page.evaluate((p) => fetch(p).then((r) => r.json()), path);
await ada.goto(B + "/?no_prefs=1");
await ada.waitForLoadState("networkidle");
expect(!!(await getJson(ada, "/api/prefs")).discover_seen_at?.value, "opening Discover recorded her last look");
const hideBtn = ada.getByRole("button", { name: /^Not interested in / }).first();
const hideName = await hideBtn.getAttribute("aria-label");
await hideBtn.click();
await ada.getByRole("button", { name: "Undo" }).waitFor().then(() => ok("Ada hid a listing; Undo offered"), () => fail("Ada hid a listing; Undo offered"));
expect((await getJson(ada, "/api/not-interested")).items.length === 1, "it's in her hidden list");
expect((await getJson(admin, "/api/not-interested")).items.length === 0, "not in the admin's");
await ada.reload();
await ada.waitForLoadState("networkidle");
expect(!(await ada.getByRole("button", { name: hideName }).count()), "gone from her Discover after a reload");
await ada.getByRole("button", { name: /More filters/ }).click();
await ada.getByText("Show hidden", { exact: true }).click();
await ada.getByRole("button", { name: "Show again" }).click();
await ada.getByRole("button", { name: hideName }).waitFor().then(() => ok("Show hidden, then Show again: back"), () => fail("Show hidden, then Show again: back"));
expect((await getJson(ada, "/api/not-interested")).items.length === 0, "nothing hidden any more");
await ada.goto(B + "/settings/");
await ada.waitForLoadState("networkidle");
await ada.getByLabel("Are you a student?").selectOption("false");
await ada.getByLabel("Age", { exact: true }).fill("30");
await ada.getByRole("button", { name: "Save profile" }).click();
await ada.getByText("Saved", { exact: true }).first().waitFor().then(() => ok("profile saved"), () => fail("profile saved"));
const adaPrefs = await getJson(ada, "/api/prefs");
expect(adaPrefs.profile_student?.value === "false" && adaPrefs.profile_age?.value === "30", "her profile is stored");
expect((await getJson(admin, "/api/prefs")).profile_student?.value == null, "the admin's profile is untouched");

// 4. Ada on a second device; she ends that session from the first.
const phone = await as("ada", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile Safari/604.1");
await phone.goto(B + "/?no_prefs=1");
await signIn(phone);
expect((await phone.evaluate(() => fetch("/api/me").then((r) => r.json()))).user?.id === "github:7", "existing user signs in again without an invite");
await ada.goto(B + "/settings/");
await ada.waitForLoadState("networkidle");
const settings = await main(ada);
expect(/Chrome on Linux\s*This browser/.test(settings) && /Safari on iOS/.test(settings), "settings lists both sessions, this one marked");
await ada.getByRole("button", { name: "Sign out", exact: true }).click();
await ada.getByText("Safari on iOS").waitFor({ state: "detached" }).then(() => ok("the phone's session is gone from the list"), () => fail("the phone's session is gone from the list"));
expect((await phone.evaluate(() => fetch("/api/me").then((r) => r.json()))).user === null, "the phone is signed out");

// 4b. Ada adds a reminder email: nothing is sent to it until she opens the link it gets.
const lastMail = (page) => page.evaluate(() => fetch("/api/fake-smtp/last").then((r) => r.json()));
await ada.getByLabel("Email address").fill("ada@example.com");
await ada.getByLabel("Email address").press("Enter");
await ada.getByText("Check your inbox").waitFor().then(() => ok("email saved; asks her to confirm"), () => fail("email saved; asks her to confirm"));
let mail = await lastMail(ada);
const confirmLink = (mail.body || "").match(/http:\S+\/confirm-email\/\?token=[\w-]+/)?.[0];
expect(mail.count === 1 && mail.to === "ada@example.com" && confirmLink, "confirmation email sent to the address");
await ada.getByRole("button", { name: "Send test notification" }).click();
await ada.getByText(/not confirmed yet/).waitFor().then(() => ok("test send refused for the unconfirmed address"), () => fail("test send refused for the unconfirmed address"));
expect((await lastMail(ada)).count === 1, "nothing else was emailed");
// She opens the link in another browser (her mail app): the link alone is enough.
const mailApp = await as("nobody", "Mozilla/5.0 (X11; Linux x86_64) Firefox/133.0");
await mailApp.goto(confirmLink);
await mailApp.waitForLoadState("networkidle");
expect(!mailApp.url().includes("token="), "token taken out of the address bar");
expect((await mailApp.evaluate(() => fetch("/api/me").then((r) => r.json()))).user === null, "mail browser isn't signed in");
await mailApp.getByRole("button", { name: "Confirm" }).click();
await mailApp.getByText("Confirmed: reminders will go to").waitFor().then(() => ok("address confirmed"), () => fail("address confirmed"));
await ada.reload();
await ada.waitForLoadState("networkidle");
expect(!/Not confirmed|Check your inbox/.test(await main(ada)), "settings no longer asks her to confirm");
await ada.getByRole("button", { name: "Send test notification" }).click();
await ada.getByText("Sent", { exact: true }).first().waitFor().then(() => ok("test email sent once confirmed"), () => fail("test email sent once confirmed"));
mail = await lastMail(ada);
expect(mail.count === 2 && mail.subject === "Logr test notification" && mail.to === "ada@example.com", "the test email went out");

// 4c. Ada adds a hackathon only she sees, and suggests another for everyone (Phase 8.4).
const soon = new Date(Date.now() + 10 * 86_400_000);
const local = `${soon.getFullYear()}-${String(soon.getMonth() + 1).padStart(2, "0")}-${String(soon.getDate()).padStart(2, "0")}T18:00`;
const fillListing = async (page, title, url) => {
  await page.getByLabel("Name", { exact: true }).fill(title);
  await page.getByLabel("Link (https://)").fill(url);
  await page.getByLabel("Registration closes").fill(local);
};
await ada.goto(B + "/add/");
await ada.waitForLoadState("networkidle");
await fillListing(ada, "Garage Hack", "https://garage.example.org/hack");
await ada.getByRole("button", { name: "Add hackathon" }).click();
await ada.getByText("You added this hackathon").waitFor().then(() => ok("Ada added a hackathon for herself"), () => fail("Ada added a hackathon for herself"));
const garage = new URL(ada.url()).searchParams.get("uid") || "";
expect(garage.startsWith("manual:") && /Added by you/.test(await main(ada)), "its page says only she sees it");
await ada.goto(B + "/add/");
await ada.waitForLoadState("networkidle");
await ada.getByRole("radio", { name: /Suggest for everyone/ }).check();
const creditBox = ada.getByRole("checkbox", { name: /Credit me/ });
expect(!(await creditBox.isChecked()), "credit starts unticked");
await creditBox.check(); // Ada signs in with GitHub: her user name may be shown
await fillListing(ada, "Community Jam", "https://jam.example.org/2027");
await ada.getByRole("button", { name: "Send suggestion" }).click();
await ada.getByText(/is waiting for review/).waitFor().then(() => ok("suggestion sent"), () => fail("suggestion sent"));
await until(ada, /Community Jam[\s\S]*Waiting for review/);
expect(/Community Jam[\s\S]*Waiting for review/.test(await main(ada)), "her suggestion is listed as waiting for review");
const peek = await admin.context().request.get(B + "/api/hackathons/" + encodeURIComponent(garage));
expect(peek.status() === 404, "the admin can't open Ada's own hackathon");

// 4d. The admin approves it on the review page; everyone sees it in Discover.
await admin.goto(B + "/admin/");
await admin.waitForLoadState("networkidle");
await admin.getByRole("link", { name: "Review suggestions" }).click();
await admin.getByText("Community Jam").waitFor().then(() => ok("the suggestion is in the review queue"), () => fail("the suggestion is in the review queue"));
expect(/from @ada/.test(await main(admin)) && !/Garage Hack/.test(await main(admin)), "queue names the suggester, and only what was suggested");
await admin.getByRole("button", { name: "Approve", exact: true }).click();
await admin.getByText("Nothing waiting for review.").waitFor().then(() => ok("approved"), () => fail("approved"));
const visitor = await as("nobody", "Mozilla/5.0 (X11; Linux x86_64) Firefox/133.0");
await visitor.goto(B + "/?no_prefs=1&q=Community+Jam");
await visitor.waitForLoadState("networkidle");
expect(/Community Jam/.test(await main(visitor)) && /Suggested by @ada/.test(await main(visitor)), "a signed-out visitor sees it in Discover, credited to Ada");
await visitor.goto(B + "/?no_prefs=1&q=Garage");
await visitor.waitForLoadState("networkidle");
expect(!/Garage Hack/.test(await main(visitor)), "Ada's own hackathon stays private");
await admin.goto(B + "/?no_prefs=1&q=Community+Jam");
await admin.waitForLoadState("networkidle");
expect(/Community Jam/.test(await main(admin)), "the admin sees it in Discover too");
await ada.goto(B + "/add/");
await ada.waitForLoadState("networkidle");
expect(/Community Jam[\s\S]*Approved/.test(await main(ada)), "Ada sees her suggestion approved");
await ada.getByRole("button", { name: "Remove my name" }).click();
await until(ada, /Community Jam[\s\S]*without credit/);
expect(/Community Jam[\s\S]*without credit/.test(await main(ada)), "Ada took her name off");
await visitor.goto(B + "/?no_prefs=1&q=Community+Jam");
await visitor.waitForLoadState("networkidle");
expect(/Community Jam/.test(await main(visitor)) && !/Suggested by/.test(await main(visitor)), "the public listing no longer names her");

// 5. The admin disables Ada: she's signed out at once and can't sign back in.
await admin.goto(B + "/admin/");
await admin.waitForLoadState("networkidle");
await admin.getByRole("row", { name: /ada/ }).getByRole("button", { name: "Disable" }).click();
await admin.getByRole("row", { name: /ada/ }).getByRole("button", { name: "Enable" }).waitFor().then(() => ok("Ada shown as disabled"), () => fail("Ada shown as disabled"));
expect((await ada.evaluate(() => fetch("/api/me").then((r) => r.json()))).user === null, "Ada's session ended");
await ada.goto(B + "/?no_prefs=1");
await signIn(ada);
expect(/has been disabled/.test(await main(ada)), "Ada's sign-in refused: account disabled");

// 6. Sign out everywhere.
await admin.goto(B + "/settings/");
await admin.waitForLoadState("networkidle");
await admin.getByRole("button", { name: "Sign out everywhere" }).click();
await admin.waitForURL(B + "/");
expect((await admin.evaluate(() => fetch("/api/me").then((r) => r.json()))).user === null, "sign out everywhere");

// ==== Phase 9.2: a shared workspace, two users ==================================================
// The admin owns "Night Owls", Ada joins it from an invite link as an editor; a
// status change by one shows up for the other; a viewer's edit is refused; once
// removed, Ada gets the same 404 as for a workspace that doesn't exist.
// (through the browser context's request API, with its cookies: a refusal
// provoked on purpose isn't logged to the page's console)
const wsFetch = async (page, method, path, body) => {
  const r = await page.context().request.fetch(B + path, {
    method,
    headers: { "X-Requested-With": "logr", ...(body ? { "Content-Type": "application/json" } : {}) },
    data: body ? JSON.stringify(body) : undefined,
  });
  return { status: r.status(), body: r.status() === 204 ? null : await r.json() };
};

// 7. The admin signs in again and enables Ada; she signs in.
await admin.goto(B + "/?no_prefs=1");
await signIn(admin);
await admin.goto(B + "/admin/");
await admin.waitForLoadState("networkidle");
await admin.getByRole("row", { name: /ada/ }).getByRole("button", { name: "Enable" }).click();
await admin.getByRole("row", { name: /ada/ }).getByRole("button", { name: "Disable" }).waitFor().then(() => ok("Ada enabled again"), () => fail("Ada enabled again"));
await ada.goto(B + "/?no_prefs=1");
await signIn(ada);
expect((await getJson(ada, "/api/me")).user?.login === "ada", "Ada signed in again");

// 8. The admin makes a workspace and an invite link (shown once, token after #).
await admin.goto(B + "/workspace/");
await admin.waitForLoadState("networkidle");
await admin.getByLabel("Workspace name").fill("Night Owls");
await admin.getByRole("button", { name: "Create" }).click();
await admin.waitForURL(/\/workspace\/\?id=\d+/);
const wsId = Number(new URL(admin.url()).searchParams.get("id"));
await admin.getByRole("button", { name: "Make invite link" }).click();
const joinLink = await admin.getByLabel("Invite link").inputValue();
expect(/\/join\/#[\w-]{20,}$/.test(joinLink), "invite link made, its token in the fragment");

// 9. Ada opens it and joins; the board shown is now the workspace's.
await ada.goto(joinLink);
await until(ada, /invited you to join as an editor/);
expect(/Admin invited you to join as an editor/.test(await main(ada)), "Ada sees who invited her, to what");
expect(!ada.url().includes("#"), "the token is taken out of the address bar");
await ada.getByRole("button", { name: "Join" }).click();
await ada.waitForURL(B + "/mine/");
await until(ada, /Night Owls/);
expect(/Night Owls/.test(await main(ada)), "Ada joined: the board shown is Night Owls'");
const members = (await getJson(admin, `/api/workspaces/${wsId}/members`)).members || [];
expect(members.map((m) => `${m.login}:${m.role}`).join(",") === "admin:owner,ada:editor", "both are members, by GitHub name");

// 10. The admin picks the board in the switcher and tracks a hackathon from Discover.
await admin.goto(B + "/?no_prefs=1");
await admin.waitForLoadState("networkidle");
// (the switch reloads the list for that board; wait for it, and for each write to answer)
const reloaded = admin.waitForResponse((r) => r.url().includes(`/api/hackathons?`) && r.url().includes(`workspace_id=${wsId}`));
await admin.getByTestId("workspace-switcher").selectOption(String(wsId));
await reloaded;
const tracked = admin.waitForResponse((r) => r.url().includes("/api/tracked") && r.request().method() === "POST");
await admin.getByRole("button", { name: "Track", exact: true }).first().click();
expect((await tracked).url().includes(`workspace_id=${wsId}`), "the Track button writes to the board picked");
const board = (await getJson(admin, `/api/tracked?workspace_id=${wsId}`)) || [];
expect(board.length === 1 && (await getJson(admin, "/api/tracked")).length === 0, "tracked on the workspace's board, not his own");
const shared = board[0]?.uid;
const sharedTitle = board[0]?.hackathon?.title || shared;

// 11. Ada sees it and moves it to Registered; the admin sees the change.
await ada.goto(B + "/mine/");
await until(ada, new RegExp(sharedTitle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").slice(0, 30)));
const patched = ada.waitForResponse((r) => r.url().includes("/api/tracked/") && r.request().method() === "PATCH");
await ada.getByLabel(`Move ${sharedTitle} to status`).selectOption("registered");
expect((await patched).status() === 200, "Ada, an editor, changes its status");
await admin.goto(B + "/mine/");
await admin.waitForLoadState("networkidle");
const seen = (await getJson(admin, `/api/tracked?workspace_id=${wsId}`))[0];
expect(seen?.status === "registered" && (await admin.getByLabel(`Move ${sharedTitle} to status`).inputValue()) === "registered",
  "Ada's status change shows on the admin's board");
await admin.goto(B + "/hackathon/?uid=" + encodeURIComponent(shared));
await until(admin, /Ada moved it from Interested to Registered/);
expect(/Ada moved it from Interested to Registered/.test(await main(admin)), "the hackathon page shows the activity");

// 12. As a viewer, Ada's edit is refused; reading is fine.
expect((await wsFetch(admin, "PATCH", `/api/workspaces/${wsId}/members/github:7`, { role: "viewer" })).status === 200, "the admin makes Ada a viewer");
const refused = await wsFetch(ada, "PATCH", `/api/tracked/${encodeURIComponent(shared)}?workspace_id=${wsId}`, { status: "won" });
expect(refused.status === 403 && /editor/.test(refused.body?.detail || ""), "a viewer's edit is refused (403)");
expect((await getJson(ada, `/api/tracked?workspace_id=${wsId}`))[0]?.status === "registered", "and changes nothing");

// 13. Removed, Ada loses access at once: the same 404 as for a made-up workspace.
expect((await wsFetch(admin, "DELETE", `/api/workspaces/${wsId}/members/github:7`)).status === 204, "the admin removes Ada");
const gone = await wsFetch(ada, "GET", `/api/tracked?workspace_id=${wsId}`);
const madeUp = await wsFetch(ada, "GET", `/api/tracked?workspace_id=${wsId + 1000}`);
expect(gone.status === 404 && JSON.stringify(gone.body) === JSON.stringify(madeUp.body), "removed: 404, same as a workspace that doesn't exist");
await ada.goto(B + "/mine/");
await until(ada, /My hackathons/);
expect(/My hackathons/.test(await main(ada)), "her dashboard falls back to her own board");
// ==== end of Phase 9.2 ==========================================================================

// ===== Phase 9.5 (p9d): the installable app, "My hackathons" offline, Stats ==========
// One browser profile that Ada and then the admin sign in on. Network errors are
// expected while it's offline, so this part keeps its own list of problems.
{
  const { checkInstallable } = await import("./pwa-check.mjs");
  const installable = await checkInstallable(B);
  expect(installable.length === 0, `installable: ${installable.join("; ") || "manifest, icons, /sw.js, CSPs"}`);

  // The admin lets Ada back in (step 5 disabled her; step 7 enabled her already, so this is a no-op then).
  const boss = await as("admin", "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Version/17.0 Safari/605.1.15");
  await boss.goto(B + "/?no_prefs=1");
  await signIn(boss);
  const enabled = await boss.evaluate(() => fetch("/api/admin/users/github%3A7/enable", { method: "POST", headers: { "X-Requested-With": "logr" } }).then((r) => r.status));
  expect(enabled === 200, "the admin enables Ada again");

  const ctx = await browser.newContext({ userAgent: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36" });
  await ctx.addCookies([{ name: "fake_who", value: "ada", url: B }]);
  await ctx.route((url) => !url.href.startsWith(B), (route) => { problems.push("external request: " + route.request().url()); route.abort(); });
  let offlineNow = false;
  const setOffline = async (on) => { offlineNow = on; await ctx.setOffline(on); };
  const pwa = await ctx.newPage();
  pwa.setDefaultTimeout(10_000);
  pwa.on("console", (m) => m.type() === "error" && !offlineNow && problems.push(`pwa: console: ${m.text()}`));
  pwa.on("response", (r) => r.url().includes("/api/") && r.status() >= 500 && problems.push(`pwa: HTTP ${r.status()} ${r.url()}`));
  pwa.on("dialog", (d) => d.accept());
  const caches = () => pwa.evaluate(() => caches.keys());
  const userCaches = async () => (await caches()).filter((k) => k.startsWith("logr-tracked-") || k.startsWith("logr-meta-"));
  const track = (uid) => pwa.evaluate((u) => fetch("/api/tracked", { method: "POST", headers: { "X-Requested-With": "logr", "Content-Type": "application/json" }, body: JSON.stringify({ uid: u, status: "registered" }) }).then((r) => r.status), uid);
  const kept = (title) => pwa.waitForFunction(async () => {
    for (const name of await caches.keys()) {
      if (!name.startsWith("logr-tracked-v1-")) continue;
      const r = await (await caches.open(name)).match("/api/tracked");
      if (r) return await r.text();
    }
    return false;
  }, null, { polling: 250, timeout: 10_000 }).then((h) => h.jsonValue()).then((t) => t.includes(title), () => false);

  await pwa.goto(B + "/?no_prefs=1");
  await signIn(pwa);
  const manifestHref = await pwa.locator('link[rel="manifest"]').getAttribute("href");
  const manifest = await getJson(pwa, manifestHref);
  expect(manifestHref === "/manifest.webmanifest" && manifest.display === "standalone" && manifest.start_url === "/mine/", "the page links the manifest");
  const reg = await pwa.evaluate(() => navigator.serviceWorker.ready.then((r) => ({ scope: r.scope, script: r.active?.scriptURL })));
  expect(reg.scope === B + "/" && reg.script === B + "/sw.js", `the service worker is registered and active (${reg.script})`);
  expect(ctx.serviceWorkers().some((w) => w.url() === B + "/sw.js"), "Chromium runs it");
  const [mineH, theirsH] = (await getJson(pwa, "/api/hackathons?limit=2&no_prefs=1")).items;
  expect((await track(mineH.uid)) === 201, `Ada tracks ${mineH.title}`);

  // Online: the list loads through the worker, which keeps Ada's copy.
  await pwa.goto(B + "/mine/");
  await pwa.waitForFunction(() => navigator.serviceWorker.controller !== null);
  await until(pwa, new RegExp(mineH.title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  expect(await kept(mineH.title), "the worker kept Ada's list");
  expect(!/Offline/.test(await main(pwa)), "online: no offline banner");

  // Offline: My hackathons opens and shows the kept list, saying so.
  await setOffline(true);
  await pwa.reload();
  await until(pwa, /Offline — last updated/);
  let text = await main(pwa);
  expect(/Offline — last updated/.test(text) && text.includes(mineH.title), "offline: My hackathons shows Ada's list with the offline banner");
  expect(await pwa.evaluate(() => navigator.onLine === false), "the browser really is offline");
  await setOffline(false);

  // Stats, online, in the nav.
  await pwa.goto(B + "/mine/");
  await pwa.getByRole("link", { name: "Stats" }).first().click();
  await until(pwa, /Month by month/);
  text = await main(pwa);
  expect(/Stats/.test(text) && /Month by month/.test(text) && /Sources you enter most/.test(text), "the Stats page shows Ada's record");
  const tables = await pwa.locator("main table caption").allInnerTexts();
  expect(tables.some((c) => /each month/.test(c)), "its chart is a table with a caption");

  // The admin signs in on the same browser without Ada signing out: her copy goes.
  await ctx.addCookies([{ name: "fake_who", value: "admin", url: B }]);
  await pwa.goto(B + "/api/auth/github/login?next=%2Fmine%2F");
  await pwa.waitForURL(B + "/mine/");
  await pwa.waitForLoadState("networkidle");
  expect((await getJson(pwa, "/api/me")).user?.id === "github:42", "the admin is signed in on Ada's browser");
  expect((await track(theirsH.uid)) === 201, `the admin tracks ${theirsH.title}`);
  await pwa.reload();
  await until(pwa, new RegExp(theirsH.title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  expect(await kept(theirsH.title), "the worker kept the admin's list");
  const copies = await userCaches();
  expect(copies.filter((k) => k.startsWith("logr-tracked-")).length === 1, `one user's copy only (${copies.join(", ")})`);
  await setOffline(true);
  await pwa.reload();
  await until(pwa, /Offline — last updated/);
  text = await main(pwa);
  expect(text.includes(theirsH.title) && !text.includes(mineH.title), "offline: the admin sees his list, never Ada's");
  await setOffline(false);

  // Signing out deletes the copy at once; offline there's nothing to show.
  await pwa.goto(B + "/mine/");
  await pwa.waitForLoadState("networkidle");
  await pwa.getByRole("button", { name: /Account menu/ }).click();
  await pwa.getByRole("menuitem", { name: "Sign out" }).click();
  await pwa.waitForURL(B + "/");
  expect((await userCaches()).length === 0, "signing out deleted the offline copy");
  expect((await caches()).some((k) => k.startsWith("logr-shell-")), "the dashboard's own files stay");
  await setOffline(true);
  await pwa.goto(B + "/mine/").catch(() => {});
  await pwa.waitForLoadState("domcontentloaded");
  await until(pwa, /Can't reach|no copy/);
  text = await main(pwa);
  expect(!text.includes(theirsH.title) && !text.includes(mineH.title) && /no copy of your list/.test(text), "offline after signing out: no list, the page says why");
  await setOffline(false);
  await ctx.close();
}

// ==== Phase 9.4-9.5 (tracking depth, portfolio): one block, signed in afresh as the admin ====
{
  const p9 = await as("admin", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36");
  await p9.goto(B + "/?no_prefs=1");
  await signIn(p9);
  const pick = (await getJson(p9, "/api/hackathons?include_closed=true")).items[0];
  const tracked = async () => (await getJson(p9, "/api/tracked?archived=true")).find((t) => t.uid === pick.uid);
  await p9.goto(B + "/hackathon/?uid=" + encodeURIComponent(pick.uid));
  await p9.waitForLoadState("networkidle");
  await p9.getByRole("button", { name: "Track", exact: true }).first().click();
  await p9.getByText("Your tracking").waitFor().then(() => ok("9.4: tracked from the detail page"), () => fail("9.4: tracked from the detail page"));
  // a multi-line note is one entry (it used to show as one entry per line)
  await p9.getByLabel("New note").fill("line one\nline two");
  await p9.getByRole("button", { name: "Add note" }).click();
  await p9.getByTestId("notes").getByText("line two").waitFor().catch(() => {});
  const notes = p9.getByTestId("notes").locator(":scope > li");
  expect((await notes.count()) === 1 && /line one\s+line two/.test(await notes.first().innerText()), "9.4: a two-line note shows as one note");
  await p9.getByRole("button", { name: "Edit note" }).click();
  await p9.getByLabel("Edit note").fill("line one\nline two, fixed");
  await p9.getByTestId("notes").getByRole("button", { name: "Save", exact: true }).click();
  await p9.getByText("(edited)").waitFor().then(() => ok("9.4: note edited"), () => fail("9.4: note edited"));
  // a teammate's name with "/" in it can be removed
  await p9.getByLabel("Teammate name").fill("AC/DC");
  await p9.getByLabel("Teammate name").press("Enter");
  await p9.getByRole("button", { name: "Remove AC/DC" }).click();
  await p9.getByRole("button", { name: "Remove AC/DC" }).waitFor({ state: "detached" }).then(() => ok('9.4: "AC/DC" removed from the team'), () => fail('9.4: "AC/DC" removed from the team'));
  // to-do text edited
  await p9.getByLabel("New to-do").fill("slides");
  await p9.getByLabel("New to-do").press("Enter");
  await p9.getByRole("button", { name: "Edit “slides”" }).click();
  await p9.getByLabel("To-do text").fill("final slides");
  await p9.getByTestId("todo-edit").getByRole("button", { name: "Save", exact: true }).click();
  await p9.getByText("final slides", { exact: true }).waitFor().then(() => ok("9.4: to-do edited"), () => fail("9.4: to-do edited"));
  // links: https only (asked outside the page, so the expected 400 isn't a console error)
  const patched = () => p9.waitForResponse((r) => r.url().includes("/api/tracked/") && r.request().method() === "PATCH");
  const refused = await p9.context().request.patch(B + "/api/tracked/" + encodeURIComponent(pick.uid), {
    headers: { "X-Requested-With": "logr" },
    data: { demo_url: "http://plain.example/x" },
  });
  expect(refused.status() === 400 && !(await tracked()).demo_url, "9.4: an http:// demo link is refused");
  await p9.getByLabel("Demo", { exact: true }).fill("https://demo.example/x");
  await p9.getByRole("button", { name: "Save links" }).click();
  await p9.getByRole("link", { name: "Open demo" }).waitFor().then(() => ok("9.4: demo link saved"), () => fail("9.4: demo link saved"));
  // outcome
  const statusSaved = patched();
  await p9.getByLabel("Current status").selectOption("won");
  await statusSaved;
  await p9.getByLabel("Placement").fill("1st place");
  await p9.getByLabel("Prize won").fill("$500");
  await p9.getByLabel("Prize received?").selectOption("pending");
  const outcomeSaved = patched();
  await p9.getByRole("button", { name: "Save outcome" }).click();
  await outcomeSaved;
  const won = await tracked();
  expect(won.status === "won" && won.placement === "1st place" && won.payout_status === "pending", "9.4: status won, placement and payout saved");
  const pf = await getJson(p9, "/api/portfolio");
  expect(pf.items.some((i) => i.uid === pick.uid && i.placement === "1st place" && i.links.demo === "https://demo.example/x"), "9.5: it's in the portfolio");
  const md = await p9.evaluate(() => fetch("/api/portfolio?format=md").then((r) => r.text()));
  expect(md.startsWith("# Hackathons") && md.includes("1st place"), "9.5: the Markdown portfolio");
  // archive, then unarchive from My hackathons
  await p9.getByRole("button", { name: "Archive", exact: true }).click();
  await until(p9, /archived/);
  await p9.goto(B + "/mine/");
  await p9.waitForLoadState("networkidle");
  await p9.getByTestId("archived").locator("summary").click();
  await p9.getByTestId("archived").getByRole("button", { name: "Unarchive" }).click();
  await p9.waitForFunction(() => /Archived \(0\)/.test(document.querySelector('[data-testid="archived"] summary')?.textContent || "")).then(() => ok("9.4: archived, then unarchived from My hackathons"), () => fail("9.4: archived, then unarchived from My hackathons"));
  // untrack: into the trash, with undo
  await p9.goto(B + "/hackathon/?uid=" + encodeURIComponent(pick.uid));
  await p9.waitForLoadState("networkidle");
  await p9.getByRole("button", { name: "Untrack" }).click();
  await p9.getByRole("button", { name: "Undo" }).click();
  await p9.getByText("line two, fixed").waitFor().then(() => ok("9.4: untrack, then Undo: back with its notes"), () => fail("9.4: untrack, then Undo: back with its notes"));
  await p9.getByRole("button", { name: "Untrack" }).click();
  await p9.goto(B + "/mine/");
  await p9.waitForLoadState("networkidle");
  await p9.getByTestId("trash").locator("summary").click();
  await p9.getByTestId("trash").getByRole("button", { name: "Restore" }).click();
  await p9.waitForFunction(() => /Trash \(0\)/.test(document.querySelector('[data-testid="trash"] summary')?.textContent || "")).catch(() => {});
  expect((await tracked())?.deleted_at === null, "9.4: restored from the trash on My hackathons");
  await p9.context().close();
}

// ===== Phase 9.1 + 9.3 (agent p9a): saved-search alerts, notification controls, mute, unsubscribe =====
// Nothing is sent: no "Send test" with ntfy or a webhook set (the server would POST to them), and the
// e2e server runs no notification passes.
{
  const p9 = await as("admin", "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Version/17.0 Safari/605.1.15");
  await p9.goto(B + "/?no_prefs=1");
  await signIn(p9);
  const send = (method, path, body) =>
    p9.evaluate(([m, p, b]) => fetch(p, { method: m, headers: { "Content-Type": "application/json", "X-Requested-With": "logr" },
      body: b ? JSON.stringify(b) : undefined }).then(async (r) => ({ status: r.status, json: await r.json().catch(() => null) })), [method, path, body]);
  // 9.1: a saved search's alert, set on the Saved searches page
  await send("PUT", "/api/searches/e2e-ai", { filter: { themes: ["AI"] } });
  await p9.goto(B + "/searches/");
  await p9.waitForLoadState("networkidle");
  // (wait for the write: "Daily digest" is also an <option>'s text, so waiting for the words alone
  // returned at once and the read below raced the PUT)
  const alertSaved = p9.waitForResponse((r) => r.url().endsWith("/api/searches/e2e-ai/alert") && r.request().method() === "PUT");
  await p9.getByLabel("Alerts for e2e-ai").selectOption("daily");
  expect((await alertSaved).status() === 200, "the alert is saved");
  const searches = await getJson(p9, "/api/searches");
  expect(searches.find((s) => s.name === "e2e-ai")?.alert === "daily", "saved search set to a daily digest");
  await send("PUT", "/api/searches/e2e-ai", { filter: { themes: ["AI", "Web3"] } });
  expect((await getJson(p9, "/api/searches")).find((s) => s.name === "e2e-ai")?.alert === "daily", "saving the filter again keeps the alert");
  // 9.3: quiet hours, a webhook (refused inside the network, masked once saved), ntfy, its format and routing
  await p9.goto(B + "/settings/");
  await p9.waitForLoadState("networkidle");
  await p9.getByLabel("From").fill("22:00");
  await p9.getByLabel("to", { exact: true }).fill("07:00");
  await p9.getByRole("button", { name: "Turn on" }).click();
  await until(p9, /On: 22:00 to 07:00/);
  expect((await getJson(p9, "/api/notify")).quiet_hours === "22:00-07:00", "quiet hours on");
  // (through the context's request API: a 400 in the page would be logged as a console error)
  const refused = await p9.context().request.put(B + "/api/prefs/notify_webhook",
    { headers: { "X-Requested-With": "logr" }, data: { value: "https://10.0.0.1/hook" } });
  expect(refused.status() === 400 && /public internet/.test((await refused.json()).detail), "a webhook address inside the network is refused");
  await p9.getByLabel("Webhook URL", { exact: true }).fill("https://hooks.example.com/in/e2e-secret-path");
  await p9.getByLabel("Webhook URL", { exact: true }).press("Enter");
  await p9.getByLabel("ntfy topic address").fill("https://ntfy.example.com/e2e-secret-topic");
  await p9.getByLabel("ntfy topic address").press("Enter");
  await until(p9, /What goes where/);
  const shown = await main(p9);
  expect(!/e2e-secret/.test(shown) && /What goes where/.test(shown), "both saved, shown masked; the routing grid appears");
  // Each control saves on its own: wait for the server to have each change before the next, so a slow
  // machine can't turn this into a test of how fast two clicks can be made.
  await p9.getByLabel("Webhook format").selectOption("slack");
  await p9.waitForFunction(() => fetch("/api/notify").then((r) => r.json()).then((n) => n.webhook_format === "slack"), null, { timeout: 20_000, polling: 250 });
  await p9.getByRole("checkbox", { name: "Saved-search digests by Webhook" }).uncheck();
  await p9.waitForFunction(() => fetch("/api/notify").then((r) => r.json()).then((n) => !n.routes.digest.includes("webhook")), null, { timeout: 20_000, polling: 250 });
  const n = await getJson(p9, "/api/notify");
  expect(n.webhook_format === "slack" && !n.routes.digest.includes("webhook") && n.routes.digest.includes("ntfy"),
    `format and routing saved (saw format=${n.webhook_format}, digest=${JSON.stringify(n.routes?.digest)})`);
  for (const key of ["notify_webhook", "notify_ntfy"]) await send("DELETE", `/api/prefs/${key}`);
  // 9.3: mute a tracked hackathon from its page
  const uid = (await getJson(p9, "/api/hackathons?limit=1&no_prefs=1")).items[0].uid;
  await send("POST", "/api/tracked", { uid });
  await p9.goto(B + "/hackathon/?uid=" + encodeURIComponent(uid));
  await p9.waitForLoadState("networkidle");
  await p9.getByRole("button", { name: "Mute reminders" }).click();
  await p9.getByRole("button", { name: "Muted" }).waitFor().then(() => ok("muted from the hackathon's page"), () => fail("muted from the hackathon's page"));
  expect((await getJson(p9, `/api/tracked/${encodeURIComponent(uid)}/mute`)).muted === true, "the mute is stored");
  await p9.getByRole("button", { name: "Muted" }).click();
  await p9.getByRole("button", { name: "Mute reminders" }).waitFor().then(() => ok("unmuted"), () => fail("unmuted"));
  // 9.3: an email's unsubscribe link, opened signed out: one click stops that kind of email only
  const { token } = await getJson(p9, "/api/fake-unsubscribe/token?user=github:42&kind=digest");
  const inbox = await as("nobody", "Mozilla/5.0 (X11; Linux x86_64) Firefox/133.0");
  await inbox.goto(B + "/api/unsubscribe?token=" + encodeURIComponent(token)); // a GET only leads to the page
  await inbox.waitForLoadState("networkidle");
  expect(new URL(inbox.url()).pathname === "/unsubscribe/" && !inbox.url().includes("token="), "the link opens the page; token out of the address bar");
  expect((await getJson(p9, "/api/notify")).routes.digest.includes("email"), "opening the link changed nothing");
  await inbox.getByRole("button", { name: "Stop these emails" }).click();
  await inbox.getByText(/no more saved-search digests by email/).waitFor().then(() => ok("unsubscribed in one click"), () => fail("unsubscribed in one click"));
  const after = await getJson(p9, "/api/notify");
  expect(!after.routes.digest.includes("email") && after.routes.reminder.includes("email"), "only digests stopped going to email");
  await send("DELETE", "/api/prefs/notify_routes");
  await send("DELETE", "/api/prefs/quiet_hours");
}

// ===== Phase 9 together (p9merge): a workspace's board with 9.3's mute, 9.4's trash, 9.5's Stats and offline copy =====
// The admin owns "Together"; Ada, an editor, picks it in the switcher. Her mute toggle, the Stats page and
// the offline copy are all of that board; untracking puts it in the workspace's trash (in its activity);
// once she is removed, the offline copy of that board goes.
{
  const boss = await as("admin", "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Version/17.0 Safari/605.1.15");
  await boss.goto(B + "/?no_prefs=1");
  await signIn(boss);
  const ctx = await browser.newContext({ userAgent: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36" });
  await ctx.addCookies([{ name: "fake_who", value: "ada", url: B }]);
  await ctx.route((url) => !url.href.startsWith(B), (route) => { problems.push("external request: " + route.request().url()); route.abort(); });
  let offlineNow = false;
  const setOffline = async (on) => { offlineNow = on; await ctx.setOffline(on); };
  const tg = await ctx.newPage();
  tg.setDefaultTimeout(10_000);
  tg.on("console", (m) => m.type() === "error" && !offlineNow && problems.push(`together: console: ${m.text()}`));
  tg.on("response", (r) => r.url().includes("/api/") && r.status() >= 500 && problems.push(`together: HTTP ${r.status()} ${r.url()}`));
  tg.on("dialog", (d) => d.accept());
  await tg.goto(B + "/?no_prefs=1");
  await signIn(tg);
  const ownBoard = await getJson(tg, "/api/tracked");
  const own = ownBoard.map((t) => t.hackathon?.title).filter(Boolean);
  // the admin makes "Together" and tracks a hackathon that isn't on Ada's own board
  const together = (await wsFetch(boss, "POST", "/api/workspaces", { name: "Together" })).body;
  const tid = together?.id;
  const inv = (await wsFetch(boss, "POST", `/api/workspaces/${tid}/invites`, { role: "editor", max_uses: 1 })).body;
  const pick = (await getJson(boss, "/api/hackathons?limit=10&no_prefs=1")).items.find((h) => !ownBoard.some((t) => t.uid === h.uid));
  const title = pick.title;
  const titleRe = new RegExp(title.slice(0, 30).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  expect((await wsFetch(boss, "POST", `/api/tracked?workspace_id=${tid}`, { uid: pick.uid, status: "registered" })).status === 201,
    "together: the admin makes “Together” and tracks a hackathon on its board");
  expect((await wsFetch(tg, "POST", `/api/invites/${encodeURIComponent(inv?.token)}/accept`)).status === 200, "together: Ada joins as an editor");
  await tg.goto(B + "/mine/");
  await tg.waitForFunction(() => navigator.serviceWorker.controller !== null);
  await tg.waitForLoadState("networkidle");
  const switched = tg.waitForResponse((r) => r.url().includes(`/api/tracked?workspace_id=${tid}`));
  await tg.getByTestId("workspace-switcher").selectOption(String(tid));
  await switched;
  await until(tg, titleRe);
  expect(titleRe.test(await main(tg)), "together: My hackathons shows Together's board");

  // 9.3 on 9.2: the mute toggle is Ada's own, on the workspace's board
  await tg.goto(B + "/hackathon/?uid=" + encodeURIComponent(pick.uid));
  await tg.getByText("The workspace's tracking").waitFor().catch(() => {});
  await tg.getByRole("button", { name: "Mute reminders" }).click()
    .then(() => tg.getByRole("button", { name: "Muted" }).waitFor())
    .then(() => ok("together: Ada mutes it from its page"), () => fail("together: Ada mutes it from its page"));
  const muted = await wsFetch(tg, "GET", `/api/tracked/${encodeURIComponent(pick.uid)}/mute?workspace_id=${tid}`);
  const bossMuted = await wsFetch(boss, "GET", `/api/tracked/${encodeURIComponent(pick.uid)}/mute?workspace_id=${tid}`);
  expect(muted.body?.muted === true && bossMuted.body?.muted === false, "together: muted on Together's board, for Ada only");

  // 9.5 on 9.2: Stats count the board picked in the switcher
  const statsAsked = tg.waitForResponse((r) => r.url().includes("/api/stats?"));
  await tg.goto(B + "/stats/");
  const statsUrl = (await statsAsked).url();
  await until(tg, /“Together”'s record/);
  expect(statsUrl.includes(`workspace_id=${tid}`) && /“Together”'s record/.test(await main(tg)), "together: the Stats page counts Together's board");

  // 9.5 on 9.2: offline, My hackathons shows the copy of the board picked, not Ada's own list
  await tg.goto(B + "/mine/");
  await until(tg, titleRe);
  const keptFor = (q) => tg.evaluate(async (query) => {
    for (const name of await caches.keys()) {
      if (!name.startsWith("logr-tracked-v1-")) continue;
      for (const r of await (await caches.open(name)).keys()) if (new URL(r.url).search.includes(query)) return true;
    }
    return false;
  }, q);
  await tg.waitForFunction((q) => caches.keys().then(async (names) => {
    for (const n of names) if (n.startsWith("logr-tracked-v1-") && await (await caches.open(n)).match(`/api/tracked?workspace_id=${q}`)) return true;
    return false;
  }), tid, { polling: 250, timeout: 10_000 }).catch(() => {});
  expect(await keptFor(`workspace_id=${tid}`), "together: the worker kept Together's board");
  await setOffline(true);
  await tg.reload();
  await until(tg, /Offline — last updated/);
  const offlineText = await main(tg);
  expect(own.length > 0 && /Offline — last updated/.test(offlineText) && titleRe.test(offlineText) && !own.some((t) => offlineText.includes(t)),
    "together: offline, My hackathons shows Together's copy, not Ada's own list");
  await setOffline(false);

  // 9.4 on 9.2: Ada untracks it: into the workspace's trash, in its activity log
  await tg.goto(B + "/hackathon/?uid=" + encodeURIComponent(pick.uid));
  await tg.waitForLoadState("networkidle");
  const untracked = tg.waitForResponse((r) => r.url().includes("/api/tracked/") && r.request().method() === "DELETE");
  await tg.getByRole("button", { name: "Untrack" }).click();
  expect((await untracked).url().includes(`workspace_id=${tid}`), "together: Untrack writes to Together's board");
  const trash = await getJson(boss, `/api/tracked?workspace_id=${tid}&trash=true`);
  expect(trash.length === 1 && trash[0].uid === pick.uid && (await getJson(tg, "/api/tracked?trash=true")).every((t) => t.uid !== pick.uid),
    "together: it's in the workspace's trash, not Ada's");
  await boss.goto(B + `/workspace/?id=${tid}`);
  await until(boss, /moved it to the trash/);
  expect(/Ada moved it to the trash/.test(await main(boss)), "together: the activity log says Ada moved it to the trash");
  expect((await wsFetch(boss, "POST", `/api/tracked/${encodeURIComponent(pick.uid)}/restore?workspace_id=${tid}`)).status === 200,
    "together: the admin restores it");

  // Removed from the workspace, Ada's browser drops the copy of its board
  expect((await wsFetch(boss, "DELETE", `/api/workspaces/${tid}/members/github:7`)).status === 204, "together: the admin removes Ada");
  await tg.goto(B + "/mine/");
  await tg.waitForLoadState("networkidle");
  await tg.waitForFunction((q) => caches.keys().then(async (names) => {
    for (const n of names) {
      if (!n.startsWith("logr-tracked-v1-")) continue;
      for (const r of await (await caches.open(n)).keys()) if (new URL(r.url).search.includes(q)) return false;
    }
    return true;
  }), `workspace_id=${tid}`, { polling: 250, timeout: 10_000 }).catch(() => {});
  expect(!(await keptFor(`workspace_id=${tid}`)), "together: removed, the offline copy of Together's board is gone");
  expect(/My hackathons/.test(await main(tg)) && (await getJson(tg, "/api/tracked")).every((t) => t.uid !== pick.uid),
    "together: her dashboard is back on her own board");
  await ctx.close();
  await boss.context().close();
}

// ===== Phase 10.1-10.2 (p10b): "From text or a link" on the Add page, with the server's fake extractor =====
// Ada (her email is confirmed in 4b) pastes an announcement, sees each field with its confidence and quoted
// words, corrects the name and saves; nothing existed before she did. The admin, with no confirmed email,
// is refused; a LinkedIn link asks for the text.
{
  const p10 = await as("ada", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36");
  await p10.goto(B + "/?no_prefs=1");
  await signIn(p10);
  const closes = new Date(Date.now() + 20 * 86_400_000).toISOString().slice(0, 10);
  const announcement = `Pasted Hack 2027 is open! Register by ${closes} 18:00 IST at https://pasted.example.org/ - a thousand dollars in prizes.`;
  await p10.goto(B + "/add/");
  await p10.getByRole("heading", { name: "From text or a link" }).waitFor()
    .then(() => ok("10.1: the Add page offers “From text or a link”"), () => fail("10.1: the Add page offers “From text or a link”"));
  expect(/sent to this server's AI provider/.test(await main(p10)) && /LinkedIn posts: paste the text/.test(await main(p10)),
    "10.1: it says the text goes to the AI provider, and that LinkedIn must be pasted");
  const owned = async () => (await getJson(p10, "/api/hackathons?source=manual&include_closed=true&no_prefs=1")).items.filter((h) => h.title.startsWith("Pasted Hack"));
  await p10.getByLabel("Paste the announcement").fill(announcement);
  await p10.getByRole("button", { name: "Read it" }).click();
  await p10.getByRole("heading", { name: "Check what Logr read" }).waitFor()
    .then(() => ok("10.1: the draft is shown for review"), () => fail("10.1: the draft is shown for review"));
  const review = await p10.getByTestId("draft-review").innerText();
  expect(/Pasted Hack/.test(review) && /Sure/.test(review) && /Not sure: check it/.test(review) && /“Pasted Hack 2027”/.test(review),
    "10.1: each field shows its confidence and the words it was read from");
  expect((await owned()).length === 0, "10.1: nothing is saved before she confirms");
  await p10.getByTestId("draft-review").getByLabel("Name", { exact: true }).fill("Pasted Hack 2027");
  await p10.getByTestId("draft-review").getByRole("button", { name: "Save for me" }).click();
  await p10.getByText("You added this hackathon").waitFor()
    .then(() => ok("10.1: saved, and her hackathon's page opens"), () => fail("10.1: saved, and her hackathon's page opens"));
  const saved = await owned();
  expect(saved.length === 1 && saved[0].title === "Pasted Hack 2027" && saved[0].url === "https://pasted.example.org/",
    "10.1: saved with her correction, as a hackathon only she sees");
  const drafts = (await getJson(p10, "/api/ingest/drafts")).drafts;
  expect(drafts.length === 1 && drafts[0].status === "saved" && drafts[0].saved_uid === saved[0].uid, "10.1: the draft is marked saved");
  const linked = await wsFetch(p10, "POST", "/api/ingest", { url: "https://www.linkedin.com/posts/club_pasted-hack" });
  expect(linked.status === 400 && linked.body?.paste_instead === true && /LinkedIn/.test(linked.body?.detail || ""),
    "10.2: a LinkedIn link asks for the text instead");
  // 10.2: what the browser extension does: a token, a POST with Bearer and no cookie, then the review link it opens
  const made = await wsFetch(p10, "POST", "/api/tokens", { name: "e2e extension" });
  expect(made.status === 201 && /^logr_pat_/.test(made.body?.token || ""), "10.2: Ada makes an access token");
  const sent = await fetch(B + "/api/ingest", {
    method: "POST",
    headers: { Authorization: `Bearer ${made.body.token}`, "Content-Type": "application/json" },
    body: JSON.stringify({ text: "Pasted Hack 2027 (from the extension), a thousand dollars in prizes.", source_kind: "extension", source_url: "https://pasted.example.org/news" }),
  });
  const extDraft = await sent.json();
  expect(sent.status === 201 && extDraft.source_kind === "extension" && extDraft.id > 0, "10.2: the extension's request makes an extension draft");
  await p10.goto(B + `/add/?draft=${extDraft.id}`);
  await p10.getByRole("heading", { name: "Check what Logr read" }).waitFor()
    .then(() => ok("10.2: the review link /add/?draft=ID opens that draft"), () => fail("10.2: the review link /add/?draft=ID opens that draft"));
  await p10.getByTestId("draft-review").getByRole("button", { name: "Save for me" }).waitFor()
    .then(() => ok("10.2: and it can be saved from there"), () => fail("10.2: and it can be saved from there"));
  await p10.goto(B + "/add/?draft=999999");
  await until(p10, /no such draft of yours/);
  ok("10.2: a link to a draft that isn't there says so");
  // the browser logs that expected 404 as a console error: take that one out of the list of problems
  for (let i = problems.length - 1; i >= 0; i--) if (/^ada: console: .*404 \(Not Found\)/.test(problems[i])) problems.splice(i, 1);
  // (the admin's first browser, still signed in: one more sign-in would meet the sign-in rate limit)
  const refused = await wsFetch(admin, "POST", "/api/ingest", { text: announcement });
  expect(refused.status === 403 && /confirm an email address/.test(refused.body?.detail || ""), "10.1: without a confirmed email, extraction is refused");
  await p10.context().close();
}
// ===== end of Phase 10.1-10.2 (p10b) =====

// --- Phase 10.4 (agent p10d): "For you" ---------------------------------------------------------
{
  const fy = await as("ada", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36");
  await fy.goto(B + "/?no_prefs=1");
  await signIn(fy);
  const put = await fy.evaluate(() => fetch("/api/prefs/skills", { method: "PUT", headers: { "X-Requested-With": "logr", "Content-Type": "application/json" }, body: JSON.stringify({ value: "python, ai, web3" }) }).then((r) => r.status));
  expect(put === 200, "for you: Ada saves her skills");
  const list = await getJson(fy, "/api/hackathons?sort=for_you&no_prefs=1");
  expect(list.items.length > 0 && list.sort_note == null && list.items.every((i) => i.reasons.length >= 1 && i.reasons.length <= 3),
    "for you: every listing comes with one to three reasons");
  await fy.goto(B + "/?no_prefs=1");
  await fy.waitForLoadState("networkidle");
  await fy.getByLabel("Sort by").selectOption("for_you");
  await fy.waitForURL(/sort=for_you/);
  await fy.getByTestId("for-you-reasons").first().waitFor().then(() => ok("for you: the sort menu shows the reasons on each row"), () => fail("for you: the sort menu shows the reasons on each row"));
  const anon = await (await browser.newContext()).newPage();
  await anon.route((url) => !url.href.startsWith(B), (route) => route.abort());
  await anon.goto(B + "/?sort=for_you");
  await until(anon, /sign in/i);
  expect(/Sorted by deadline: sign in/.test(await main(anon)), "for you: signed out, the deadline order with a note");
  await anon.context().close();
  await fy.context().close();
}

// --- Phase 10.2 (c): an access token made and revoked in Settings ---------------
// (a fresh admin session: Ada's account was disabled above)
{
  const ada = await as("admin", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36");
  await ada.goto(B + "/?no_prefs=1");
  await signIn(ada);
  const myId = (await getJson(ada, "/api/me")).user?.id;
  await ada.goto(B + "/settings/");
  await until(ada, /Access tokens/);
  await ada.getByLabel("Token name").fill("E2E laptop");
  await ada.getByRole("button", { name: "Create token" }).click();
  const tokenBox = ada.getByLabel(/Your new token/);
  await tokenBox.waitFor({ timeout: 10_000 });
  const token = await tokenBox.inputValue();
  expect(/^logr_pat_[\w-]{20,}$/.test(token), "tokens: Settings shows the new token once");
  expect(/E2E laptop/.test(await main(ada)) && /never used/.test(await main(ada)), "tokens: it is listed, never used");
  const bearer = (path, init = {}) =>
    fetch(B + path, { ...init, headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", ...(init.headers || {}) } });
  const who = await bearer("/api/me");
  expect(who.status === 200 && (await who.json()).user?.id === myId && !!myId, "tokens: GET /api/me with the token is its owner");
  expect((await bearer("/api/tracked")).status === 403, "tokens: the token can't read the tracked list (403)");
  expect((await bearer("/api/prefs/tz", { method: "PUT", body: JSON.stringify({ value: "UTC" }) })).status === 403,
    "tokens: nor change a setting, with no CSRF header needed to be refused");
  await ada.getByRole("button", { name: "Done" }).click();
  await ada.getByRole("button", { name: "Revoke" }).first().click();
  await until(ada, /No tokens yet/);
  expect(!/E2E laptop/.test(await main(ada)), "tokens: revoked in Settings, it is no longer listed");
  expect((await bearer("/api/me")).status === 401, "tokens: the revoked token gets 401");
  expect(!/Forward emails to Logr/.test(await main(ada)), "tokens: no forwarding section on a server that doesn't read email");
  await ada.context().close();
}

await browser.close();
if (problems.length) { console.log("problems:\n  " + [...new Set(problems)].join("\n  ")); process.exitCode = 1; }
console.log(process.exitCode ? "FAILED" : "all good");

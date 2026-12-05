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
  await p9.getByLabel("Alerts for e2e-ai").selectOption("daily");
  await until(p9, /Daily digest/);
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
  await p9.getByLabel("Webhook format").selectOption("slack");
  await p9.getByRole("checkbox", { name: "Saved-search digests by Webhook" }).uncheck();
  await p9.waitForLoadState("networkidle");
  await p9.waitForFunction(() => fetch("/api/notify").then((r) => r.json()).then((n) => !n.routes.digest.includes("webhook")), null, { timeout: 10_000 }).catch(() => {});
  const n = await getJson(p9, "/api/notify");
  expect(n.webhook_format === "slack" && !n.routes.digest.includes("webhook") && n.routes.digest.includes("ntfy"), "format and routing saved");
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

await browser.close();
if (problems.length) { console.log("problems:\n  " + [...new Set(problems)].join("\n  ")); process.exitCode = 1; }
console.log(process.exitCode ? "FAILED" : "all good");

// Checks a running Logr server against what browsers (and Lighthouse's
// "installable" audit) require before they offer to install the dashboard as an
// app. Lighthouse isn't a dependency, so this checks the same criteria itself:
//   - served over HTTPS (http is accepted only on localhost, as browsers do);
//   - the page links a manifest with name, short_name, start_url inside scope,
//     display standalone (or fullscreen / minimal-ui), theme and background
//     colours, and no prefer_related_applications;
//   - PNG icons of 192x192 and 512x512 ("any"), and a maskable one, each
//     fetchable, image/png, and really that size;
//   - a service worker at /sw.js with a fetch handler, served as JavaScript,
//     whose own CSP lets it fetch from this origin, and a page CSP that lets
//     the page load the worker and the manifest;
//   - the start_url loads, and the page has a theme-color.
// Registration itself (the worker becomes active and controls the page) is
// checked in a browser by e2e-oauth.mjs.
//
// Usage: node scripts/pwa-check.mjs [base-url=http://127.0.0.1:8000]
import { pathToFileURL } from "node:url";

const DISPLAY = new Set(["standalone", "fullscreen", "minimal-ui"]);
const LOCAL = new Set(["localhost", "127.0.0.1", "[::1]"]);

function directives(csp) {
  const out = {};
  for (const part of (csp || "").split(";")) {
    const [name, ...values] = part.trim().split(/\s+/);
    if (name) out[name] = values;
  }
  return out;
}

/** The sources a CSP allows for `directive`, following CSP's fallbacks. */
function allowed(csp, directive) {
  const d = directives(csp);
  const chain = {
    "worker-src": ["worker-src", "child-src", "script-src", "default-src"],
    "manifest-src": ["manifest-src", "default-src"],
    "connect-src": ["connect-src", "default-src"],
  }[directive];
  for (const name of chain) if (d[name]) return d[name];
  return ["*"];
}

function pngSize(buf) {
  const sig = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];
  if (buf.length < 24 || !sig.every((b, i) => buf[i] === b)) return null;
  return [buf.readUInt32BE(16), buf.readUInt32BE(20)];
}

export async function checkInstallable(base) {
  const problems = [];
  const fail = (msg) => problems.push(msg);
  const origin = new URL(base);
  if (origin.protocol !== "https:" && !LOCAL.has(origin.hostname))
    fail(`served over ${origin.protocol.replace(":", "")}: browsers install (and run service workers) over HTTPS only`);

  const page = await fetch(new URL("/", base));
  const html = await page.text();
  const pageCsp = page.headers.get("content-security-policy") || "";
  if (!/<meta[^>]+name="theme-color"/.test(html)) fail("the page has no <meta name=theme-color>");
  const link = /<link[^>]+rel="manifest"[^>]*>/.exec(html)?.[0];
  const href = link && /href="([^"]+)"/.exec(link)?.[1];
  if (!href) {
    fail("the page links no manifest");
    return problems;
  }
  const manifestUrl = new URL(href, base);
  if (manifestUrl.origin !== origin.origin) fail(`the manifest is on another origin: ${manifestUrl}`);
  if (!allowed(pageCsp, "manifest-src").some((s) => s === "'self'" || s === "*")) fail("the page's CSP blocks its manifest");
  if (!allowed(pageCsp, "worker-src").some((s) => s === "'self'" || s === "*")) fail("the page's CSP blocks /sw.js");

  const mres = await fetch(manifestUrl);
  if (!mres.ok) fail(`manifest: HTTP ${mres.status}`);
  if (!/^application\/(manifest\+)?json/.test(mres.headers.get("content-type") || ""))
    fail(`manifest served as ${mres.headers.get("content-type")}`);
  const m = await mres.json();
  if (!m.name || !m.short_name) fail("manifest: needs name and short_name");
  if (m.short_name && m.short_name.length > 12) fail(`manifest: short_name "${m.short_name}" is longer than 12 characters`);
  if (!DISPLAY.has(m.display)) fail(`manifest: display is ${m.display}`);
  if (m.prefer_related_applications) fail("manifest: prefer_related_applications is set");
  for (const key of ["theme_color", "background_color"])
    if (!/^#[0-9a-f]{6}$/i.test(m[key] || "")) fail(`manifest: ${key} is ${m[key]}`);
  const scope = new URL(m.scope || "./", manifestUrl);
  const start = new URL(m.start_url || ".", manifestUrl);
  if (start.origin !== origin.origin || !start.pathname.startsWith(scope.pathname))
    fail(`manifest: start_url ${start} isn't inside scope ${scope}`);
  const startRes = await fetch(start);
  if (!startRes.ok) fail(`start_url: HTTP ${startRes.status}`);

  const icons = Array.isArray(m.icons) ? m.icons : [];
  const have = new Set();
  for (const icon of icons) {
    const url = new URL(icon.src, manifestUrl);
    const res = await fetch(url);
    const size = pngSize(Buffer.from(await res.arrayBuffer()));
    const purposes = (icon.purpose || "any").split(/\s+/);
    if (!res.ok || res.headers.get("content-type") !== "image/png" || icon.type !== "image/png" || !size) {
      fail(`icon ${icon.src}: HTTP ${res.status}, ${res.headers.get("content-type")}, not a PNG it says it is`);
      continue;
    }
    if (`${size[0]}x${size[1]}` !== icon.sizes) fail(`icon ${icon.src}: says ${icon.sizes}, is ${size[0]}x${size[1]}`);
    for (const p of purposes) have.add(`${p} ${icon.sizes}`);
  }
  for (const want of ["any 192x192", "any 512x512"]) if (!have.has(want)) fail(`manifest: no ${want} PNG icon`);
  if (![...have].some((x) => x.startsWith("maskable "))) fail("manifest: no maskable icon");

  const sw = await fetch(new URL("/sw.js", base));
  const swText = await sw.text();
  if (!sw.ok) fail(`/sw.js: HTTP ${sw.status}`);
  if (!/javascript/.test(sw.headers.get("content-type") || "")) fail(`/sw.js served as ${sw.headers.get("content-type")}`);
  if (!/addEventListener\(\s*["']fetch["']/.test(swText)) fail("/sw.js has no fetch handler");
  if (/version: "dev"/.test(swText)) fail("/sw.js wasn't built (npm run build runs scripts/sw-build.mjs)");
  const swCsp = sw.headers.get("content-security-policy") || "";
  if (!allowed(swCsp, "connect-src").includes("'self'")) fail(`/sw.js's own CSP doesn't let it fetch: ${swCsp}`);
  if (/unsafe-inline|unsafe-eval/.test(swCsp + pageCsp)) fail("a CSP allows unsafe-inline or unsafe-eval");
  return problems;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const base = process.argv[2] || "http://127.0.0.1:8000";
  const problems = await checkInstallable(base);
  for (const p of problems) console.log("FAIL", p);
  console.log(problems.length ? `${problems.length} problem(s)` : `installable: ${base} meets every check`);
  process.exit(problems.length ? 1 : 0);
}

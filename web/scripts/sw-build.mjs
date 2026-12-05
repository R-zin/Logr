// After `next build` (and csp-manifest.mjs): write out/sw.js, the service
// worker (source: sw/sw.js), with the list of the export's files it keeps for
// offline use and a version that changes whenever any of them does. A new
// version makes browsers install the new worker, which deletes the old copy.
// Part of `npm run build`. Usage: node scripts/sw-build.mjs [out-dir=out]
//
// The source is never served as it is: without this step there is no /sw.js,
// and the dashboard simply works online only.
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const START = "/*LOGR_BUILD*/";
const END = "/*LOGR_BUILD_END*/";
// Not for the browser to keep: the server's CSP manifest, the worker itself,
// and the second copy of the 404 page (404.html is the one served).
const SKIP = new Set(["csp.json", "sw.js", "404/index.html"]);

function* files(dir) {
  for (const name of readdirSync(dir).sort()) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) yield* files(p);
    else yield p;
  }
}

/** The address each file is served at: `mine/index.html` is `/mine/`. */
function urlOf(rel) {
  if (rel === "index.html") return "/";
  if (rel.endsWith("/index.html")) return "/" + rel.slice(0, -"index.html".length);
  return "/" + rel;
}

function exported(out) {
  return [...files(out)]
    .map((p) => [relative(out, p).split(sep).join("/"), p])
    .filter(([rel]) => !SKIP.has(rel));
}

export function precacheList(out) {
  return exported(out).map(([rel]) => urlOf(rel)).sort();
}

/** The source with its build placeholder replaced by `build` ({version, precache}). */
export function inject(source, build) {
  const a = source.indexOf(START);
  const b = source.indexOf(END);
  if (a < 0 || b < a) throw new Error(`sw-build: no ${START} ... ${END} marker in the service worker source`);
  return source.slice(0, a) + JSON.stringify(build) + source.slice(b + END.length);
}

export function buildServiceWorker(out, source) {
  const hash = createHash("sha256").update(source);
  for (const [rel, p] of exported(out)) hash.update(`\0${rel}\0`).update(readFileSync(p));
  const build = { version: hash.digest("hex").slice(0, 12), precache: precacheList(out) };
  writeFileSync(join(out, "sw.js"), inject(source, build));
  return build;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const out = process.argv[2] || "out";
  const source = readFileSync(fileURLToPath(new URL("../sw/sw.js", import.meta.url)), "utf8");
  const build = buildServiceWorker(out, source);
  console.log(`sw-build: version ${build.version}, ${build.precache.length} files kept for offline use -> ${join(out, "sw.js")}`);
}

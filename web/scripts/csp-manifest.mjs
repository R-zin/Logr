// After `next build`: hash every page's inline scripts and styles into
// out/csp.json, which `logr serve` turns into each page's Content-Security-Policy
// (src/logr/api/security.py). Part of `npm run build`, so a build always has one.
// Usage: node scripts/csp-manifest.mjs [out-dir=out]
//
// The static export puts hydration data in inline <script> tags that differ per
// page, so each page gets its own list. Only what the browser would run counts:
// <script> without src (data blocks such as type="application/json" are
// skipped), <style> elements, and style="" attributes (which CSP matches only
// with 'unsafe-hashes'; better to use a class).
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, relative, sep } from "node:path";

const out = process.argv[2] || "out";
const JS_TYPES = new Set(["", "text/javascript", "application/javascript", "module"]);
// The browser hashes the text after its parser turns CRLF and CR into LF.
const sha = (text) => "sha256-" + createHash("sha256").update(text.replace(/\r\n?/g, "\n"), "utf8").digest("base64");
// Attribute values as the DOM sees them (React escapes these five).
const decode = (s) => s.replace(/&quot;/g, '"').replace(/&#x27;/g, "'").replace(/&#39;/g, "'")
  .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");

function* htmlFiles(dir) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) yield* htmlFiles(p);
    else if (name.endsWith(".html")) yield p;
  }
}

function attr(attrs, name) {
  const m = new RegExp(`\\s${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s>]+))`, "i").exec(attrs);
  return m ? decode(m[1] ?? m[2] ?? m[3]) : null;
}

function hashesOf(html) {
  const script = [], style = [], styleAttr = [];
  // Raw text elements first, then blank them so their contents aren't read as tags.
  const rest = html
    .replace(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi, (_, attrs, body) => {
      const type = (attr(attrs, "type") ?? "").trim().toLowerCase();
      if (attr(attrs, "src") === null && JS_TYPES.has(type)) script.push(sha(body));
      return "";
    })
    .replace(/<style\b[^>]*>([\s\S]*?)<\/style\s*>/gi, (_, body) => {
      style.push(sha(body));
      return "";
    });
  for (const tag of rest.matchAll(/<[a-zA-Z][^\s>/]*(\s[^>]*)?>/g)) {
    const value = tag[1] ? attr(tag[1], "style") : null;
    if (value !== null) styleAttr.push(sha(value));
  }
  const uniq = (xs) => [...new Set(xs)];
  return { script: uniq(script), style: uniq(style), style_attr: uniq(styleAttr) };
}

const pages = {};
for (const file of htmlFiles(out)) {
  pages[relative(out, file).split(sep).join("/")] = hashesOf(readFileSync(file, "utf8"));
}
const names = Object.keys(pages).sort();
if (!names.length) {
  console.error(`csp-manifest: no .html files in ${out}; run next build first`);
  process.exit(1);
}
const manifest = { version: 1, pages: Object.fromEntries(names.map((n) => [n, pages[n]])) };
writeFileSync(join(out, "csp.json"), JSON.stringify(manifest, null, 1) + "\n");
const counts = names.map((n) => pages[n].script.length + pages[n].style.length + pages[n].style_attr.length);
console.log(`csp-manifest: ${names.length} pages, ${counts.reduce((a, b) => a + b, 0)} inline hashes -> ${join(out, "csp.json")}`);
for (const n of names) {
  if (pages[n].style_attr.length) console.warn(`csp-manifest: ${n} has style="" attributes; allowed by hash with 'unsafe-hashes', but a class is better`);
}

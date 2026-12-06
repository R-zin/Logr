// The extension's decisions, kept free of chrome.* so `node --test` can check them.
//
// The rule that matters most: on LinkedIn, only text the user selected is sent,
// never the page's address (Logr never fetches LinkedIn: docs/PLAN.md 10.2).

export const TOKEN_PREFIX = "logr_pat_";
export const MAX_TEXT = 50_000; // characters; the server cuts it again (limits.INGEST_TEXT_CHARS)

const LINKEDIN = ["linkedin.com", "linkedin.cn", "lnkd.in"]; // logr.ingest_policy.NEVER_FETCH

/** The host of an address, or "" if it isn't one. */
function hostOf(url) {
  try {
    return new URL(url).hostname.toLowerCase().replace(/\.$/, "");
  } catch {
    return "";
  }
}

/** Is this address on LinkedIn (or its link shortener), subdomains included? */
export function isLinkedIn(url) {
  const host = hostOf(url);
  return LINKEDIN.some((d) => host === d || host.endsWith("." + d));
}

/** The tab's address as an http(s) page without its fragment, or null. */
function pageAddress(tabUrl) {
  try {
    const url = new URL(tabUrl);
    if (url.protocol !== "https:" && url.protocol !== "http:") return null;
    url.hash = "";
    url.username = "";
    url.password = "";
    return url.href;
  } catch {
    return null;
  }
}

/**
 * What to send for a tab: `{ text }` when text is selected (with `sourceUrl`,
 * the page it came from, except on LinkedIn), else `{ url }`.
 * Returns `{ error }` when there's nothing Logr may read.
 */
export function chooseInput(tabUrl, selection) {
  const text = (selection || "").trim();
  if (isLinkedIn(tabUrl)) {
    if (!text) return { error: "On LinkedIn, select the post's text first: Logr never reads LinkedIn pages." };
    return { text: text.slice(0, MAX_TEXT) };
  }
  if (text) {
    const sourceUrl = pageAddress(tabUrl);
    return { text: text.slice(0, MAX_TEXT), ...(sourceUrl ? { sourceUrl } : {}) };
  }
  let url;
  try {
    url = new URL(tabUrl);
  } catch {
    return { error: "This tab has no web address to send. Select some text instead." };
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") {
    return { error: "Logr can only read web pages. Select some text instead." };
  }
  url.hash = "";
  url.username = ""; // https://user:password@host/ must never leave the browser
  url.password = "";
  return { url: url.href };
}

/**
 * The server address the user typed, as an origin: https, or http only for
 * this computer. Throws an Error with a message for the user.
 */
export function serverOrigin(input) {
  let url;
  try {
    url = new URL(String(input || "").trim());
  } catch {
    throw new Error("Enter your Logr address, like https://logr.example.org");
  }
  const local = url.hostname === "localhost" || url.hostname === "127.0.0.1";
  if (url.protocol !== "https:" && !(url.protocol === "http:" && local)) {
    throw new Error("The address must start with https:// (http:// only for localhost)");
  }
  if (url.username || url.password) throw new Error("The address can't contain a user name or password");
  return url.origin;
}

/** Does this look like a Logr access token? */
export function isToken(token) {
  return typeof token === "string" && token.startsWith(TOKEN_PREFIX) && /^[A-Za-z0-9_-]{20,200}$/.test(token);
}

/** The match pattern to ask the browser for, so the extension may call the server. */
export function hostPermission(origin) {
  const u = new URL(origin);
  return `${u.protocol}//${u.hostname}/*`;
}

const FETCH_DEFAULTS = { credentials: "omit", cache: "no-store", redirect: "error" };

/** The fetch() arguments for sending input to the server. */
export function buildRequest(origin, token, input) {
  let body;
  if (typeof input?.text === "string") {
    // POST /api/ingest: text from here is recorded as an extension draft; source_url is never fetched
    body = { text: input.text, source_kind: "extension" };
    if (typeof input.sourceUrl === "string" && !isLinkedIn(input.sourceUrl)) body.source_url = input.sourceUrl;
  }
  else if (typeof input?.url === "string" && !isLinkedIn(input.url)) body = { url: input.url };
  else throw new Error("nothing Logr may read");
  return {
    url: `${origin}/api/ingest`,
    init: {
      method: "POST",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body),
      ...FETCH_DEFAULTS,
    },
  };
}

/** The fetch() arguments for "Test connection". */
export function meRequest(origin, token) {
  return {
    url: `${origin}/api/me`,
    init: { method: "GET", headers: { Authorization: `Bearer ${token}`, Accept: "application/json" }, ...FETCH_DEFAULTS },
  };
}

/** The draft's id in POST /api/ingest's answer. */
export function draftId(answer) {
  const id = answer?.id ?? answer?.draft_id;
  return Number.isInteger(id) && id > 0 ? id : null;
}

/** Where the user checks the draft (the dashboard's add page). */
export function reviewUrl(origin, id) {
  return `${origin}/add/?draft=${encodeURIComponent(String(id))}`;
}

/** A short message for an answer that wasn't a success. */
export function errorMessage(status, body) {
  const detail = typeof body?.detail === "string" ? body.detail : body?.detail?.message;
  if (status === 401) return "Logr didn't accept the token: it may be revoked or expired. Make a new one in Settings.";
  if (status === 403) return "This token can't do that.";
  if (status === 429) return "Too many requests: try again in a minute.";
  return detail ? String(detail).slice(0, 300) : `Logr answered ${status}.`;
}

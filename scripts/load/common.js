// Shared by the k6 scripts in this folder (see docs/PERFORMANCE.md).
import { SharedArray } from "k6/data";

export const BASE = (__ENV.BASE_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
export const RATE = Number(__ENV.RATE || 50); // requests per second
export const DURATION = __ENV.DURATION || "60s";
// Send If-None-Match with the ETag this VU last got for the same URL, as a
// browser does. Off by default, so runs compare like with like.
export const REVALIDATE = __ENV.REVALIDATE === "1";

// Session tokens written by make_db.py (USERS=path/to/load.db.users.json).
export const tokens = new SharedArray("tokens", () => {
  if (!__ENV.USERS) throw new Error("set USERS to the .users.json file make_db.py wrote");
  return JSON.parse(open(__ENV.USERS)).users.filter((u) => u.token).map((u) => u.token);
});

/** An open-model scenario: RATE requests a second whatever the latency, so a
 * slow server shows up as latency and dropped iterations, not a lower rate. */
export function scenario(exec) {
  return {
    executor: "constant-arrival-rate",
    exec,
    rate: RATE,
    timeUnit: "1s",
    duration: DURATION,
    preAllocatedVUs: 50,
    maxVUs: 500,
  };
}

export const trendStats = ["avg", "min", "med", "p(90)", "p(95)", "p(99)", "max", "count"];

/** Each VU stands for one browser behind the reverse proxy: its own address
 * (uvicorn trusts X-Forwarded-For from loopback, as from a local Caddy), so
 * the per-IP read limit (1,200 a minute) applies per simulated client, as in
 * production, rather than to the whole test. */
export function clientIp() {
  const n = __VU;
  return `10.${(n >> 16) & 255}.${(n >> 8) & 255}.${n & 255}`;
}

export function pick(weighted) {
  const total = weighted.reduce((s, [w]) => s + w, 0);
  let r = Math.random() * total;
  for (const [w, v] of weighted) {
    if ((r -= w) < 0) return v;
  }
  return weighted[weighted.length - 1][1];
}

const etags = {};

/** Headers for one request; ``token`` null means signed out. */
export function headers(url, token) {
  const h = { Accept: "application/json", "X-Forwarded-For": clientIp() };
  if (token) h.Cookie = `logr_session=${token}`;
  const key = `${token || ""} ${url}`;
  if (REVALIDATE && etags[key]) h["If-None-Match"] = etags[key];
  return h;
}

export function remember(url, token, res) {
  const tag = res.headers.Etag || res.headers.ETag;
  if (REVALIDATE && tag) etags[`${token || ""} ${url}`] = tag;
}

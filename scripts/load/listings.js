// Load test: GET /api/hackathons as the dashboard calls it (docs/PERFORMANCE.md).
// Target (docs/PLAN.md §6): 1,000 listings, 50 requests a second on 2 vCPU:
// p50 <= 40 ms, p95 <= 120 ms, p99 <= 250 ms.
//
//   USERS=load.db.users.json BASE_URL=http://127.0.0.1:8410 k6 run scripts/load/listings.js
//
// Half the traffic is signed in (a session cookie from make_db.py: tracked
// flags, default saved searches), half signed out. Filters follow what the
// dashboard sends: mostly the first page unfiltered, then search, mode,
// deadline window, themes, sources, prize sort and "load more".
import http from "k6/http";
import { check } from "k6";
import { BASE, headers, pick, remember, scenario, tokens, trendStats } from "./common.js";

const SIGNED_IN = Number(__ENV.SIGNED_IN_SHARE ?? 0.5);

export const options = {
  scenarios: { listings: scenario("listings") },
  summaryTrendStats: trendStats,
  thresholds: {
    "http_req_duration{expected_response:true}": ["p(50)<40", "p(95)<120", "p(99)<250"],
    http_req_failed: ["rate<0.01"],
    dropped_iterations: ["count<1"],
  },
};

const FILTERS = [
  [35, ""],
  [8, "&offset=25"],
  [4, "&offset=50"],
  [3, "&q=ai"],
  [2, "&q=climate"],
  [2, "&q=bengaluru"],
  [1, "&q=zen"],
  [10, "&mode=online"],
  [4, "&mode=offline&region=bengaluru"],
  [6, "&within=7"],
  [3, "&within=30&mode=online"],
  [4, "&theme=AI"],
  [2, "&theme=Fintech&theme=Health"],
  [3, "&source=devfolio"],
  [2, "&source=unstop&source=devpost"],
  [5, "&sort=prize"],
  [3, "&min_prize=1000"],
  [2, "&team_size=4"],
  [2, "&include_closed=true"],
];

export function listings() {
  const token = Math.random() < SIGNED_IN ? tokens[Math.floor(Math.random() * tokens.length)] : null;
  const url = `${BASE}/api/hackathons?limit=25${pick(FILTERS)}`;
  const res = http.get(url, { headers: headers(url, token), tags: { name: "GET /api/hackathons", signed: token ? "in" : "out" } });
  remember(url, token, res);
  check(res, { "200 or 304": (r) => r.status === 200 || r.status === 304 });
}

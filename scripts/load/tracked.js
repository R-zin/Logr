// Load test: GET /api/tracked for signed-in users tracking 50 hackathons each
// (docs/PERFORMANCE.md). Target (docs/PLAN.md §6): p95 <= 100 ms; the statement
// budget (<= 10 SQL statements) is checked by tests/test_perf.py.
//
//   USERS=load.db.users.json BASE_URL=http://127.0.0.1:8410 k6 run scripts/load/tracked.js
import http from "k6/http";
import { check } from "k6";
import { BASE, headers, remember, scenario, tokens, trendStats } from "./common.js";

export const options = {
  scenarios: { tracked: scenario("tracked") },
  summaryTrendStats: trendStats,
  thresholds: {
    "http_req_duration{expected_response:true}": ["p(95)<100"],
    http_req_failed: ["rate<0.01"],
    dropped_iterations: ["count<1"],
  },
};

export function tracked() {
  const token = tokens[Math.floor(Math.random() * tokens.length)];
  const url = `${BASE}/api/tracked`;
  const res = http.get(url, { headers: headers(url, token), tags: { name: "GET /api/tracked" } });
  remember(url, token, res);
  check(res, {
    "200 or 304": (r) => r.status === 200 || r.status === 304,
    "50 tracked": (r) => r.status === 304 || r.json().length === 50,
  });
}

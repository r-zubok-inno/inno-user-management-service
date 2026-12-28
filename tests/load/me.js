// tests/load/me.js  (NFR-002: GET /me p95 < 100 ms, other profile GETs < 200 ms)
import http from 'k6/http';
import { check } from 'k6';
import { scenario } from 'k6/execution';
import { BASE, headers, login } from './common.js';

export const options = {
  setupTimeout: '5m',
  scenarios: { reads: { executor: 'constant-arrival-rate', rate: 50, timeUnit: '1s', duration: '60s', preAllocatedVUs: 50 } },
  thresholds: {
    'http_req_duration{name:me}': ['p(95)<100'],
    'http_req_duration{name:profile}': ['p(95)<200'],
    checks: ['rate==1'],
    dropped_iterations: ['count==0'],
  },
};

export function setup() {
  // 200 principals keep each one far below 300 requests/min.
  return Array.from({ length: 200 }, (_, n) => login(`user${n}@load.example.com`, n));
}

export default function (tokens) {
  const i = scenario.iterationInTest;
  const params = (name) => ({ headers: headers(i, tokens[i % tokens.length]), tags: { name } });
  check(http.get(`${BASE}/me`, params('me')), { 'me 200': (r) => r.status === 200 });
  check(http.get(`${BASE}/me/players`, params('profile')), { 'players 200': (r) => r.status === 200 });
}

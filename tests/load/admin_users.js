// tests/load/admin_users.js  (NFR-003: p95 < 500 ms over 10 000 users)
import http from 'k6/http';
import { check } from 'k6';
import { BASE, headers, login } from './common.js';

export const options = {
  scenarios: { directory: { executor: 'constant-arrival-rate', rate: 4, timeUnit: '1s', duration: '60s', preAllocatedVUs: 10 } },
  thresholds: { 'http_req_duration{name:directory}': ['p(95)<500'], checks: ['rate==1'], dropped_iterations: ['count==0'] },
};

export function setup() {
  return login('admin@load.example.com', 1);
}

export default function (token) {
  const response = http.get(`${BASE}/admin/users?limit=50`, { headers: headers(1, token), tags: { name: 'directory' } });
  check(response, { 'directory 200': (r) => r.status === 200 });
}

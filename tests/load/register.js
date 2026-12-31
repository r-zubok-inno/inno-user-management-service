// tests/load/register.js  (NFR-004: p95 < 400 ms at 100 concurrent)
import http from 'k6/http';
import { check } from 'k6';
import { scenario } from 'k6/execution';
import { BASE, PASSWORD, headers } from './common.js';

export const options = {
  scenarios: { register: { executor: 'shared-iterations', vus: 100, iterations: 1000 } },
  thresholds: { 'http_req_duration{name:register}': ['p(95)<400'], checks: ['rate==1'] },
};

export default function () {
  const i = scenario.iterationInTest;
  const body = {
    email: `new-${__ENV.RUN_ID}-${i}@load.example.com`,
    password: PASSWORD,
    first_name: 'Load',
    last_name: 'New',
    timezone: 'UTC',
  };
  const response = http.post(`${BASE}/auth/register?share_code=loadteststaticcode0001`, JSON.stringify(body), {
    headers: headers(i), tags: { name: 'register' },
  });
  check(response, { 'register 201': (r) => r.status === 201 });
}

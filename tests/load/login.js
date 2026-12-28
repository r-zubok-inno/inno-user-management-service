// tests/load/login.js  (NFR-001: p95 < 300 ms at 50 RPS)
import { scenario } from 'k6/execution';
import { login } from './common.js';

export const options = {
  scenarios: { login: { executor: 'constant-arrival-rate', rate: 50, timeUnit: '1s', duration: '60s', preAllocatedVUs: 100 } },
  thresholds: { 'http_req_duration{name:login}': ['p(95)<300'], checks: ['rate==1'], dropped_iterations: ['count==0'] },
};

export default function () {
  const n = scenario.iterationInTest % 10000; // each identifier once: limit is 5/min
  login(`user${n}@load.example.com`, n);
}

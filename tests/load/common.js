// tests/load/common.js
import http from 'k6/http';
import { check } from 'k6';

export const BASE = `${__ENV.BASE_URL || 'http://127.0.0.1:8000'}/api/v1`;
export const PASSWORD = __ENV.LOAD_PASSWORD;

// A distinct client address per request keeps per-IP limits out of the measurement.
export function headers(index, token) {
  const result = {
    'Content-Type': 'application/json',
    'X-Forwarded-For': `10.${(index >> 16) & 255}.${(index >> 8) & 255}.${index & 255}`,
  };
  if (token) result.Authorization = `Bearer ${token}`;
  return result;
}

export function login(email, index) {
  const response = http.post(
    `${BASE}/auth/login`,
    JSON.stringify({ identifier: email, password: PASSWORD }),
    { headers: headers(index), tags: { name: 'login' } },
  );
  check(response, { 'login 200': (r) => r.status === 200 });
  return response.json('access_token');
}

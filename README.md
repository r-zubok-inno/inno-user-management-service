# inno-user-management-service
Accelerated Python Task Execution

## Running

Environment variables (names only; never commit values): `DATABASE_URL`, `REDIS_URL`,
`JWT_SIGNING_KEY` (>= 32 chars), `HASH_SALT` (>= 16 chars), `DELIVERY_ENCRYPTION_KEY` (>= 32 chars),
`ENVIRONMENT`, `FRONTEND_BASE_URL`, optional `APP_DB_ROLE` (migrations only).

```bash
uv run alembic upgrade head                          # APP_DB_ROLE=<DB_ROLE> to apply the audit_log grants
uv run uvicorn --factory src.main:create_app
uv run arq src.jobs.worker.WorkerSettings
uv run pytest -m "not integration"                   # unit tests, no Docker
uv run pytest                                        # full suite, needs Docker
```

`FRONTEND_BASE_URL` is the base of every link sent by email (default `http://localhost:3000`); set it
in any deployed environment.

Object storage is not configured: no adapter exists yet, so `POST /me/avatar/upload-url` and
`POST /me/avatar/confirm` return `502 NOT_AVAILABLE` and stored file URLs are `null`.

Proxy deployment: the client IP used for rate limiting and `ip_hash` is taken from `X-Forwarded-For`
only when the TCP peer is listed in `FORWARDED_ALLOW_IPS` (comma-separated IPs/CIDRs, default
`127.0.0.1`; enforced by the app itself, independent of uvicorn flags). Set it to the proxy or
ingress address, never `*`; otherwise every request shares the proxy IP and the 10/min login limit
locks everyone out.

Known gap: an access token stays valid for up to 15 minutes after logout or password change (see
`specs/architect-architecture.md`, section 1).

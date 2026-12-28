# Load tests (NFR-001..004)

k6 scripts and a seed for a disposable local database. They are not part of CI. Never point them at a shared
environment. k6 is a binary or a pinned `grafana/k6` image; a dockerised k6 needs `--network host`, otherwise
`X-Forwarded-For` is not trusted and the per-IP limits distort the result.

## Run

1. Create a database named `identity_load` (the seed refuses a name that does not end with `_load`).
2. Export `DATABASE_URL`, `REDIS_URL` (a dedicated Redis database, so the flush cannot touch other data), the
   application secrets and `LOAD_PASSWORD` (12+ characters, throwaway).
3. `uv run alembic upgrade head`
4. `uv run python -m tests.load.seed`
5. `uv run uvicorn --factory src.main:create_app --workers <cores>`
6. `k6 run -e LOAD_PASSWORD="$LOAD_PASSWORD" -e RUN_ID=$(date +%s) tests/load/<script>.js`

Flush the dedicated Redis database and recreate `identity_load` between runs.

| Script | Requirement |
|---|---|
| `login.js` | NFR-001: p95 < 300 ms at 50 RPS |
| `me.js` | NFR-002: `GET /me` p95 < 100 ms, other profile reads < 200 ms |
| `admin_users.js` | NFR-003: p95 < 500 ms over 10 000 users |
| `register.js` | NFR-004: p95 < 400 ms at 100 concurrent |

A missed threshold is a finding to report, not a threshold to raise. Record p95 values, hardware and worker count.

## Index check for NFR-003

`EXPLAIN ANALYZE SELECT u.*, p.* FROM users u JOIN profiles p ON p.user_id = u.id ORDER BY u.created_at, u.id LIMIT 51;`

Keep it in line with `AdminRepository.list_users`; expect an index scan on `ix_users_created_at_id`.

## Sizing

One argon2 hash uses 64 MiB and 4 lanes. Core count alone does not size it: a 14-CPU development host reached only about
43 verifications per second, so 50 RPS of logins was above its capacity. Measure the hash rate of the target host first.
Results and their conditions are in `specs/architect-architecture.md` ("Load results").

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

Object storage is S3-compatible: `S3_BUCKET`, `S3_PUBLIC_BASE_URL` (required with a bucket), optional
`S3_REGION`, `S3_ENDPOINT_URL`, `S3_PUBLIC_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`. Without
`S3_BUCKET`, `PUT /me/avatar`, avatar confirm and the logo routes return `502 NOT_AVAILABLE` and stored file URLs are
`null`. The bucket needs:

- CORS for `PUT` and `GET` with the `Content-Type` and `If-None-Match` headers;
- public read on `logos/*` only;
- lifecycle expiry on `uploads/`;
- `Content-Security-Policy: default-src 'none'` on SVG responses, set at the CDN or proxy (S3 cannot set it).

No virus scanner is wired in: with `S3_BUCKET` set, uploads are accepted unscanned and startup logs
`storage.virus_scan_disabled`.

Purchases: with `LOCAL_COMMERCE_ENABLED=true` a local ledger adapter confirms bookings and **moves no money**. It is
off by default, and the service refuses to start with it when `ENVIRONMENT` is `production` or `prod`. Without it,
approving a purchase or booking returns `502 NOT_AVAILABLE`. No camp service exists: registering with `camp_submission_id`
returns `502 NOT_AVAILABLE`.

The worker (`arq`) must run for email and cleanup. Email goes to `ConsoleEmailSender` only: no mail
provider is wired in, so nothing is delivered. Cron times are in the worker host's time zone.

| Job | When | Does |
|:---|:---|:---|
| `send_password_reset` | after a reset request | emails the reset link |
| `send_verification_email` | after registration, child login creation or a resend request | emails the verification link |
| `send_email_change` | after an email change request | emails the confirmation link to the new address |
| `send_trainer_invite` | after a trainer is provisioned or re-invited | emails the setup link |
| `send_welcome_email` | after registration | emails a welcome |
| `notify_parent_approval_request` | after a purchase request | emails the parent |
| `notify_child_decision` | after an approve or a deny | emails the child (skipped for synthetic mailboxes) |
| `notify_parent_share_link_blocked` | every share link attempt by a child | emails the parent; attempts for the same child and link are merged while the notice is queued or running and for one hour after it ends |
| `expire_impersonation_sessions` | cron, every 5 min | closes overdue impersonation sessions |
| `purge_erasure_ledger` | cron, daily 03:00 | deletes ledger rows past retention; keeps those whose stored files are not yet purged |
| `expire_purchase_approvals` | cron, every 5 min | marks overdue approvals `expired` |
| `purge_idempotency_keys` | cron, daily 03:30 | deletes keys older than 24 h |
| `purge_erased_objects` | after an erasure | deletes the erased user's stored avatar and logos |
| `purge_expired_tokens` | cron, daily 03:15 | deletes tokens 7 days past expiry, clears stale grace ciphertext |
| `sweep_erased_objects` | cron, daily 03:45 | retries object deletion for erasures not yet marked purged |

Load tests (k6) are described in [tests/load/README.md](tests/load/README.md).

Proxy deployment: the client IP used for rate limiting and `ip_hash` is taken from `X-Forwarded-For`
only when the TCP peer is listed in `FORWARDED_ALLOW_IPS` (comma-separated IPs/CIDRs, default
`127.0.0.1`; enforced by the app itself, independent of uvicorn flags). Set it to the proxy or
ingress address, never `*`; otherwise every request shares the proxy IP and the 10/min login limit
locks everyone out.

Known gap: an access token stays valid for up to 15 minutes after logout or password change (see
`specs/architect-architecture.md`, section 1).

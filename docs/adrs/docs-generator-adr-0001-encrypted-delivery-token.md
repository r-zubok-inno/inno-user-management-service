# ADR-0001: Encrypted delivery ciphertext for one-time tokens

## Status
Accepted (architect decision A2, TASK-001). Implemented in P1 (`src/services/auth.py`, `src/core/security.py`, `src/jobs/identity_jobs.py`).

## Context
Verification and password-reset emails must contain the raw one-time token. The database stores only `token_hash`
(SEC-05), so the raw value cannot be recovered from the table. The email job must therefore receive the secret
somehow. Two constraints apply:

- BR-015: job arguments are ids or scalars only, never PII.
- No secret may sit in Redis. ARQ results are kept with `keep_result=0`, but the queue payload itself is still
  stored in Redis until the job runs.

Options considered in `tasks/TASK-001/writing-plans-plan.md` (A2) and `tasks/TASK-001/brainstorm-design.md`:

1. Put the raw token in the job argument. Simple, but the secret lives in the queue and in any job log.
2. Store the raw token in plaintext on `one_time_tokens`. Breaks the hash-only rule.
3. Store the raw token AES-GCM encrypted on the row (`delivery_ciphertext`), and pass only `ott_id` in the job.

## Decision
Option 3.

- `one_time_tokens.delivery_ciphertext` holds the raw token, sealed with AES-GCM.
- The AES key is derived with HKDF-SHA256 from `DELIVERY_ENCRYPTION_KEY` (>= 32 chars).
- The row id is passed as AES-GCM associated data, so a ciphertext copied to another row fails to decrypt.
- The job payload is `ott_id` only. The job loads the row, decrypts, sends the mail, then nulls the column.
- `delivery_ciphertext` is also nulled on consume (`used_at` set) and on supersede (a new token is issued).
- `job_id` is deterministic (`send_verification_email:{ott_id}`), and the job checks `used_at` as an idempotency guard.

## Consequences

### Positive
- No plaintext token in Redis, the ARQ payload, or job logs. Logs carry `ott_id` only.
- A database dump without `DELIVERY_ENCRYPTION_KEY` does not reveal pending tokens.
- Consume and supersede invalidate the stored secret immediately, so the window of a recoverable token is limited to
  the time between issue and successful send.

### Negative
- The ciphertext column adds schema (`0001_identity_core`) and a key dependency for the worker and the API.
- The ciphertext format has no key version prefix (`core/security.py`: `nonce || AESGCM output`). Rotating
  `DELIVERY_ENCRYPTION_KEY` makes pending undelivered rows undecryptable. The job then fails and the user must resend.
  A rotation runbook is needed before the first key change.
- A crash between commit and the ARQ enqueue leaves an undelivered row with a ciphertext that is never sent. This is
  the accepted after-commit gap (`specs/architect-architecture.md`, section 4), recoverable via resend flows.

### Neutral
- The encryption key is a runtime secret. It must be injected per environment and never committed (see `README.md`).

## References
- `specs/architect-architecture.md`, section 4 (token delivery, decision A2)
- `specs/api-designer-spec.md`, section on one-time tokens and async jobs
- `tasks/TASK-001/writing-plans-plan.md`, decision table row A2
- `tasks/TASK-001/code-reviewer-findings.md`, positive notes on delivery ciphertext

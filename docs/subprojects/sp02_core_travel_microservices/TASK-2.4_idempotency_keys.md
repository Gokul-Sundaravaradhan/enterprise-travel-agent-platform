# TASK-2.4 — Idempotency Keys for Booking Writes

| Field         | Value                                                                                                                          |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Epic          | SP02 — Productionizing Flight & Hotel Core Microservices                                                                       |
| PR            | PR 3 of 4, commit 2 of 2 (after TASK-2.3). **Rebase-merge**                                                                    |
| Branch        | `feat/sp02-t03-t04-transactional-bookings`                                                                                     |
| Target branch | `productionize`                                                                                                                |
| Depends on    | TASK-2.3, SP00 TASK-0.7                                                                                                        |
| Parent docs   | [`EPIC_PRD.md`](EPIC_PRD.md), [`06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md`](../../06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md) |

## 1. Objective

A client retry never creates a second booking or releases inventory twice.

## 2. Scope

**In scope:** the `Idempotency-Key` header on create and cancel in both services, the key table, replay, and the `booking.replayed` audit event.

**Out of scope:** key expiry and cleanup (keys are kept indefinitely), per-user scoping (SP03), idempotency for reads.

## 3. Design decisions

| #   | Decision                                                                                                                                                             |
| --- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| D1  | The header is required: exactly one value, 16 to 128 characters from `A-Za-z0-9._:+/=-`. A random UUID is recommended. It is validated by hand so it is never echoed |
| D2  | Only `SHA-256(version, principal scope, method and route, key)`, length-prefixed, is stored, logged and audited                                                      |
| D3  | The scope is `anonymous` until SP03                                                                                                                                  |
| D4  | The fingerprint is SHA-256 of the canonical validated request (path and body). A different fingerprint for a known key is 422                                        |
| D5  | `INSERT ... ON CONFLICT DO NOTHING` claims the key in the booking transaction. A concurrent duplicate waits: commit means replay, rollback means it executes         |
| D6  | Only successful outcomes are stored. A request that failed (for example sold out) is evaluated again on retry                                                        |
| D7  | A replay returns the stored status and body with `Idempotent-Replayed: true`, even if the booking has changed since                                                  |
| D8  | A replay reads booking then inventory `FOR SHARE`, writes `booking.replayed` and changes nothing else. If the audit write fails, the response is 503                 |

## 4. Contract

| Status | `detail`                          | When                                                                    |
| ------ | --------------------------------- | ----------------------------------------------------------------------- |
| 400    | `invalid_idempotency_key`         | Missing, repeated or malformed header                                   |
| 409    | `idempotency_request_in_progress` | The claim hit `lock_timeout` (`55P03` on that statement). `Retry-After` |
| 422    | `idempotency_key_reused`          | Same key, different request (including a cancel of another booking)     |
| 503    | as in TASK-2.3                    | Lock timeout on booking, inventory or audit head; audit failure         |

## 5. Data model (migration `0003`, additive)

`<schema>.idempotency_keys`: primary key `(principal_scope, operation, key_hash)`, not deferrable; `request_fingerprint`; `booking_id` (FK), `response_status`, `response_body`, `original_audit_event_id`; `created_at`.

The four outcome columns are NULL during the claim. PostgreSQL cannot defer `NOT NULL` or `CHECK`, so a deferred constraint trigger rejects an incomplete row at commit. It re-reads the row, because `NEW` is the row as first inserted.

`travel_app_rt` gets `SELECT, INSERT, UPDATE`. `DELETE` is revoked by the migration and again by `scripts/db/audit_roles.sql`.

## 6. Audit

Every event of a keyed request carries `correlation.idempotency_key_hash`. `booking.replayed` has the original action and arguments, `parent_event_id` set to the original event, and a booking and inventory delta pair with `changed: []` and identical `before` and `after`, showing the state at replay time. No other event type may record an empty change.

## 7. Tests

`tests/test_bookings.py` and `tests/audit/test_state_delta_shapes.py`: replay, concurrent duplicates across two processes, rollback then retry, claim timeout, mismatch, replay after cancel, replay audit and lock failures, incomplete claim rejection, grants, and a sentinel key that must appear in no table, log or response.

## 8. Acceptance criteria

| #   | Criterion                                                                     |
| --- | ----------------------------------------------------------------------------- |
| AC1 | Any number of duplicates yields one booking and one inventory change          |
| AC2 | Each replay is audited; a replay that cannot be audited is not answered       |
| AC3 | The raw key appears in no database table, log line, audit payload or response |
| AC4 | An incomplete claim cannot commit                                             |
| AC5 | `travel_app_rt` cannot delete keys                                            |

## 9. Rollout, rollback and risks

- **Rollout:** CD runs `db-migrate`, then deploys. Writes remain disabled in production.
- **Rollback:** route traffic to the previous revision; the tables are ignored. Downgrading forgets keys, so do not downgrade a database with live clients.
- **Risks:** unbounded key growth (no expiry yet); with a shared `anonymous` scope, anyone holding a key can replay its response until SP03.

# TASK-2.3 — ACID Booking Transactions

| Field         | Value                                                                                                                          |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Epic          | SP02 — Productionizing Flight & Hotel Core Microservices                                                                       |
| PR            | PR 3 of 4, commit 1 of 2 (with TASK-2.4). **Rebase-merge**, so both commits survive                                            |
| Branch        | `feat/sp02-t03-t04-transactional-bookings`                                                                                     |
| Target branch | `productionize`                                                                                                                |
| Depends on    | TASK-2.1, TASK-2.2, SP00 TASK-0.7                                                                                              |
| Parent docs   | [`EPIC_PRD.md`](EPIC_PRD.md), [`06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md`](../../06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md) |

## 1. Objective

Book and cancel flight seats and hotel rooms without overselling, with every state change and its audit event committing together or not at all.

## 2. Scope

**In scope:** `bookings` tables, create and cancel endpoints on both services, row locking, audit events with before and after state, the writes flag, and the audit bootstrap for Compose and CI.

**Out of scope:** idempotency keys (TASK-2.4, same PR), authentication (SP03), MCP booking tools, email (TASK-2.5), per-night or per-seat inventory, metrics and structured logging (SP00 TASK-0.4 and 0.5 are not implemented; standard logging is used).

## 3. Design decisions

| #   | Decision                                                                                                                                   |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| D1  | **`BOOKINGS_ENABLED` defaults to `false`.** Writes return 503 before any database work. Compose, CI and tests enable it                    |
| D2  | Until SP03 there is no caller identity: `user_id` and `tenant_id` are null and the audit principal is `system`. No identity is accepted    |
| D3  | One `SELECT ... FOR UPDATE` on the single inventory row. Cancel locks the booking first, then the inventory. The audit stream head is last |
| D4  | All locks are transaction-scoped (PgBouncer safe). `lock_timeout` is set per transaction (`BOOKING_LOCK_TIMEOUT_MS`, default 3000)         |
| D5  | Booking IDs are random UUIDs, shown as `bkg_<32 hex>`. A malformed ID is a 404 and never reaches the database                              |
| D6  | Prices are computed only from the locked inventory row, as integers. `unit_price` and `total_price` use the `INTEGER` price column type    |
| D7  | A request books 1 to 9 seats or rooms                                                                                                      |

The `booking` audit stream is shared by both services, so its head lock serializes all booking commits. It is taken last to keep that window short.

## 4. Contract

| Endpoint                             | Body                                              | Success |
| ------------------------------------ | ------------------------------------------------- | ------- |
| `POST /bookings`                     | `{flight_id, seats}` or `{offer_id, rooms}`       | 201     |
| `POST /bookings/{booking_id}/cancel` | None. Only the path ID is read; a body is ignored | 200     |

Response: `id`, `status`, `flight_id` or `offer_id`, `quantity`, `unit_price`, `total_price`, `created_at`, `cancelled_at`.

| Status | `detail`                                                                                                      |
| ------ | ------------------------------------------------------------------------------------------------------------- |
| 404    | `Flight not found`, `Hotel not found`, `Booking not found`                                                    |
| 409    | `insufficient_inventory`, `booking_already_cancelled`                                                         |
| 422    | Validation errors (unknown fields, non-integers, quantity out of range), `total_price_out_of_range`           |
| 503    | `bookings_disabled`, `audit_unavailable`, `temporarily_unavailable` (lock timeout, deadlock, lost connection) |

A 503 after a lost connection during commit has an unknown outcome. TASK-2.4 makes the retry safe.

Price: flight `price × seats`; hotel `price_per_night × nights × rooms`.

## 5. Data model (migration `0002`, additive)

`flight.bookings` and `hotel.bookings`: `id` uuid PK, `flight_id` or `offer_id` FK (`RESTRICT`, indexed), `quantity`, `unit_price`, `total_price`, `status` (`confirmed`, `cancelled`), `user_id`, `tenant_id` (both null or both set), `created_at`, `cancelled_at` (set exactly when cancelled). The migration grants `SELECT, INSERT, UPDATE` to `travel_app_rt` when that role exists and revokes `DELETE`; `scripts/db/audit_roles.sql` revokes it again after its blanket grant, so a re-run cannot restore it.

Both migrations only add objects, so the previous revision keeps serving while `db-migrate` runs.

## 6. Audit

`booking.created` and `booking.cancelled` are written by the service in the business transaction. `state_delta` is a list of two entries, booking first, then inventory. A single object (the earlier shape) stays valid.

| Event               | Booking before → after                        | Inventory before → after     |
| ------------------- | --------------------------------------------- | ---------------------------- |
| `booking.created`   | `{}` → status, reference, quantity, prices    | available count goes down    |
| `booking.cancelled` | `confirmed` → `cancelled` (other fields same) | available count goes back up |

Each entry carries keyed `before_hash` and `after_hash` of the full row (no `before_hash` for a new row). The booking `row_id` and resource ID are always the `bkg_` form. No audit-schema migration is needed.

## 7. Tests

`tests/test_bookings.py` (both services, real Postgres, services connected as `travel_app_rt`) and `tests/audit/test_state_delta_shapes.py`: overselling across two API processes, lock waits, lock timeouts, audit failure and commit failure atomicity, concurrent cancel, contract and price rules, the disabled flag, runtime-role grants, and verification of a chain holding both delta shapes.

## 8. Acceptance criteria

| #   | Criterion                                                                                             |
| --- | ----------------------------------------------------------------------------------------------------- |
| AC1 | Parallel requests for N units yield exactly N successes and never a negative count                    |
| AC2 | A failed audit write leaves no booking and no inventory change; a failed commit leaves no audit event |
| AC3 | Every booking and cancellation has one event with both deltas, and `audit verify` passes              |
| AC4 | With the flag unset, writes return 503 without touching the database                                  |
| AC5 | `travel_app_rt` can select, insert and update `bookings`, and cannot delete from it                   |
| AC6 | Existing read contracts, MCP, agent and end-to-end tests are unchanged                                |

## 9. Verification

```powershell
docker compose up -d postgres
pytest tests/test_bookings.py tests/audit/test_state_delta_shapes.py tests/test_migrations.py
pytest
docker compose up --build --abort-on-container-exit --exit-code-from agent
```

## 10. Rollout, rollback and risks

- **Rollout:** CD runs `db-migrate`, then deploys. Writes stay disabled in production.
- **Rollback:** route traffic to the previous revision; the new tables are ignored. Do not downgrade a database that holds bookings.
- **Risks:** public unauthenticated writes (flag, D1); serialized commits on the shared audit head; booking IDs are the only protection for cancellation until SP03.

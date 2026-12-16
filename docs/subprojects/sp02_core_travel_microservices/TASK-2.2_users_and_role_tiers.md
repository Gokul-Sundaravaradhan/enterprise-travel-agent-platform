# TASK-2.2 — Users and Role Tiers

| Field         | Value                                                                                                                                                                                                                                                    |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Epic          | SP02 — Productionizing Flight & Hotel Core Microservices                                                                                                                                                                                                 |
| PR            | PR 2 of 4                                                                                                                                                                                                                                                |
| Branch        | `feat/sp02-t02-users-and-role-tiers`                                                                                                                                                                                                                     |
| Target branch | `productionize`                                                                                                                                                                                                                                          |
| Status        | Design confirmed (Phase 1 defaults accepted). Implementation in this PR                                                                                                                                                                                  |
| Depends on    | TASK-2.1 (async Postgres, `common/db.py`, `common/alembic_env.py`, the Postgres test fixtures)                                                                                                                                                           |
| Parent docs   | [`EPIC_PRD.md`](EPIC_PRD.md), [`00_MASTER_PRD.md`](../../00_MASTER_PRD.md), [`06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md`](../../06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md), [`03_AGENT_MEMORY_ARCHITECTURE.md`](../../03_AGENT_MEMORY_ARCHITECTURE.md) |

---

## 1. Objective

Create the identity foundation that later epics rely on: **tenants**, **users** and **role tiers**, in their own `identity` schema. The task's real product is a small set of guarantees, not a feature:

- every user has a **stable, opaque identifier** and a **tenant identifier** that never change and are never an email address or any value a user can edit;
- role tiers are **data with a defined ordering**, so "the approver must hold at least manager" is a testable rule;
- personal data (email, display name) is stored for later use (TASK-2.5) but is **never exposed** by this task's API, and can be erased while the identity row survives;
- nothing in the flight, hotel, MCP or agent contracts changes.

Bookings (TASK-2.3) will store a `user_id` as a plain value; SP03 will authenticate against these identities; SP04 will scope agent memory by `(tenant_id, user_id)`; the audit trail (TASK-0.7) will use them as the subject of every record.

## 2. Scope

### In scope

| Area                  | Change                                                                                                                                                                                 |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `identity_api/` (new) | A third service following the `flight_api` pattern: `database.py`, `seed.py`, `app.py`, `ids.py`, `domain.py`, `alembic.ini`, `migrations/` (own Alembic history in schema `identity`) |
| Schema                | `identity.tenants`, `identity.role_tiers`, `identity.users` with constraints, one hand-written index and an immutability trigger (3.2)                                                 |
| Reference data        | The four role tiers are inserted by the **migration** (they are required reference data); the demo tenant and users come from the idempotent seed                                      |
| API                   | `/health`, `/ready`, and three **read-only** endpoints that expose no personal data (3.3)                                                                                              |
| Domain functions      | Create, change tier, change status and erase, used by the seed and tests; the future admin surface (no HTTP writes until SP03)                                                         |
| Docker                | `identity_api/Dockerfile` and a Docker Compose service on port 8002                                                                                                                    |
| Tests                 | Unit, migration, integrity (with an index inventory) and API tests (3.5); the existing suite stays green                                                                               |

### Out of scope

- **Authentication and authorization of callers**, JWTs and token exchange (SP03). Until then the API exposes only non-sensitive fields and is not intended to be public.
- HTTP write endpoints, a user list, password or credential storage, sessions, multi-tenant membership.
- **Deployment**: Terraform, Cloud Run, Secret Manager and CD wiring are deferred until a production consumer exists (bookings in PR 3 or SP03). The service is built, tested and runnable in Compose now.
- Audit events for tier and status changes (they arrive with SP00 TASK-0.7; the domain functions carry the hook points).
- An admin CLI (the domain functions are the admin surface; a thin wrapper is a small follow-up).

## 3. Architectural Notes

### 3.1 Design decisions

| #   | Decision                                                                                                                        | Alternative considered                           | Why                                                                                                                                                                                       |
| --- | ------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| D1  | A standalone **`identity_api`** service owns the `identity` schema (the EPIC left ownership to this PRD)                        | Schema plus library inside the existing services | Clear ownership, the same proven pattern, and a natural home for SP03's token exchange. Deployment is deferred, so it costs nothing in production yet                                     |
| D2  | **`role_tiers` is a lookup table**, not a Postgres enum. The ladder is data with a `rank`                                       | A Postgres `ENUM` type                           | Adding or reordering a tier is a row change, not an `ALTER TYPE`; ordering lives next to the data; foreign keys give integrity                                                            |
| D3  | **Opaque IDs**: stored as `uuid`, exposed as prefixed strings (`usr_<32 hex>`, `ten_<32 hex>`)                                  | Raw UUIDs, sequential integers, emails           | The prefix prevents using a tenant ID where a user ID is expected, matches the forms used in the audit and memory designs, and reveals nothing (integers would be enumerable)             |
| D4  | **Personal data is stored but never exposed**: `email` and `display_name` exist for TASK-2.5, and the v1 API never returns them | Omit them until needed                           | Avoids a later schema change; the API exposure rule is enforced by response models and a test                                                                                             |
| D5  | **No HTTP writes in v1.** Changes go through domain functions                                                                   | Write endpoints now                              | Without authentication a write endpoint is an open door. SP03 adds authenticated writes                                                                                                   |
| D6  | **Identity keys are immutable**: a trigger rejects any update of `users.id` or `users.tenant_id`                                | Rely on application code                         | "Never a value a user can change" must hold even for a buggy or hostile writer                                                                                                            |
| D7  | **Tiers come from the migration; demo tenant and users from the seed** (fixed, documented IDs; `SEED_MOCK_DATA`)                | Everything in the seed                           | Tiers are required reference data that must exist even when mock seeding is off. **Production must set `SEED_MOCK_DATA=false`** so known demo users with elevated tiers never exist there |
| D8  | A user belongs to **exactly one tenant**                                                                                        | Cross-tenant membership                          | Keeps scoping simple and safe; a user needing two tenants is two identities                                                                                                               |
| D9  | **`timestamptz`** for the new tables                                                                                            | `timestamp` (TASK-2.1 D6)                        | D6 was about keeping the flight and hotel JSON identical; identity has no legacy contract, so the correct type is free to choose                                                          |
| D10 | Tenants carry a human-readable **`slug`**                                                                                       | Omit it                                          | A stable, readable label for config, logs and admin tooling that is not the opaque ID and not the editable display name. It is cheap and can be dropped without affecting anything else   |

### 3.2 Data model (schema `identity`, advisory-lock key `7202603`)

| Table        | Columns                                                                                                                                       | Constraints and indexes                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tenants`    | `id` uuid PK (default `gen_random_uuid()`), `slug`, `name`, `status`, `created_at` timestamptz                                                | Unique `slug` matching `^[a-z0-9-]{3,40}$`; `status` in (`active`, `suspended`); non-empty `name`                                                                                                                                                                                                                                                                                                                         |
| `role_tiers` | `code` text PK, `rank` integer, `display_name`, `description`                                                                                 | `code` matching `^[a-z][a-z_]{1,31}$`; unique `rank`, `rank > 0`                                                                                                                                                                                                                                                                                                                                                          |
| `users`      | `id` uuid PK, `tenant_id` FK, `role_tier` FK, `email` (nullable), `display_name` (nullable), `status`, `created_at`, `updated_at` timestamptz | FK `tenant_id` to `tenants` and FK `role_tier` to `role_tiers`, both `ON DELETE RESTRICT`; `status` in (`active`, `disabled`, `erased`); email lowercase and shaped like an address; **personal data matches status**: an `erased` user has null email and name, any other user has both; **unique index on `(tenant_id, lower(email))`**; trigger rejecting changes to `id` and `tenant_id` and maintaining `updated_at` |

**Role tiers (seeded by the migration):** `employee` (rank 10), `manager` (20), `director` (30), `executive` (40). The gaps leave room for new tiers. A tier here means **seniority and entitlement only**; capability flags and an "approver" role are deferred, and "approver" is defined as tier at least `manager`, subject to SP05 policy.

**Indexes.** Primary keys and the unique constraints provide the indexes for the hot path (`GET /users/{id}`, slug lookup, tier lookup). **One index is written by hand**: the unique expression index on `(tenant_id, lower(email))`, which also serves per-tenant email lookups. Postgres treats NULLs as distinct, so any number of erased users coexist. No index on `users.tenant_id` (covered by the composite) and none on `role_tier` or `status` yet. Deferred, each with its trigger: `(tenant_id, role_tier)` partial on active users when SP04 needs "eligible approvers"; `lower(email)` alone when SP03 logs in by email without a known tenant; `(tenant_id, created_at, id)` when an admin list exists. An **index inventory test** pins the exact set.

**Demo seed (idempotent, fixed IDs so tests and mock mode can refer to them):** one demo tenant and five users: one active user per tier plus one disabled user.

### 3.3 API contract (read-only, no personal data)

| Endpoint                   | Response                                                                                   |
| -------------------------- | ------------------------------------------------------------------------------------------ |
| `GET /health`              | `{"status": "ok"}` (liveness, no database)                                                 |
| `GET /ready`               | `200` when the database answers, else `503` (same as the other services)                   |
| `GET /role-tiers`          | The ladder ordered by `rank`: `code`, `rank`, `display_name`, `description`                |
| `GET /tenants/{tenant_id}` | `id` (`ten_…`), `slug`, `name`, `status`                                                   |
| `GET /users/{user_id}`     | `id` (`usr_…`), `tenant_id`, `role_tier`, `role_tier_rank`, `status`. **No email or name** |

A malformed ID and an unknown ID return the **same `404`**, so the format cannot be probed. A disabled or erased user returns its status (not 404), because callers need to know. There is no list endpoint (enumeration risk) and no write verb.

### 3.4 Domain code and integration

- `ids.py`: format and parse helpers for the prefixed IDs (parse returns nothing for anything malformed).
- `domain.py`: the role-tier ladder as a small value object with an `at_least(user_tier, required_tier)` check, and async functions to create tenants and users, change a tier, change a status and erase a user. Each carries a comment marking where the TASK-0.7 audit event is emitted.
- **Integration with TASK-2.1:** the service reuses `common/db.py` and `common/alembic_env.py` unchanged. There are no cross-schema foreign keys: bookings will store `user_id` as a plain value. No flight, hotel, MCP or agent code changes, so `LLM_PROVIDER=mock` and the end-to-end tests are untouched.

### 3.5 Test strategy

| Layer                  | Cases                                                                                                                                                                                                                                                   |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Unit (no database)     | ID round trips and rejection of bad prefixes, lengths and characters; the tier ladder across all pairs; demo seed data consistency                                                                                                                      |
| Migration (`db`)       | The identity service joins the existing migration tests: CLI upgrade, own `identity.alembic_version`, idempotent upgrade, downgrade round trip, no tables in other schemas                                                                              |
| Integrity (`db`)       | Each constraint is violated on purpose, each with a positive control: foreign keys, uniqueness per tenant, email shape, status values, the personal-data-matches-status rule, and **updates of `id` and `tenant_id` are rejected**; the exact index set |
| API (`db`, TestClient) | `/ready`; tiers ordered; the seeded user shape; malformed equals unknown 404; disabled user returns its status; **no personal data in any response**; no write verbs; a second start leaves the same rows                                               |
| Regression             | The existing suite and `pytest -m "not db and not integration"` stay green                                                                                                                                                                              |

### 3.6 Deployment (deferred) and a checklist for when it happens

Not in this PR: Terraform (a Cloud Run service, IAM-only invoker, **`SEED_MOCK_DATA=false`**), the CD workflow job, and the CI container-security build for the image. The reason is that nothing in production consumes identity yet. The service **must be private** when deployed, because until SP03 there is no caller authentication.

## 4. Acceptance Criteria

| #    | Criterion                                                                                                                                                                                |
| ---- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| AC1  | The `identity` schema, with `tenants`, `role_tiers` and `users` and its own `identity.alembic_version`, is created by migration `0001`; upgrade is idempotent and downgrade round-trips. |
| AC2  | The four role tiers exist after migration alone (with mock seeding off); the demo tenant and users come only from the seed.                                                              |
| AC3  | The database enforces the constraints in 3.2 (foreign keys with RESTRICT, uniqueness per tenant, email shape, status values, personal data matching status).                             |
| AC4  | `users.id` and `users.tenant_id` cannot be changed (a trigger rejects it); `updated_at` is maintained on change.                                                                         |
| AC5  | The only hand-written index is the unique `(tenant_id, lower(email))`; an inventory test pins the exact index set of the schema.                                                         |
| AC6  | IDs are exposed as `usr_` and `ten_` prefixed opaque strings; parsing rejects anything else.                                                                                             |
| AC7  | `GET /users/{id}`, `GET /tenants/{id}` and `GET /role-tiers` behave as in 3.3; a malformed and an unknown ID return an identical 404.                                                    |
| AC8  | **No response ever contains an email or a display name**, proven by a test over every endpoint and every seeded user.                                                                    |
| AC9  | There is no write verb and no list endpoint (405 and 404 respectively).                                                                                                                  |
| AC10 | The tier ladder check (`at_least`) is correct for every pair of tiers and rejects unknown tiers.                                                                                         |
| AC11 | Domain functions create, retier, change the status of and erase users; erasing nulls the personal data and keeps the identity row and its IDs.                                           |
| AC12 | `/health` stays 200 without a database and `/ready` returns 503 when it is down (same behavior as the other services).                                                                   |
| AC13 | Starting two instances leaves exactly one set of tiers and demo rows.                                                                                                                    |
| AC14 | The Docker image builds and runs as a non-root user; the Compose service becomes ready on port 8002.                                                                                     |
| AC15 | The existing flight, hotel, MCP, agent and end-to-end tests pass unchanged; `LLM_PROVIDER=mock` works.                                                                                   |
| AC16 | The deployment checklist (3.6) is recorded, and the EPIC links this PRD.                                                                                                                 |

## 5. Verification Commands

Run from the repository root (PowerShell) with the virtual environment active and Docker Desktop running.

```powershell
# 1. Database and the full suite (AC1-AC13, AC15)
docker compose up -d postgres
pytest                                                                       # expect: all pass; report.html written

# 2. Fast tests only (no database)
pytest -m "not db and not integration"                                       # expect: pass

# 3. Migrations from the CLI against a scratch database (AC1, AC2)
docker compose exec postgres psql -U travel -d postgres -c "CREATE DATABASE scratch_identity"
$env:DATABASE_URL = "postgresql://travel:travel_dev_password@127.0.0.1:5432/scratch_identity"
alembic -c identity_api/alembic.ini upgrade head
alembic -c identity_api/alembic.ini current                                  # expect: 0001 (head)
docker compose exec postgres psql -U travel -d scratch_identity -c "SELECT code, rank FROM identity.role_tiers ORDER BY rank"   # expect: four tiers, no demo users yet
docker compose exec postgres psql -U travel -d scratch_identity -c "\d identity.users"                                           # expect: constraints, the unique lower(email) index, the trigger
alembic -c identity_api/alembic.ini downgrade base
alembic -c identity_api/alembic.ini upgrade head
Remove-Item Env:DATABASE_URL
docker compose exec postgres psql -U travel -d postgres -c "DROP DATABASE scratch_identity"

# 4. Run the service and call it (AC6-AC9)
$env:DATABASE_URL = "postgresql://travel:travel_dev_password@127.0.0.1:5432/travel_agent"
$api = Start-Process python -ArgumentList "-m","uvicorn","identity_api.app:app","--port","8002" -PassThru -WindowStyle Hidden
Start-Sleep -Seconds 8
Invoke-RestMethod http://127.0.0.1:8002/role-tiers                           # expect: employee, manager, director, executive in rank order
Invoke-RestMethod http://127.0.0.1:8002/users/usr_a0000000000040008000000000000002   # expect: id, tenant_id, role_tier, role_tier_rank, status; no email or name
try { Invoke-RestMethod http://127.0.0.1:8002/users/not-an-id } catch { $_.Exception.Response.StatusCode.value__ }                 # expect: 404
try { Invoke-RestMethod http://127.0.0.1:8002/users/usr_ffffffffffffffffffffffffffffffff } catch { $_.Exception.Response.StatusCode.value__ }   # expect: 404 (same as above)
try { Invoke-RestMethod -Method Post http://127.0.0.1:8002/users } catch { $_.Exception.Response.StatusCode.value__ }             # expect: 404 or 405 (no write endpoints)
Stop-Process -Id $api.Id
Remove-Item Env:DATABASE_URL

# 5. Compose and image (AC14)
docker compose up -d --build identity_api
Invoke-RestMethod http://127.0.0.1:8002/ready                                # expect: status ready
docker compose run --rm --no-deps identity_api id                            # expect: uid=10001(appuser)
docker compose down

# 6. Existing end-to-end flow unchanged (AC15)
docker compose up --build --abort-on-container-exit --exit-code-from agent
"Exit code: $LASTEXITCODE"                                                    # expect: 0
```

## 6. Rollout & Rollback

- **Rollout:** merge the PR. Nothing is deployed (3.6), so production is unaffected; the service and schema exist in Compose, CI and tests. Run the formatters (`pre-commit run --all-files`) before pushing.
- **Rollback:** revert the PR. The `identity` schema is additive; if a deployment ever existed, `DROP SCHEMA identity CASCADE` removes it.
- **Later:** deploying identity (Terraform, CD, `SEED_MOCK_DATA=false`) is done in or before PR 3, following the checklist in 3.6.

## 7. Risks

| Risk                                                                                      | Mitigation                                                                                                                            |
| ----------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| Known demo users with elevated tiers exist in a deployed environment                      | Seed is flagged, documented and set to `false` in the deployment checklist; tiers (not users) are the only data the migration inserts |
| The unauthenticated API is exposed publicly before SP03                                   | Deployment is deferred, the service is documented as private, and the API returns no personal data and has no write or list endpoints |
| Personal data leaks through a later response model                                        | Response models are explicit and a test asserts no email or name appears in any endpoint                                              |
| Identity keys are changed by a bug                                                        | A database trigger rejects it, with a test                                                                                            |
| Tier semantics grow beyond seniority (capability flags, approver rules)                   | Explicitly deferred; the ladder is data, so extending it is additive                                                                  |
| A third service adds maintenance (Dockerfile, Compose, CI image build)                    | It reuses `common/` unchanged; the deferred CI image build and CD wiring are listed in the checklist                                  |
| The trigger and expression index differ between the SQLAlchemy metadata and the migration | The migration is hand-written and explicit; the integrity and index-inventory tests run against the migrated schema                   |
| Hand-written code was not executed when authored                                          | The verification commands are the first run; the tests cover the schema, the API and the domain functions                             |

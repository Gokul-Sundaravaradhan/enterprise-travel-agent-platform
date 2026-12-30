# TASK-0.7 — Agent Audit Trail Foundation

| Field         | Value                                                                                                                                                                             |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Epic          | SP00 — Platform, DX & Repo Standardization                                                                                                                                        |
| PR            | Single PR (feat); the Terraform changes may be a second commit in the same PR                                                                                                     |
| Branch        | `feat/sp00-t07-agent-audit-trail`                                                                                                                                                 |
| Target branch | `productionize`                                                                                                                                                                   |
| Status        | **Deployed and verified on `feat/sp00-t07-agent-audit-trail` (pending PR merge to `main` and `productionize`).** See Sign-off below                                               |
| Sequencing    | After SP02 TASK-2.2 (identity) and **before SP02 TASK-2.3** (the first state-changing actions), alongside or after TASK-0.4 and TASK-0.5                                          |
| Depends on    | SP02 TASK-2.1 (async Postgres, `common/` package), SP02 TASK-2.2 (opaque user and tenant IDs), SP00 TASK-0.4 (request IDs, redaction rules), SP01 (Terraform, Secret Manager, CD) |
| Design        | [`06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md`](../../06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md) is the decision record; this task implements it                                  |
| Related       | [`02_AI_AND_MCP_SECURITY_THREAT_MODEL.md`](../../02_AI_AND_MCP_SECURITY_THREAT_MODEL.md) (C-19, C-28 to C-33, A-01 to A-08), [`EPIC_PRD.md`](EPIC_PRD.md)                         |

---

## 1. Objective

Deliver the platform foundation of a **tamper-evident security audit trail** that answers who acted, under whose authority, what happened and when, for every consequential agent action. The task builds the storage, the typed event model, the emitter, redaction, integrity (hash chains and seals), signed external checkpoints, archival, verification and the infrastructure plan. It does **not** instrument the business flows themselves: SP02, SP03 and SP04 do that by calling the interface defined here (section 3.9), so the audit exists **before** the first booking can be made.

It stays within the standing rule: **nothing costs money**, and the design states the free-tier ceilings it respects.

## 2. Scope

### In scope

| Area                                             | Change                                                                                                                                                  |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `audit` schema and migrations                    | Events (monthly partitions), stream heads, checkpoints, segments; migrations under a shared audit module following the one-schema-per-component rule    |
| Database roles                                   | Least-privilege roles (3.3), created by Terraform in Neon and by an init script for local Docker Compose                                                |
| Typed event models and emitter (`common/audit/`) | Strict Pydantic models for every event type, redaction at emit, canonical serialization, the same-transaction write API, the degrade path with spooling |
| Integrity                                        | Chain at insert for authority and state streams; Merkle-sealed batches for high-volume streams                                                          |
| Signer job                                       | A daily, conditional job that seals, writes signed Ed25519 checkpoints and reports audit size                                                           |
| Verifier and forensics CLI                       | `audit verify`, reconciliation, and standard investigation queries                                                                                      |
| Archival                                         | Monthly export to a signed segment in Cloud Storage; partition detach only after verified archive                                                       |
| Infrastructure (Terraform, planned here)         | Roles, archive bucket with an unlocked-by-default retention policy, signer job, scheduler, secrets, IAM split, variables (3.10)                         |
| Tests                                            | Schema, redaction, append-only, same-transaction, concurrency, tamper, signature, archival, lineage and retention tests (3.11)                          |
| Docs                                             | An operations [runbook](../../runbooks/audit_trail.md): verification, key rotation, compromise procedure, archive lock warning; README section          |
| Reference integration                            | A test-only action that exercises the whole path (a throwaway resource table), proving the contract before SP02 uses it                                 |

### Out of scope

- Instrumenting bookings, cancellations, approvals, token exchange or agent runs: SP02 TASK-2.3 and TASK-2.4, SP03 TASK-3.2 and TASK-3.7, SP04 TASK-4.3 to TASK-4.6 (they use the contract in 3.9).
- Real payments (mocked or absent), a SIEM, real-time detection, an OpenTelemetry Collector, and legal compliance certification.
- Recording conversation content, raw prompts or model output.
- Paid components: Cloud KMS HSM keys, hosted audit products, chargeable alert policies.

## 3. Architectural Notes

### 3.1 Delivery in two layers

| Layer                      | Delivered here                                                                                               | Filled in by                                                                                     |
| -------------------------- | ------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------ |
| **Foundation** (this task) | Schema, models, emitter, integrity, signing, archive, verifier, roles, infrastructure, reference integration | n/a                                                                                              |
| **Domain integration**     | The fields and events that only the business flows can supply                                                | SP02 (business actions, state delta), SP03 (delegation claims), SP04 (agent identity, approvals) |

Until SP03 and SP04 exist, fields such as `delegation` and `approval` are valid but empty (explicitly `not_applicable`), so adopting the foundation early never blocks on later epics.

### 3.2 Module layout (proposed)

```text
common/audit/
  models.py        strict typed events (one model per event_type), field classes, allow-lists
  redact.py        keyed hashing (HMAC), masking, sentinel-safe serializers
  canonical.py     canonical JSON and hash definitions
  emitter.py       record(event, tx=...) and the degrade path with a local spool
  chain.py         stream heads and chain-at-insert
  seal.py          Merkle seals for batch streams
  sign.py          the daily conditional signer (Ed25519)
  verify.py        integrity verification and cross-source reconciliation
  export.py        monthly archive segments and manifests
  migrations/      the audit schema (its own Alembic environment)
  queries/         standard forensic queries and read-only views
tests/audit/       the test suite
```

### 3.3 Database roles and the append-only guarantee

| Role                | Privileges on `audit`                                                                                                 | Used by                                                        |
| ------------------- | --------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| `audit_owner`       | Owns the objects; used only for migrations and break-glass                                                            | Migrations                                                     |
| `audit_writer`      | `INSERT` on events and stream heads (heads updated through a function); no `UPDATE`, `DELETE` or `TRUNCATE` on events | The services' runtime role, in addition to its business rights |
| `audit_reader`      | `SELECT` on views only                                                                                                | Investigators, the verifier                                    |
| `audit_signer`      | Read events; insert checkpoints and segments                                                                          | The signer job only                                            |
| `audit_maintenance` | Detach and drop partitions marked archived and verified                                                               | A controlled monthly step                                      |

Row-level triggers reject `UPDATE` and `DELETE` unconditionally (no role exemption); `TRUNCATE` is blocked by role privileges (never granted to runtime or reader roles), and `audit_maintenance` handles retention via partition `DETACH`/`DROP` rather than row deletes (planned). Ownership is not held by any runtime role. **Today** both services use the Neon project owner role, which can grant itself anything; this task therefore introduces a separate runtime role for the services (a Terraform and migration change) so that append-only is **prevented** and not merely detected. The hash chain and signed checkpoints remain the independent detection layer.

- Services do not migrate on start (`RUN_MIGRATIONS_ON_START` defaults to `false`) and serve traffic as `travel_app_rt`. The `db-migrate` Cloud Run job (`python -m ops.migrate`) migrates every schema over the owner connection.

### 3.4 Typed events and redaction

- One Pydantic model per event type with `extra = forbid`; the envelope and sections follow the design document (6.1). Unknown fields, missing required sections and free text are rejected at construction.
- Each field is declared with a class (identifier, business fact, hashed, omitted) and an allow-list. Hashed fields use an HMAC with a secret pepper held in Secret Manager, readable by the writers (so they can hash) but never by investigators.
- A single approver reason code or short redacted text is the only permitted free text, length-limited and flagged.
- A database check constraint rejects rows lacking the required sections, as a second line of defense.

### 3.5 Hashing and canonical form

A canonical serialization (sorted keys, fixed number and string encoding) is the single input to every hash, so verification is reproducible across processes and versions. `record_hash = SHA-256(canonical(record without hashes) || prev_hash)`. The schema version is part of the record, so the canonical form can evolve without invalidating old rows.

- The partitioned primary key is `(occurred_at, stream, seq)`. For chained streams, global `(stream, seq)` continuity across partitions is enforced through locked `audit.stream_heads` rows (`audit.next_chain_position()`) and verified by `audit verify`.

### 3.6 The same-transaction write and its failure modes

| Class                                  | Behavior                                                                                                                                                                                                          |
| -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| State-changing and authority events    | Inserted in the caller's transaction, chained at insert (the stream head row is locked for the insert). If the audit insert fails the whole transaction fails; if the transaction rolls back no audit row remains |
| Read-only tool calls and orchestration | A minimal separate insert; on failure the record goes to a bounded local spool and is retried, a loss counter increments, and an error is logged for attention                                                    |
| The spool                              | Bounded in size and age; overflow is counted as loss and raises an error; spooled records keep their original observation time                                                                                    |

The database clock supplies `occurred_at`; the writer's clock is stored as `observed_at`, and a large difference is itself flagged.

### 3.7 Signing, sealing and the Neon guardrail

The signer is a small Cloud Run job under its own service account, triggered **once a day** by Cloud Scheduler. Each run: (1) one cheap query for the highest sequence per stream; (2) **exit immediately if nothing is newer than the last checkpoint** (no checkpoint, no further work); (3) otherwise seal new batch rows, write the checkpoint document, sign it with the Ed25519 key, store the signed checkpoint in the archive bucket and in `audit.checkpoints`, and record `audit.checkpoint.signed`; (4) report audit table size and raise an error when it exceeds the storage threshold.

**Why daily.** On Neon's free plan (100 CU-hours a month, compute suspended after 5 idle minutes), a daily wake is about 0.6 CU-hours a month, an hourly one about 15, and a 15-minute schedule would keep compute running continuously (about 180 CU-hours) and exhaust the allowance. The schedule is therefore fixed at daily and is not a casual setting: changing it requires a documented change.

**Key custody:** the Ed25519 private key is a secret readable only by the `audit-signer` and `audit-archiver` service accounts (the archiver signs export manifests; see the residual risk in the design record, 8.5). Writers cannot read it. Secret Manager has six free active versions, and the steady state uses five: the app bundle (`DATABASE_URL`, pepper, `REDIS_URL`), the owner database URL, the `audit_signer` URL, the `audit_maintenance` URL (archiver only, so the signer cannot detach or drop partitions) and the signing key. A Cloud KMS signing key is preferable if its free tier is verified to cover software Ed25519 signing keys; otherwise it is not used. The public key and key ID are committed to the repository. Rotation introduces a new key ID, keeps the old public key published, and destroys superseded secret versions so the count stays within six.

### 3.8 Archive, retention and the lock toggle

- **Hot window** in Postgres (default 30 days, a variable) and **12 months** in the archive.
- **Monthly export:** a closed month becomes a compressed JSON-lines segment plus a manifest (row count, range, hash, signature), written to the bucket; a verification pass confirms the segment matches the database; only then does `audit_maintenance` detach and drop the partition, itself an audited step.
- **Bucket:** standard class, in a region covered by Cloud Storage's always-free allowance (confirmed at implementation), uniform bucket-level access, no public access, the signer and archiver allowed to create and read but not delete or overwrite objects (no Object Versioning, which excludes a retention policy), a lifecycle rule that removes segments after the retention period.
- **`terraform destroy` safety:** a retention policy is always configured, but its **lock is a variable, `audit_archive_lock_retention`, defaulting to `false`**. Locking is irreversible and would prevent deleting the bucket (and complicate project cleanup) until retention expires, so enabling it is a deliberate production decision, documented in the variable description, the runbook and the pull request.

### 3.9 The integration contract for other tasks

What SP02, SP03 and SP04 call, and what they must supply:

| Caller                                           | Calls                                                                           | Must supply                                                                                                                                  |
| ------------------------------------------------ | ------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| SP02 business services (bookings, cancellations) | `audit.record(event, tx=<the business transaction>)` for state-changing actions | Resource IDs, the allow-listed **state delta** (before and after), the principal and actor from the request context, the correlation IDs     |
| SP03 token exchange and MCP servers              | `audit.record` for authorization decisions and server-side tool-call records    | Captured delegation claims (subject, actor chain, audience, scopes, `jti`, expiry, assurance), the `tool_call_id` shared with the agent side |
| SP04 agent and approval service                  | `audit.record` for run, plan, tool-call and approval events                     | Agent ID and role, graph node, model and digest, prompt hash, manifest hash, approval evidence bound to the payload hash                     |
| Anyone reading                                   | The `audit_reader` views and `audit verify`                                     | A role with access; every read is recorded                                                                                                   |

A request context object carries the principal, actor, delegation and correlation fields so that call sites never assemble audit fields by hand.

### 3.10 Terraform and infrastructure changes (planned, applied at implementation)

| Item                    | Detail                                                                                                                                                                                                                                                                          |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Neon roles              | Created by `scripts/db/audit_roles.sql`, on Neon through `scripts/bootstrap_neon_audit_roles.py`, not by Terraform; grants on audit objects applied by migration                                                                                                                |
| Archive bucket          | Standard class, qualifying region, uniform access, retention policy, `audit_archive_lock_retention` (default `false`), lifecycle rule, IAM split (creator versus reader)                                                                                                        |
| Signer job and schedule | A Cloud Run job under a dedicated service account, a daily Cloud Scheduler trigger                                                                                                                                                                                              |
| Secrets                 | `travel-agent-app-secrets` (app bundle), `travel-agent-database-url` (owner, migration job only), `travel-agent-audit-signer-db-url`, `travel-agent-audit-maintenance-db-url` (archiver only) and the standalone signing key; values except the owner URL are added out of band |
| Variables               | `audit_hot_days`, `audit_retention_months`, `audit_archive_region`, `audit_archive_lock_retention`, `audit_signing_enabled`                                                                                                                                                     |
| APIs                    | Cloud Scheduler and Cloud Storage (and Cloud Run jobs where needed)                                                                                                                                                                                                             |
| Checks                  | `terraform fmt`, `validate` and plan in CI; no priced resource; the count of active secret versions documented and kept within six                                                                                                                                              |

### 3.11 Test strategy

| Test                      | What it proves                                                                                                                           |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| Schema and typing         | Unknown fields, missing sections and free text are rejected; every event type round-trips                                                |
| **Redaction (sentinel)**  | A sentinel secret and a sentinel personal value never appear in any audit row, across all event types                                    |
| **Append-only**           | As `audit_writer`, `UPDATE`, `DELETE` and `TRUNCATE` fail; only `audit_maintenance` can detach partitions (tests run as non-owner roles) |
| **Same transaction**      | Roll back the business transaction: no audit row. Fail the audit insert: the business change does not commit                             |
| **Concurrency**           | Many parallel writers to one stream produce a gapless, fork-free chain                                                                   |
| **Tamper drills**         | Modifying, deleting, inserting or reordering a row makes `audit verify` fail and name the first bad sequence                             |
| Seals and Merkle roots    | Batch rows are sealed and the seal chain verifies; tampering inside a sealed batch is detected                                           |
| **Signatures**            | A checkpoint verifies with the published public key and fails with a wrong key, a modified body or a wrong key ID                        |
| **Conditional signer**    | With no new rows the signer exits without writing a checkpoint; with new rows it writes exactly one                                      |
| Archive round trip        | Export, verify, detach, then verify across the archive boundary; a corrupted segment is rejected                                         |
| Degrade path              | With the audit store unavailable, read-only events spool and are retried, loss counters are right, state-changing actions are refused    |
| Lineage                   | One scripted flow is traced from the user message hash to the resource through every link                                                |
| Access and audit-of-audit | Reading through the views records `audit.access`; a role without access is denied                                                        |
| Isolation                 | Eval and PR-tier runs write nothing to the audit store                                                                                   |

## 4. Acceptance Criteria

| #    | Criterion                                                                                                                                                                                                                                                                                            |
| ---- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| AC1  | The `audit` schema (events with monthly partitions, stream heads, checkpoints, segments) exists through migrations with their own Alembic environment.                                                                                                                                               |
| AC2  | The roles in 3.3 exist (Terraform in Neon, an init script locally); the services run on a runtime role that is **not** the owner of the audit objects.                                                                                                                                               |
| AC3  | The runtime role cannot `UPDATE`, `DELETE` or `TRUNCATE` audit events; the test runs as a non-owner role and proves it.                                                                                                                                                                              |
| AC4  | Every event type has a strict typed model rejecting unknown fields and free text; a sentinel secret and personal value never reach the audit data.                                                                                                                                                   |
| AC5  | A state-changing event commits atomically with the business change (rollback leaves no row; audit failure blocks the change); read-only events degrade to a bounded spool with a loss counter.                                                                                                       |
| AC6  | Authority and state streams are chained at insert, and parallel writers produce a gapless, fork-free chain.                                                                                                                                                                                          |
| AC7  | High-volume streams are Merkle-sealed, and the seals form a verifiable chain.                                                                                                                                                                                                                        |
| AC8  | A daily, conditional signer writes an Ed25519-signed checkpoint only when new rows exist, otherwise exits after one cheap query; the schedule is daily and documented as not to be shortened.                                                                                                        |
| AC9  | The signing key and the hashing pepper are held in Secret Manager; the signing key is readable only by the `audit-signer` and `audit-archiver` service accounts (the archiver signs export manifests), and writers cannot read it. Active versions stay within the six free ones outside a rotation. |
| AC10 | The public signing key and key ID are committed; checkpoints verify against them, and key rotation and compromise handling are documented in the runbook.                                                                                                                                            |
| AC11 | `audit verify` detects modification, deletion, insertion, reordering and a wrong or missing signature, and reports the first offending sequence.                                                                                                                                                     |
| AC12 | Monthly export writes a signed segment and manifest; partitions are detached only after a verified archive; verification spans the archive boundary.                                                                                                                                                 |
| AC13 | The archive bucket uses a qualifying free-tier region and a retention policy; `audit_archive_lock_retention` exists and defaults to `false`, and `terraform destroy` succeeds with the default.                                                                                                      |
| AC14 | The hot window (default 30 days) and the 12-month archive retention are configurable; the signer reports audit size and raises an error above the storage threshold.                                                                                                                                 |
| AC15 | Reads go through `audit_reader` views and are recorded as `audit.access`.                                                                                                                                                                                                                            |
| AC16 | The correlation chain (user message hash, run, plan, step, tool call, downstream request, transaction, resource) is stored, and a lineage test traces one flow end to end without relying on traces.                                                                                                 |
| AC17 | Eval and PR-tier runs write nothing to the audit store.                                                                                                                                                                                                                                              |
| AC18 | A reference integration (a test-only action) exercises the full path and documents the contract in 3.9 for SP02, SP03 and SP04.                                                                                                                                                                      |
| AC19 | `terraform fmt`, `validate` and plan pass; no priced resource is added; free-tier assumptions are verified and recorded in the results table.                                                                                                                                                        |
| AC20 | A runbook and README section cover verification, key rotation, compromise procedure, the archive lock warning, and the standard forensic queries.                                                                                                                                                    |

### Results (recorded 29 December 2026)

`reference_action --journeys 100`, local Postgres, runtime role `travel_app_rt`:

| Step      | Canonical record bytes |
| --------- | ---------------------- |
| started   | 515                    |
| search    | 769                    |
| requested | 676                    |
| granted   | 777                    |
| booked    | 805                    |
| ended     | 513                    |
| **Total** | **4,055** per journey  |

| Item                                 | Result                                                                                       |
| ------------------------------------ | -------------------------------------------------------------------------------------------- |
| Median booking transaction           | 10.13 ms without audit, 21.86 ms with audit: **11.73 ms overhead** (local; Neon will differ) |
| 30 days at 100 journeys a day        | 4,055 x 100 x 30 = 12.2 MB, 1.2% of 1 GB                                                     |
| Peak hot window (about 63 days)      | 25.5 MB; about 38 MB (3.8%) with an assumed 1.5x for indexes                                 |
| Conservative peak (design: 24 KB)    | 151 MB, 15% of 1 GB                                                                          |
| Ceiling at a 250 MB audit budget     | about 650 journeys a day (measured size, 1.5x, 63 days)                                      |
| 12-month archive                     | 148 MB uncompressed, 3% of 5 GB                                                              |
| Neon compute for the signer          | **Not measured.** Design estimate 0.6 of 100 CU-hours a month                                |
| Neon free plan (checked 29 Dec 2026) | 1 GB storage and 100 CU-hours per project                                                    |
| Secret Manager                       | 5 secrets, 5 active versions of 6 free                                                       |
| Cloud Scheduler                      | 3 jobs per billing account; 2 used (secondary source)                                        |
| Cloud Storage                        | 5 GB-months in us-central1, us-east1, us-west1                                               |
| Cloud KMS                            | Free allowance covers Autokey keys only; not used                                            |
| Cloud Run jobs                       | Two small jobs, about 31 runs a month; free allowance not separately verified                |

The measured journey has 6 events; the design assumed about 20, so real journeys will be larger. Sizes are record bytes, not table size on disk.

### Sign-off

Repository tests (`pytest`), `terraform validate`, `terraform plan`, and `terraform apply` have been executed on `feat/sp00-t07-agent-audit-trail`, and the first deployment is live and verified in GCP (`enterprise-travel-agent-514215`, `us-central1`) and Neon (`little-poetry-15200818`):

- **Database roles and migrations:** `travel_app_rt`, `audit_signer`, and `audit_maintenance` were bootstrapped via `scripts/bootstrap_neon_audit_roles.py` without `neon_superuser` inheritance, and `db-migrate` applied the audit migrations as `audit_owner`. Live checks connected as `travel_app_rt` confirmed `permission denied` on `DELETE FROM audit.events` and `CREATE TABLE flight_api.rogue`.
- **Secrets and service cutover:** `travel-agent-app-secrets` (`DATABASE_URL`, `AUDIT_HMAC_PEPPER`, `REDIS_URL`), `travel-agent-audit-signer-db-url`, and `travel-agent-audit-maintenance-db-url` were provisioned as BOM-free UTF-8 secrets (5 active secret versions total, within GCP Secret Manager's 6-version free tier). `flight-api` and `hotel-api` cut over to `APP_SECRETS_JSON` with `DATABASE_URL` and `REDIS_URL` removed, and `/ready` returned HTTP 200 on both services.
- **Audit jobs and IAM isolation:** With `audit_signing_enabled = true` and `audit_archive_lock_retention = false`, both `audit-signer` (`no new rows`) and `audit-archiver` (`no month to archive`) ran to completion, Cloud Scheduler triggers (`audit-signer-schedule` and `audit-archiver-schedule`) are active, and `audit-signer` has no IAM access to `travel-agent-audit-maintenance-db-url`.

| Item    | State / Operational Note                                                                                                                                                                                       |
| ------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| AC2     | **Verified live:** Neon non-superuser bootstrap, `db-migrate` execution, 5-secret bundle cutover, `/ready` health checks, `travel_app_rt` write/DDL denials, and `audit-signer` / `audit-archiver` runs passed |
| AC19    | **Verified live:** `terraform validate`, `terraform plan`, and `terraform apply` completed cleanly (including removing `template[0].revision` from `ignore_changes` on Cloud Run services)                     |
| AC13    | **Standing constraint:** `terraform destroy` fails once `enterprise-travel-agent-514215-audit-archive` holds objects until the retention policy is removed and the bucket is emptied                           |
| Rollout | **Open until merge:** CD does not run migrations or update Cloud Run jobs. Do not push other changes to `productionize` until this branch is merged into `main` and `productionize`                            |

## 5. Verification Commands

The commands below were written before implementation and several are superseded (`verify`, `sign`, `export`, `queries` and `reference_action` are subcommands of `python -m common.audit`). Use the [runbook](../../runbooks/audit_trail.md).

```powershell
# 0. Setup and the audit test suite (AC3-AC7, AC11, AC15-AC18)
docker compose up -d postgres
pytest tests/audit -v                                                              # expect: all pass, including tamper, concurrency and sentinel tests

# 1. Roles and append-only (AC2, AC3): connect as the runtime role, not the owner
docker compose exec postgres psql -U travel_app_rt -d travel_agent -c "UPDATE audit.events SET outcome = 'success' WHERE false"   # expect: permission denied
docker compose exec postgres psql -U travel_app_rt -d travel_agent -c "DELETE FROM audit.events WHERE false"                      # expect: permission denied

# 2. Tamper drill (AC11): modify as the OWNER (simulating an insider), then verify
docker compose exec postgres psql -U audit_owner -d travel_agent -c "ALTER TABLE audit.events DISABLE TRIGGER USER; UPDATE audit.events SET outcome = 'denied' WHERE seq = 5; ALTER TABLE audit.events ENABLE TRIGGER USER"
python -m common.audit.verify --stream booking                                     # expect: FAIL at seq 5 with the expected and found hashes

# 3. Signing (AC8-AC10)
python -m common.audit.sign --once                                                 # expect: one signed checkpoint
python -m common.audit.sign --once                                                 # expect: "no new rows", exits, no checkpoint
python -m common.audit.verify --checkpoints --public-key security\audit-signing-public.pem    # expect: signatures valid
python -m common.audit.verify --checkpoints --public-key other-key.pem             # expect: FAIL (wrong key)

# 4. Archive round trip (AC12)
python -m common.audit.export --month 2026-11
python -m common.audit.verify --archive audit-archive\2026-11                      # expect: manifest, hash and signature verify
python -m common.audit.verify --stream booking                                     # expect: still verifies across the archive boundary after detach

# 5. Same-transaction behavior (AC5): covered by tests; also try the reference action
python -m common.audit.reference_action --fail-audit                               # expect: the business change did not commit

# 6. Lineage (AC16): trace one flow
python -m common.audit.queries lineage --message-hash <hash>                       # expect: run, plan, step, tool call, downstream request, transaction, resource

# 7. Terraform (AC13, AC19)
terraform -chdir=infra/terraform fmt -check -recursive
terraform -chdir=infra/terraform validate
terraform -chdir=infra/terraform plan                                              # expect: no priced resource; archive lock false; daily schedule only
Select-String -Path infra\terraform\variables.tf -Pattern "audit_archive_lock_retention" -Context 0,4   # expect: default = false

# 8. Free-tier checks (AC9, AC14, AC19): record in the Results table
gcloud secrets list --format "table(name)"                                         # expect: total active versions within six
#   Neon console: compute hours used this month; storage used versus 1 GB
#   Scheduler: gcloud scheduler jobs list --format "table(name,schedule)"            # expect: one daily job
```

## 6. Rollout & Rollback

- **Rollout:** follow section 2 of the runbook: secrets and images, role bootstrap, the migration job, new service images, the secret bundle cutover, then the signer.
- **Operations:** the runbook's weekly step is a read-only `audit verify`; the daily signer is automatic; archival is monthly.
- **Rollback:** disable the signer (`audit_signing_enabled = false`) and stop emitting; the audit tables can remain, since nothing else depends on them until SP02 starts relying on them. Reverting the runtime-role change requires care and is documented in the runbook. Never lock the archive retention as part of a rollback.

## 7. Risks

| Risk                                                                                         | Mitigation                                                                                                                                                              |
| -------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A full database (Neon's 1 GB) stops bookings because audit is fail-closed                    | A small hot window, size reporting with an error alert, monthly archival, and the stated scale ceiling                                                                  |
| Moving the services to a new runtime role breaks existing access                             | A staged migration with grants tested in Compose first; the role change is its own, reviewable commit                                                                   |
| Hash-chain locking slows state-changing transactions                                         | Only low-volume streams are chained at insert; the measured overhead is a recorded result; streams are split by class                                                   |
| The signer's schedule is changed to something frequent and exhausts Neon's compute allowance | Daily and conditional by design; a documented guardrail; the Results table records the monthly compute used                                                             |
| Signing-key compromise, or a writer reading the key                                          | Key readable only by the signer; key IDs and rotation; a recorded compromise procedure; KMS used if verified free                                                       |
| Secret Manager's six free versions are exceeded by rotation                                  | Superseded versions are destroyed; the version count is checked in the verification steps                                                                               |
| Locked archive retention traps the project                                                   | The lock variable defaults to `false`; the effect is documented in three places; the destroy path is tested                                                             |
| Over-collection leaks personal data into the audit                                           | Strict typed schema, allow-lists, keyed hashes, no free text except one flagged field, sentinel tests                                                                   |
| A compromised writer records false but consistent events                                     | Stated limit; dual-sided records and reconciliation; comparison with platform logs                                                                                      |
| Domain tasks bypass the contract and assemble audit fields by hand                           | The request context object and the reference integration make the right path the easy one; a lint test forbids direct inserts into the audit tables outside the emitter |
| Free-tier terms change                                                                       | Verified at implementation and recorded; no paid service is used                                                                                                        |

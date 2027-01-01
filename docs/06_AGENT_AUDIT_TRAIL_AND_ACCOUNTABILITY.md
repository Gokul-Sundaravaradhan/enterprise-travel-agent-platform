# 06 — Agent Audit Trail and Accountability

| Field               | Value                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Status              | Architecture decision record, planned ahead of the work. Implementation: **SP00 TASK-0.7** (the platform foundation), with acceptance criteria in SP02, SP03, SP04 and SP06                                                                                                                                                                                                                                                                                             |
| Decision            | Build a **separate, append-only, tamper-evident security audit trail** in an `audit` schema in Postgres, written in the **same transaction** as each state-changing action, with hash chains and **signed external checkpoints**. It shares correlation IDs with telemetry but **not** its pipeline                                                                                                                                                                     |
| Standing constraint | **Nothing may cost money.** Every storage, signing and archival choice below is checked against free-tier limits; where a limit makes a design infeasible at scale, this document says so                                                                                                                                                                                                                                                                               |
| Scope               | Bookings, cancellations, human approvals, tool calls, authorization decisions and agent run lifecycle. **Payments are out of scope:** the project has no real payment processing (any payment step is mocked) and keeps its own flight and hotel inventory                                                                                                                                                                                                              |
| Related             | [`02_AI_AND_MCP_SECURITY_THREAT_MODEL.md`](02_AI_AND_MCP_SECURITY_THREAT_MODEL.md) (C-19, new controls C-28 to C-33), [`03_AGENT_MEMORY_ARCHITECTURE.md`](03_AGENT_MEMORY_ARCHITECTURE.md), [`TASK-0.4`](subprojects/sp00_platform_and_dx/TASK-0.4_api_logging_foundation.md), [`TASK-0.5`](subprojects/sp00_platform_and_dx/TASK-0.5_api_metrics_traces_and_free_alerting.md), [`TASK-0.7`](subprojects/sp00_platform_and_dx/TASK-0.7_agent_audit_trail_foundation.md) |

---

## 1. Purpose

Observability answers "is the system healthy and fast?" A **security audit trail** answers a different set of questions, long after the fact and under dispute:

| Question                          | What it must establish                                                                                                                                                   |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Who** acted?                    | Which agent, in which role, running which model and prompt version, on which service revision                                                                            |
| **Under whose authority?**        | Which human the agent acted **on behalf of**, with what delegated scope, and, for consequential actions, which human **approved** it and exactly what they approved      |
| **What** happened?                | Which tool, with which (sanitized) arguments, on which resource, with what outcome, and what changed (before and after)                                                  |
| **When**, and how did it connect? | An authoritative time, and an unbroken chain from the user's request through the agent's reasoning step and tool call to the downstream API call and the database change |

It must also remain **trustworthy**: nobody, including someone with database access, should be able to alter, delete or invent entries without that being detectable. It is not telemetry (which tolerates loss and sampling), not real-time security monitoring, and not a legal compliance claim.

## 2. Gap Against the Current Plans

| Area                  | Planned today                                                                                   | Missing                                                                                                                                                                                    |
| --------------------- | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Who                   | Service and revision in logs; model in Langfuse traces; manifest hash                           | The model version **actually used for this action** (routing can change it); prompt hash; graph node; a distinct **agent principal**                                                       |
| Under whose authority | JWT propagation; role tiers; an approval pause; a tool policy table                             | An **on-behalf-of** structure (user as subject, agent as actor); captured token claims; **approval evidence** (approver, decision, time, the exact payload approved); separation of duties |
| What                  | C-19 ("tool, redacted arguments, result size and hash"); redaction rules; a tool error taxonomy | An **event schema**; resource IDs as first-class fields; **before and after state**; denied and blocked actions as events; sanitized argument values (today only names are logged)         |
| When and lineage      | UTC timestamps; request, trace and span IDs                                                     | Lineage that does not depend on **sampled, 30-day, mutable traces**; an authoritative clock; **tamper-evidence**; retention longer than operational logs                                   |

Four conflicts with existing decisions are resolved here: log retention is capped at 30 days (audit needs 12 months, so it lives elsewhere); logs must not hold argument values (audit holds allow-listed values and keyed hashes under a strict schema); tracing is sampled (audit is not); conversation content is deleted on a schedule (audit holds IDs and hashes, never content).

## 3. Principles

| #   | Principle                                                                                                                                   |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| A1  | **No consequential action without a record.** A state-changing action and its audit row commit together or not at all                       |
| A2  | **Separate from telemetry.** Same correlation IDs, different pipeline: lossless instead of best-effort, longer retention, stricter access   |
| A3  | **A typed schema, redacted at emit.** No free text, no raw prompts, no secrets. The schema, not a downstream filter, is the privacy control |
| A4  | **Append-only and tamper-evident**, so alteration is detectable even by a privileged insider                                                |
| A5  | **Independently verifiable.** Signed checkpoints are published outside the database, so integrity can be checked without trusting it        |
| A6  | **Dual attribution.** Every action names the human principal, the agent actor and, where relevant, the approver                             |
| A7  | **Least access.** Writers can only append; readers read through views; every read of the audit is itself recorded                           |
| A8  | **Pseudonymous by design.** Subjects are opaque IDs, so audit retention does not conflict with removing personal data                       |
| A9  | **Free to run, honest about scale.** Sized against free-tier limits, with the break point stated                                            |

## 4. Assurance Model: What It Does and Does Not Protect Against

| Threat                                                                        | Defended?                                                                                                                                                                                                                                                          |
| ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Altering or deleting audit rows after the fact (insider, database owner, bug) | **Detected** by the hash chain and signed checkpoints; **prevented** for the application role by append-only grants                                                                                                                                                |
| A user, approver or agent denying an action                                   | **Mitigated**: dual attribution, approval evidence bound to the exact payload, and signed time anchors                                                                                                                                                             |
| Swapping the action after approval                                            | **Prevented**: the approval carries the hash of the exact request, and execution refuses a mismatch                                                                                                                                                                |
| Backdating or reordering                                                      | **Detected**: database clock, sequence numbers and signed checkpoints (optionally an external timestamp)                                                                                                                                                           |
| Gaps: an action that left no record                                           | **Prevented** for state changes (same transaction); **measured** for read-only calls (spooling and reconciliation)                                                                                                                                                 |
| **A compromised writer inserting false but consistent entries**               | **Not prevented.** An audit trail proves integrity of what was recorded, not truthfulness of the recorder. Mitigated by recording both sides of each call (agent and server) and reconciling them, and by comparing with platform logs the application cannot edit |
| Compromise of the signing key                                                 | Limited: key custody separated from the writers, key IDs, rotation, and a recorded compromise procedure; history already published cannot be re-signed                                                                                                             |

## 5. Identity and Authority: the On-Behalf-Of Model

### 5.1 Principals

| Principal             | Identity                                                                   | Where it comes from                                                          |
| --------------------- | -------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| **Requester** (human) | Opaque `user_id`, `tenant_id`, role tier                                   | The authenticated user (SP02 TASK-2.2, SP03 TASK-3.2)                        |
| **Agent** (actor)     | A stable agent principal such as `agent:booking`, with role and graph node | A distinct identity issued to each agent role; never the user's own identity |
| **Approver** (human)  | Opaque `user_id` and role                                                  | The authenticated manager completing a HITL approval                         |
| **Services**          | Service name and revision                                                  | The Cloud Run runtime (`K_SERVICE`, `K_REVISION`), recorded at each hop      |

### 5.2 Delegation

The user's authenticated token is **exchanged** for a short-lived, audience-bound **agent token**, following the OAuth 2.0 token-exchange pattern (RFC 8693). The agent token keeps the user as the subject, names the agent in the **actor (`act`) claim** (nested if several agents are chained, for example supervisor then sub-agent), narrows the scope to what that sub-agent may do, is bound to one MCP server as its audience, and carries a token identifier (`jti`) and an expiry. A server never forwards a received token (no token passthrough; threat-model rule C-09).

**Captured for every authorized action (never the token itself):** issuer, audience, `jti`, subject and actor chain, granted scopes, issue and expiry times, and the authentication assurance of the original login (for example, whether multi-factor was used). This is what makes "under whose authority" a recorded fact instead of an inference.

### 5.3 Human approval evidence

For state-changing or out-of-policy actions the policy table (SP04 TASK-4.6) requires approval. An approval is a first-class audit object:

| Rule                           | Meaning                                                                                                                                                                                                        |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Bound to the exact payload** | The approver sees a summary generated from verified data, and the approval stores the **hash of the canonical request** (tool, arguments, resource, user, run). Execution recomputes it and refuses a mismatch |
| **Single use and expiring**    | An approval authorizes one execution within a time window, then lapses                                                                                                                                         |
| **Separation of duties**       | The approver may not be the requester, and must hold the required role; violations are denied and recorded                                                                                                     |
| **Complete decision record**   | Requested, granted, denied and expired are all events, with approver, role, time, the policy rule that required it, and a short redacted reason code                                                           |
| **Strong authentication**      | The approver's authentication assurance is captured; high-stakes approvals can require a fresh authentication                                                                                                  |

## 6. The Audit Event Model

### 6.1 Envelope and sections

Every event has the same envelope and four sections. Fields not applicable to an event type are absent, never free-form.

| Section           | Fields                                                                                                                                                                                                                                                                |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Envelope**      | `event_id` (time-ordered unique ID), `schema_version`, `event_type`, `outcome` (`success`, `denied`, `failed`, `pending`), `occurred_at` (from the **database clock** at insert) plus `observed_at` (the writer's clock), `stream`, `seq`, `prev_hash`, `record_hash` |
| **WHO** (`actor`) | Agent ID and role, graph node, model (provider, identifier, digest or version, and the router decision that chose it), prompt version (the static-prefix hash), tool-manifest hash, runtime service and revision                                                      |
| **AUTHORITY**     | `principal` (user, tenant, role tier, session), `delegation` (the captured claims in 5.2), `authorization` (decision, policy rule, tool class), `approval` (the evidence in 5.3)                                                                                      |
| **WHAT**          | `action` (server, tool, operation, **arguments**: allow-listed fields in clear plus a keyed hash of the full canonical arguments, **resource** type and IDs), `result` (status, error code from the SP03 taxonomy, result size and hash), `state_delta` (6.4)         |
| **LINEAGE**       | `correlation` (6.5)                                                                                                                                                                                                                                                   |

### 6.2 Event types

| Group            | Events                                                                                                                                                                                                                                                    |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Agent run        | `agent.run.started`, `agent.run.ended`, `agent.plan.validated`, `agent.plan.rejected`                                                                                                                                                                     |
| Tool use         | `tool_call` (decision and outcome in one record; state-changing calls also write `tool_call.requested` first)                                                                                                                                             |
| Authorization    | `authz.denied`, `guardrail.blocked` (injection screen, scope violation, kill switch, budget stop)                                                                                                                                                         |
| Human approval   | `hitl.requested`, `hitl.granted`, `hitl.denied`, `hitl.expired`                                                                                                                                                                                           |
| Business actions | `booking.created`, `booking.modified`, `booking.cancelled` (written by the service **inside the business transaction**, with the state delta), `booking.replayed` (an idempotent retry: unchanged before and after state, pointing at the original event) |
| Memory           | `memory.written`, `memory.deleted` (keys and versions only; values stay in `memory.events` and the memory store)                                                                                                                                          |
| Configuration    | `config.kill_switch.changed`, `config.tool_policy.changed`                                                                                                                                                                                                |
| Audit itself     | `audit.checkpoint.signed`, `audit.verified`, `audit.exported`, `audit.access` (who read the audit and what they asked)                                                                                                                                    |

### 6.3 An example (sanitized, abbreviated)

```json
{
  "event_id": "0194f3a2-…",
  "schema_version": 1,
  "event_type": "tool_call",
  "outcome": "success",
  "occurred_at": "2026-11-18T09:14:07.412Z",
  "stream": "booking",
  "seq": 18422,
  "prev_hash": "sha256:ab12…",
  "record_hash": "sha256:c9f0…",
  "actor": {
    "agent_id": "agent:booking",
    "graph_node": "book_flight",
    "model": {
      "provider": "ollama",
      "model_id": "llama3.2",
      "digest": "sha256:5e1d…"
    },
    "prompt_version": "t0:91ac…",
    "tool_manifest_hash": "tm:77de…",
    "runtime": { "service": "agent", "revision": "agent-00042-abc1234-17-1" }
  },
  "principal": {
    "user_id": "usr_9d3…",
    "tenant_id": "ten_7f3…",
    "role_tier": "employee"
  },
  "delegation": {
    "jti": "…",
    "issuer": "…",
    "audience": "mcp:flight",
    "scopes": ["flight.book"],
    "act": ["agent:booking"],
    "auth_assurance": "mfa",
    "expires_at": "2026-11-18T09:19:07Z"
  },
  "authorization": {
    "decision": "require_approval",
    "policy_rule": "pol-017",
    "tool_class": "state_changing"
  },
  "approval": {
    "approval_id": "apr_…",
    "status": "granted",
    "approver": { "user_id": "usr_3b1…", "role": "manager" },
    "decided_at": "2026-11-18T09:13:51Z",
    "payload_hash": "sha256:41ee…"
  },
  "action": {
    "server": "flight",
    "tool": "book_flight",
    "operation": "create",
    "arguments": { "safe": { "flight_id": 1, "seats": 1 }, "hmac": "…" },
    "resource": { "type": "booking", "id": "bk_…" }
  },
  "result": {
    "status": "ok",
    "error_code": null,
    "result_hash": "sha256:7a90…"
  },
  "state_delta": {
    "resource": "flight.flights:1",
    "changed": ["seats_available"],
    "before": { "seats_available": 12 },
    "after": { "seats_available": 11 }
  },
  "correlation": {
    "request_id": "…",
    "trace_id": "…",
    "run_id": "…",
    "thread_id": "…",
    "turn": 3,
    "step_id": "book_flight",
    "plan_hash": "…",
    "tool_call_id": "…",
    "user_prompt_ref": { "message_id": "…", "content_hash": "sha256:…" },
    "downstream_request_id": "…",
    "db_txid": 8812345
  }
}
```

### 6.4 State delta (before and after)

For each state-changing action the business service records, **in the same transaction**, the allow-listed fields that changed:

| Resource                | Allow-listed fields in the delta                                                     |
| ----------------------- | ------------------------------------------------------------------------------------ |
| Booking                 | Status, flight or offer reference, quantity, price                                   |
| Flight and hotel offers | Inventory counts (`seats_available`, `rooms_available`) with before and after values |
| Approval                | Status transitions                                                                   |
| Memory                  | Key and version only (the audit never stores memory values)                          |

Each delta also stores a hash of the full before and after row, so a delta can be re-verified against the business data. Secrets and personal data are never in an allow-list.

### 6.5 Lineage: the correlation chain

| Link                         | Identifier carried                                                                               |
| ---------------------------- | ------------------------------------------------------------------------------------------------ |
| The user's request           | `message_id` and a **hash** of the content (never the content)                                   |
| The reasoning step           | `run_id`, `thread_id`, `turn`, `plan_hash`, `step_id`                                            |
| The tool invocation          | `tool_call_id`, shared by the agent-side and the server-side record                              |
| The downstream API call      | `downstream_request_id` (the API's request ID)                                                   |
| The database change          | `db_txid` and the resource ID                                                                    |
| Cross-reference to telemetry | `trace_id` and `span_id` as **pointers only**: lineage never depends on a sampled trace existing |

Each link is a stored field, so the chain survives when traces are sampled away or expire after 30 days.

## 7. Redaction and Data Classification at Emit

| Class             | Treatment                                                                                                                                     | Examples                                                                                                                 |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| **Identifier**    | Stored in clear                                                                                                                               | `user_id`, `tenant_id`, booking and approval IDs, tool names                                                             |
| **Business fact** | Stored in clear if on the allow-list for that field                                                                                           | Airport codes, dates, quantities, inventory counts                                                                       |
| **Hashed**        | A **keyed hash** (HMAC with a secret pepper) of the canonical value, so low-entropy values cannot be recovered by guessing                    | Full argument sets, user prompt content, results                                                                         |
| **Omitted**       | Never stored                                                                                                                                  | Tokens, API keys, passwords, payment or identity numbers, raw prompts and model output, memory values, conversation text |
| **Free text**     | Disallowed, with one exception: an approver's short reason, limited to a small length, redacted by the SP03 redactor and flagged as free text | Approval justification                                                                                                   |

Mechanics: events are built from **strict typed models that reject unknown fields**, the allow-lists live in code and are reviewed like code, a database constraint rejects rows missing required sections, and a CI test runs actions with a sentinel secret and a sentinel personal value and fails if either appears anywhere in the audit data. Users are referred to only by opaque ID, so the mapping to a person can be removed (pseudonymization) without touching the audit, and conversation content is never present to be deleted.

## 8. Storage Architecture

### 8.1 Where it lives

An `audit` schema in the existing Postgres database (the SP02 one-schema-per-component rule), separate from the business schemas. Core tables:

| Table                | Purpose                                                                              |
| -------------------- | ------------------------------------------------------------------------------------ |
| `audit.events`       | The events, partitioned by month; insert-only                                        |
| `audit.stream_heads` | The latest sequence number and hash per stream, used to chain the next insert        |
| `audit.checkpoints`  | Signed checkpoints (8.4)                                                             |
| `audit.segments`     | Archive manifest: which month was exported, its hash, signature and archive location |

`audit.events` is range-partitioned by month on `occurred_at`, with primary key `(occurred_at, stream, seq)` and a default partition. Chained writers take `seq` from the locked stream head; batch rows get it from `audit.batch_seq` in the insert trigger.

### 8.2 Same-transaction write (the outbox idea)

State-changing actions insert their audit row **in the same transaction** as the business change. If the business change rolls back, so does the audit row; if the audit insert fails, the business change fails. "No action without a record" is therefore enforced by the database, not by discipline.

| Event class                                       | Write mode                                                                          | If the audit cannot be written                                                 |
| ------------------------------------------------- | ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| **State-changing and authority events**           | Same transaction, chained at insert                                                 | **Fail closed**: the action does not happen                                    |
| **Read-only tool calls and orchestration events** | A separate insert with a minimal record (identifiers and hashes); sealed in batches | **Degrade**: spool locally, retry, count the loss, emit an error for attention |

### 8.3 Integrity: two modes, chosen by volume

| Mode                | How                                                                                                                                            | Used for                                                                            | Trade-off                                                                                                                                              |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Chain at insert** | Each row stores `prev_hash` and `record_hash = SHA-256(canonical record + prev_hash)`; the stream head row is locked briefly during the insert | Bookings, cancellations, approvals, authority and configuration events (low volume) | Strongest: every row is chained immediately. Concurrent writers to one stream serialize, which these actions already do through row locks              |
| **Batch seal**      | Rows are inserted without a chain link; the daily signer computes a Merkle root over the new rows and chains the **seal** to the previous seal | High-volume read-only tool-call and orchestration events                            | No write contention; a tamper-evidence window equal to the sealing interval (up to one day), during which only the append-only grants protect the rows |

Streams are split by event class (and tenant where useful) so the locking in the first mode stays narrow. The hash uses a canonical serialization (sorted keys, fixed encoding) so verification is reproducible.

### 8.4 Roles and the append-only guarantee

| Role                | Privileges on `audit`                                                  | Used by                                                    |
| ------------------- | ---------------------------------------------------------------------- | ---------------------------------------------------------- |
| `audit_owner`       | Owns the objects; no application uses it                               | Migrations and break-glass only                            |
| `audit_writer`      | `INSERT` on events; no `UPDATE`, `DELETE` or `TRUNCATE`                | The services' runtime role (alongside its business rights) |
| `audit_reader`      | `SELECT` through views; every use is itself recorded as `audit.access` | Investigators and the verifier                             |
| `audit_signer`      | Read events; insert checkpoints and segments                           | The signer job only                                        |
| `audit_maintenance` | Detach and drop **archived and verified** partitions                   | A controlled monthly job; each use is audited              |

A trigger additionally rejects `UPDATE` and `DELETE` for every role, including the owner; `TRUNCATE` is blocked by privileges only. Retention runs through `SECURITY DEFINER` functions owned by `audit_owner`: `audit.mark_segment_verified` (executed by `audit_signer`) and `audit.detach_partition` (executed by `audit_maintenance`), which detaches and drops only a closed, verified month whose row count matches its segment. The group roles and the `audit_signer` and `travel_app_rt` logins are created by `scripts/db/audit_roles.sql`, not by Terraform. On Neon, `scripts/bootstrap_neon_audit_roles.py` runs that script and also gives `audit_maintenance` a login. All are created with SQL, so none joins `neon_superuser`. The services connect as `travel_app_rt` and never migrate; only the `db-migrate` job holds the owner connection. Until that cutover is applied (see the runbook), the deployed services still use the owner role, and tampering is detectable but not prevented.

### 8.5 Signing and checkpoints

| Aspect                  | Decision                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ----------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Algorithm               | **Ed25519** signatures over a checkpoint document                                                                                                                                                                                                                                                                                                                                                                                               |
| Checkpoint content      | Stream, sequence range, row count, the head hash (or Merkle root), the previous checkpoint's hash, a key ID, and the signing time                                                                                                                                                                                                                                                                                                               |
| **Cadence (guardrail)** | **Once a day, and only if rows were written since the last checkpoint.** The check is one cheap query of the latest sequence                                                                                                                                                                                                                                                                                                                    |
| Why not more often      | Neon's free plan includes **100 CU-hours a month** and suspends compute after **5 minutes** of inactivity (not configurable). At the smallest compute size a **daily** job wakes it for about 5 minutes: roughly **0.6 CU-hours a month**. An **hourly** job costs about **15**. A **15-minute** job would keep compute running continuously, about **180 CU-hours** a month, exceeding the allowance and suspending the database               |
| Publication             | Each signed checkpoint is written to the archive bucket and kept as a workflow or job artifact; the **public key and its key ID are committed to the repository**, so anyone can verify. **Optional extras:** a weekly commit of the head hashes to the repository (Git hosting as an independent witness) and an RFC 3161 trusted timestamp from a free timestamp authority, to prove the time independently of the clock of any system we run |
| Verification            | The `audit verify` command recomputes chains and seals, checks every signature against the published public keys, and reconciles the database with the archive                                                                                                                                                                                                                                                                                  |

**Signing key custody at $0.**

| Option                                                                 | Cost and fit                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **A. Ed25519 key in Secret Manager** (default)                         | Free within Secret Manager's allowance of **6 active secret versions** per billing account. The project's steady state is 5: the app runtime bundle, the owner database URL, the `audit_signer` URL, the `audit_maintenance` URL and the signing key, which stays on its own so that rotating it never touches database credentials, leaving 1 free for that rotation. **Only the `audit-signer` and `audit-archiver` service accounts may read it**; the services that write audit rows cannot, so a compromised writer cannot forge signatures |
| B. Cloud KMS signing key                                               | Preferable if free, because the private key never leaves KMS. Google's free-tier page lists a Cloud KMS allowance, but **whether it covers software asymmetric signing keys and Ed25519 must be verified before relying on it**; otherwise not used                                                                                                                                                                                                                                                                                              |
| C. Key in a GitHub environment secret, signing in a scheduled workflow | Free in minutes for a public repository, but puts database credentials in GitHub and spends Actions minutes on private repositories; an alternative, not the default                                                                                                                                                                                                                                                                                                                                                                             |

The signer is a **separate identity** from the writers (a small Cloud Run job triggered daily by Cloud Scheduler, within their free allowances, to be verified at implementation). It never uses a paid HSM.

**Audit job boundaries.** The two database URLs are separate secrets. `audit-signer` reads the signing key and the `audit_signer` URL only: it has no `audit_maintenance` credential, so it cannot detach or drop partitions. `audit-archiver` reads all three.

**Residual risk: a compromised archiver.** `audit-archiver` reads `AUDIT_SIGNING_KEY` because it signs each export's `manifest.json`. It also holds the `audit_signer` database connection (read events; insert checkpoints and segments; mark segments verified), an `audit_maintenance` connection (detach verified partitions) and create and read access to the bucket. A compromised archiver could therefore mint valid checkpoints and manifests, and could remove a closed month by recording a false segment. A compromised signer could mint checkpoints and record or mark segments, but could not detach or drop anything itself (a false segment it recorded could still mislead the archiver). What limits it: a service account separate from the writers, no `UPDATE` or `DELETE` on events, and create-only bucket access under a retention policy, so checkpoints already published cannot be replaced and contradicting history is detectable. The retention policy is not write-once unless locked. A separate manifest-signing key would close the checkpoint-minting gap; it is not implemented.

### 8.6 Retention, archival and the free-tier ceiling

| Tier                  | Retention              | Where                                                                        | Notes                                                                              |
| --------------------- | ---------------------- | ---------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Operational telemetry | 30 days                | Cloud Logging, Langfuse                                                      | Unchanged from TASK-0.4 and TASK-0.5                                               |
| **Audit, hot window** | 30 days (configurable) | Postgres `audit` schema, monthly partitions                                  | Sized against Neon's storage (below)                                               |
| **Audit, archive**    | **12 months**          | Cloud Storage, monthly compressed JSON-lines segments with a signed manifest | Free-tier sizing below; lifecycle rule removes segments after the retention period |

**Why the hot window is small.** Neon's free plan has **1 GB of storage per project, shared with all business data**, and once exceeded, writes that grow storage **fail**. With a fail-closed audit, a full audit table would stop bookings. The hot window is therefore budgeted as a small fraction of the storage (target no more than about a quarter), and the signer job reports audit size and **raises an error for attention** when it passes a threshold.

**Sizing estimate (to be measured).** A booking journey in the tokenomics model is about 20 audit events (about 12 read-only tool calls at roughly 600 bytes, two to three state-changing events at roughly 2.5 KB with deltas, plus run, plan and approval events), about **16 KB** raw and about **24 KB** with indexes.

| Journeys per day                  | Hot window, 30 days (in Postgres) | Archive, 12 months (compressed, roughly 8 to 10 times) | Fits the free tiers?                                                                           |
| --------------------------------- | --------------------------------- | ------------------------------------------------------ | ---------------------------------------------------------------------------------------------- |
| 100 (portfolio)                   | about 72 MB (7% of 1 GB)          | about 70 MB of the 5 GB bucket allowance               | **Yes**, comfortably                                                                           |
| 1,000                             | about 720 MB                      | about 700 MB                                           | Archive yes; the **hot window must shrink to about a week**                                    |
| 10,000 (the tokenomics reference) | about 7 GB                        | about 7 GB                                             | **No.** A paid database and bucket would be required; this is a stated limit, not a hidden one |

Archival is a controlled, audited maintenance step: export a closed month, verify its hash and signature, then detach the partition. Records are never edited on the way out, and verification continues across segments through the signed checkpoints.

### 8.7 The write-once archive bucket and the `terraform destroy` trap

The archive bucket (standard class, in a region covered by Cloud Storage's always-free allowance of 5 GB, to be confirmed) uses a **retention policy**. A policy that is **locked** can never be removed or shortened, objects cannot be deleted until their retention expires, and as a result the **bucket cannot be deleted** (and project cleanup can be affected) until then. That is exactly the property an audit archive wants in production, and exactly what would trap a portfolio project that wants `terraform destroy` to work.

Therefore the lock is a **Terraform variable that defaults to `false`**:

| Setting                                                                  | Behavior                                                                                                                                                                                                                                                    |
| ------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `audit_archive_lock_retention = false` (default; dev and portfolio)      | A retention policy is set but **not locked**: it demonstrates and enforces retention operationally, yet an administrator can remove it, so destroy still works. The guarantee is weaker, and the hash chain and signed checkpoints are what prove integrity |
| `audit_archive_lock_retention = true` (a deliberate production decision) | The policy is locked irreversibly. The variable's description, the runbook and the pull request must state that this is one-way before it is ever set                                                                                                       |

Uniform bucket-level access, no public access, and an IAM split are used regardless: the signer and archiver may create and read objects but not delete or overwrite them (uploads use `if_generation_match=0`). Cloud Storage does not allow a retention policy together with Object Versioning, so versioning is off.

## 9. Access, Privacy and Erasure

Operating steps are in the [audit trail runbook](runbooks/audit_trail.md).

- Only `audit_reader` (through views) reads audit data, and **every read is itself an audit event** (`audit.access`).
- Subjects are opaque IDs; removing the identity mapping pseudonymizes the trail without altering it. This follows common privacy principles; it is a design aim, not a compliance claim.
- Memory forgetting (document 03) is consistent with this: audit rows never contain memory values or conversation content, only keys, versions, IDs and hashes.
- Exports for an investigation are produced from verified data and are themselves recorded.

## 10. Verification and Forensics

| Capability                  | How                                                                                                                                                                                                                                  |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Integrity check             | `audit verify` recomputes chains and seals, validates signatures, and checks the archive against the database; a failure raises an error (the free Error Reporting alert path)                                                       |
| Cross-source reconciliation | Agent-side and server-side records of the same `tool_call_id` must agree; a missing or mismatched side is reported; counts are compared with platform request logs                                                                   |
| Standard investigations     | "Everything user X's agents did on date D"; "who approved booking B, and what exactly"; "trace this booking back to the user's request"; "was this action within the delegated scope"; "what changed in this inventory row and when" |
| Time proof                  | Database clock, sequence order and signed checkpoints (and, where enabled, an external trusted timestamp)                                                                                                                            |

## 11. Interactions

| Area                          | Interaction                                                                                                                                                           |
| ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Telemetry (SP00, SP06)**    | Shared correlation IDs; no OpenTelemetry Collector for now; separate retention and access. If a Collector is introduced later, audit records can be routed separately |
| **Eval runs (TASK-6.8, 6.9)** | Eval runs use a synthetic principal and write to the eval ledger, **not** the audit store; an `environment` field keeps eval traffic out of the audit trail           |
| **Memory**                    | `memory.events` stays the memory store's own history; the audit records only that a memory change happened                                                            |
| **Threat model**              | New controls C-28 to C-33 and scenarios A-01 to A-08 (in the threat model)                                                                                            |
| **Idempotency (TASK-2.4)**    | A replayed request returns the original result and records a replay event; the idempotency key appears only as a hash                                                 |

## 12. Where It Lands in the Plan

| Item                                                                                                    | Task                                                |
| ------------------------------------------------------------------------------------------------------- | --------------------------------------------------- |
| Schema, typed event models, emitter, redaction, chain and seal, roles, signer, verifier, archive, tests | **SP00 TASK-0.7 (new)**                             |
| State delta in the business transaction, audit events for bookings and cancellations                    | SP02 TASK-2.3 and TASK-2.4                          |
| Stable opaque user and tenant identifiers as the subject                                                | SP02 TASK-2.2                                       |
| Token exchange with the actor claim, claim capture, MCP-server-side records, tool-call events           | SP03 TASK-3.2 and TASK-3.7                          |
| Agent principal, run and plan events, approval evidence, separation of duties                           | SP04 TASK-4.3, TASK-4.5 and TASK-4.6                |
| Correlation with traces; eval-run separation                                                            | SP06 TASK-6.4 and TASK-6.9                          |
| Controls and scenarios                                                                                  | Threat model C-28 to C-33, A-01 to A-08             |
| Least-privilege database roles, archive bucket, signer job, scheduler, secrets (infrastructure)         | Terraform changes made when TASK-0.7 is implemented |

## 13. Cost and Free-Tier Register

| Item                   | Free basis                                                                                               | Watch                                                                                     |
| ---------------------- | -------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| Audit store            | Postgres on the Neon Free plan (1 GB per project, 100 CU-hours)                                          | Storage shared with business data; fail-closed makes a full database a stop; monitor size |
| Signing job            | Daily, conditional; about 0.6 CU-hours a month of Neon compute                                           | Never schedule frequently; verify Cloud Run job and Cloud Scheduler free allowances       |
| Signing key and pepper | Secret Manager, 5 active versions of 6 (app bundle, owner URL, signer URL, maintenance URL, signing key) | Rotation adds one temporarily; destroy superseded versions                                |
| Archive                | Cloud Storage always-free allowance (5 GB in qualifying US regions)                                      | Region choice; operations allowance is ample; archive lock default off                    |
| Alerts                 | Error Reporting path from TASK-0.5                                                                       | Chargeable alert policies stay off                                                        |
| **Not used**           | Paid KMS or HSM, a hosted audit or SIEM service, a Collector                                             |                                                                                           |

## 14. Risks, Limits and Non-Goals

| Item                                                                                     | Handling                                                                                                                          |
| ---------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| Neon's 1 GB limit makes fail-closed audit a business stop if storage fills               | Small hot window, size reporting with an error alert, monthly archive and partition detach, stated scale ceiling                  |
| The shared database role cannot enforce append-only                                      | Services run as `travel_app_rt` after the cutover in the runbook; detection through chain and signatures is the interim guarantee |
| Hash chain at insert serializes writers within a stream                                  | Streams split by class; only low-volume authority and state events are chained at insert                                          |
| Batch-sealed rows have a tamper window of up to a day                                    | Append-only grants during the window; acceptable for read-only, minimal records                                                   |
| Signing-key compromise                                                                   | Custody separated from writers, key IDs, rotation, recorded compromise procedure; published history cannot be re-signed           |
| A compromised writer can record false events                                             | Dual-sided records and reconciliation, platform-log comparison; stated openly as a limit                                          |
| Free-tier terms change (Secret Manager versions, Scheduler, KMS, bucket allowance, Neon) | Verified at implementation; the design avoids paid services and records the break points                                          |
| Locked retention would block `terraform destroy`                                         | Lock is a variable defaulting to `false`; the one-way effect is documented where it is set                                        |
| Audit volume or detail causes privacy leakage                                            | Typed schema, allow-lists, keyed hashes, sentinel tests                                                                           |
| **Non-goals**                                                                            | Real payments, real-time threat detection, a SIEM, legal compliance certification, recording conversation content                 |

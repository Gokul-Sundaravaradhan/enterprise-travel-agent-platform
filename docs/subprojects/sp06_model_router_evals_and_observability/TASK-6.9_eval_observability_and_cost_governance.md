# TASK-6.9 — Eval Observability and Cost Governance

| Field         | Value                                                                                                                                                                                                                                                                  |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Epic          | SP06 — Dynamic Model Router, Egress Validation, Observability, Evals & AI-BOM                                                                                                                                                                                          |
| PR            | Single PR (feat)                                                                                                                                                                                                                                                       |
| Branch        | `feat/sp06-t09-eval-observability-cost-governance`                                                                                                                                                                                                                     |
| Target branch | `productionize`                                                                                                                                                                                                                                                        |
| Status        | **Fully specified; implementation deferred.** Writing this document changes no code, tests, workflows or configuration                                                                                                                                                 |
| Depends on    | TASK-6.8 (repeated-trial runner), TASK-6.5 (golden set), TASK-6.4 (Langfuse and token telemetry), TASK-6.2 (compaction); SP00 TASK-0.4 (structured logging)                                                                                                            |
| Related       | [`04_PROMPT_LAYOUT_AND_PREFIX_CACHING.md`](../../04_PROMPT_LAYOUT_AND_PREFIX_CACHING.md), [`05_TOKENOMICS_AND_CAPACITY_FORECAST.md`](../../05_TOKENOMICS_AND_CAPACITY_FORECAST.md), [`TASK-6.8`](TASK-6.8_eval_reliability_pass_at_k.md), [`EPIC_PRD.md`](EPIC_PRD.md) |

---

## 1. Objective

Evaluations are not free to run, even when no money changes hands: repeated trials multiply model calls, judges and simulators add more, and every run consumes tokens, wall-clock time and free-tier quota. Today the plan **estimates** that overhead but never **records** it, and the data an eval run produces lives on a machine or a CI runner that disappears when the run ends.

This task makes the cost and behavior of the eval suite itself **observable and governed**:

1. **Persist** what every eval run did (tokens, cache behavior, compaction overhead, attempts, retries, grading) **continuously**, so nothing is lost when an ephemeral environment shuts down.
2. **Separate** the cost of the **system under test** (the agent) from the cost of the **eval harness** (repeated trials, judges, simulators), and tag every run with enough metadata to compare runs.
3. **Govern** it with tiers, caps and hard budgets that make an accidental expensive run impossible, and a hard rule that pull requests make **zero LLM calls**.
4. **Keep portfolio proof** after short-lived storage expires, with a small committed summary of the latest run.

The standing rule stays: **real money is never spent.** Cost here means tokens, seconds and quota, plus a **notional** price (the hypothetical prices of the tokenomics document) so that return-on-investment reasoning remains possible.

## 2. Scope

### In scope

| Area                                     | Change                                                                                                                     |
| ---------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| Append-only **ledger** (source of truth) | One JSON-lines file per run recording every model call, attempt, grade and the run outcome, flushed as it happens (3.4)    |
| Cost taxonomy and run metadata           | A `cost_role` on every call and a fixed set of run tags (3.2, 3.3)                                                         |
| **DuckDB query layer**                   | Dev and eval tooling only: SQL over ledger files for aggregation across runs, with no effect on the runtime services (3.5) |
| **Langfuse Cloud export**                | Full eval traces sent with `environment=eval` for exploration, plus a unit estimate and guard (3.6)                        |
| Tiered suites and triggers               | A zero-LLM PR tier and manual stochastic tiers, with a **hard cap on k** (3.7)                                             |
| Zero-LLM guarantee for PRs               | Enforced in layers so a mistake cannot spend quota (3.8)                                                                   |
| Manual GitHub workflow                   | A `workflow_dispatch` workflow for real-model stochastic runs with `suite_tier`, `k` and `experiment_tag` inputs (3.9)     |
| Budgets and circuit breakers             | Per-run caps on calls, tokens, minutes and quota, enforced at runtime (3.10)                                               |
| Persistence beyond ephemeral storage     | Artifacts for 90 days and a committed `eval_results/latest_summary` (3.11)                                                 |
| Reports                                  | A quality-and-cost report per run, written to the job summary and the artifact (3.12)                                      |
| Addenda                                  | Short updates to TASK-6.8, the SP06 epic and the tokenomics document (section 8)                                           |

### Out of scope

- Any real spending, paid tier, hosted judge or paid observability plan.
- Production request telemetry (TASK-6.4); this task covers **eval runs** and keeps them out of production dashboards.
- Fine-tuning pipelines (TASK-6.8 sets the data policy).
- A new dashboard product. Exploration uses DuckDB and the Langfuse UI.
- Long-term trend storage beyond the artifact window and the latest committed summary (an explicit decision: no data branch).

## 3. Architectural Notes

### 3.1 Principles

| #   | Principle                                                                                                                                                              |
| --- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| G1  | **Write as you go.** Every attempt is appended and flushed the moment it finishes. Durability never depends on a graceful shutdown                                     |
| G2  | **The ledger is the source of truth.** Langfuse is a viewer that can lose data (30-day retention on the free plan, unit limits); the ledger cannot                     |
| G3  | **Separate the cost of the thing from the cost of measuring it.** Every call is attributed to the system under test or to a named harness activity                     |
| G4  | **Tag everything** so any two runs can be compared and any spike traced to its cause                                                                                   |
| G5  | **Budgets are enforced, not advisory.** A run that would exceed its budget is refused before it starts, and a run that exceeds it mid-flight stops cleanly and says so |
| G6  | **PR runs cost nothing**, by construction and by test                                                                                                                  |
| G7  | **Eval telemetry never pollutes production telemetry** (separate environment, excluded from the capacity calibration)                                                  |

### 3.2 Cost taxonomy: system under test versus harness

Every model call carries one `cost_role`. The split is the heart of the task.

| Group                 | `cost_role`           | What it is                                                                                             | Counted as                                 |
| --------------------- | --------------------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------ |
| **System under test** | `sut_agent`           | The travel agent's own planning, tool-calling and answering calls                                      | What production would also spend           |
|                       | `sut_tool_pruning`    | Calls or processing that trim tool results out of history                                              | SUT overhead (production would pay it too) |
|                       | `sut_compaction`      | The summarizer calls of context compaction, **and** the cold-prefix recompute right after a compaction | SUT overhead                               |
|                       | `sut_repair`          | Repair-loop retries after a validation failure (SP04 TASK-4.4)                                         | SUT overhead                               |
| **Eval harness**      | `harness_repeat`      | Calls of attempt index 1 and above: the **extra cost of k trials**                                     | Pure measurement overhead                  |
|                       | `harness_judge`       | A model grading an answer (advisory local-model judges only; none in PR or gating runs)                | Measurement overhead                       |
|                       | `harness_simulator`   | A model playing the user in a multi-turn case (scripted users are the default and cost nothing)        | Measurement overhead                       |
|                       | `harness_retry`       | Re-sends after provider errors or rate limits that are not part of the agent's design                  | Waste                                      |
| (not model calls)     | deterministic graders | Code that checks tool calls, groundedness and invariants                                               | Negligible; timed only                     |

**Cost units recorded per call** (a local model has no price, so more than money is needed):

| Unit               | Meaning                                                                                                                       |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| Tokens             | Input, output, cached and uncached, plus prefix size per prompt tier (document 04)                                            |
| Wall-clock seconds | Total latency and time to first token; for local models the real constraint                                                   |
| Quota units        | Requests consumed against a free hosted limit (requests per day and per minute)                                               |
| Notional cost      | Tokens times the **hypothetical** prices in a versioned pricing file shared with the tokenomics document; never a real charge |

**Derived indicators** (DuckDB views over the ledger):

| Indicator                        | Definition                                                                                                                                              |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Realized multiplier**          | Attempts actually run divided by cases (the planned k, or the adaptive average); exposes how many mixed cases expanded                                  |
| **Harness overhead factor**      | Total model calls divided by the calls of a single pass (attempt index 0 only): how much more the run cost than one evaluation                          |
| **Harness share**                | Calls (and tokens) with a `harness_*` role as a share of all calls                                                                                      |
| **SUT cost per passing attempt** | `sut_*` notional cost divided by the number of passing attempts: the production-relevant efficiency figure                                              |
| **Cache hit ratio**              | Cached divided by input tokens, by agent role, by attempt index and by run (repeated trials share the static prefix, so later attempts should hit more) |
| **Compaction overhead**          | Tokens in `sut_compaction` calls plus the uncached tokens of the first call after each compaction, as a share of SUT tokens                             |
| **Retry waste**                  | Tokens and quota units in failed or retried calls                                                                                                       |
| **Budget utilization**           | Each budget dimension (3.10) as a percentage consumed                                                                                                   |
| **Estimate error**               | Pre-run estimate versus actual calls and tokens, so the estimator in TASK-6.8 improves                                                                  |

### 3.3 Run metadata (tags)

Written once in the run manifest and copied onto every ledger record and every Langfuse trace.

| Tag                                              | Values and notes                                                                           |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------ |
| `run_id`                                         | Unique, sortable                                                                           |
| **`git_commit_sha`**                             | The code under test; with a `git_dirty` flag for local runs                                |
| **`experiment_tag`**                             | A short, validated label such as `prompt-v7` or `baseline`; defaults to `adhoc`            |
| **`trigger_source`**                             | `pr`, `nightly` (reserved, no scheduled real-model run exists), `manual_dispatch`, `local` |
| `environment`                                    | Always `eval`                                                                              |
| `suite_tier`, `profile`, `track`                 | `pr` / `smoke` / `standard` / `deep`; adaptive or fixed; deterministic or stochastic       |
| `n`, `k`, `seed`                                 | Sampling parameters                                                                        |
| `model_profile`, model, model digest             | The named profile and what it resolved to                                                  |
| `prompt_version` (T0 hash), `tool_manifest_hash` | Same fields as TASK-6.8 provenance                                                         |
| `workflow_run_id` and URL, runner type           | For GitHub runs: where it ran and with what hardware class                                 |
| `budget` and `budget_status`                     | The caps applied, and the final status                                                     |

### 3.4 The ledger (source of truth)

**Files per run** under `eval-results/<run_id>/`:

| File            | Content                                                                                                                                     |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `manifest.json` | The tags in 3.3, the budgets, the pre-run estimate, the environment                                                                         |
| `ledger.jsonl`  | Append-only records: `run_start`, `attempt_start`, `llm_call`, `tool_call`, `grade`, `attempt_end`, `run_end`; each with a `schema_version` |
| `summary.json`  | Written at the end (or reconstructed from the ledger if the run died): quality metrics from TASK-6.8 plus the cost indicators in 3.2        |
| `report.md`     | The human-readable report (3.12)                                                                                                            |

**Key `llm_call` fields:** run, case and attempt identifiers, timestamp, `cost_role`, provider, model and digest, input, output, cached and uncached tokens, prefix tokens per tier, time to first token, latency, outcome (`ok`, `retry`, `rate_limited`, `error`), the repair or compaction flag, quota units, notional cost, and the Langfuse trace identifier. No raw prompt text is stored by default (hashes and counts only); trajectories for failed or flaky attempts may be stored because all eval inputs are synthetic.

**Durability (the ephemeral-environment guarantee):**

- Each record is appended and flushed when it is produced; an attempt's records are complete before the next attempt starts.
- A `run_end` record carries the final status: `completed`, `aborted` (signal or cancellation), `budget_exceeded`, `policy_violation` or `failed`. **A ledger with no `run_end` is classified `crashed` by the report tool**, so even a hard kill produces a readable, honestly labeled run.
- Signal handlers write `run_end` and `summary.json` quickly, but nothing depends on them finishing: on GitHub cancellation a runner gives processes only seconds, and a Windows hard stop gives none.
- The CI step that uploads the directory uses `if: always()`, so it runs after failure and after cancellation.
- Expected size is small: about 200 attempts of 16 calls is roughly 3,200 records, on the order of a few megabytes.

### 3.5 Query layer: DuckDB (dev and eval tooling only)

DuckDB reads the JSON-lines files directly, so SQL aggregation across runs needs **no server and no import step**. It is used by the report script and by developers; no runtime service or deployed image depends on it. It is installed outside the runtime dependency path (for example through the command-line tool, or a dev-only requirements file if the requirements split lands), because the single `requirements.in` is also installed in the Docker images.

A small set of **views** over `read_json_auto('eval-results/*/ledger.jsonl')` defines the indicators in 3.2, for example tokens and notional cost by `cost_role` and run, cache hit ratio by attempt index, and run-to-run comparison by `experiment_tag` and `git_commit_sha`. Cross-run queries require the ledgers to be present locally: download the artifacts first, which is a documented one-line command.

### 3.6 Langfuse Cloud export

Full eval traces go to Langfuse Cloud with `environment=eval` and the tags in 3.3, giving a convenient viewer without an extra tool. The integration stays simple: every attempt is a trace, every model call a generation, and the deterministic grades are scores.

| Aspect            | Decision                                                                                                                                                                                                                                                                                                                                                       |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Unit budget       | The free plan allows **50,000 units a month**, counting traces, observations and scores, with **30-day** data access. A rough estimate is about 33 units per attempt (one trace, about 16 generations, about 12 tool spans, a few scores), so a standard 50-case, k=4 run is about 6,600 units and **roughly seven such runs fit in a month** (to be measured) |
| Per-run guard     | Before exporting, the harness estimates the run's units. Above a configured per-run cap (default 8,000) it **automatically exports only the run summary and the flagged attempts** and records that it did so; the ledger is unaffected                                                                                                                        |
| Failure isolation | An export failure, rate limit or quota stop **never fails or slows the run**; the manifest records `langfuse_export_status`                                                                                                                                                                                                                                    |
| Separation        | Eval traces carry `environment=eval` and are excluded from production dashboards and from the tokenomics calibration                                                                                                                                                                                                                                           |
| Retention         | 30 days is short, which is why the ledger and the committed summary exist                                                                                                                                                                                                                                                                                      |
| Content           | Synthetic inputs only, so storing trajectories there is acceptable                                                                                                                                                                                                                                                                                             |

### 3.7 Tiered suites and triggers

| Tier           | Trigger                     | Provider                     | Model calls | k                                        | Where it runs                               | Gates CI? |
| -------------- | --------------------------- | ---------------------------- | ----------- | ---------------------------------------- | ------------------------------------------- | --------- |
| **`pr`**       | Every pull request and push | **Mock only**                | **Zero**    | 1, plus the k=2 determinism check        | GitHub Actions                              | **Yes**   |
| **`smoke`**    | Manual (local or dispatch)  | A real model (named profile) | Small       | 1 (10 cases)                             | Local, or GitHub with a small profile       | No        |
| **`standard`** | Manual (local or dispatch)  | A real model (named profile) | Moderate    | **2 to 4**, adaptive by default          | Local, or GitHub with a hosted free profile | No        |
| **`deep`**     | Manual (local or dispatch)  | A real model (named profile) | Highest     | **up to 8**, only on cases flagged flaky | Local, or GitHub with a hosted free profile | No        |

**Hard cap on k:** `smoke` allows 1, `standard` 2 to 4, `deep` 5 to 8. The harness refuses any other combination, and no automatic trigger can reach a stochastic tier.

### 3.8 The zero-LLM guarantee for pull requests (hard rule, enforced in layers)

| Layer | Mechanism                                                                                                                                                                   |
| ----- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1     | **Provider allow-list:** the `pr` tier accepts only the mock provider; any other provider aborts with `policy_violation` and a non-zero exit                                |
| 2     | **No credentials in PR workflows:** the PR workflow has no model API keys, no hosted endpoint variables and no local-model URL; a test fails if the workflow references one |
| 3     | **Adapter counter:** the model adapter counts real-provider client creations and calls; the `pr` run asserts both are zero and the ledger records `llm_calls_real = 0`      |
| 4     | **Workflow separation:** real-model runs exist only in the manual workflow (3.9), which is not triggered by pull requests, pushes or schedules                              |
| 5     | **A CI check on the workflows themselves:** a lint step fails if any workflow other than the manual one references the stochastic tiers or the secrets                      |

### 3.9 The manual GitHub workflow

A dedicated workflow (for example `eval-real.yml`) with `workflow_dispatch` runs the stochastic tiers on demand. It is a manual convenience for the portfolio, not a substitute for local runs.

| Input             | Type and rules                                                                                                                                                                                                                                                          |
| ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `suite_tier`      | Choice: `smoke`, `standard`, `deep`                                                                                                                                                                                                                                     |
| `k`               | Choice limited to the allowed values (`1`, `2`, `3`, `4`, `8`); the harness also validates the tier-and-k pairing from 3.7                                                                                                                                              |
| `experiment_tag`  | String validated against a safe pattern (lowercase letters, digits, dots, dashes; maximum 40 characters); default `adhoc`                                                                                                                                               |
| `model_profile`   | Choice from a reviewed list of **named profiles** in a configuration file (not a free-text model name), each carrying its own budget; this is the one input beyond the three requested, because a run needs a model and named profiles stop anyone bypassing the budget |
| `publish_summary` | Boolean, default `false`: open a pull request updating `eval_results/latest_summary` (3.11)                                                                                                                                                                             |

**What a GitHub-hosted runner can and cannot do.** Runners are CPU-only with a six-hour job limit, and private repositories have a finite free-minutes allowance. Two profiles are therefore realistic: **`hosted-free`**, a free-tier hosted model whose key is held as a secret in a protected **`eval` environment** and whose daily request limit the pre-run check respects; and **`tiny-local`**, a very small model run through Ollama on the runner, suitable for `smoke` only. Larger local-model runs (the main use) stay on a developer machine with the same harness and the same ledger.

**Workflow properties:** one run at a time (concurrency group, no cancel-in-progress); `timeout-minutes` set from the profile's wall-clock budget; read-only permissions, with write permissions only in the optional publish job; the ledger directory uploaded with `if: always()` and `retention-days: 90`; the report appended to the job summary; the `eval` environment can require approval before secrets are exposed; actionlint and the other workflow checks apply as to any workflow.

### 3.10 Budgets and circuit breakers

Every run has a budget, set by tier and profile, enforced in three places: **before** (the pre-run estimate refuses a run that cannot fit), **during** (counters checked after each call), and **after** (the report compares estimate with actual).

| Dimension          | Default `smoke`     | Default `standard`  | Default `deep`      | Notes                                                                                     |
| ------------------ | ------------------- | ------------------- | ------------------- | ----------------------------------------------------------------------------------------- |
| Model calls        | 300                 | 4,000               | 8,000               | Roughly 10 cases at 16 calls; 200 attempts at 16 calls with margin; a flaky subset at k=8 |
| Total tokens       | per profile         | per profile         | per profile         | Set from the profile's tokenizer and the document 05 model                                |
| Wall-clock minutes | 20                  | 180                 | 330                 | Below the six-hour job limit; for local runs a configurable ceiling                       |
| Quota units        | profile daily share | profile daily share | profile daily share | A run may use at most a fixed fraction of the provider's free daily requests              |
| Langfuse units     | 8,000               | 8,000               | 8,000               | Above it the export degrades to summary and flagged attempts (3.6)                        |
| Notional cost      | per profile         | per profile         | per profile         | A sanity cap that catches a runaway loop even when real cost is zero                      |

The defaults are starting points to be tuned from the first measured runs. When a counter reaches its cap, the harness **stops cleanly**, finalizes the ledger with `budget_exceeded`, still produces the report, and exits non-zero. An overall **harness overhead factor** above a configured warning level (for example more than 5 times a single pass on `standard`) is flagged in the report. A rolling view of monthly Langfuse units and provider daily quota is the developer's responsibility to check in the respective consoles; the per-run units are in the ledger.

### 3.11 Persistence beyond ephemeral storage

| Layer                                                        | What persists                                                                                                                                                                                                                                                                                                                                                   | How long                                 |
| ------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| **Workflow artifact**                                        | The full run directory: manifest, ledger, summary and report                                                                                                                                                                                                                                                                                                    | 90 days                                  |
| **Local `eval-results/`**                                    | The same directory for local runs (ignored by Git)                                                                                                                                                                                                                                                                                                              | Until deleted                            |
| **`eval_results/latest_summary.json` and `.md`** (committed) | **Only the most recent run's** compact summary: tags, quality metrics (pass@1, pass@k, pass^k, flakiness gap, class counts with intervals) and the cost headline (tokens, harness overhead factor, SUT cost per passing attempt, notional cost, cache hit ratio, budget status), with the run date, commit and a note that the linked artifact may have expired | Indefinitely, replaced by each newer run |

**How the summary is updated.** A local run with a `--publish-summary` option writes the two files for the developer to commit. The manual workflow, when `publish_summary` is true, opens a pull request with the change rather than pushing (the repository's branch protection stays intact; note that a pull request opened by the workflow's default token does not trigger other workflows, and the repository setting that lets Actions create pull requests must be enabled). The files are generated in a formatting-stable way (the same style the repository's formatters produce) so the format check stays green. The summary states plainly that it is **the latest run**, not the current state of the system.

### 3.12 Reporting

Each run's `report.md` has two parts: **quality** (the TASK-6.8 tables) and **cost and governance**: tokens and notional cost by `cost_role`, the SUT versus harness split, realized multiplier and harness overhead factor, cache hit ratio by role and attempt index, compaction overhead, retry waste, budget utilization, estimate error, and the export status of Langfuse. The same text goes to the GitHub job summary. Comparisons between two runs are allowed only when their `git_commit_sha`, prompt version and tool-manifest hash are compatible, and the report says which tags differ.

### 3.13 Interactions with the rest of the plan

- **Prefix caching (document 04):** repeated trials of the same case share the static prefix, so later attempts should show a higher hit ratio; the per-attempt-index cache metric verifies it, and the cold-prefix cost after compaction is attributed to `sut_compaction`.
- **Tokenomics (document 05):** the ledger turns the eval-overhead estimate into a measurement (section 8), and eval-derived calls-per-journey and token sizes are an early, **synthetic** calibration source, kept apart from production telemetry.
- **TASK-6.8:** supplies the trials; this task records what they cost and enforces the caps.
- **TASK-6.4 and SP00 telemetry:** reuse the same attribute naming (OpenTelemetry GenAI conventions where they exist) so production and eval data are comparable but never mixed.

## 4. Acceptance Criteria

| #    | Criterion                                                                                                                                                                                                             |
| ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| AC1  | Every eval run writes a manifest, an append-only ledger flushed per record, a summary and a report to `eval-results/<run_id>/`.                                                                                       |
| AC2  | A run killed mid-way leaves a readable ledger, and the report tool classifies it `crashed`; a run ending normally, by signal, or over budget records the matching `run_end` status.                                   |
| AC3  | Every model call carries a `cost_role` from the taxonomy in 3.2, and the report separates system-under-test cost from harness cost.                                                                                   |
| AC4  | Every run carries `git_commit_sha`, `experiment_tag` and `trigger_source` (plus the other tags in 3.3), copied onto every ledger record and Langfuse trace.                                                           |
| AC5  | The report shows realized multiplier, harness overhead factor, SUT cost per passing attempt, cache hit ratio by role and attempt index, compaction overhead, retry waste, budget utilization and estimate error.      |
| AC6  | DuckDB views over the ledger files reproduce the report's numbers, and no runtime service or image depends on DuckDB.                                                                                                 |
| AC7  | Full eval traces reach Langfuse Cloud with `environment=eval`; export above the per-run unit cap degrades to summary and flagged attempts, and an export failure never fails the run.                                 |
| AC8  | Eval telemetry is excluded from production dashboards and from the capacity calibration.                                                                                                                              |
| AC9  | The `pr` tier makes **zero** real-model calls (provider allow-list, no credentials, adapter counter assertion, workflow lint), proven by tests and recorded as `llm_calls_real = 0`.                                  |
| AC10 | The harness refuses any tier-and-k pairing outside 3.7; no automatic trigger can reach a stochastic tier.                                                                                                             |
| AC11 | The manual workflow accepts `suite_tier`, `k`, `experiment_tag` and a named `model_profile`, validates them, runs in the protected `eval` environment, and uploads the run directory with `if: always()` for 90 days. |
| AC12 | Budgets are enforced before, during and after a run; exceeding one stops the run cleanly with `budget_exceeded`, a finished ledger and a report.                                                                      |
| AC13 | `eval_results/latest_summary.json` and `.md` can be produced by a local flag or by the workflow's pull request, hold only the most recent run, and state its date, commit and the artifact's expiry.                  |
| AC14 | The committed summary files are formatting-stable (the repository's format check passes without changes).                                                                                                             |
| AC15 | No paid service, plan or real charge is used; notional cost comes from a versioned pricing file shared with the tokenomics document.                                                                                  |
| AC16 | TASK-6.8, the SP06 epic and the tokenomics document are updated as described in section 8.                                                                                                                            |

## 5. Verification Commands

Run after implementation, from the repository root (PowerShell). The script, workflow and file names are placeholders for whatever the implementation chooses.

```powershell
# 0. The PR tier makes zero real-model calls (AC9, AC10)
pytest tests/test_eval_pr_tier_zero_llm.py -v                                   # expect: provider allow-list, no-credentials and adapter-counter tests pass
python scripts/eval_reliability.py --trigger-source pr --provider ollama         # expect: refused with policy_violation, non-zero exit
python scripts/eval_reliability.py --suite-tier standard --k 6                   # expect: refused (k outside 2..4 for standard)

# 1. A deterministic PR-tier run and its ledger (AC1, AC3, AC4)
python scripts/eval_reliability.py --suite-tier pr --experiment-tag baseline
Get-ChildItem eval-results\<run_id>                                             # expect: manifest.json, ledger.jsonl, summary.json, report.md
Get-Content eval-results\<run_id>\summary.json | ConvertFrom-Json              # expect: llm_calls_real = 0, tags present

# 2. Local stochastic run with a real model (AC5)
python scripts/eval_reliability.py --suite-tier standard --k 4 --model-profile local-small --experiment-tag prompt-v7
Get-Content eval-results\<run_id>\report.md                                     # expect: quality tables and the cost and governance section

# 3. Crash safety (AC2): start a run, stop it hard, and inspect
$p = Start-Process python -ArgumentList "scripts/eval_reliability.py","--suite-tier","standard","--k","4","--model-profile","local-small" -PassThru
Start-Sleep -Seconds 90; Stop-Process -Id $p.Id -Force
python scripts/eval_report.py eval-results\<run_id>                             # expect: status crashed, partial totals, nothing lost

# 4. Budget enforcement (AC12)
python scripts/eval_reliability.py --suite-tier smoke --model-profile local-small --budget-calls 20
#   expect: stops cleanly, run_end status budget_exceeded, ledger and report complete, non-zero exit

# 5. DuckDB cross-run queries (AC5, AC6)
duckdb -c "SELECT cost_role, count(*) AS calls, sum(input_tokens) AS input, sum(output_tokens) AS output, sum(cached_tokens) AS cached FROM read_json_auto('eval-results/*/ledger.jsonl') WHERE record_type = 'llm_call' GROUP BY cost_role ORDER BY calls DESC"
duckdb -c "SELECT experiment_tag, git_commit_sha, avg(cache_hit_ratio) FROM eval_run_summaries GROUP BY 1, 2"    # a view defined by the report tooling

# 6. Manual GitHub run, then fetch its artifact (AC11)
gh workflow run eval-real.yml -f suite_tier=standard -f k=4 -f experiment_tag=prompt-v7 -f model_profile=hosted-free -f publish_summary=false
gh run watch
gh run download <run-id> -n eval-results -D eval-results\downloaded               # expect: the full run directory
gh workflow run eval-real.yml -f suite_tier=deep -f k=6                           # expect: rejected (k not an allowed choice)

# 7. Langfuse export (AC7, AC8): open the project, filter environment = eval; confirm tags, and that a large run degraded to summary export above the unit cap

# 8. Persistent summary (AC13, AC14)
python scripts/eval_reliability.py --suite-tier smoke --model-profile local-small --publish-summary
git diff --stat eval_results                                                     # expect: latest_summary.json and .md only
pre-commit run --all-files                                                       # expect: no changes needed to the generated files

# 9. Workflow and policy checks (AC9, AC11)
docker run --rm -v "${PWD}:/repo" -w /repo rhysd/actionlint:1.7.12 -color
Select-String -Path .github\workflows\*.yml -Pattern "eval-real|model_profile|EVAL_PROVIDER" | Where-Object { $_.Path -notmatch "eval-real" }   # expect: no output
```

## 6. Rollout & Rollback

- **Rollout:** merge the PR. The PR tier is the only part that runs automatically, and it is deterministic and free. Perform one local `smoke` run to record the first measured numbers, then one manual `standard` run to calibrate the budgets, and commit the first `latest_summary`.
- **Tuning:** adjust the budget defaults and the Langfuse unit cap from the first measured runs; record the measured estimate error in the results table.
- **Rollback:** remove the manual workflow, the export and the budget enforcement, or revert the PR. The deterministic PR tier and the ledger can stay; nothing at runtime depends on this task.

## 7. Risks

| Risk                                                                                  | Mitigation                                                                                                                                              |
| ------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A pull request accidentally calls a real model                                        | Five independent layers in 3.8, plus the `llm_calls_real = 0` assertion in the run record                                                               |
| The manual workflow cannot run useful models on a CPU-only, time-limited runner       | Named profiles restrict it to a free hosted model or a tiny smoke model; main stochastic runs stay local; the limits are documented                     |
| The free Langfuse unit allowance is exhausted by repeated trials                      | Per-run unit estimate and automatic degrade to summary and flagged attempts; the ledger is the source of truth; roughly seven standard runs a month fit |
| Langfuse's 30-day retention and cloud availability lose the data                      | The ledger, 90-day artifacts and the committed latest summary                                                                                           |
| A hard kill loses the final records                                                   | Flush per record and per attempt; a missing `run_end` is classified `crashed`; nothing depends on a graceful shutdown                                   |
| Costs are attributed wrongly, so the harness overhead looks like SUT cost             | A fixed `cost_role` taxonomy, tested with synthetic ledgers of known composition                                                                        |
| Notional prices are mistaken for real spend, or drift from the tokenomics assumptions | One versioned pricing file shared by both, always labeled notional                                                                                      |
| DuckDB creeps into runtime dependencies or enlarges the Docker images                 | Installed outside the runtime path; a check that the images do not contain it                                                                           |
| The committed summary goes stale and misleads                                         | It states the run date, commit and "latest run", and is replaced by newer runs; staleness is visible, not hidden                                        |
| Workflow-created pull requests do not trigger required checks                         | Documented; the setting and the manual merge path are part of the runbook, and the summary files are formatting-stable                                  |
| Secrets for the hosted profile are exposed to an unreviewed run                       | A protected `eval` environment, manual dispatch only by collaborators with write access, optional required approval                                     |
| The budgets are guesses                                                               | Treated as starting values; the estimate-error indicator and the first runs set them                                                                    |

## 8. Addenda to Existing Documents (applied with this task)

| Document                     | Change                                                                                                                                                                                                                        |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **TASK-6.8**                 | Provenance gains the tags in 3.3; the runner records the realized multiplier and writes the ledger (AC13 to AC16 added); the out-of-scope line about runners is refined to the named-profile approach in 3.9                  |
| **SP06 epic**                | New TASK-6.9 row; exit criteria for the ledger, the zero-LLM PR tier, budgets and the latest summary                                                                                                                          |
| **Tokenomics (document 05)** | Section 7's eval overhead becomes a measurement from the ledger; section 8 gains rows for eval-run parameters (kept separate from production), compaction overhead, judge and simulator overhead, and the realized multiplier |

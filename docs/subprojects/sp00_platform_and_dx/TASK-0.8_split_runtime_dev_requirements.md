# TASK-0.8 — Split Runtime and Dev Requirements (Layered Slices)

| Field         | Value                                                                                                                                                                                                                                                                                                               |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Epic          | SP00 — Platform, DX & Repo Standardization                                                                                                                                                                                                                                                                          |
| PR            | Single PR (chore), staged in three commits (3.6)                                                                                                                                                                                                                                                                    |
| Branch        | `chore/sp00-t08-split-runtime-dev-requirements`                                                                                                                                                                                                                                                                     |
| Target branch | `productionize`                                                                                                                                                                                                                                                                                                     |
| Status        | **Fully specified; implementation deferred.** Writing this document changes no code, lockfile, Dockerfile or workflow                                                                                                                                                                                               |
| Origin        | The backlog item recorded in [`TASK-1.2`](../sp01_cicd_and_serverless_infra/TASK-1.2_service_dockerization.md): "splitting runtime and dev requirements is a candidate follow-up". It was meant to land before the Cloud Run deploy; **SP01 has since shipped, so production images already carry the dev tooling** |
| Sequencing    | **Before SP00 TASK-0.4, 0.5 and 0.6 are implemented, and before SP03**, so structlog, OpenTelemetry and the SBOM gate land in the right slices from day one. It does not block SP02 TASK-2.2                                                                                                                        |
| Depends on    | TASK-0.1 (the `pip-tools` lockfile and the Linux-container compile helper), TASK-0.2 (pre-commit), SP01 TASK-1.1 and 1.2 (CI, Dockerfiles)                                                                                                                                                                          |
| Related       | [`TASK-0.6`](TASK-0.6_sbom_generation_and_validation.md) (per-slice SBOMs and scans), [`07_TIERED_DECISION_CASCADE.md`](../../07_TIERED_DECISION_CASCADE.md) (a reserved encoder slice), [`EPIC_PRD.md`](EPIC_PRD.md)                                                                                               |

---

## 1. Objective

Make every container image install **only what it runs**, and keep every development, test, lint and evaluation tool out of production, **without changing the tooling, losing determinism, or spending anything**. The mechanism is a set of **layered requirement slices** that are all resolved against one root lockfile, so shared packages have identical versions everywhere while each image gets a small, purpose-built dependency list.

## 2. Current State

| Aspect                   | Today                                                                                                                                                                                                                                                                                                                                                                             |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Source                   | One `requirements.in` with about 13 top-level packages                                                                                                                                                                                                                                                                                                                            |
| Lock                     | One compiled `requirements.txt` with about **66 pins**, produced in a Linux container by the compile helper; CI checks parity; `requirements-windows.txt` is a local-only supplement                                                                                                                                                                                              |
| Images                   | All three Dockerfiles run `pip install -r requirements.txt`. The **API images** therefore include the test and lint tools (`pytest`, `ruff`, `pre-commit` and its `virtualenv` chain, `pyyaml`, `jinja2`, `pygments`) **and** agent-only packages they never import (`mcp`, `openai`, `cryptography`, `jsonschema`, `pyjwt`). The **agent image** carries the API stack in return |
| CI                       | `pip-sync requirements.txt` for tests and lint, which is correct because the lock is a full superset                                                                                                                                                                                                                                                                              |
| Tooling                  | `pip-tools` (no `pyproject.toml`)                                                                                                                                                                                                                                                                                                                                                 |
| Rough split (to confirm) | About 22 pins are needed by the APIs, about 20 more by the agent and MCP servers, and about 22 are development-only                                                                                                                                                                                                                                                               |

## 3. Scope

### In scope

| Area                      | Change                                                                                                                                              |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| Source layout             | `requirements/base.in`, `api.in`, `agent.in`, `dev.in`, `eval.in` (plus reserved files), with a root `requirements.in` that aggregates them         |
| Compile helper            | The existing Linux-container helper (`scripts/compile-requirements.ps1` and `.sh`) compiles the root lock first, then every slice constrained by it |
| Slices                    | `requirements/api.txt`, `agent.txt`, `eval.txt`, committed; the root `requirements.txt` stays the full lock                                         |
| Dockerfiles               | Each image copies and installs only its slice                                                                                                       |
| CI                        | Extended parity check; a **per-slice import-smoke check**; image-size reporting; cache paths updated                                                |
| Dependency manifest check | Every top-level requirement lives in exactly one slice source file, so no dependency is unlabeled                                                   |
| Docs                      | README and a short runbook: where a new dependency goes, how to recompile and sync                                                                  |
| Pointers                  | One-line pointers in the SP00 epic, TASK-1.2 and TASK-0.6                                                                                           |

### Out of scope

- **Migrating to `uv` or PEP 735 dependency groups** (3.7).
- Hash pinning (`--require-hashes`), an optional later hardening.
- Automated dependency updates (an SP00 backlog item with its own care around the lockfile).
- The Python code itself and the application images' contents beyond dependencies.

## 4. Architectural Notes

### 4.1 Slices

| Slice        | Contains (today, then planned)                                                                                                                              | Installed in                                          |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| **`base`**   | Cross-cutting runtime dependencies shared by several services: **none today**; `structlog` and the OpenTelemetry packages arrive with TASK-0.4 and TASK-0.5 | Not installed alone; included by `api` and `agent`    |
| **`api`**    | FastAPI, uvicorn, SQLAlchemy (asyncio), asyncpg, Alembic, plus `base`                                                                                       | The `flight_api` and `hotel_api` images               |
| **`agent`**  | `mcp`, `openai`, `requests`, plus `base`; later the orchestration and database client for SP04                                                              | The `agent` image                                     |
| **`dev`**    | pytest, pytest-html, httpx (the test client), ruff, pre-commit                                                                                              | Local development and CI only. **Never in any image** |
| **`eval`**   | `duckdb` and the eval harness dependencies (TASK-6.8, TASK-6.9)                                                                                             | On demand only, kept out of default CI                |
| **Reserved** | `mcp_server` (after SP03: `mcp` and an HTTP client, no `openai`), `classifier` (an ONNX encoder stack for the Tier 1 gates in document 07), `rag`, `finops` | Only the services that use them                       |

**Rule:** a pull request that adds a dependency must name its slice. A manifest check enforces that each top-level requirement appears in exactly one slice source file (or in `base.in`).

### 4.2 The layered compile

```text
requirements/base.in  api.in  agent.in  dev.in  eval.in      (source, edited by people)
        |
requirements.in  =  -r api.in  -r agent.in  -r dev.in         (the aggregator)
        |   compile (Linux container, existing helper)
requirements.txt                                              (the FULL lock: source of truth for versions)
        |   compile each slice with -c requirements.txt
requirements/api.txt   requirements/agent.txt   requirements/eval.txt    (slices: complete, self-contained pinned lists)
```

- Each slice file is a **complete pinned closure** for that image, so `pip install -r requirements/api.txt` works on its own.
- Because every slice is compiled **constrained by the root lock**, a shared package (for example `pydantic`) has the **same version in every file**, and a slice can never pull a newer transitive dependency than the lock allows. A script verifies that shared pins agree.
- If a slice requirement conflicts with the constraint, compilation **fails loudly** instead of drifting.
- The root file name and role do not change, so CI, `sync-dev.ps1`, the pre-commit version-sync step, the SBOM and every existing reference to `requirements.txt` keep working.

### 4.3 Windows pins stay out of the images

The compile helper already runs `pip-compile` **inside a Linux container**, so the root lock and every slice are resolved for Linux only. Windows-only packages (`pywin32`, `colorama`) can never appear in a slice or in a Docker image. They remain in `requirements-windows.txt`, a **local-only** supplement applied by `sync-dev.ps1` (`pip-sync requirements.txt requirements-windows.txt`). An acceptance criterion greps for `win32` markers and these package names in the lock and every slice, and neither Docker nor CI ever reads the Windows file.

### 4.4 Docker strategy

- Each Dockerfile copies **only its own slice** and runs `pip install --no-cache-dir -r requirements/<slice>.txt`.
- The dependency layer is keyed on that one file, so a change to agent-only or dev-only requirements **does not invalidate the API images' dependency layer**, which also shortens CD builds.
- The build context keeps excluding everything it excluded before (`tests/`, `docs/`, `infra/`), and `requirements/` is included.
- Planned optional hardening, out of scope here: `--require-hashes` on the Linux slices.

### 4.5 CI changes

| Change                           | Detail                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Parity check**                 | Recompiles the root lock **and every slice** (slices constrained by the root) and diffs them, with the same comment-stripping and existing-pin seeding used today; the failure message says to run the compile helper                                                                                                                                                                                                                                                                                                                                                             |
| **Per-slice import-smoke check** | For each slice: create a **clean virtual environment**, install **only that slice**, run `pip check`, import the modules the image needs (for the API slice the two app modules; for the agent slice the agent and both MCP server modules), and **assert that forbidden modules are absent** (for the API slice `pytest`, `ruff`, `pre_commit`, `mcp`, `openai`; for the agent slice `pytest`, `ruff`, `pre_commit`, `sqlalchemy`, `alembic`, `asyncpg`). The required and forbidden lists live in one small manifest file, so adding a dependency is an explicit, reviewed edit |
| Existing jobs                    | `lint-and-test` still runs `pip-sync requirements.txt` (the full lock); `format-check` still reads the pre-commit version from the root lock                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Image build job                  | The existing container check builds the API images from their slices, **reports image sizes** in the job summary, and a size budget can be ratcheted after the first measurement                                                                                                                                                                                                                                                                                                                                                                                                  |
| Caching                          | The pip cache key covers `requirements.txt` and `requirements/*.txt`; image builds path-filter on `requirements/**`                                                                                                                                                                                                                                                                                                                                                                                                                                                               |

The smoke check exists because the failure mode of slicing is a **dependency that is missing at runtime** (an import error in production). It catches that in CI, and the Compose end-to-end run is the second line.

### 4.6 Delivery in three commits

1. **Add the layout, the compile helper changes and the CI parity extension** without touching Dockerfiles. The root lock is unchanged, so nothing can break.
2. **Switch the Dockerfiles** and add the import-smoke check and size reporting. Revert is one line per Dockerfile (back to the root lock).
3. **Measure and document**: before and after image sizes and startup times, README and runbook.

### 4.7 Decision record: no `uv` or PEP 735 migration now

PEP 735 dependency groups with one lock are not available on the current tooling: `pip-compile` and `pip-sync` do not parse `[dependency-groups]` yet (tracked upstream), and a new `pip-lock` command that reads them is still an unmerged proposal. `uv` supports groups natively (`--no-dev`, `--group`, `--only-group`) and a universal lock that would also retire the Windows supplement and the container compile trick. That is a **tool migration**, not a refactor, so it is deliberately deferred. **Revisit** if `pip-tools` gains group support, or if the Windows supplement and the container compile helper become a recurring burden. The slice layout here is compatible with either path, because each slice maps one-to-one onto a future dependency group.

### 4.8 Expected effects (to be measured, not promised)

| Effect                  | Expectation                                                                                                                                                                                                              |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Image size**          | The API images drop roughly 40 to 50% of their dependency weight and roughly 25 to 35% of the whole image (the base image is fixed). This is an estimate; the acceptance criteria require measurement                    |
| **Cold start**          | A **modest** gain only, from a smaller image to pull. Unused packages are never imported, and cold starts here are dominated by the database wake, migrations and the uvicorn start. Measured and reported, not promised |
| **Attack surface**      | About 40 fewer packages in production, including tools that can fetch and run code (`pre-commit`, `virtualenv`) and agent-only libraries the APIs never use                                                              |
| **Supply-chain signal** | SBOMs and vulnerability scans run on the **runtime slices**, so a vulnerability in a development tool cannot block a production deploy (see TASK-0.6), and runtime findings are no longer diluted                        |
| **Build speed**         | API images no longer rebuild their dependency layer when agent or dev requirements change                                                                                                                                |
| Cost                    | $0; same tools, a few more seconds in the parity check                                                                                                                                                                   |

## 5. Acceptance Criteria

| #    | Criterion                                                                                                                                                                                                          |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| AC1  | `requirements/base.in`, `api.in`, `agent.in`, `dev.in` and `eval.in` exist, and the root `requirements.in` aggregates the runtime and dev slices.                                                                  |
| AC2  | The root `requirements.txt` and `requirements/api.txt`, `agent.txt` and `eval.txt` are produced by the **existing Linux-container compile helper**, with every slice compiled constrained by the root lock.        |
| AC3  | Shared packages have identical pins in the root lock and every slice (checked by script).                                                                                                                          |
| AC4  | **Windows-only pins are absent**: no `win32`-marked pin and no `pywin32` or `colorama` in the root lock or any slice; `requirements-windows.txt` is local-only and is read by neither a Dockerfile nor a workflow. |
| AC5  | Each Dockerfile copies and installs only its slice; the API images contain none of the dev-only or agent-only packages (negative import check run inside the built image).                                         |
| AC6  | A manifest check fails if a top-level requirement is missing from, or duplicated across, the slice source files.                                                                                                   |
| AC7  | The CI parity check recompiles the root lock and every slice and fails on drift, with a message naming the compile helper.                                                                                         |
| AC8  | A **per-slice import-smoke check** runs in CI: clean virtual environment per slice, only that slice installed, `pip check` clean, required modules import, forbidden modules are absent.                           |
| AC9  | `lint-and-test`, `format-check` and the pre-commit version sync keep working from the full lock unchanged.                                                                                                         |
| AC10 | **Image sizes are measured with `docker image ls` before and after** for `flight-api`, `hotel-api` and `agent`, recorded in the results table; the API images shrink by **at least 20%** (estimate 25 to 35%).     |
| AC11 | Changing an agent-only or dev-only requirement does not rebuild the API images' dependency layer (the build log shows the layer as cached).                                                                        |
| AC12 | `docker compose up --build --abort-on-container-exit --exit-code-from agent` passes with the sliced images, and the CD run passes its health gate.                                                                 |
| AC13 | SBOM generation and vulnerability gating (TASK-0.6) run per runtime slice, and findings in development-only tools cannot block a deploy.                                                                           |
| AC14 | Startup time and Cloud Run start-up latency are measured before and after and recorded (informational; no target).                                                                                                 |
| AC15 | The compile helper compiles the root lock then the slices; `sync-dev.ps1` keeps its meaning; installing the eval slice on demand is documented.                                                                    |
| AC16 | The README and runbook say where a new dependency goes, how to recompile and how to sync, including the Windows note.                                                                                              |
| AC17 | No paid service is introduced, `pip-tools` remains the tool, and the deferred `uv` and PEP 735 decision is recorded with its revisit triggers (4.7).                                                               |
| AC18 | The pointers in the SP00 epic, TASK-1.2 and TASK-0.6 are in place.                                                                                                                                                 |

### Results (recorded at implementation)

| Item                                                   | Before | After | Change |
| ------------------------------------------------------ | ------ | ----- | ------ |
| `flight-api` image size (`docker image ls`)            |        |       |        |
| `hotel-api` image size                                 |        |       |        |
| `agent` image size                                     |        |       |        |
| Pins per slice (api, agent, eval) versus the full lock |        |       |        |
| API container start-up time to first healthy response  |        |       |        |
| Cloud Run container start-up latency (informational)   |        |       |        |
| Added CI time (parity check and import-smoke check)    |        |       |        |

## 6. Verification Commands

Run after implementation, from the repository root (PowerShell). Docker Desktop must be running. Names are placeholders.

```powershell
# 0. Baseline: record image sizes BEFORE the change (run on the baseline commit)
docker build -f flight_api/Dockerfile -t travel-agent/flight-api:before .
docker build -f hotel_api/Dockerfile  -t travel-agent/hotel-api:before  .
docker build -f agent/Dockerfile      -t travel-agent/agent:before      .
docker image ls --format "{{.Repository}}:{{.Tag}}  {{.Size}}" "travel-agent/*"

# 1. Compile the root lock and every slice in the Linux container (AC2)
.\scripts\compile-requirements.ps1
Get-ChildItem requirements\*.txt                                                  # expect: api.txt, agent.txt, eval.txt
(Get-Content requirements\api.txt | Select-String "^[a-z]").Count                 # expect: roughly a third of the full lock

# 2. Windows pins stay out (AC4)
Select-String -Path requirements.txt, requirements\*.txt -Pattern "win32|pywin32|colorama"   # expect: no output
Select-String -Path .github\workflows\*.yml, flight_api\Dockerfile, hotel_api\Dockerfile, agent\Dockerfile -Pattern "requirements-windows"   # expect: no output

# 3. Shared pins agree, and every dependency has exactly one slice (AC3, AC6)
python scripts/check_requirements_slices.py                                       # expect: OK, with a clear message for any disagreement or unlabeled requirement

# 4. Per-slice import-smoke check, locally (AC8)
python scripts/check_slice.py api                                                 # expect: pip check clean, required imports OK, forbidden modules absent
python scripts/check_slice.py agent

# 5. Build the sliced images and compare sizes (AC5, AC10)
docker build -f flight_api/Dockerfile -t travel-agent/flight-api:after .
docker build -f hotel_api/Dockerfile  -t travel-agent/hotel-api:after  .
docker build -f agent/Dockerfile      -t travel-agent/agent:after      .
docker image ls --format "{{.Repository}}:{{.Tag}}  {{.Size}}" "travel-agent/*"   # expect: API images at least 20% smaller
docker run --rm travel-agent/flight-api:after python -c "import importlib.util as u; print([m for m in ('pytest','ruff','pre_commit','mcp','openai') if u.find_spec(m)])"   # expect: []

# 6. Layer caching (AC11): change an agent-only requirement, rebuild the API image
#    expect: the dependency layer shows CACHED in the build output

# 7. Whole stack still works (AC12)
docker compose up --build --abort-on-container-exit --exit-code-from agent
"Exit code: $LASTEXITCODE"                                                          # expect: 0

# 8. Local development is unchanged (AC9, AC15)
.\scripts\sync-dev.ps1
pytest
pre-commit run --all-files

# 9. CI (AC7, AC8, AC13): push the branch
git push -u origin chore/sp00-t08-split-runtime-dev-requirements
#    expect: parity check green, per-slice smoke jobs green, image sizes in the job summary

# 10. Start-up measurement (AC14): time to first healthy response, before versus after
Measure-Command { docker run --rm -d -p 8000:8000 travel-agent/flight-api:after | Out-Null; do { Start-Sleep -Milliseconds 500 } until ((try { (Invoke-WebRequest http://127.0.0.1:8000/health -UseBasicParsing).StatusCode } catch { 0 }) -eq 200) }
```

## 7. Rollout & Rollback

- **Rollout:** merge commit 1 first (it changes nothing at runtime), then commit 2, and watch the CD health gate on the first redeploy; its automatic rollback covers a bad image. Record the measurements, then close the task.
- **Rollback:** point the Dockerfiles back at `requirements.txt` (one line each). The root lock was never removed, so no data or process is lost.
- **Operating it:** the compile helper is the only place versions change. A dependency is added by editing one slice source file, recompiling, syncing, and committing all changed lock files.

## 8. Risks

| Risk                                                                                   | Mitigation                                                                                                                             |
| -------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| A needed package is missing from a slice, causing an import error in production        | The per-slice import-smoke check with `pip check`, the Compose end-to-end run, and the CD health gate with automatic rollback          |
| Slice and root lock drift apart                                                        | Slices are compiled constrained by the root lock, a script checks shared pins, and the CI parity check recompiles everything           |
| A developer adds a dependency to the wrong slice or none                               | The manifest check requires exactly one home; the README and runbook say where it goes                                                 |
| A slice requirement conflicts with the root constraints                                | Compilation fails loudly in the helper and in CI instead of silently resolving differently                                             |
| Windows-only pins leak into an image                                                   | Compilation happens in a Linux container, an acceptance criterion greps for them, and no Dockerfile or workflow reads the Windows file |
| Savings smaller than estimated (the base image dominates, and agent images stay large) | Measured, not promised; AC10 sets a 20% floor on the API images, and the numbers are recorded either way                               |
| Cold-start benefit is negligible                                                       | Stated up front as modest and informational; the main benefits are attack surface and scan signal                                      |
| Future heavy slices (an ONNX encoder stack, RAG) grow images later                     | They are reserved as separate slices installed only where used, each with its own size budget                                          |
| More files and a longer parity check                                                   | A few seconds of CI time, recorded in the results table                                                                                |
| Choosing `pip-tools` now makes a later `uv` move harder                                | The slices map one-to-one to dependency groups, so migration remains mechanical (4.7)                                                  |

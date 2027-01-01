# TASK-0.9 — Gated CD Migrations and Registry Cleanup

| Field         | Value                                                                                                    |
| ------------- | -------------------------------------------------------------------------------------------------------- |
| Epic          | SP00 — Platform, DX & Repo Standardization                                                               |
| PR            | Single PR (chore)                                                                                        |
| Branch        | `chore/sp00-t09-cd-db-migrate-and-registry-cleanup`                                                      |
| Target branch | `productionize`                                                                                          |
| Status        | **Complete (applied, validated, and verified in production)**                                            |
| Depends on    | SP00 TASK-0.7 (`ops` image, `db-migrate` job, role split), SP01 TASK-1.4 (Terraform, WIF), TASK-1.5 (CD) |
| Related       | [`audit trail runbook`](../../runbooks/audit_trail.md), [`EPIC_PRD.md`](EPIC_PRD.md)                     |

---

## 1. Objective

Every deploy from `productionize` applies schema migrations before the APIs change, and fails without deploying if a migration fails. Image storage stays within the Artifact Registry free tier. Nothing costs money.

## 2. Scope

### In scope

| Area                         | Change                                                                                              |
| ---------------------------- | --------------------------------------------------------------------------------------------------- |
| `.github/workflows/cd.yml`   | Build `flight-api`, `hotel-api` and `ops` with Buildx and the GHA cache; migrate, then deploy       |
| `infra/terraform/migrate.tf` | Deployer access to `db-migrate` only; CD owns the job's image                                       |
| `infra/terraform/main.tf`    | Cleanup policies: keep 2 versions per image, delete others after 1 day, keep the pinned audit image |
| Docs                         | Runbook, README, TASK-1.4 and TASK-1.5 pointers, SP00 epic                                          |

### Out of scope

- Updating `audit-signer` or `audit-archiver` from CD, or any change to their secrets, schedules or IAM.
- Applying Terraform from CD. Down-migrations. New secrets or secret versions.

## 3. Architectural Notes

### 3.1 Order

```text
build and push flight-api, hotel-api, ops (commit SHA)
  -> gcloud run jobs update db-migrate --image ops:<sha>
  -> gcloud run jobs execute db-migrate --wait      (failure stops here; no API is touched)
  -> record previous revisions -> deploy -> /ready gate -> roll back on failure
```

A rollback restores API revisions, **not** the schema. Every migration must therefore work with the revision already serving (expand first, remove in a later release). The job also runs the idempotent mock-data seed, and it runs during a rollback drill.

### 3.2 IAM

| Principal         | Role                           | Scope                                  |
| ----------------- | ------------------------------ | -------------------------------------- |
| `github-deployer` | `roles/run.developer`          | The `db-migrate` job only              |
| `github-deployer` | `roles/iam.serviceAccountUser` | The `db-migrator` service account only |

No project-level role, and no secret access for the deployer or the API runtimes. The WIF provider (this repository, `productionize` only) is unchanged.

**Accepted trade-off.** Whoever can change the job's image and run it as `db-migrator` can run code that reads `travel-agent-database-url`. Automated migrations require this, so a merge to `productionize` is now equivalent to owner access to the database. Protect the branch (pull request and required CI), and add required reviewers to the `production` environment where the GitHub plan allows it. Signed audit checkpoints remain the detection layer for tampering.

### 3.3 Why CD does not update the audit jobs

It would need the same two roles on `audit-signer` and `audit-archiver`, letting CI run code with the signing key and the maintenance login. Instead the operator pins their image by **digest** in `ops_image` and tags it `audit-<sha>`, which a `KEEP` policy retains. Update the pin after a change to `common/audit/`, the audit schema or `security/*.pem`.

### 3.4 Free-tier guardrails

- **Artifact Registry (0.5 GiB-month):** 2 newest versions per image plus the pinned audit image. Provenance and SBOM attestations are off so that one push is one version. Cleanup runs in the background (about daily), so storage can briefly exceed the steady state.
- **Rollback:** Cloud Run services keep their own copy of a deployed image. The same is not assumed for jobs, hence the pin.
- **Secret Manager:** unchanged, 5 active versions.
- **GitHub:** per-image cache scopes (the cache is capped by GitHub), no build-record artifacts.

## 4. Acceptance Criteria

| #    | Criterion                                                                                                                    |
| ---- | ---------------------------------------------------------------------------------------------------------------------------- |
| AC1  | CD builds and pushes `flight-api`, `hotel-api` and `ops` tagged with the commit SHA, using `type=gha` cache with `mode=max`. |
| AC2  | CD updates `db-migrate` to the new `ops` image and executes it with `--wait` before any API deploy.                          |
| AC3  | A failed migration fails the run, and both APIs keep their previous revisions.                                               |
| AC4  | The deployer's new bindings are exactly those in 3.2; it has no `secretAccessor` anywhere.                                   |
| AC5  | `flight-api` and `hotel-api` runtimes still cannot read `travel-agent-database-url`.                                         |
| AC6  | `terraform plan` after a CD run does not revert the `db-migrate` image.                                                      |
| AC7  | Audit job secret bindings, schedules and IAM are unchanged.                                                                  |
| AC8  | Cleanup is active (`cleanup_policy_dry_run = false`) with keep-2, delete-after-86400s and keep-`audit-` policies.            |
| AC9  | The audit jobs still execute after cleanup has run.                                                                          |
| AC10 | No new secret or secret version; repository size stays under 0.5 GiB (measured and recorded below).                          |

## Results (recorded at rollout)

| Check                                             | Result                    | Notes                                                                                                                                                                                                                                            |
| :------------------------------------------------ | :------------------------ | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Cold-cache CD run (`52902673729`, `5e86e05`)**  | 3m 22s total (2m 57s job) | Baseline TASK-0.9 rollout (no-op `db-migrate`).                                                                                                                                                                                                  |
| **Warm-cache CD run (`53102023618`, `dd94d59`)**  | 3m 29s total (3m 12s job) | Full `type=gha` cache hits on all 3 images (`flight-api` 12s, `hotel-api` 3s, `ops` layers `#7-#12 CACHED`). Remaining time is fixed Cloud Run control-plane overhead plus executing Alembic `0002` and `0003`.                                  |
| **Migration ordering (`db-migrate-pc9ms`)**       | Passed                    | `db-migrate-pc9ms` completed at `2027-01-01T06:43:46Z`, before `flight-api-dd94d59-20-1` (`06:43:51Z`) and `hotel-api-dd94d59-20-1` (`06:44:07Z`) were created.                                                                                  |
| **Pinned audit jobs**                             | Passed                    | `audit-signer` and `audit-archiver` remained pinned to `@sha256:c204c226af5c...` (`audit-8dabb5d`) across CD deploys.                                                                                                                            |
| **Artifact Registry storage (24h+ post-rollout)** | **259.2 MB**              | Well below the 0.5 GiB (512 MiB) free tier. Pre-`b3d5d600` images pruned cleanly; 5 digests per package (`dd94d59` and `5e86e05` single-manifest builds, plus `b3d5d600` awaiting next daily sweep on APIs and pinned `audit-8dabb5d` on `ops`). |

## 5. Verification Commands

```powershell
terraform -chdir=infra/terraform fmt -check -recursive
terraform -chdir=infra/terraform validate
terraform -chdir=infra/terraform plan                              # expect: no secret changes, nothing destroyed

gcloud run jobs get-iam-policy db-migrate --region us-central1     # expect: github-deployer, run.developer
gcloud secrets get-iam-policy travel-agent-database-url            # expect: db-migrator only
gcloud run jobs executions list --job db-migrate --region us-central1 --limit 3
gcloud artifacts repositories describe travel-agent --location us-central1   # size and policies
gcloud run jobs execute audit-signer --region us-central1 --wait   # after cleanup has run (AC9)
```

## 6. Rollout & Rollback

- **Rollout:** (1) tag the audit jobs' current `ops` image `audit-<sha>` and set `ops_image` to its digest; (2) `terraform apply`; (3) merge. Step 1 must come first, or cleanup may delete that image.
- **Rollback:** revert the commit and apply. Set `cleanup_policy_dry_run = true` to stop deletions at once. Deleted images cannot be restored, only rebuilt. Schema changes are fixed forward.

## 7. Risks

| Risk                                                       | Mitigation                                                                |
| ---------------------------------------------------------- | ------------------------------------------------------------------------- |
| CI identity reaches owner database access through the job  | Branch protection, environment reviewers, WIF limited to one branch       |
| A breaking migration harms the serving revision            | Backward-compatible migrations only; review them as such                  |
| Cleanup deletes the audit jobs' image                      | Digest pin plus `audit-` tag, applied before the policy                   |
| Audit code or schema moves ahead of the pinned image       | Update the pin in the same release                                        |
| A resource-level role misses a permission on the first run | Fails before any API deploy; add the narrowest permission the error names |
| Images outgrow 0.5 GiB                                     | Measure (AC10); TASK-0.8 slices the dependencies and shrinks the images   |

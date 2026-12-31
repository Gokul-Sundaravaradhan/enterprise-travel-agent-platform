# Runbook: Agent Audit Trail

Related: [design record](../06_AGENT_AUDIT_TRAIL_AND_ACCOUNTABILITY.md), [TASK-0.7](../subprojects/sp00_platform_and_dx/TASK-0.7_agent_audit_trail_foundation.md), [`audit.tf`](../../infra/terraform/audit.tf), [`migrate.tf`](../../infra/terraform/migrate.tf), [`rotate_audit_key.py`](../../scripts/rotate_audit_key.py), [`bootstrap_neon_audit_roles.py`](../../scripts/bootstrap_neon_audit_roles.py).

Commands are PowerShell, run from the repository root. Set these once:

```powershell
$PROJECT = "<gcp-project-id>"
$REGION  = "<cloud-run-region>"
$REPO    = "$REGION-docker.pkg.dev/$PROJECT/travel-agent"
$BUCKET  = "$PROJECT-audit-archive"
$TF      = "-chdir=infra/terraform"
```

## 1. Commands, connections and secrets

`python -m common.audit <command>`, where `<command>` is `sign`, `verify`, `export`, `archive`, `queries`, `reference_action` (underscore) or `public-key` (hyphen).

| Variable                         | Login                                   | Used by                                     |
| -------------------------------- | --------------------------------------- | ------------------------------------------- |
| `AUDIT_SIGNER_DATABASE_URL`      | `audit_signer`                          | `sign`, `verify`, `export`, `archive`       |
| `AUDIT_MAINTENANCE_DATABASE_URL` | `audit_maintenance`                     | `archive` (detach)                          |
| `AUDIT_READER_DATABASE_URL`      | a member of `audit_reader`              | `queries`                                   |
| `DATABASE_URL`                   | `travel_app_rt`                         | services, `queries`, `reference_action`     |
| `MIGRATION_DATABASE_URL`         | Neon owner, direct (not pooled) address | `python -m ops.migrate`, the role bootstrap |

Exit codes of the audit commands: `0` success, `1` the trail does not verify, `2` anything else. `reference_action` writes permanent events: never set `AUDIT_ALLOW_REFERENCE_ACTION` in production.

| Secret                                  | Content                                                | Read by                          |
| --------------------------------------- | ------------------------------------------------------ | -------------------------------- |
| `travel-agent-app-secrets`              | JSON: `DATABASE_URL`, `AUDIT_HMAC_PEPPER`, `REDIS_URL` | service runtime accounts         |
| `travel-agent-database-url`             | Neon owner direct URL (written by Terraform)           | `db-migrator`                    |
| `travel-agent-audit-signer-db-url`      | `audit_signer` connection URL (plain string)           | `audit-signer`, `audit-archiver` |
| `travel-agent-audit-maintenance-db-url` | `audit_maintenance` connection URL (plain string)      | `audit-archiver` only            |
| `travel-agent-audit-signing-key`        | Ed25519 private key (PEM)                              | `audit-signer`, `audit-archiver` |

These five are the whole steady-state inventory. Explicit environment variables win over the app bundle, which may hold only the keys listed, each a non-empty string.

## 2. First deployment from the feature branch

CD deploys only from `productionize`, so images are built and deployed by hand here. **Until this branch is merged, do not push anything else to `productionize`:** CD would deploy images that cannot read the secret bundle, and the services would lose their database.

Keep `audit_archive_lock_retention = false` and `audit_signing_enabled = false` throughout.

### 2.1 Secret containers and bucket

A targeted apply leaves the running services untouched. Terraform warns about `-target`; that is expected.

```powershell
terraform $TF init
terraform $TF apply `
  "-target=google_project_service.apis" `
  "-target=google_artifact_registry_repository.images" `
  "-target=google_secret_manager_secret.app" `
  "-target=google_secret_manager_secret.audit_signing_key" `
  "-target=google_secret_manager_secret.audit_signer_db" `
  "-target=google_secret_manager_secret.audit_maintenance_db" `
  "-target=google_storage_bucket.audit_archive"
```

### 2.2 First signing key

```powershell
python scripts/rotate_audit_key.py --dry-run
python scripts/rotate_audit_key.py --project $PROJECT
```

Commit the new `security/audit-<key_id>.pem` before building the images. There is no earlier version to pin for the first key.

### 2.3 Build and push the images

```powershell
gcloud auth configure-docker "$REGION-docker.pkg.dev"
$TAG = git rev-parse --short HEAD
foreach ($pair in @(@("ops","ops/Dockerfile"), @("flight-api","flight_api/Dockerfile"), @("hotel-api","hotel_api/Dockerfile"))) {
  docker build -f $pair[1] -t "$REPO/$($pair[0]):$TAG" .
  docker push "$REPO/$($pair[0]):$TAG"
}
```

Set `ops_image = "<REPO>/ops:<TAG>"` in `terraform.tfvars`, then create the migration job (still without touching the services):

```powershell
terraform $TF apply "-target=google_cloud_run_v2_job.migrate"
```

### 2.4 Roles, passwords, logins

This comes **before** the first migration: the audit migration runs as `audit_owner` and grants to roles that must already exist.

```powershell
$env:MIGRATION_DATABASE_URL = gcloud secrets versions access latest --secret travel-agent-database-url --project $PROJECT
python scripts/bootstrap_neon_audit_roles.py --prepare-nologin
foreach ($role in "travel_app_rt", "audit_signer", "audit_maintenance") {
  neon roles reset-password $role --project-id "little-poetry-15200818" --branch main
}
python scripts/bootstrap_neon_audit_roles.py --enable-login
Remove-Item Env:MIGRATION_DATABASE_URL
```

Neon prints each new password once: keep them for steps 2.6 and 2.7. Do not create these roles in the Neon Console or API (those join `neon_superuser`, and the script refuses them). psql's `\password` does not work on Neon.

### 2.5 Migrate, then deploy the new images

```powershell
gcloud run jobs execute db-migrate --region $REGION --project $PROJECT --wait
gcloud run deploy flight-api --image "$REPO/flight-api:$TAG" --region $REGION --project $PROJECT
gcloud run deploy hotel-api  --image "$REPO/hotel-api:$TAG"  --region $REGION --project $PROJECT
```

The job can run again safely. The new images never migrate and still use the old `DATABASE_URL` here, so this step changes no credentials. If traffic is pinned to an old revision (after a CD rollback), run `gcloud run services update-traffic <name> --to-latest`.

### 2.6 App secret bundle and cutover

Use the **direct** Neon host from the console. The values go to `gcloud` on standard input, never to a file.

```powershell
$NEONHOST = "ep-misty-waterfall-bec4vnvs.c-9.us-east-2.aws.neon.tech"
$RTPASS   = Read-Host "travel_app_rt password"
$app = @{
  DATABASE_URL      = "postgresql://travel_app_rt:$RTPASS@$NEONHOST/travel_agent?sslmode=require"
  AUDIT_HMAC_PEPPER = python -c "import secrets; print(secrets.token_hex(32))"
  REDIS_URL         = terraform $TF output -raw upstash_redis_url
} | ConvertTo-Json -Compress
$app | gcloud secrets versions add travel-agent-app-secrets --data-file=- --project $PROJECT
Remove-Variable app, RTPASS
```

Leave out `REDIS_URL` if Upstash is disabled. If `terraform output` does not know `upstash_redis_url` yet, run `terraform $TF apply -refresh-only` first.

Set `app_secrets_ready = true`, then review the plan and apply it in full:

```powershell
terraform $TF plan -out tfplan
terraform $TF apply tfplan
```

Expect the plan to remove the services' `DATABASE_URL` and `REDIS_URL`, their access to the owner secret, and the old `travel-agent-redis-url` secret. **Revisions older than this cutover can no longer start**, so roll back by deploying a branch image again, not by routing traffic to an old revision.

### 2.7 Audit jobs

Each URL is its own secret, so the signer never receives the maintenance login.

```powershell
$SIGNPASS  = Read-Host "audit_signer password"
$MAINTPASS = Read-Host "audit_maintenance password"
"postgresql://audit_signer:$SIGNPASS@$NEONHOST/travel_agent?sslmode=require" |
  gcloud secrets versions add travel-agent-audit-signer-db-url --data-file=- --project $PROJECT
"postgresql://audit_maintenance:$MAINTPASS@$NEONHOST/travel_agent?sslmode=require" |
  gcloud secrets versions add travel-agent-audit-maintenance-db-url --data-file=- --project $PROJECT
Remove-Variable SIGNPASS, MAINTPASS
```

PowerShell adds a newline to piped text; the audit commands ignore it. The ops image must be built from a commit that includes that handling (section 2.3).

Set `audit_signing_key_version` to the current version number and `audit_signing_enabled = true`, then plan and apply.

### 2.8 Live verification

1. The services hold only the bundle. Expect `APP_SECRETS_JSON` and no `DATABASE_URL`:

   ```powershell
   gcloud run services describe flight-api --region $REGION --project $PROJECT --format="yaml(spec.template.spec.containers[0].env)"
   ```

2. `/ready` returns 200 on both service URLs (`terraform $TF output cloud_run_urls`), and a flight and a hotel search return data.
3. Connected as `travel_app_rt` (for example `docker run --rm -it postgres:16 psql "<url>"`), both of these fail with permission denied:

   ```sql
   DELETE FROM audit.events WHERE false;
   CREATE TABLE flight.rogue (x int);
   ```

4. Run both jobs. Expect `no new rows` (the services emit no audit events yet) and `no month to archive`:

   ```powershell
   gcloud run jobs execute audit-signer   --region $REGION --project $PROJECT --wait
   gcloud run jobs execute audit-archiver --region $REGION --project $PROJECT --wait
   gcloud scheduler jobs list --location $REGION --project $PROJECT
   ```

5. Confirm the signer cannot read the maintenance URL. Only `audit-archiver` may appear:

   ```powershell
   gcloud secrets get-iam-policy travel-agent-audit-maintenance-db-url --project $PROJECT
   ```

6. Count active secret versions (section 3).

A signed checkpoint, an export and a detach cannot be seen live until events exist. `tests/audit` covers them.

### Later schema changes

CD migrates: every deploy builds the ops image, points `db-migrate` at it and runs it before the APIs deploy ([TASK-0.9](../subprojects/sp00_platform_and_dx/TASK-0.9_cd_db_migrate_and_registry_cleanup.md)). Migrations must stay compatible with the running revision, because a rollback does not undo them.

### Pinning the audit jobs' image

CD does **not** update `audit-signer` or `audit-archiver`, and registry cleanup deletes old images. Do this before the first apply of the cleanup policy, and after any change to `common/audit/`, the audit schema or `security/*.pem`. `$TAG` is an ops image tag already in the registry (a commit SHA).

```powershell
gcloud artifacts docker tags add "$REPO/ops:$TAG" "$REPO/ops:audit-$TAG"
$DIGEST = gcloud artifacts docker images describe "$REPO/ops:$TAG" --format="value(image_summary.digest)"
"ops_image = `"$REPO/ops@$DIGEST`""   # put this line in terraform.tfvars, then plan and apply
```

After the jobs use the new digest, remove superseded `audit-` tags (`gcloud artifacts docker tags delete "$REPO/ops:audit-<old>"`) so cleanup can reclaim them.

## 3. Free tier: active secret versions

Six versions are free per billing account. **Disabled versions are still billed and count; only destroyed versions do not.** The steady state is five, one per secret in section 1, which leaves one free slot for a signing key rotation. After adding a version to any secret, destroy the one it replaces once nothing needs it.

```powershell
foreach ($s in gcloud secrets list --project $PROJECT --format="value(name)") {
  "$s"; gcloud secrets versions list $s --project $PROJECT --filter="state!=DESTROYED" --format="value(name,state)"
}
```

New service instances read `latest`. To pick up a changed bundle at once, deploy a new revision.

## 4. Routine key rotation

1. **Pin first.** Set `audit_signing_key_version` to the current version number in `terraform.tfvars` and apply. With `latest`, the next signer run would use the new key before its public key is deployed.
2. Generate the key:

   ```powershell
   python scripts/rotate_audit_key.py --dry-run
   python scripts/rotate_audit_key.py --project $PROJECT
   ```

3. Commit `security/audit-<key_id>.pem` through a pull request. Record the key ID and its secret version number there. **Keep every old public key.**
4. Build and push an ops image containing the new PEM (section 2.3, or the one CD built for the merge commit), then pin it (section 2, "Pinning the audit jobs' image").
5. Set `audit_signing_key_version` to the new version number, apply, and run the signer:

   ```powershell
   gcloud run jobs execute audit-signer --region $REGION --project $PROJECT --wait
   ```

6. Confirm the archive state is clean (section 5). **Do not continue if it is not.**
7. Destroy the retired version:

   ```powershell
   gcloud secrets versions destroy <old-version> --secret travel-agent-audit-signing-key --project $PROJECT
   ```

## 5. Clean archive state

Every `manifest.json` in the bucket must have a row in `audit.segments`, and the latest archiver execution must have succeeded.

```powershell
gcloud run jobs executions list --job audit-archiver --region $REGION --project $PROJECT --limit 3
gcloud storage ls "gs://$BUCKET/**/manifest.json"
```

```sql
SELECT month, row_count, verified_at, detached_at FROM audit.segments ORDER BY month;
```

## 6. Recovery: an export failed during or around a key rotation

**The crash window.** The export writes to two systems that cannot commit together. It uploads `events.ndjson.gz` and `manifest.json` to Cloud Storage, then records the segment in PostgreSQL. If it stops between the two, the bucket holds a manifest that PostgreSQL does not know about. Uploads use `if_generation_match=0` and the bucket has a retention policy, so the object cannot be replaced. A retry succeeds only if it produces the **same bytes**. A retry under a new key changes the manifest's `key_id` and signature, so it fails every time, and later months wait behind it.

**Rule: never destroy a retired `AUDIT_SIGNING_KEY` version while an archive job is failed or incomplete.**

1. Read `document.key_id` from the orphaned manifest and find that key's secret version in the rotation pull request:

   ```powershell
   gcloud storage cat "gs://$BUCKET/<YYYY-MM>/manifest.json"
   ```

2. Pin `audit_signing_key_version` to that version and apply. The signer also uses it until you unpin.
3. Retry with the **same ops image** as the failed run. Ed25519 signing is deterministic, but the compressed bytes can differ between builds or platforms, so do not retry from a workstation.

   ```powershell
   gcloud run jobs execute audit-archiver --region $REGION --project $PROJECT --wait
   ```

4. Confirm that the month now has a row in `audit.segments`.
5. Set `audit_signing_key_version` to the newest version number, apply, then destroy the old version.

If the old key is already destroyed or compromised, a retry cannot succeed. While the retention policy is **unlocked**, an administrator can remove it, delete the two orphaned objects (only for a month with **no** `audit.segments` row), and apply Terraform to restore it. Record who did this and why. With a locked policy the objects stay until retention expires.

## 7. Key compromise

1. Set `audit_signing_enabled = false` and apply. This removes both jobs' schedules and the jobs.
2. Record the key ID and the earliest time of possible compromise.
3. Rotate (section 4) and destroy the compromised version at once. This overrides the rule in section 6.
4. Verify (section 9). Treat checkpoints signed by that key after the recorded time as untrusted, and compare the database against checkpoints already in the bucket.
5. Keep the old public key: it is needed to verify history.

If a job itself was compromised, also reset the password of each login it could read (`audit_signer`; for the archiver also `audit_maintenance`) and add new versions of those URL secrets.

## 8. Partition and retention checks (monthly)

The archiver runs on the 2nd and archives only months that ended before the 30-day hot window, so a month stays in PostgreSQL for up to about 63 days. Run as the owner:

```sql
SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'audit.events'::regclass ORDER BY 1;
SELECT count(*) FROM audit.events WHERE tableoid = 'audit.events_default'::regclass;
SELECT pg_size_pretty(sum(pg_total_relation_size(inhrelid))) FROM pg_inherits
WHERE inhparent = 'audit.events'::regclass;
```

Expect partitions for the current and next two months, and zero rows in `events_default`. Rows there block creating and detaching that month's partition: escalate. Check the bucket policy:

```powershell
gcloud storage buckets describe "gs://$BUCKET" --format="yaml(retention_policy,lifecycle_config)"
```

**Archive lock warning:** `audit_archive_lock_retention = true` is irreversible. Objects, and therefore the bucket, cannot be deleted until retention expires. Set it only after section 2 has been verified. Even unlocked, `terraform destroy` fails on a non-empty bucket until an administrator removes the policy and empties it.

## 9. Manual export and verification

Export and verify one month without detaching it. Run it as the job, so the private key never reaches a workstation:

```powershell
gcloud run jobs execute audit-archiver --region $REGION --project $PROJECT --wait `
  --args="-m,common.audit,archive,--month,<YYYY-MM>,--no-detach,--archive-uri,gs://$BUCKET"
```

Never export production data to a local directory: the database would record that location as the archive.

Verify a downloaded segment (no database needed):

```powershell
gcloud storage cp --recursive "gs://$BUCKET/<YYYY-MM>" audit-archive/
python -m common.audit verify --archive audit-archive/<YYYY-MM>
```

Verify the live trail weekly (needs `AUDIT_SIGNER_DATABASE_URL`, `google-cloud-storage` and Google credentials). It records an `audit.verified` event unless `--no-record` is given:

```powershell
python -m common.audit verify --archive-uri "gs://$BUCKET"
```

## 10. Forensic queries

Create an investigator login once, as the owner. Use any long random string as the throwaway password, then reset it with Neon and allow the login:

```sql
CREATE ROLE audit_investigator NOLOGIN PASSWORD '<throwaway>' IN ROLE audit_reader;
-- neon roles reset-password audit_investigator --project-id <neon-project-id> --branch main
ALTER ROLE audit_investigator LOGIN;
```

Set `AUDIT_READER_DATABASE_URL` (that login) and `DATABASE_URL` (`travel_app_rt`). Every query is recorded as `audit.access`.

```powershell
python -m common.audit queries search --user-id <usr_id> --since 2026-12-01T00:00:00+00:00 --until 2026-12-02T00:00:00+00:00
python -m common.audit queries search --run-id <run_id>
python -m common.audit queries search --request-id <request_id>
python -m common.audit queries lineage --message-hash <hash>
```

Other filters: `--trace-id`, `--thread-id`, `--agent-id`, `--limit`. Identify yourself with `--user-id-investigator` and `--tenant-id-investigator`.

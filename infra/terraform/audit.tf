# -----------------------------------------------------------------------------
# Agent audit trail (SP00, TASK-0.7): archive bucket, secret containers, IAM, signer and archiver jobs.
#
# Secret VALUES are never managed here, so no private key or audit database URL reaches terraform.tfstate.
# Add versions out of band (the signing key with scripts/rotate_audit_key.py), then set
# audit_signing_enabled = true: a Cloud Run job cannot reference a secret that has no version.
# -----------------------------------------------------------------------------
locals {
  audit_bucket_name    = "${var.project_id}-audit-archive"
  audit_retention_days = var.audit_retention_months * 31

  audit_secret_ids = {
    signing_key    = google_secret_manager_secret.audit_signing_key.secret_id
    signer_db      = google_secret_manager_secret.audit_signer_db.secret_id
    maintenance_db = google_secret_manager_secret.audit_maintenance_db.secret_id
  }

  # Both jobs sign and read as audit_signer. Only the archiver gets the maintenance URL, so the signer cannot
  # detach or drop partitions.
  audit_job_secret_access = {
    "signer-signing_key"      = { account = "signer", secret = "signing_key" }
    "signer-signer_db"        = { account = "signer", secret = "signer_db" }
    "archiver-signing_key"    = { account = "archiver", secret = "signing_key" }
    "archiver-signer_db"      = { account = "archiver", secret = "signer_db" }
    "archiver-maintenance_db" = { account = "archiver", secret = "maintenance_db" }
  }

  # Schedules are UTC. The archiver runs on the 2nd, after the signer's run on the 1st has sealed the tail of
  # the month that just closed. The signer stays daily: a shorter interval would use up Neon's free compute.
  audit_jobs = {
    sign = {
      name     = "audit-signer"
      account  = "signer"
      schedule = "0 2 * * *"
      timeout  = "600s"
      retries  = 1
      args     = ["-m", "common.audit", "sign", "--archive-uri", "gs://${local.audit_bucket_name}"]
      # Env var name => secret.
      env = {
        AUDIT_SIGNING_KEY         = "signing_key"
        AUDIT_SIGNER_DATABASE_URL = "signer_db"
      }
    }
    archive = {
      name     = "audit-archiver"
      account  = "archiver"
      schedule = "0 6 2 * *"
      timeout  = "1800s"
      retries  = 0
      args = [
        "-m", "common.audit", "archive",
        "--archive-uri", "gs://${local.audit_bucket_name}",
        "--hot-days", tostring(var.audit_hot_days),
      ]
      env = {
        AUDIT_SIGNING_KEY              = "signing_key"
        AUDIT_SIGNER_DATABASE_URL      = "signer_db"
        AUDIT_MAINTENANCE_DATABASE_URL = "maintenance_db"
      }
    }
  }

  enabled_audit_jobs = { for key, job in local.audit_jobs : key => job if var.audit_signing_enabled }
}

resource "google_service_account" "audit" {
  for_each = toset(["signer", "archiver", "scheduler"])

  project      = var.project_id
  account_id   = "audit-${each.key}"
  display_name = "Audit trail ${each.key}"

  depends_on = [google_project_service.apis]
}

# -----------------------------------------------------------------------------
# Archive bucket
# -----------------------------------------------------------------------------
resource "google_storage_bucket" "audit_archive" {
  project                     = var.project_id
  name                        = local.audit_bucket_name
  location                    = var.audit_archive_region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Cloud Storage does not allow Object Versioning together with a retention policy. Retention is the
  # stronger guardrail: it blocks both deletion and overwrite until an object is old enough.
  versioning {
    enabled = false
  }

  # Locking is IRREVERSIBLE: the period can then never be shortened or removed.
  retention_policy {
    retention_period = local.audit_retention_days * 86400
    is_locked        = var.audit_archive_lock_retention
  }

  lifecycle_rule {
    condition {
      age = local.audit_retention_days + 1
    }

    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.apis]
}

# Create and read only. Neither role can delete or overwrite an object.
resource "google_storage_bucket_iam_member" "audit_archive" {
  for_each = {
    for pair in setproduct(["signer", "archiver"], ["roles/storage.objectCreator", "roles/storage.objectViewer"]) :
    "${pair[0]}-${pair[1]}" => { account = pair[0], role = pair[1] }
  }

  bucket = google_storage_bucket.audit_archive.name
  role   = each.value.role
  member = "serviceAccount:${google_service_account.audit[each.value.account].email}"
}

# -----------------------------------------------------------------------------
# Secret containers and per-secret access
# -----------------------------------------------------------------------------
# Standalone, so that key rotation never touches database credentials.
resource "google_secret_manager_secret" "audit_signing_key" {
  project   = var.project_id
  secret_id = "travel-agent-audit-signing-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Connection URL of the audit_signer login.
resource "google_secret_manager_secret" "audit_signer_db" {
  project   = var.project_id
  secret_id = "travel-agent-audit-signer-db-url"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# Connection URL of the audit_maintenance login. Archiver only.
resource "google_secret_manager_secret" "audit_maintenance_db" {
  project   = var.project_id
  secret_id = "travel-agent-audit-maintenance-db-url"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "audit_access" {
  for_each = local.audit_job_secret_access

  project   = var.project_id
  secret_id = local.audit_secret_ids[each.value.secret]
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.audit[each.value.account].email}"
}

# -----------------------------------------------------------------------------
# Cloud Run jobs and their schedules (2 of the 3 free Cloud Scheduler jobs per billing account)
# -----------------------------------------------------------------------------
resource "google_cloud_run_v2_job" "audit" {
  for_each = local.enabled_audit_jobs

  project             = var.project_id
  name                = each.value.name
  location            = var.region
  deletion_protection = var.deletion_protection

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.audit[each.value.account].email
      max_retries     = each.value.retries
      timeout         = each.value.timeout

      containers {
        image   = var.ops_image
        command = ["python"]
        args    = each.value.args

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = each.value.env

          content {
            name = env.key

            value_source {
              secret_key_ref {
                secret  = local.audit_secret_ids[env.value]
                version = env.value == "signing_key" ? var.audit_signing_key_version : "latest"
              }
            }
          }
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = var.ops_image != ""
      error_message = "Set ops_image to an image built from ops/Dockerfile."
    }
  }

  depends_on = [
    google_project_service.apis,
    google_secret_manager_secret_iam_member.audit_access,
    google_storage_bucket_iam_member.audit_archive,
  ]
}

resource "google_cloud_run_v2_job_iam_member" "audit_scheduler" {
  for_each = local.enabled_audit_jobs

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.audit[each.key].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.audit["scheduler"].email}"
}

resource "google_cloud_scheduler_job" "audit" {
  for_each = local.enabled_audit_jobs

  project          = var.project_id
  region           = var.region
  name             = "${each.value.name}-schedule"
  schedule         = each.value.schedule
  time_zone        = "Etc/UTC"
  attempt_deadline = "180s"

  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.audit[each.key].name}:run"

    oauth_token {
      service_account_email = google_service_account.audit["scheduler"].email
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.audit_scheduler]
}

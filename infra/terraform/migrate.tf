# -----------------------------------------------------------------------------
# Schema migration job: the only thing that changes the database structure (python -m ops.migrate).
#
# Its identity can read one secret, the Neon owner's direct connection string, and nothing else. CD points the job at
# the ops image of the commit being deployed and runs it before the API deploys (TASK-0.9). The deployer can therefore
# run code as this identity: whoever can merge to the deploy branch effectively has owner access to the database.
# -----------------------------------------------------------------------------
resource "google_service_account" "migrator" {
  project      = var.project_id
  account_id   = "db-migrator"
  display_name = "Database schema migration job"

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "migrator_database_url" {
  count = var.enable_neon ? 1 : 0

  project   = var.project_id
  secret_id = google_secret_manager_secret.database_url[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.migrator.email}"
}

resource "google_cloud_run_v2_job" "migrate" {
  count = var.enable_neon && var.ops_image != "" ? 1 : 0

  project             = var.project_id
  name                = "db-migrate"
  location            = var.region
  deletion_protection = var.deletion_protection

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.migrator.email
      max_retries     = 0
      timeout         = "900s"

      containers {
        image   = var.ops_image
        command = ["python"]
        args    = ["-m", "ops.migrate"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        env {
          name = "MIGRATION_DATABASE_URL"

          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.database_url[0].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  lifecycle {
    # The CD pipeline owns the image (var.ops_image only seeds a new job), so an apply does not revert it.
    ignore_changes = [
      client,
      client_version,
      template[0].template[0].containers[0].image,
    ]
  }

  depends_on = [
    google_project_service.apis,
    google_secret_manager_secret_iam_member.migrator_database_url,
    google_secret_manager_secret_version.database_url,
  ]
}

# Update and execute this one job, and act as its identity. No project-level role and no secret access.
resource "google_cloud_run_v2_job_iam_member" "deployer_run_developer_migrate" {
  count = var.enable_neon && var.ops_image != "" ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.migrate[0].name
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_service_account_iam_member" "deployer_acts_as_migrator" {
  count = var.enable_neon && var.ops_image != "" ? 1 : 0

  service_account_id = google_service_account.migrator.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer.email}"
}

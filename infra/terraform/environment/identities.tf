# One service account per workload, each granted only what it uses (P10-03).

locals {
  runtime_accounts = {
    api    = "API service and migration job"
    worker = "Celery worker pool"
    ui     = "UI service"
    erp    = "Mock ERP service"
    state  = "Redis and Qdrant VM"
  }

  # Which secret each workload may read.
  backend_secrets = [
    "database-url", "redis-url", "qdrant-api-key", "jwt-secret-key", "metrics-token",
    "erp-api-key", "gemini-api-key", "jina-api-key",
  ]
  secret_access = merge(
    { for s in local.backend_secrets : "api/${s}" => { account = "api", secret = s } },
    { for s in local.backend_secrets : "worker/${s}" => { account = "worker", secret = s } },
    {
      "erp/erp-api-key"      = { account = "erp", secret = "erp-api-key" }
      "state/redis-password" = { account = "state", secret = "redis-password" }
      "state/qdrant-api-key" = { account = "state", secret = "qdrant-api-key" }
    },
  )
}

resource "google_service_account" "runtime" {
  for_each     = local.runtime_accounts
  account_id   = "${local.name}-${each.key}"
  display_name = "NexusAI ${var.environment}: ${each.value}"
}

resource "google_secret_manager_secret_iam_member" "access" {
  for_each  = local.secret_access
  secret_id = local.secret_ids[each.value.secret]
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.runtime[each.value.account].member
}

resource "google_storage_bucket_iam_member" "uploads" {
  for_each = toset(["api", "worker"])
  bucket   = google_storage_bucket.uploads.name
  role     = "roles/storage.objectUser"
  member   = google_service_account.runtime[each.key].member
}

resource "google_project_iam_member" "state_logs" {
  for_each = toset(["roles/logging.logWriter", "roles/monitoring.metricWriter"])
  project  = var.project_id
  role     = each.key
  member   = google_service_account.runtime["state"].member
}

# ---- the deploy workflow: this environment's workloads only -------------------------------------
resource "google_service_account_iam_member" "deployer_acts_as" {
  for_each           = toset(["api", "worker", "ui", "erp"])
  service_account_id = google_service_account.runtime[each.key].name
  role               = "roles/iam.serviceAccountUser"
  member             = local.deployer
}

resource "google_cloud_run_v2_service_iam_member" "deployer" {
  for_each = local.services
  name     = each.value
  location = var.region
  role     = "roles/run.developer"
  member   = local.deployer
}

resource "google_cloud_run_v2_job_iam_member" "deployer" {
  name     = google_cloud_run_v2_job.migrate.name
  location = var.region
  role     = "roles/run.developer"
  member   = local.deployer
}

resource "google_cloud_run_v2_worker_pool_iam_member" "deployer" {
  name     = google_cloud_run_v2_worker_pool.worker.name
  location = var.region
  role     = "roles/run.developer"
  member   = local.deployer
}

# One NexusAI environment (P10-03, ADR-0017, ADR-0018): Cloud Run services for the API and UI
# (and the mock ERP for demos), a Cloud Run worker pool for Celery, a Cloud Run job for
# migrations, Cloud SQL, Redis and Qdrant on a small VM, and an upload bucket.

data "google_project" "this" {}

locals {
  name   = "nexusai-${var.environment}"
  zone   = "${var.region}-b"
  labels = { app = "nexusai", environment = var.environment }

  # The deploy workflow's identity for this environment, created in ../shared.
  deployer = "serviceAccount:nexusai-deploy-${var.environment}@${var.project_id}.iam.gserviceaccount.com"

  # Cloud Run needs an image to create a service; the deploy workflow replaces these with the
  # real digests, and Terraform ignores the image from then on.
  placeholder_service_image = "us-docker.pkg.dev/cloudrun/container/hello"
  placeholder_job_image     = "us-docker.pkg.dev/cloudrun/container/job"
  placeholder_worker_image  = "us-docker.pkg.dev/cloudrun/container/worker-pool"
}

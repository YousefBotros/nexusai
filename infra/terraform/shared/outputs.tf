# These become GitHub variables (docs/deployment.md): none of them is a secret.

output "workload_identity_provider" {
  description = "GCP_WIF_PROVIDER"
  value       = google_iam_workload_identity_pool_provider.github.name
}

output "deployer_service_accounts" {
  description = "GCP_DEPLOY_SA, per GitHub environment"
  value       = { for env, sa in google_service_account.deployer : env => sa.email }
}

output "registry" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

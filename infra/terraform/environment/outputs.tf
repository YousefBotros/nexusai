output "api_url" {
  value = google_cloud_run_v2_service.api.uri
}

output "ui_url" {
  value = google_cloud_run_v2_service.ui.uri
}

output "mock_erp_url" {
  value = var.mock_erp ? google_cloud_run_v2_service.mock_erp[0].uri : null
}

output "uploads_bucket" {
  value = google_storage_bucket.uploads.name
}

output "database_instance" {
  value = google_sql_database_instance.this.name
}

output "provider_key_secrets" {
  description = "Add the real Gemini and Jina keys as new versions of these (docs/deployment.md)."
  value       = { for k in local.external_secrets : k => local.secret_ids[k] }
}

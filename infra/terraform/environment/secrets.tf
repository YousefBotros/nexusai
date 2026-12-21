# Secrets (P10-03). Generated ones are created here and live in Secret Manager and in the
# Terraform state, which is why the state bucket is private and versioned. The provider keys
# (Gemini, Jina) are never seen by Terraform: it creates the secret with a placeholder, and
# the owner adds the real value as a new version (docs/deployment.md). Every reader uses
# "latest", so rotating a secret is a new version plus a new revision.

resource "random_password" "generated" {
  for_each = toset(["db", "redis", "qdrant", "jwt", "metrics", "erp"]) # names only: not sensitive
  length   = 48
  special  = false # they go into URLs and config files
}

locals {
  generated_secrets = {
    "database-url"   = "postgresql+asyncpg://${google_sql_user.app.name}:${random_password.generated["db"].result}@${google_sql_database_instance.this.private_ip_address}:5432/${google_sql_database.app.name}?ssl=require"
    "redis-url"      = "redis://:${random_password.generated["redis"].result}@${google_compute_address.state.address}:6379/0"
    "redis-password" = random_password.generated["redis"].result
    "qdrant-api-key" = random_password.generated["qdrant"].result
    "jwt-secret-key" = random_password.generated["jwt"].result
    "metrics-token"  = random_password.generated["metrics"].result
    "erp-api-key"    = random_password.generated["erp"].result
  }

  external_secrets = toset(["gemini-api-key", "jina-api-key"])
}

# for_each needs keys Terraform may show; the values are sensitive, so the names are listed.
locals {
  generated_secret_names = toset([
    "database-url", "redis-url", "redis-password", "qdrant-api-key", "jwt-secret-key",
    "metrics-token", "erp-api-key",
  ])
}

resource "google_secret_manager_secret" "generated" {
  for_each  = local.generated_secret_names
  secret_id = "${local.name}-${each.key}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "generated" {
  for_each    = local.generated_secret_names
  secret      = google_secret_manager_secret.generated[each.key].id
  secret_data = local.generated_secrets[each.key]
}

resource "google_secret_manager_secret" "external" {
  for_each  = local.external_secrets
  secret_id = "${local.name}-${each.key}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "external_placeholder" {
  for_each    = local.external_secrets
  secret      = google_secret_manager_secret.external[each.key].id
  secret_data = "unset"
  lifecycle {
    ignore_changes = [secret_data]
  }
}

locals {
  secret_ids = merge(
    { for k, s in google_secret_manager_secret.generated : k => s.secret_id },
    { for k, s in google_secret_manager_secret.external : k => s.secret_id },
  )
}

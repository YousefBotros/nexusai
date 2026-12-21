# Project-wide resources (P10-03, ADR-0018): applied once, before any environment.

data "google_project" "this" {}

locals {
  services = [
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
    "storage.googleapis.com",
    "sts.googleapis.com",
  ]

  # GitHub environment name -> deployer. Production's deployer can be used only from a job in
  # the `production` environment, which waits for the required reviewer.
  deployers = {
    staging    = "staging"
    production = "prod"
  }
}

resource "google_project_service" "apis" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

# ---- images -----------------------------------------------------------------------------------
resource "google_artifact_registry_repository" "images" {
  location      = var.region
  repository_id = "nexusai"
  description   = "NexusAI images, pushed by the deploy workflow by digest."
  format        = "DOCKER"

  docker_config {
    immutable_tags = true # a tag is a commit sha: it never moves
  }

  cleanup_policy_dry_run = false
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = var.image_keep_count
    }
  }
  cleanup_policies {
    id     = "delete-older"
    action = "DELETE"
    condition {
      older_than = "1209600s" # 14 days, for whatever the keep rule does not cover
    }
  }

  depends_on = [google_project_service.apis]
}

# ---- GitHub Actions identity (Workload Identity Federation: no keys) --------------------------
resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github-actions"
  display_name              = "GitHub Actions"
  depends_on                = [google_project_service.apis]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub OIDC"

  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository"    = "assertion.repository"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.environment"   = "assertion.environment"
    "attribute.ref"           = "assertion.ref"
  }

  # Only this repository, and only workflows running from main: a pull request or another
  # branch cannot obtain a token at all.
  attribute_condition = join(" && ", [
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.repository == '${var.github_repository}'",
    "assertion.ref == 'refs/heads/main'",
  ])

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "deployer" {
  for_each     = local.deployers
  account_id   = "nexusai-deploy-${each.value}"
  display_name = "NexusAI deployer (${each.key})"
  description  = "Used by the deploy workflow in the GitHub ${each.key} environment."
}

resource "google_service_account_iam_member" "deployer_federation" {
  for_each           = local.deployers
  service_account_id = google_service_account.deployer[each.key].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.environment/${each.key}"
}

# Only staging's deployer pushes; production deploys the digests staging already ran.
resource "google_artifact_registry_repository_iam_member" "staging_pushes" {
  repository = google_artifact_registry_repository.images.name
  location   = var.region
  role       = "roles/artifactregistry.writer"
  member     = google_service_account.deployer["staging"].member
}

resource "google_artifact_registry_repository_iam_member" "production_reads" {
  repository = google_artifact_registry_repository.images.name
  location   = var.region
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.deployer["production"].member
}

# ---- spending -----------------------------------------------------------------------------------
resource "google_monitoring_notification_channel" "owner" {
  display_name = "NexusAI owner"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }
  depends_on = [google_project_service.apis]
}

# A budget alerts; it does not stop spending. The daily provider token caps
# (GEMINI_DAILY_TOKEN_CAP, JINA_DAILY_TOKEN_CAP) and the instance limits are what bound cost.
resource "google_billing_budget" "monthly" {
  billing_account = var.billing_account
  display_name    = "NexusAI monthly"

  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
  }

  amount {
    specified_amount {
      currency_code = var.budget_currency
      units         = tostring(var.budget_amount)
    }
  }

  dynamic "threshold_rules" {
    for_each = [0.5, 0.9, 1.0]
    content {
      threshold_percent = threshold_rules.value
    }
  }
  threshold_rules {
    threshold_percent = 1.0
    spend_basis       = "FORECASTED_SPEND"
  }

  all_updates_rule {
    monitoring_notification_channels = [google_monitoring_notification_channel.owner.id]
    disable_default_iam_recipients   = false
  }

  depends_on = [google_project_service.apis]
}

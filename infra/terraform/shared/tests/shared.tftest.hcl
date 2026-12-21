# terraform test with a mocked provider (P10-03).

mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "123456789" }
  }
  mock_resource "google_service_account" {
    defaults = {
      name   = "projects/p/serviceAccounts/sa@p.iam.gserviceaccount.com"
      email  = "sa@p.iam.gserviceaccount.com"
      member = "serviceAccount:sa@p.iam.gserviceaccount.com"
    }
  }
  mock_resource "google_iam_workload_identity_pool" {
    defaults = { name = "projects/123456789/locations/global/workloadIdentityPools/github-actions" }
  }
}

variables {
  project_id           = "p"
  github_repository    = "owner/nexusai"
  github_repository_id = "42"
  billing_account      = "000000-000000-000000"
  alert_email          = "owner@example.com"
}

run "only_main_of_this_repository_gets_tokens" {
  command = apply

  assert {
    condition = (
      strcontains(google_iam_workload_identity_pool_provider.github.attribute_condition, "assertion.repository_id == '42'") &&
      strcontains(google_iam_workload_identity_pool_provider.github.attribute_condition, "assertion.ref == 'refs/heads/main'")
    )
    error_message = "the provider admits only this repository's main branch"
  }
}

run "each_deployer_is_bound_to_its_github_environment" {
  command = apply

  assert {
    condition     = endswith(google_service_account_iam_member.deployer_federation["production"].member, "/attribute.environment/production")
    error_message = "production's deployer only from the production environment"
  }
  assert {
    condition     = endswith(google_service_account_iam_member.deployer_federation["staging"].member, "/attribute.environment/staging")
    error_message = "staging's deployer only from the staging environment"
  }
  assert {
    condition     = google_artifact_registry_repository_iam_member.production_reads.role == "roles/artifactregistry.reader"
    error_message = "production does not push images"
  }
}

run "image_tags_never_move" {
  command = apply

  assert {
    condition     = google_artifact_registry_repository.images.docker_config[0].immutable_tags
    error_message = "a tag is a commit"
  }
}

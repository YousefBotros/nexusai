# terraform test with mocked providers (P10-03): no cloud, no credentials. Runs the real
# configuration logic: parking, single-instance limits, identity and secret wiring.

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
  mock_data "google_compute_image" {
    defaults = { self_link = "projects/cos-cloud/global/images/cos-stable-0" }
  }
  mock_resource "google_cloud_run_v2_service" {
    defaults = { uri = "https://service.example.run.app" }
  }
  mock_resource "google_sql_database_instance" {
    defaults = { private_ip_address = "10.30.0.3" }
  }
  mock_resource "google_compute_network" {
    defaults = { id = "projects/p/global/networks/nexusai-staging" }
  }
  mock_resource "google_compute_address" {
    defaults = { address = "10.10.0.5" }
  }
  mock_resource "google_secret_manager_secret" {
    defaults = { secret_id = "nexusai-staging-secret" }
  }
}

mock_provider "random" {}

variables {
  project_id  = "p"
  environment = "staging"
  subnet_cidr = "10.10.0.0/24"
  alert_email = "owner@example.com"
}

run "a_running_environment" {
  command = apply

  assert {
    condition     = google_cloud_run_v2_worker_pool.worker.scaling[0].manual_instance_count == 1
    error_message = "one worker, which runs the dispatcher"
  }
  assert {
    condition     = google_sql_database_instance.this.settings[0].activation_policy == "ALWAYS"
    error_message = "the database runs"
  }
  assert {
    condition     = google_compute_instance.state.desired_status == "RUNNING"
    error_message = "the state VM runs"
  }
  assert {
    condition     = google_cloud_run_v2_service.ui.template[0].scaling[0].max_instance_count == 1
    error_message = "the UI keeps sessions in memory: one instance at most"
  }
  assert {
    condition = anytrue([
      for e in google_cloud_run_v2_service.api.template[0].containers[0].env :
      e.name == "TRUSTED_PROXY_HOPS" && e.value == "1"
    ])
    error_message = "the API counts sign-in attempts per real caller behind Cloud Run"
  }
  assert {
    condition = anytrue([
      for e in google_cloud_run_v2_worker_pool.worker.template[0].containers[0].env :
      e.name == "WORKER_BEAT" && e.value == "1"
    ])
    error_message = "the worker runs the periodic dispatcher"
  }
  assert {
    condition     = google_cloud_run_v2_service.api.template[0].vpc_access[0].egress == "PRIVATE_RANGES_ONLY"
    error_message = "only private traffic goes through the VPC; provider calls leave directly"
  }
  assert {
    condition     = length(google_compute_instance.state.network_interface[0].access_config) == 0
    error_message = "the state VM has no public address"
  }
  assert {
    condition     = google_storage_bucket.uploads.public_access_prevention == "enforced"
    error_message = "uploads are never public"
  }
  assert {
    condition     = google_sql_database_instance.this.settings[0].ip_configuration[0].ipv4_enabled == false
    error_message = "the database has no public address"
  }
  assert {
    condition     = google_sql_database_instance.this.settings[0].ip_configuration[0].ssl_mode == "ENCRYPTED_ONLY"
    error_message = "the database refuses unencrypted connections"
  }
  assert {
    condition     = google_cloud_run_v2_job.migrate.template[0].template[0].vpc_access[0].egress == "PRIVATE_RANGES_ONLY"
    error_message = "the migration job reaches the private database through the VPC"
  }
}

run "secrets_reach_only_the_workloads_that_use_them" {
  command = apply

  assert {
    condition = toset([for k, m in google_secret_manager_secret_iam_member.access : k if startswith(k, "state/")]) == toset([
      "state/redis-password", "state/qdrant-api-key",
    ])
    error_message = "the state VM reads only the Redis password and the Qdrant key"
  }
  assert {
    condition     = toset([for k, m in google_secret_manager_secret_iam_member.access : k if startswith(k, "erp/")]) == toset(["erp/erp-api-key"])
    error_message = "the mock ERP reads only its key"
  }
  assert {
    condition     = length([for k, m in google_secret_manager_secret_iam_member.access : k if startswith(k, "ui/")]) == 0
    error_message = "the UI reads no secret"
  }
  assert {
    condition     = alltrue([for v in google_secret_manager_secret_version.external_placeholder : v.secret_data == "unset"])
    error_message = "Terraform never holds the provider keys: placeholders only"
  }
}

run "the_deployer_reaches_only_this_environment" {
  command = apply

  assert {
    condition = alltrue([
      for m in google_cloud_run_v2_service_iam_member.deployer :
      m.member == "serviceAccount:nexusai-deploy-staging@p.iam.gserviceaccount.com"
    ])
    error_message = "staging's services are deployed by staging's deployer"
  }
  assert {
    condition     = google_cloud_run_v2_worker_pool_iam_member.deployer.member == "serviceAccount:nexusai-deploy-staging@p.iam.gserviceaccount.com"
    error_message = "and its worker pool"
  }
}

run "a_parked_environment_stops_what_bills_by_the_hour" {
  command = apply
  variables {
    parked = true
  }

  assert {
    condition     = google_cloud_run_v2_worker_pool.worker.scaling[0].manual_instance_count == 0
    error_message = "the worker stops"
  }
  assert {
    condition     = google_sql_database_instance.this.settings[0].activation_policy == "NEVER"
    error_message = "the database stops"
  }
  assert {
    condition     = google_compute_instance.state.desired_status == "TERMINATED"
    error_message = "the state VM stops"
  }
  assert {
    condition     = google_monitoring_alert_policy.api_down.enabled == false
    error_message = "a parked API is not an outage"
  }
}

run "without_the_mock_erp_the_real_one_is_used" {
  command = apply
  variables {
    mock_erp     = false
    erp_base_url = "https://erp.example.com"
  }

  assert {
    condition     = length(google_cloud_run_v2_service.mock_erp) == 0
    error_message = "no mock ERP"
  }
  assert {
    condition = anytrue([
      for e in google_cloud_run_v2_service.api.template[0].containers[0].env :
      e.name == "ERP_BASE_URL" && e.value == "https://erp.example.com"
    ])
    error_message = "the API calls the configured ERP"
  }
}

run "registration_is_closed_unless_asked_for" {
  command = apply

  assert {
    condition = anytrue([
      for e in google_cloud_run_v2_service.api.template[0].containers[0].env :
      e.name == "REGISTRATION_ENABLED" && e.value == "false"
    ])
    error_message = "the API is told sign-up is closed"
  }
}

run "uploads_are_writable_by_the_images_user" {
  command = apply

  assert {
    condition = alltrue([
      for v in concat(google_cloud_run_v2_service.api.template[0].volumes, google_cloud_run_v2_worker_pool.worker.template[0].volumes) :
      v.gcs[0].mount_options == tolist(["uid=10001", "gid=10001"]) if length(v.gcs) > 0
    ])
    error_message = "the upload mount belongs to uid 10001, the user the images run as"
  }
}

run "the_pools_fit_the_database" {
  command = apply
  variables {
    api_max_instances = 3
  }

  assert {
    condition = (
      # API instances + worker (2 children + the parent) + migration job, 5 each at most
      (3 + 3 + 1) * 5 <= tonumber(one([for f in google_sql_database_instance.this.settings[0].database_flags : f.value if f.name == "max_connections"]))
    )
    error_message = "max_connections covers every pool at its worst"
  }
  assert {
    condition = anytrue([
      for e in google_cloud_run_v2_service.api.template[0].containers[0].env :
      e.name == "DB_POOL_SIZE" && e.value == "3"
    ])
    error_message = "the API's pool is sized for the database"
  }
}

run "prod_is_protected" {
  command = apply
  variables {
    environment = "prod"
    subnet_cidr = "10.20.0.0/24"
  }

  assert {
    condition     = google_sql_database_instance.this.deletion_protection && google_cloud_run_v2_service.api.deletion_protection
    error_message = "deletion protection is on by default"
  }
}

run "a_second_worker_is_refused" {
  command = plan
  variables {
    worker_instances = 2
  }
  expect_failures = [var.worker_instances]
}

run "a_second_ui_instance_is_refused" {
  command = plan
  variables {
    ui_min_instances = 2
  }
  expect_failures = [var.ui_min_instances]
}

run "an_unknown_environment_is_refused" {
  command = plan
  variables {
    environment = "dev"
  }
  expect_failures = [var.environment]
}

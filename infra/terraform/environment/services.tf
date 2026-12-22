# The workloads. Terraform owns their configuration; the deploy workflow owns their images
# and traffic (ignore_changes below), so the two never undo each other.

locals {
  erp_base_url = var.erp_base_url != "" ? var.erp_base_url : (
    var.mock_erp ? google_cloud_run_v2_service.mock_erp[0].uri : ""
  )

  backend_env = merge({
    APP_ENV                = "prod"
    LOG_LEVEL              = "INFO"
    SECURITY_STATE_BACKEND = "redis"
    STORAGE_ROOT           = "/data/storage"
    QDRANT_URL             = "http://${google_compute_address.state.address}:6333"
    ERP_BASE_URL           = local.erp_base_url
    GEMINI_DAILY_TOKEN_CAP = tostring(var.gemini_daily_token_cap)
    JINA_DAILY_TOKEN_CAP   = tostring(var.jina_daily_token_cap)
    REGISTRATION_ENABLED   = tostring(var.registration_enabled)
    # Per process: at most 5 connections. Worst case about 31 (3 API instances, the worker's
    # processes, the migration job) against db_max_connections (50).
    DB_POOL_SIZE    = "3"
    DB_MAX_OVERFLOW = "2"
  }, var.extra_env)

  backend_secret_env = {
    DATABASE_URL   = local.secret_ids["database-url"]
    REDIS_URL      = local.secret_ids["redis-url"]
    QDRANT_API_KEY = local.secret_ids["qdrant-api-key"]
    JWT_SECRET_KEY = local.secret_ids["jwt-secret-key"]
    METRICS_TOKEN  = local.secret_ids["metrics-token"]
    ERP_API_KEY    = local.secret_ids["erp-api-key"]
    GEMINI_API_KEY = local.secret_ids["gemini-api-key"]
    JINA_API_KEY   = local.secret_ids["jina-api-key"]
  }

  services = merge(
    { api = "${local.name}-api", ui = "${local.name}-ui" },
    var.mock_erp ? { "mock-erp" = "${local.name}-mock-erp" } : {},
  )
}

# ---- API ------------------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "api" {
  name                = local.services["api"]
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = var.deletion_protection
  labels              = local.labels

  template {
    service_account = google_service_account.runtime["api"].email
    timeout         = "60s"

    scaling {
      min_instance_count = var.parked ? 0 : var.api_min_instances
      max_instance_count = var.api_max_instances
    }

    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"
      network_interfaces {
        network    = google_compute_network.this.id
        subnetwork = google_compute_subnetwork.this.id
      }
    }

    volumes {
      name = "uploads"
      gcs {
        bucket = google_storage_bucket.uploads.name
        # The images run as uid 10001 (infra/docker/Dockerfile); without these the mount is
        # root's and uploads cannot be written.
        mount_options = ["uid=10001", "gid=10001"]
      }
    }

    containers {
      image = local.placeholder_service_image
      ports {
        container_port = 8080
      }
      resources {
        limits            = { cpu = "1", memory = "1Gi" }
        cpu_idle          = true # billed per request, not per instance-hour
        startup_cpu_boost = true
      }

      env {
        name  = "TRUSTED_PROXY_HOPS"
        value = "1" # Cloud Run's front end appends the caller to X-Forwarded-For
      }
      dynamic "env" {
        for_each = local.backend_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.backend_secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }

      volume_mounts {
        name       = "uploads"
        mount_path = "/data/storage"
      }

      startup_probe {
        http_get {
          path = "/health/live"
        }
        period_seconds    = 3
        failure_threshold = 20
      }
      liveness_probe {
        http_get {
          path = "/health/live"
        }
        period_seconds = 30
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image, client, client_version, traffic, template[0].revision,
    ]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.access,
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_version.external_placeholder,
  ]
}

# ---- UI --------------------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "ui" {
  name                = local.services["ui"]
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = var.deletion_protection
  labels              = local.labels

  template {
    service_account = google_service_account.runtime["ui"].email
    # Sessions live in process memory (apps/ui/sessions.py): exactly one instance, ever.
    scaling {
      min_instance_count = var.parked ? 0 : var.ui_min_instances
      max_instance_count = 1
    }

    containers {
      image = local.placeholder_service_image
      ports {
        container_port = 8080
      }
      resources {
        limits   = { cpu = "1", memory = "512Mi" }
        cpu_idle = true
      }
      env {
        name  = "UI_ENV"
        value = "prod"
      }
      env {
        name  = "UI_API_BASE_URL"
        value = google_cloud_run_v2_service.api.uri
      }
      env {
        name  = "UI_COOKIE_SECURE"
        value = "true"
      }
      startup_probe {
        http_get {
          path = "/health/live"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image, client, client_version, traffic, template[0].revision,
    ]
  }
}

# ---- mock ERP (demos) ---------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "mock_erp" {
  count               = var.mock_erp ? 1 : 0
  name                = local.services["mock-erp"]
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL" # every request needs the ERP API key
  deletion_protection = var.deletion_protection
  labels              = local.labels

  template {
    service_account = google_service_account.runtime["erp"].email
    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }
    containers {
      image = local.placeholder_service_image
      ports {
        container_port = 8080
      }
      resources {
        limits   = { cpu = "1", memory = "512Mi" }
        cpu_idle = true
      }
      env {
        name = "MOCK_ERP_API_KEYS"
        value_source {
          secret_key_ref {
            secret  = local.secret_ids["erp-api-key"]
            version = "latest"
          }
        }
      }
      startup_probe {
        http_get {
          path = "/health"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image, client, client_version, traffic, template[0].revision,
    ]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.access,
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_version.external_placeholder,
  ]
}

# Anyone may reach the API, UI and mock ERP; each authenticates every request itself.
resource "google_cloud_run_v2_service_iam_member" "public" {
  for_each = local.services
  name     = each.value
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"

  depends_on = [
    google_cloud_run_v2_service.api, google_cloud_run_v2_service.ui, google_cloud_run_v2_service.mock_erp,
  ]
}

# ---- migrations ------------------------------------------------------------------------------------
resource "google_cloud_run_v2_job" "migrate" {
  name                = "${local.name}-migrate"
  location            = var.region
  deletion_protection = var.deletion_protection
  labels              = local.labels

  template {
    task_count = 1
    template {
      service_account = google_service_account.runtime["api"].email
      max_retries     = 0 # a failed migration needs a person, not a retry
      timeout         = "600s"

      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = google_compute_network.this.id
          subnetwork = google_compute_subnetwork.this.id
        }
      }

      containers {
        image   = local.placeholder_job_image
        command = ["alembic"]
        args    = ["upgrade", "head"]

        env {
          name  = "APP_ENV"
          value = "prod"
        }
        env {
          name  = "SECURITY_STATE_BACKEND"
          value = "redis"
        }
        dynamic "env" {
          # Settings validation in prod needs the JWT key even here.
          for_each = { DATABASE_URL = "database-url", JWT_SECRET_KEY = "jwt-secret-key" }
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = local.secret_ids[env.value]
                version = "latest"
              }
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.access,
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_version.external_placeholder,
  ]
}

# ---- worker (ADR-0017) --------------------------------------------------------------------------
resource "google_cloud_run_v2_worker_pool" "worker" {
  name                = "${local.name}-worker"
  location            = var.region
  deletion_protection = var.deletion_protection
  labels              = local.labels

  scaling {
    scaling_mode          = "MANUAL"
    manual_instance_count = var.parked ? 0 : var.worker_instances
  }

  template {
    service_account = google_service_account.runtime["worker"].email

    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"
      network_interfaces {
        network    = google_compute_network.this.id
        subnetwork = google_compute_subnetwork.this.id
      }
    }

    volumes {
      name = "uploads"
      gcs {
        bucket = google_storage_bucket.uploads.name
        # The images run as uid 10001 (infra/docker/Dockerfile); without these the mount is
        # root's and uploads cannot be written.
        mount_options = ["uid=10001", "gid=10001"]
      }
    }

    containers {
      image = local.placeholder_worker_image
      resources {
        limits = { cpu = var.worker_cpu, memory = var.worker_memory }
      }

      env {
        name  = "WORKER_BEAT"
        value = "1" # the only worker runs the periodic dispatcher (ADR-0017)
      }
      env {
        name  = "CELERY_CONCURRENCY"
        value = "2"
      }
      dynamic "env" {
        for_each = local.backend_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.backend_secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }

      volume_mounts {
        name       = "uploads"
        mount_path = "/data/storage"
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image, client, client_version, instance_splits, template[0].revision,
    ]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.access,
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_version.external_placeholder,
  ]
}

# Cloud SQL for PostgreSQL 16 (ADR-0018). Private IP only, inside the environment's network
# (Private Services Access): it has no public address at all. Cloud Run reaches it through
# Direct VPC egress, over TLS (the server refuses anything else).

resource "google_compute_global_address" "sql_range" {
  name          = "${local.name}-sql"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 24
  network       = google_compute_network.this.id
}

resource "google_service_networking_connection" "sql" {
  network                 = google_compute_network.this.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.sql_range.name]
}

resource "google_sql_database_instance" "this" {
  name                = local.name
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = var.deletion_protection

  settings {
    edition                     = "ENTERPRISE"
    tier                        = var.db_tier
    availability_type           = "ZONAL"
    activation_policy           = var.parked ? "NEVER" : "ALWAYS"
    disk_type                   = "PD_SSD"
    disk_size                   = var.db_disk_gb
    disk_autoresize             = true
    deletion_protection_enabled = var.deletion_protection

    ip_configuration {
      ipv4_enabled                                  = false
      private_network                               = google_compute_network.this.id
      enable_private_path_for_google_cloud_services = true
      ssl_mode                                      = "ENCRYPTED_ONLY"
    }

    backup_configuration {
      enabled                        = true
      start_time                     = "02:00"
      point_in_time_recovery_enabled = var.db_point_in_time_recovery
      backup_retention_settings {
        retained_backups = 7
      }
    }

    # db-f1-micro defaults to 25 connections; idle ones cost little memory.
    database_flags {
      name  = "max_connections"
      value = tostring(var.db_max_connections)
    }

    maintenance_window {
      day  = 7 # Sunday
      hour = 3
    }

    user_labels = local.labels
  }

  depends_on = [google_service_networking_connection.sql]
}

resource "google_sql_database" "app" {
  name     = "nexusai"
  instance = google_sql_database_instance.this.name
}

resource "google_sql_user" "app" {
  name     = "nexus"
  instance = google_sql_database_instance.this.name
  password = random_password.generated["db"].result
}

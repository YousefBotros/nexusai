# Redis and Qdrant on one small VM (ADR-0018): the managed alternatives cost several times
# more at this size. Container-Optimized OS; no public address; data on its own persistent
# disk, snapshotted daily, so replacing the VM loses nothing. Secrets are read from Secret
# Manager at boot, not passed in instance metadata.

data "google_compute_image" "cos" {
  family  = "cos-stable"
  project = "cos-cloud"
}

resource "google_compute_resource_policy" "state_snapshots" {
  name   = "${local.name}-state-daily"
  region = var.region
  snapshot_schedule_policy {
    schedule {
      daily_schedule {
        days_in_cycle = 1
        start_time    = "02:00"
      }
    }
    retention_policy {
      max_retention_days    = 7
      on_source_disk_delete = "KEEP_AUTO_SNAPSHOTS"
    }
  }
}

resource "google_compute_disk" "state" {
  name   = "${local.name}-state"
  type   = "pd-balanced"
  zone   = local.zone
  size   = var.state_disk_gb
  labels = local.labels
}

resource "google_compute_disk_resource_policy_attachment" "state" {
  name = google_compute_resource_policy.state_snapshots.name
  disk = google_compute_disk.state.name
  zone = local.zone
}

resource "google_compute_instance" "state" {
  name                      = "${local.name}-state"
  zone                      = local.zone
  machine_type              = var.state_machine_type
  tags                      = ["nexusai-state"]
  desired_status            = var.parked ? "TERMINATED" : "RUNNING"
  allow_stopping_for_update = true
  labels                    = local.labels

  boot_disk {
    initialize_params {
      image = data.google_compute_image.cos.self_link
      size  = 10
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.state.id
    device_name = "state"
  }

  network_interface {
    subnetwork = google_compute_subnetwork.this.id
    network_ip = google_compute_address.state.address
    # no access_config: no public address
  }

  service_account {
    email  = google_service_account.runtime["state"].email
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "TRUE"
    google-logging-enabled = "true"
    user-data = templatefile("${path.module}/state-cloud-init.yaml", {
      project       = var.project_id
      redis_secret  = local.secret_ids["redis-password"]
      qdrant_secret = local.secret_ids["qdrant-api-key"]
    })
  }

  lifecycle {
    # COS updates itself; a newer image in the family must not replace the VM.
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }

  depends_on = [
    google_secret_manager_secret_version.generated,
    google_secret_manager_secret_iam_member.access,
  ]
}

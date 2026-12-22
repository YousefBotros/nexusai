# Uploaded files (STORAGE_ROOT), shared by the API, which writes them, and the worker, which
# ingests them: mounted into both with Cloud Storage FUSE, so the code keeps using a directory.

resource "google_storage_bucket" "uploads" {
  name                        = "${var.project_id}-${local.name}-uploads"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  labels                      = local.labels
}

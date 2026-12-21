# A private network per environment. Cloud Run reaches the state VM through Direct VPC egress
# (no connector to pay for); only private ranges go through the VPC, so calls to Gemini and
# Jina leave Cloud Run directly. The VM has no public address; Cloud NAT lets it pull images.

resource "google_compute_network" "this" {
  name                    = local.name
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "this" {
  name                     = local.name
  network                  = google_compute_network.this.id
  region                   = var.region
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_firewall" "state_from_subnet" {
  name        = "${local.name}-state"
  network     = google_compute_network.this.id
  description = "Redis and Qdrant, from Cloud Run instances in this environment's subnet only."
  direction   = "INGRESS"
  allow {
    protocol = "tcp"
    ports    = ["6379", "6333"]
  }
  source_ranges = [var.subnet_cidr]
  target_tags   = ["nexusai-state"]
}

resource "google_compute_firewall" "ssh_from_iap" {
  name        = "${local.name}-iap-ssh"
  network     = google_compute_network.this.id
  description = "SSH for maintenance, only through Identity-Aware Proxy."
  direction   = "INGRESS"
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
  source_ranges = ["35.235.240.0/20"]
  target_tags   = ["nexusai-state"]
}

resource "google_compute_router" "this" {
  name    = local.name
  network = google_compute_network.this.id
  region  = var.region
}

resource "google_compute_router_nat" "this" {
  name                               = local.name
  router                             = google_compute_router.this.name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
}

resource "google_compute_address" "state" {
  name         = "${local.name}-state"
  region       = var.region
  subnetwork   = google_compute_subnetwork.this.id
  address_type = "INTERNAL"
}

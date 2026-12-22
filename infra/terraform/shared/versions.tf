terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }

  # Remote state in a Cloud Storage bucket the owner creates once (docs/deployment.md). The
  # bucket is passed at init: terraform init -backend-config="bucket=<state bucket>".
  backend "gcs" {
    prefix = "shared"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region

  # The budget API bills its quota to a project; with user credentials it needs one named.
  user_project_override = true
  billing_project       = var.project_id
}

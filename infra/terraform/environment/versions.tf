terraform {
  required_version = ">= 1.9, < 2.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }

  # One state per environment, in the bucket the owner created (docs/deployment.md):
  #   terraform init -backend-config="bucket=<state bucket>" -backend-config="prefix=env/staging"
  backend "gcs" {}
}

provider "google" {
  project = var.project_id
  region  = var.region
}

variable "project_id" {
  type = string
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "environment" {
  description = "staging or prod. Names every resource, and picks the deployer service account."
  type        = string
  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "environment must be staging or prod."
  }
}

variable "parked" {
  description = <<-EOT
    Stops what bills by the hour while nothing is being tested: the database instance, the
    state VM and the worker. Storage is kept. A deploy to a parked environment fails at its
    smoke check, which also stops the promotion to production: unpark first.
  EOT
  type        = bool
  default     = false
}

variable "deletion_protection" {
  description = "Refuse to destroy the database and services. Keep true for prod."
  type        = bool
  default     = true
}

variable "subnet_cidr" {
  description = "The environment's subnet: Cloud Run's VPC egress and the state VM."
  type        = string
}

# ---- database -----------------------------------------------------------------------------------
variable "db_tier" {
  type    = string
  default = "db-f1-micro"
}

variable "db_disk_gb" {
  type    = number
  default = 10
}

variable "db_max_connections" {
  description = "Postgres max_connections. Keep above the pools' worst case (services.tf)."
  type        = number
  default     = 50
}

variable "db_point_in_time_recovery" {
  description = "Keeps write-ahead logs for point-in-time restore (extra storage)."
  type        = bool
  default     = false
}

# ---- state VM (Redis and Qdrant, ADR-0018) ------------------------------------------------------
variable "state_machine_type" {
  type    = string
  default = "e2-small"
}

variable "state_disk_gb" {
  type    = number
  default = 10
}

# ---- Cloud Run -----------------------------------------------------------------------------------
variable "api_min_instances" {
  description = "0 scales to zero (a cold start of a few seconds); 1 keeps one warm, billed all month."
  type        = number
  default     = 0
}

variable "api_max_instances" {
  type    = number
  default = 3
}

variable "ui_min_instances" {
  description = <<-EOT
    The UI keeps sessions in memory (apps/ui/sessions.py), so it runs one instance at most;
    scaling to zero signs everyone out after an idle period. 1 avoids that, billed all month.
  EOT
  type        = number
  default     = 0
  validation {
    condition     = var.ui_min_instances <= 1
    error_message = "The UI runs a single instance: its sessions are in process memory."
  }
}

variable "worker_instances" {
  description = <<-EOT
    0 or 1. The worker runs the periodic dispatcher (Celery beat) in-process; a second
    instance would run a second dispatcher (ADR-0017).
  EOT
  type        = number
  default     = 1
  validation {
    condition     = var.worker_instances >= 0 && var.worker_instances <= 1
    error_message = "worker_instances must be 0 or 1 (ADR-0017)."
  }
}

variable "worker_cpu" {
  type    = string
  default = "1"
}

variable "worker_memory" {
  type    = string
  default = "1Gi"
}

variable "mock_erp" {
  description = "Run the stand-in ERP. For demos; a real deployment sets erp_base_url instead."
  type        = bool
  default     = true
}

variable "erp_base_url" {
  description = "The real ERP. Empty: the mock ERP's URL."
  type        = string
  default     = ""
}

variable "gemini_daily_token_cap" {
  type    = number
  default = 500000
}

variable "jina_daily_token_cap" {
  type    = number
  default = 500000
}

variable "extra_env" {
  description = "More plain (non-secret) settings for the API and worker, e.g. {SENTRY_RELEASE = \"...\"}."
  type        = map(string)
  default     = {}
}

variable "registration_enabled" {
  description = <<-EOT
    Self-service sign-up. Closed unless asked for: pass true on the command line only while
    creating the organizations (docs/deployment.md), so any later apply closes it again.
    Every organization shares the daily provider budget.
  EOT
  type        = bool
  default     = false
}

variable "alert_email" {
  description = "Receives the API uptime alert."
  type        = string
}

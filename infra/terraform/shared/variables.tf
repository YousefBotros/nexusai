variable "project_id" {
  description = "The Google Cloud project that holds every environment."
  type        = string
}

variable "region" {
  description = "Region for the image registry; the environments use the same one."
  type        = string
  default     = "us-central1"
}

variable "github_repository" {
  description = "owner/name of the repository whose workflows may deploy."
  type        = string
}

variable "github_repository_id" {
  description = <<-EOT
    The repository's numeric id (gh api repos/<owner>/<name> --jq .id). Matched as well as the
    name: a deleted repository's name can be taken by someone else, its id cannot.
  EOT
  type        = string
}

variable "billing_account" {
  description = "Billing account id (XXXXXX-XXXXXX-XXXXXX) the budget alert watches."
  type        = string
}

variable "budget_amount" {
  description = "Monthly budget, in whole units of budget_currency. Alerts at 50%, 90%, 100% and a forecast of 100%."
  type        = number
  default     = 60
}

variable "budget_currency" {
  description = "Must be the billing account's own currency (gcloud billing accounts describe)."
  type        = string
  default     = "USD"
}

variable "alert_email" {
  description = "Where budget alerts go."
  type        = string
}

variable "image_keep_count" {
  description = "Image versions kept per image; older ones are deleted. Rollback reaches this far back."
  type        = number
  default     = 10
}

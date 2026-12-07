# Descriptions and validation of every variable are in ../relay/variables.tf.

variable "region" {
  type    = string
  default = "us-west-2"
}

variable "name_prefix" {
  type    = string
  default = "relay"
}

variable "owner_email" {
  type = string
}

variable "api_artifact" {
  type = object({
    filename          = optional(string)
    s3_bucket         = optional(string)
    s3_key            = optional(string)
    s3_object_version = optional(string)
  })
}

variable "broker_artifact" {
  type = object({
    filename          = optional(string)
    s3_bucket         = optional(string)
    s3_key            = optional(string)
    s3_object_version = optional(string)
  })
  default = null
}

variable "api_handler" {
  type    = string
  default = "relay_api.handler.handler"
}

variable "api_runtime" {
  type    = string
  default = "python3.13"
}

variable "api_memory_mb" {
  type    = number
  default = 512
}

variable "api_timeout_seconds" {
  type    = number
  default = 29
}

variable "api_throttle_rate" {
  type    = number
  default = 10
}

variable "api_throttle_burst" {
  type    = number
  default = 20
}

variable "cli_callback_url" {
  type    = string
  default = "http://localhost:8976/callback"
}

variable "dashboard_domain" {
  type    = string
  default = ""
}

variable "dashboard_domain_live" {
  type    = bool
  default = false
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "controller_principal_arn" {
  type = string
}

variable "ci_deploy_repository" {
  type    = string
  default = ""
}

variable "ci_deploy_subject_prefix" {
  type    = string
  default = ""
}

variable "ci_deploy_repository_id" {
  type    = string
  default = ""
}

variable "ci_oidc_provider_exists" {
  type    = bool
  default = false
}

variable "month_limit_usd" {
  type    = string
  default = null
}

variable "worker_enabled" {
  type    = bool
  default = false
}

variable "worker_instance_type" {
  type    = string
  default = "t4g.large"
}

variable "worker_data_volume_gb" {
  type    = number
  default = 64
}

variable "worker_release" {
  type    = string
  default = ""
}

variable "worker_availability_zone" {
  type    = string
  default = ""
}

variable "worker_month_limit_usd" {
  type    = string
  default = "5"
}

variable "budget_usd" {
  type    = number
  default = 20
}

variable "lifecycle_handler" {
  type    = string
  default = "relay_lifecycle.handler.handle"
}

variable "lifecycle_schedule_enabled" {
  type    = bool
  default = false
}

variable "broker_handler" {
  type    = string
  default = "relay_broker.handler.handle"
}

variable "routing_repositories" {
  type    = list(string)
  default = []
}

variable "broker_repositories" {
  type    = list(string)
  default = []
}

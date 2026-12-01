variable "region" {
  description = "Region for every resource in the control plane."
  type        = string
  default     = "us-west-2"

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.region))
    error_message = "region must look like us-west-2."
  }
}

variable "name_prefix" {
  description = "Short prefix for resource names. It ends up in bucket names, so it stays under 13 characters."
  type        = string
  default     = "relay"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,10}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 3 to 12 lowercase letters, digits, or hyphens, starting with a letter and not ending in a hyphen."
  }
}

variable "owner_email" {
  description = "Address that receives questions, completion notices, and operational events."
  type        = string

  validation {
    condition     = can(regex("^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$", var.owner_email))
    error_message = "owner_email must be an email address."
  }
}

variable "api_artifact" {
  description = "Where the control API package comes from when the function is first created: a local zip (filename) or a versioned S3 object (s3_bucket, s3_key, s3_object_version), not both. Later changes are ignored here; code goes out through scripts/deploy_api.py. The package must be built for arm64: native wheels built for x86 fail at import."
  type = object({
    filename          = optional(string)
    s3_bucket         = optional(string)
    s3_key            = optional(string)
    s3_object_version = optional(string)
  })

  validation {
    condition = (
      (var.api_artifact.filename != null && var.api_artifact.s3_bucket == null && var.api_artifact.s3_key == null && var.api_artifact.s3_object_version == null) ||
      (var.api_artifact.filename == null && var.api_artifact.s3_bucket != null && var.api_artifact.s3_key != null && var.api_artifact.s3_object_version != null)
    )
    error_message = "Set either filename, or all of s3_bucket, s3_key, and s3_object_version."
  }
}

variable "api_handler" {
  description = "Lambda handler for the control API (the Mangum entry point)."
  type        = string
  default     = "relay_api.handler.handler"
}

variable "api_runtime" {
  description = "Lambda Python runtime for the control API."
  type        = string
  default     = "python3.13"

  validation {
    condition     = can(regex("^python3[.][0-9]+$", var.api_runtime))
    error_message = "api_runtime must be a Python runtime such as python3.13."
  }
}

variable "api_memory_mb" {
  description = "Memory for the control API function, in MB."
  type        = number
  default     = 512

  validation {
    condition     = var.api_memory_mb >= 128 && var.api_memory_mb <= 10240
    error_message = "api_memory_mb must be between 128 and 10240."
  }
}

variable "api_timeout_seconds" {
  description = "Timeout for the control API function. HTTP APIs cut requests off at 30 seconds."
  type        = number
  default     = 29

  validation {
    condition     = var.api_timeout_seconds >= 1 && var.api_timeout_seconds <= 29
    error_message = "api_timeout_seconds must be between 1 and 29."
  }
}

variable "api_throttle_rate" {
  description = "Steady-state requests per second allowed on the API stage."
  type        = number
  default     = 10

  validation {
    condition     = var.api_throttle_rate >= 1
    error_message = "api_throttle_rate must be at least 1."
  }
}

variable "api_throttle_burst" {
  description = "Burst request limit on the API stage."
  type        = number
  default     = 20

  validation {
    condition     = var.api_throttle_burst >= 1
    error_message = "api_throttle_burst must be at least 1."
  }
}

variable "cli_callback_url" {
  description = "Loopback URL the CLI listens on for the OAuth redirect."
  type        = string
  default     = "http://localhost:8976/callback"

  validation {
    condition     = can(regex("^http://(localhost|127[.]0[.]0[.]1)(:[0-9]+)?/", var.cli_callback_url))
    error_message = "cli_callback_url must be an http loopback URL with a path, such as http://localhost:8976/callback."
  }
}

variable "dashboard_domain" {
  description = "Host name to serve the dashboard on, such as dashboard.example.com. Empty keeps the CloudFront address."
  type        = string
  default     = ""

  validation {
    condition     = var.dashboard_domain == "" || (length(var.dashboard_domain) <= 64 && can(regex("^([a-z0-9]([a-z0-9-]*[a-z0-9])?[.])+[a-z0-9]([a-z0-9-]*[a-z0-9])?$", var.dashboard_domain)) && !can(regex("^[0-9.]+$", var.dashboard_domain)))
    error_message = "dashboard_domain must be a host name of at least two lowercase labels, up to 64 characters, with no scheme and no trailing dot, and not an IP address."
  }
}

variable "dashboard_domain_live" {
  description = "Serve the dashboard on dashboard_domain. Set it once the certificate's validation record is in DNS and the certificate is issued."
  type        = bool
  default     = false

  validation {
    condition     = !var.dashboard_domain_live || var.dashboard_domain != ""
    error_message = "dashboard_domain_live needs dashboard_domain."
  }
}

variable "log_retention_days" {
  description = "Retention for every CloudWatch log group, in days."
  type        = number
  default     = 30

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.log_retention_days)
    error_message = "log_retention_days must be a value CloudWatch Logs accepts."
  }
}

variable "controller_principal_arn" {
  description = "IAM user or role allowed to assume the controller role: the ARN of one user or role in your account."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:(user|role)/[A-Za-z0-9+=,.@_/-]+$", var.controller_principal_arn))
    error_message = "controller_principal_arn must be the ARN of an IAM user or role."
  }
}

variable "ci_deploy_repository" {
  description = "GitHub repository, as owner/name, allowed to deploy the dashboard and the API from CI. Empty creates nothing. The role trusts only the production environment's deploy workflow on main in this repository, matched by exact name and by ci_deploy_repository_id."
  type        = string
  default     = ""

  validation {
    condition     = var.ci_deploy_repository == "" || can(regex("^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$", var.ci_deploy_repository))
    error_message = "ci_deploy_repository must look like owner/name, with no wildcard."
  }
}

variable "ci_deploy_subject_prefix" {
  description = "Start of the subject GitHub puts in this repository's tokens, from `gh api repos/OWNER/NAME/actions/oidc/customization/sub --jq .sub_claim_prefix`. A repository with immutable subjects reports repo:OWNER@ID/NAME@ID. Empty means repo:OWNER/NAME."
  type        = string
  default     = ""

  validation {
    condition     = var.ci_deploy_subject_prefix == "" || can(regex("^repo:[A-Za-z0-9-]+(@[0-9]+)?/[A-Za-z0-9._-]+(@[0-9]+)?$", var.ci_deploy_subject_prefix))
    error_message = "ci_deploy_subject_prefix must look like repo:OWNER/NAME or repo:OWNER@ID/NAME@ID, with no wildcard."
  }
}

variable "ci_deploy_repository_id" {
  description = "Numeric id of ci_deploy_repository, from `gh api repos/OWNER/NAME --jq .id`. It survives a rename of the repository, so a new repository under the old name cannot assume the role."
  type        = string
  default     = ""

  validation {
    condition     = var.ci_deploy_repository == "" || can(regex("^[0-9]+$", var.ci_deploy_repository_id))
    error_message = "ci_deploy_repository_id must be the numeric repository id whenever ci_deploy_repository is set."
  }
}

variable "ci_oidc_provider_exists" {
  description = "The account already has the GitHub Actions OIDC identity provider (token.actions.githubusercontent.com). Look it up instead of creating it; an account holds one per URL."
  type        = bool
  default     = false
}

variable "month_limit_usd" {
  description = "Monthly spend figure the API reports on GET /budget, as a USD decimal such as 250.00. It is never enforced. Null leaves it unset and the API reports no limit."
  type        = string
  default     = null

  validation {
    condition     = var.month_limit_usd == null || can(regex("^[0-9]{1,9}([.][0-9]{1,9})?$", var.month_limit_usd))
    error_message = "month_limit_usd must be a non-negative decimal such as 250.00, with up to 9 digits on each side of the point."
  }
}

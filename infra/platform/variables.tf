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
  description = "Short prefix for resource names. It ends up in bucket names, so it stays under 13 characters. An account and region hold one relay, whatever the prefix, since the parameter path /relay/ is fixed."
  type        = string
  default     = "relay"
}

variable "owner_email" {
  description = "Address that receives questions, completion notices, and operational events."
  type        = string
}

variable "api_artifact" {
  description = "Where the control API package comes from when the function is first created: a local zip (filename) or a versioned S3 object (s3_bucket, s3_key, s3_object_version), not both. Later changes are ignored here; code goes out through scripts/deploy_api.py. The package must be built for arm64: native wheels built for x86 fail at import."
  type = object({
    filename          = optional(string)
    s3_bucket         = optional(string)
    s3_key            = optional(string)
    s3_object_version = optional(string)
  })
}

variable "broker_artifact" {
  description = "Where the GitHub token function's package comes from when the function is first created, in the same form as api_artifact. Null uses api_artifact. Later changes are ignored here. The package comes from scripts/package-broker.sh."
  type = object({
    filename          = optional(string)
    s3_bucket         = optional(string)
    s3_key            = optional(string)
    s3_object_version = optional(string)
  })
  default = null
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
}

variable "api_memory_mb" {
  description = "Memory for the control API function, in MB."
  type        = number
  default     = 512
}

variable "api_timeout_seconds" {
  description = "Timeout for the control API function. HTTP APIs cut requests off at 30 seconds."
  type        = number
  default     = 29
}

variable "api_throttle_rate" {
  description = "Steady-state requests per second allowed on the API stage."
  type        = number
  default     = 10
}

variable "api_throttle_burst" {
  description = "Burst request limit on the API stage."
  type        = number
  default     = 20
}

variable "cli_callback_url" {
  description = "Loopback URL the CLI listens on for the OAuth redirect."
  type        = string
  default     = "http://localhost:8976/callback"
}

variable "dashboard_domain" {
  description = "Host name to serve the dashboard on, such as dashboard.example.com. Empty keeps the CloudFront address."
  type        = string
  default     = ""
}

variable "dashboard_domain_live" {
  description = "Serve the dashboard on dashboard_domain. Set it once the certificate's validation record is in DNS and the certificate is issued."
  type        = bool
  default     = false
}

variable "log_retention_days" {
  description = "Retention for every CloudWatch log group, in days."
  type        = number
  default     = 30
}

variable "controller_principal_arn" {
  description = "IAM user or role allowed to assume the controller role: the ARN of one user or role in your account."
  type        = string
}

variable "month_limit_usd" {
  description = "Monthly spend figure the API reports on GET /budget, as a USD decimal such as 250.00. It is never enforced. Null leaves it unset and the API reports no limit."
  type        = string
  default     = null
}

variable "worker_enabled" {
  description = "Create the worker machine and everything around it: network, instance, data volume, roles, parameters, the lifecycle function and its schedule. False creates none of it. Setting it back to false after an apply plans to destroy all of that, and the data volume's prevent_destroy stops the plan; take the volume out of the state first (tofu state rm) if you mean to keep it."
  type        = bool
  default     = false
}

variable "worker_instance_type" {
  description = "Instance type of the worker, an arm64 type. t4g.large is 2 vCPU and 8 GB. Changing it later resizes the stopped instance in place."
  type        = string
  default     = "t4g.large"
}

variable "worker_data_volume_gb" {
  description = "Size in GB of the worker's data volume, which holds Docker's data root (the sandbox images and build cache) and the release trees. Raising it grows the volume in place; it can never be lowered."
  type        = number
  default     = 64
}

variable "worker_release" {
  description = "Full commit SHA (40 lowercase hex characters) of this repository that the worker's first boot installs; the boot checks out exactly that commit and powers off if HEAD differs. It is also the first value of /relay/host/release. Required when worker_enabled is true. Afterwards the owner changes the parameter by hand, and later updates on the box accept a tag or a SHA there."
  type        = string
  default     = ""
}

variable "worker_availability_zone" {
  description = "Zone for the worker's subnet, instance and data volume, such as us-west-2a. Empty takes the first zone of the region."
  type        = string
  default     = ""
}

variable "worker_month_limit_usd" {
  description = "First value of /relay/config/month_limit_usd, the spend the worker's loop stops at. `relay-cloud limit` changes the parameter afterwards and this variable is ignored."
  type        = string
  default     = "5"
}

variable "budget_usd" {
  description = "Monthly AWS Budget in USD for the whole account, with an email to owner_email at 80 percent actual and 100 percent forecast. 0 creates none."
  type        = number
  default     = 20
}

variable "lifecycle_handler" {
  description = "Handler of the relay-lifecycle function, which packages/lifecycle provides. The function starts the worker when the store has work, on a five-minute schedule and when the API invokes it. It reads RELAY_TABLE_NAME, RELAY_INPUTS_BUCKET and RELAY_TOPIC_ARN, and gets the names of two parameters, RELAY_INSTANCE_ID_PARAMETER and RELAY_MONTH_LIMIT_PARAMETER, which it reads at run time on every invocation, so a replaced instance needs no deploy. The API invokes it with Qualifier live through RELAY_LIFECYCLE_FUNCTION; the API's live alias sees that variable only after scripts/deploy_api.py --republish, and an invoke error must not fail the API request."
  type        = string
  default     = "relay_lifecycle.handler.handle"
}

variable "lifecycle_schedule_enabled" {
  description = "Let the five-minute schedule invoke the lifecycle function. Leave it false until the function's code is deployed, then set it true."
  type        = bool
  default     = false
}

variable "broker_handler" {
  description = "Handler of the GitHub token function, which holds the GitHub App's key so the worker machine does not. It reads RELAY_TABLE_NAME and RELAY_INPUTS_BUCKET, and gets the names of three parameters, RELAY_GITHUB_APP_ID_PARAMETER, RELAY_GITHUB_APP_KEY_PARAMETER and RELAY_BROKER_REPOSITORIES_PARAMETER, which it reads at run time. The function is created from broker_artifact, or from api_artifact when that is null, which carries no key-signing code; its real package, from scripts/package-broker.sh, goes out by hand with scripts/deploy_api.py because code deployed to it can read the key. The CI deploy role has no permission on it."
  type        = string
  default     = "relay_broker.handler.handle"
}

variable "routing_repositories" {
  description = "Repositories, each owner/name, whose runs are sent to the classification service for advice when they are submitted. A run of any other repository sends nothing unless routing_all_repositories is on, and one on routing_excluded_repositories never does. Empty by default. The advice is stored with the run and does not change how it is routed."
  type        = list(string)
  default     = []
}

variable "routing_all_repositories" {
  description = "Send the runs of every repository to the classification service for advice, less the ones on routing_excluded_repositories. Off by default, and an empty routing_repositories never turns it on."
  type        = bool
  default     = false
}

variable "routing_excluded_repositories" {
  description = "Repositories, each owner/name, that are never sent to the classification service, even when listed in routing_repositories or routing_all_repositories is on."
  type        = list(string)
  default     = []
}

variable "routing_daily_limit" {
  description = "How many runs of one owner are sent to the classification service a UTC day. A run past it is stored as having no advice. It guards against a runaway loop."
  type        = number
  default     = 500
}

variable "pass_chance_enabled" {
  description = "Whether the API answers POST /advice/estimate and shows a run's estimate on its view, which send a handoff's manifest and brief to the classification service for the chance each task has of passing. Off by default. It reads the same key parameter and repository list as routing_repositories, so a repository the install does not ask about is still never sent."
  type        = bool
  default     = false
}

variable "pass_chance_daily_limit" {
  description = "How many pass-chance asks that reach the classification service one owner may make a UTC day, when pass_chance_enabled. Each costs a model call; an answer or a failure already kept is not counted. Past the limit the route answers 429 with when the count resets."
  type        = number
  default     = 50

  validation {
    condition     = var.pass_chance_daily_limit >= 0 && floor(var.pass_chance_daily_limit) == var.pass_chance_daily_limit
    error_message = "The daily limit must be a whole number, zero or more."
  }
}

variable "broker_repositories" {
  description = "First value of /relay/config/broker_repositories, the repositories the GitHub token function may issue tokens for, each owner/name, joined by commas. Empty is stored as a single comma, since a parameter cannot be empty, and refuses every request. The owner edits the parameter by hand afterwards and this variable is ignored; the function reads it on every request, so an edit needs no deploy. The function's limits (one token per run per 10 minutes, broker_hourly_limit per hour in all) are not a bound against the worker machine: its role can write run records, so a caller with that role can forge publishing runs and is bounded only by this list and the hourly limit."
  type        = list(string)
  default     = []
}

variable "broker_hourly_limit" {
  description = "How many GitHub tokens the token function issues an hour in all, across every run. Raising it lets more runs publish in the same hour and raises what a caller holding the worker's role can do with forged publishing runs. It reaches the function as RELAY_BROKER_HOURLY_LIMIT."
  type        = number
  default     = 10

  validation {
    condition     = var.broker_hourly_limit >= 1 && var.broker_hourly_limit <= 60 && floor(var.broker_hourly_limit) == var.broker_hourly_limit
    error_message = "The hourly limit must be a whole number from 1 to 60."
  }
}

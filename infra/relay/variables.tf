variable "name_prefix" {
  description = "Short prefix for resource names. It ends up in bucket names, so it stays under 13 characters. An account and region hold one relay, whatever the prefix, since the parameter path /relay/ is fixed."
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

variable "broker_artifact" {
  description = "Where the GitHub token function's package comes from when the function is first created, in the same form as api_artifact. Null uses api_artifact. Later changes are ignored here. The package comes from scripts/package-broker.sh."
  type = object({
    filename          = optional(string)
    s3_bucket         = optional(string)
    s3_key            = optional(string)
    s3_object_version = optional(string)
  })
  default = null

  validation {
    condition = var.broker_artifact == null || (
      (var.broker_artifact.filename != null && var.broker_artifact.s3_bucket == null && var.broker_artifact.s3_key == null && var.broker_artifact.s3_object_version == null) ||
      (var.broker_artifact.filename == null && var.broker_artifact.s3_bucket != null && var.broker_artifact.s3_key != null && var.broker_artifact.s3_object_version != null)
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

variable "answer_link_throttle_rate" {
  description = "Steady-state requests per second allowed on each answer link route."
  type        = number
  default     = 2

  validation {
    condition     = var.answer_link_throttle_rate >= 1
    error_message = "answer_link_throttle_rate must be at least 1."
  }
}

variable "answer_link_throttle_burst" {
  description = "Burst request limit on each answer link route."
  type        = number
  default     = 5

  validation {
    condition     = var.answer_link_throttle_burst >= 1
    error_message = "answer_link_throttle_burst must be at least 1."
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

variable "month_limit_usd" {
  description = "Monthly spend figure the API reports on GET /budget, as a USD decimal such as 250.00. It is never enforced. Null leaves it unset and the API reports no limit."
  type        = string
  default     = null

  validation {
    condition     = var.month_limit_usd == null || can(regex("^[0-9]{1,9}([.][0-9]{1,9})?$", var.month_limit_usd))
    error_message = "month_limit_usd must be a non-negative decimal such as 250.00, with up to 9 digits on each side of the point."
  }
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

  validation {
    condition     = can(regex("^[a-z]+[0-9]+g[a-z]*[.][a-z0-9]+$", var.worker_instance_type))
    error_message = "worker_instance_type must be a Graviton (arm64) type such as t4g.large."
  }
}

variable "worker_data_volume_gb" {
  description = "Size in GB of the worker's data volume, which holds Docker's data root (the sandbox images and build cache) and the release trees. Raising it grows the volume in place; it can never be lowered."
  type        = number
  default     = 64

  validation {
    condition     = var.worker_data_volume_gb == floor(var.worker_data_volume_gb) && var.worker_data_volume_gb >= 64 && var.worker_data_volume_gb <= 500
    error_message = "worker_data_volume_gb must be a whole number from 64 to 500."
  }
}

variable "image_build_repository_url" {
  description = "Git URL the image build fetches the release in /relay/host/release from, without credentials, so anyone must be able to read it. The default is the repository the worker installs from; the worker's own fetch takes its URL from RELAY_REPO_URL on the machine, not from this variable."
  type        = string
  default     = "https://github.com/sean-reid/relay.git"
}

variable "worker_release" {
  description = "Full commit SHA (40 lowercase hex characters) of this repository that the worker's first boot installs; the boot checks out exactly that commit and powers off if HEAD differs. It is also the first value of /relay/host/release. Required when worker_enabled is true. Afterwards the owner changes the parameter by hand, and later updates on the box accept a tag or a SHA there."
  type        = string
  default     = ""

  validation {
    condition     = var.worker_release == "" || can(regex("^[0-9a-f]{40}$", var.worker_release))
    error_message = "worker_release must be a full commit SHA, 40 lowercase hex characters."
  }

  validation {
    condition     = !var.worker_enabled || var.worker_release != ""
    error_message = "worker_enabled needs worker_release, the commit SHA to run."
  }
}

variable "worker_availability_zone" {
  description = "Zone for the worker's subnet, instance and data volume, such as us-west-2a. Empty takes the first zone of the region."
  type        = string
  default     = ""
}

variable "worker_network" {
  description = "Existing subnet and security group to launch the worker in. Null makes the worker its own VPC, subnet, internet gateway and security group. The group needs no inbound rule and open outbound access, and must be in the subnet's VPC. The worker needs outbound access to GitHub, the model provider, the package mirrors and the AWS APIs, so a private subnet needs a NAT gateway. The data volume takes the subnet's zone, and worker_availability_zone must be empty or the same, so for a worker that exists the subnet must be in its zone (the worker_zone output). Switching this on for a worker that exists replaces the machine and removes the network it made, so set it from the first apply, and read the plan before applying a change to it. This is an object, not two ids, so the module can tell it is set before a subnet made in the same stack has an id."
  type = object({
    subnet_id         = string
    security_group_id = string
  })
  default = null

  validation {
    condition     = var.worker_network == null || can(regex("^subnet-[0-9a-f]{8,17}$", var.worker_network.subnet_id))
    error_message = "worker_network.subnet_id must look like subnet-0123456789abcdef0."
  }

  validation {
    condition     = var.worker_network == null || can(regex("^sg-[0-9a-f]{8,17}$", var.worker_network.security_group_id))
    error_message = "worker_network.security_group_id must look like sg-0123456789abcdef0."
  }

  validation {
    condition     = var.worker_network == null || var.worker_enabled
    error_message = "worker_network has no effect unless worker_enabled is true."
  }
}

variable "worker_month_limit_usd" {
  description = "First value of /relay/config/month_limit_usd, the spend the worker's loop stops at. `relay-cloud limit` changes the parameter afterwards and this variable is ignored."
  type        = string
  default     = "5"

  validation {
    condition     = can(regex("^[0-9]{1,9}([.][0-9]{1,9})?$", var.worker_month_limit_usd))
    error_message = "worker_month_limit_usd must be a non-negative decimal such as 5 or 12.50."
  }
}

variable "budget_usd" {
  description = "Monthly AWS Budget in USD for the whole account, with an email to owner_email at 80 percent actual and 100 percent forecast. 0 creates none."
  type        = number
  default     = 20

  validation {
    condition     = var.budget_usd >= 0
    error_message = "budget_usd must be zero or more."
  }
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

  validation {
    condition     = alltrue([for name in var.routing_repositories : can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", name))])
    error_message = "Each routing repository must be owner/name."
  }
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

  validation {
    condition     = alltrue([for name in var.routing_excluded_repositories : can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", name))])
    error_message = "Each excluded repository must be owner/name."
  }
}

variable "routing_daily_limit" {
  description = "How many runs of one owner are sent to the classification service a UTC day. A run past it is stored as having no advice. It guards against a runaway loop."
  type        = number
  default     = 500

  validation {
    condition     = var.routing_daily_limit >= 0 && floor(var.routing_daily_limit) == var.routing_daily_limit
    error_message = "The daily limit must be a whole number, zero or more."
  }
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

  validation {
    condition     = alltrue([for name in var.broker_repositories : can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", name))])
    error_message = "Each broker repository must be owner/name."
  }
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

variable "tags" {
  description = "Tags put on every resource the module makes that takes tags, on top of the default tags of the provider. A key the module sets itself, Name on the worker network and machine, keeps the module value."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for key in keys(var.tags) : !startswith(lower(key), "aws:")])
    error_message = "A tag key cannot start with aws:, which AWS reserves."
  }
}

variable "permissions_boundary_arn" {
  description = "ARN of an IAM policy set as the permissions boundary of every role the module makes. Null sets none. A boundary that lacks what a role is granted, such as the worker role or the CI deploy role, stops it from using the grant. Setting it later changes roles that exist in place and can stop what they do from working, so check the boundary and read the plan first."
  type        = string
  default     = null

  validation {
    condition     = var.permissions_boundary_arn == null || can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:policy/[A-Za-z0-9+=,.@_/-]+$", var.permissions_boundary_arn))
    error_message = "permissions_boundary_arn must be the ARN of an IAM policy."
  }
}

variable "alarm_topic" {
  description = "Existing SNS topic that receives every CloudWatch alarm the module makes. Null sends the lifecycle and token function alarms to the owner topic, and the notify function alarms to a topic of their own that emails owner_email. The topic must be in the same region, its policy must let cloudwatch.amazonaws.com publish to it, and its subscribers are the caller to arrange. Setting it later on an install that exists removes the module's own alarm topic and the email subscription already confirmed on it, so read the plan first. This is an object, not a bare ARN, so the module can tell it is set before a topic made in the same stack has an ARN."
  type = object({
    arn = string
  })
  default = null

  validation {
    condition     = var.alarm_topic == null || can(regex("^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]{1,256}$", var.alarm_topic.arn))
    error_message = "alarm_topic.arn must be the ARN of an SNS topic."
  }

  validation {
    condition     = var.alarm_topic == null || var.worker_enabled
    error_message = "alarm_topic has no effect unless worker_enabled is true, since every alarm belongs to the worker."
  }
}

variable "expected_account_id" {
  description = "Account the module is meant to be applied in. Null does not check. A plan made with credentials for another account fails."
  type        = string
  default     = null

  validation {
    condition     = var.expected_account_id == null || can(regex("^[0-9]{12}$", var.expected_account_id))
    error_message = "expected_account_id must be a 12 digit account id."
  }
}

variable "expected_region" {
  description = "Region the aws provider passed to the module is meant to be in. Null does not check."
  type        = string
  default     = null

  validation {
    condition     = var.expected_region == null || can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.expected_region))
    error_message = "expected_region must look like us-west-2."
  }
}

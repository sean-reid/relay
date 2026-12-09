variable "region" {
  description = "Region of the stack, and of the one relay this account and region can hold."
  type        = string
  default     = "us-west-2"
}

variable "owner_email" {
  description = "Address that receives questions, completion notices and operational events."
  type        = string
}

variable "controller_principal_arn" {
  description = "IAM user or role allowed to assume the controller role."
  type        = string
}

variable "api_artifact" {
  description = "Where the control API package comes from: a local zip (filename) or a versioned S3 object (s3_bucket, s3_key, s3_object_version)."
  type = object({
    filename          = optional(string)
    s3_bucket         = optional(string)
    s3_key            = optional(string)
    s3_object_version = optional(string)
  })
}

variable "worker_release" {
  description = "Full commit SHA of the relay repository the worker installs on its first boot."
  type        = string
}

variable "permissions_boundary_arn" {
  description = "Permissions boundary for every role the module makes. Null sets none."
  type        = string
  default     = null
}

variable "tags" {
  description = "Tags for every resource in the stack."
  type        = map(string)
  default     = { stack = "existing-stack" }
}

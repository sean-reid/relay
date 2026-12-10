output "api_url" {
  description = "Base URL of the control API."
  value       = module.relay.api_url
}

output "dashboard_domain" {
  description = "CloudFront domain serving the dashboard."
  value       = module.relay.dashboard_domain
}

output "dashboard_url" {
  description = "HTTPS address of the dashboard, for RELAY_DASHBOARD_URL."
  value       = module.relay.dashboard_url
}

output "dashboard_cname_target" {
  description = "Where the CNAME record for the custom host name points."
  value       = module.relay.dashboard_cname_target
}

output "dashboard_certificate_validation" {
  description = "DNS record that validates the dashboard certificate; empty without dashboard_domain."
  value       = module.relay.dashboard_certificate_validation
}

output "dashboard_certificate_arn" {
  description = "ARN of the dashboard certificate in us-east-1; empty without dashboard_domain."
  value       = module.relay.dashboard_certificate_arn
}

output "dashboard_bucket" {
  description = "Bucket the dashboard assets are uploaded to."
  value       = module.relay.dashboard_bucket
}

output "dashboard_distribution_id" {
  description = "CloudFront distribution id, for cache invalidation after an upload."
  value       = module.relay.dashboard_distribution_id
}

output "user_pool_id" {
  description = "Cognito user pool id."
  value       = module.relay.user_pool_id
}

output "user_pool_domain" {
  description = "Cognito hosted domain prefix used for the login pages."
  value       = module.relay.user_pool_domain
}

output "dashboard_client_id" {
  description = "Public Cognito client for the dashboard."
  value       = module.relay.dashboard_client_id
}

output "cli_client_id" {
  description = "Public Cognito client for the CLI."
  value       = module.relay.cli_client_id
}

output "api_scopes" {
  description = "Fully qualified OAuth scopes the API requires."
  value       = module.relay.api_scopes
}

output "table_name" {
  description = "Name of the DynamoDB table."
  value       = module.relay.table_name
}

output "bucket_names" {
  description = "Names of the data buckets, keyed by purpose."
  value       = module.relay.bucket_names
}

output "topic_arn" {
  description = "ARN of the owner notification topic."
  value       = module.relay.topic_arn
}

output "api_function_name" {
  description = "Name of the control API Lambda function."
  value       = module.relay.api_function_name
}

output "ci_deploy_role_arn" {
  description = "Role the production environment of ci_deploy_repository assumes to deploy; null without ci_deploy_repository."
  value       = module.relay.ci_deploy_role_arn
}

output "lifecycle_role_arn" {
  description = "Role reserved for the lifecycle Lambda."
  value       = module.relay.lifecycle_role_arn
}

output "controller_role_arn" {
  description = "Role the controller assumes. The worker machine has its own instance role."
  value       = module.relay.controller_role_arn
}

output "issuer_url" {
  description = "Token issuer URL for the user pool."
  value       = module.relay.issuer_url
}

output "auth_url" {
  description = "Hosted UI base URL for the login pages."
  value       = module.relay.auth_url
}

output "cli_env" {
  description = "Settings file for the CLI, to save as ~/.relay/env: tofu output -raw cli_env."
  value       = module.relay.cli_env
}

output "worker_instance_id" {
  description = "Id of the worker instance; null while worker_enabled is false."
  value       = module.relay.worker_instance_id
}

output "worker_data_volume_id" {
  description = "Id of the worker's data volume; null while worker_enabled is false. Its prevent_destroy ends with the module block, as do the guards on the data buckets: removing the block plans to destroy all of them, so take what you mean to keep out of the state first (tofu state rm)."
  value       = module.relay.worker_data_volume_id
}

output "worker_zone" {
  description = "Availability zone chosen for the worker; set worker_availability_zone to this value to pin it. Null while worker_enabled is false."
  value       = module.relay.worker_zone
}

output "lifecycle_function_name" {
  description = "Name of the lifecycle function; null while worker_enabled is false."
  value       = module.relay.lifecycle_function_name
}

output "worker_ssm_parameters" {
  description = "Names of the SecureString parameters the worker reads, which tofu never creates: the owner creates them before the first boot, or `relay-cloud up` stores the provider key. The GitHub App and Pushover ones can be left out."
  value       = module.relay.worker_ssm_parameters
}

output "github_token_function_name" {
  description = "Name of the GitHub token function, the value of /relay/config/github_token_function and of --function when its package is deployed by hand; null while worker_enabled is false."
  value       = module.relay.github_token_function_name
}

output "module_digest" {
  description = "A digest of the module's own files, so `relay-cloud update` can tell that the infrastructure a stack applied fits the checkout's code."
  value       = module.relay.module_digest
}

output "notify_function_name" {
  description = "Name of the function that posts owner topic messages to Pushover; null while worker_enabled is false."
  value       = module.relay.notify_function_name
}

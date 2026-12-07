output "api_url" {
  value = module.relay.api_url
}

output "dashboard_domain" {
  value = module.relay.dashboard_domain
}

output "dashboard_url" {
  value = module.relay.dashboard_url
}

output "dashboard_cname_target" {
  value = module.relay.dashboard_cname_target
}

output "dashboard_certificate_validation" {
  value = module.relay.dashboard_certificate_validation
}

output "dashboard_bucket" {
  value = module.relay.dashboard_bucket
}

output "dashboard_distribution_id" {
  value = module.relay.dashboard_distribution_id
}

output "user_pool_id" {
  value = module.relay.user_pool_id
}

output "user_pool_domain" {
  value = module.relay.user_pool_domain
}

output "dashboard_client_id" {
  value = module.relay.dashboard_client_id
}

output "cli_client_id" {
  value = module.relay.cli_client_id
}

output "api_scopes" {
  value = module.relay.api_scopes
}

output "table_name" {
  value = module.relay.table_name
}

output "bucket_names" {
  value = module.relay.bucket_names
}

output "topic_arn" {
  value = module.relay.topic_arn
}

output "api_function_name" {
  value = module.relay.api_function_name
}

output "ci_deploy_role_arn" {
  value = module.relay.ci_deploy_role_arn
}

output "lifecycle_role_arn" {
  value = module.relay.lifecycle_role_arn
}

output "controller_role_arn" {
  value = module.relay.controller_role_arn
}

output "issuer_url" {
  value = module.relay.issuer_url
}

output "auth_url" {
  value = module.relay.auth_url
}

output "cli_env" {
  value = module.relay.cli_env
}

output "worker_instance_id" {
  value = module.relay.worker_instance_id
}

output "worker_data_volume_id" {
  value = module.relay.worker_data_volume_id
}

output "worker_zone" {
  value = module.relay.worker_zone
}

output "lifecycle_function_name" {
  value = module.relay.lifecycle_function_name
}

output "worker_ssm_parameters" {
  value = module.relay.worker_ssm_parameters
}

output "github_token_function_name" {
  value = module.relay.github_token_function_name
}

output "notify_function_name" {
  value = module.relay.notify_function_name
}

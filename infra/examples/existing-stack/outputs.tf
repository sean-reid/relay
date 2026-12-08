output "api_url" {
  description = "Base URL of the control API."
  value       = module.relay.api_url
}

output "dashboard_url" {
  description = "HTTPS address of the dashboard."
  value       = module.relay.dashboard_url
}

output "cli_env" {
  description = "Settings file for the CLI: terraform output -raw cli_env."
  value       = module.relay.cli_env
}

output "worker_ssm_parameters" {
  description = "SecureString parameters to create by hand before the worker's first boot."
  value       = module.relay.worker_ssm_parameters
}

output "worker_instance_id" {
  description = "Id of the worker instance."
  value       = module.relay.worker_instance_id
}

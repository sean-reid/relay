module "relay" {
  source = "../relay"

  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }

  name_prefix                = var.name_prefix
  owner_email                = var.owner_email
  api_artifact               = var.api_artifact
  broker_artifact            = var.broker_artifact
  api_handler                = var.api_handler
  api_runtime                = var.api_runtime
  api_memory_mb              = var.api_memory_mb
  api_timeout_seconds        = var.api_timeout_seconds
  api_throttle_rate          = var.api_throttle_rate
  api_throttle_burst         = var.api_throttle_burst
  cli_callback_url           = var.cli_callback_url
  dashboard_domain           = var.dashboard_domain
  dashboard_domain_live      = var.dashboard_domain_live
  log_retention_days         = var.log_retention_days
  controller_principal_arn   = var.controller_principal_arn
  month_limit_usd            = var.month_limit_usd
  worker_enabled             = var.worker_enabled
  worker_instance_type       = var.worker_instance_type
  worker_data_volume_gb      = var.worker_data_volume_gb
  worker_release             = var.worker_release
  worker_availability_zone   = var.worker_availability_zone
  worker_month_limit_usd     = var.worker_month_limit_usd
  budget_usd                 = var.budget_usd
  lifecycle_handler          = var.lifecycle_handler
  lifecycle_schedule_enabled = var.lifecycle_schedule_enabled
  broker_handler             = var.broker_handler
  routing_repositories       = var.routing_repositories
  routing_all_repositories   = var.routing_all_repositories
  routing_daily_limit        = var.routing_daily_limit

  routing_excluded_repositories = var.routing_excluded_repositories
  pass_chance_enabled        = var.pass_chance_enabled
  pass_chance_daily_limit    = var.pass_chance_daily_limit
  broker_repositories        = var.broker_repositories
  broker_hourly_limit        = var.broker_hourly_limit
}

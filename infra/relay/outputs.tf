output "api_url" {
  description = "Base URL of the control API."
  value       = aws_apigatewayv2_api.main.api_endpoint
}

output "dashboard_domain" {
  description = "CloudFront domain serving the dashboard."
  value       = aws_cloudfront_distribution.dashboard.domain_name
}

output "dashboard_url" {
  description = "HTTPS address of the dashboard, for RELAY_DASHBOARD_URL."
  value       = "${local.dashboard_origin}/"
}

output "dashboard_cname_target" {
  description = "Where the CNAME record for the custom host name points."
  value       = aws_cloudfront_distribution.dashboard.domain_name
}

output "dashboard_certificate_validation" {
  description = "DNS record that validates the dashboard certificate; empty without dashboard_domain."
  value = local.dashboard_custom ? tomap({
    name  = tolist(aws_acm_certificate.dashboard[0].domain_validation_options)[0].resource_record_name
    type  = tolist(aws_acm_certificate.dashboard[0].domain_validation_options)[0].resource_record_type
    value = tolist(aws_acm_certificate.dashboard[0].domain_validation_options)[0].resource_record_value
  }) : tomap({})
}

output "dashboard_certificate_arn" {
  description = "ARN of the dashboard certificate in us-east-1; empty without dashboard_domain."
  value       = local.dashboard_custom ? aws_acm_certificate.dashboard[0].arn : ""
}

output "dashboard_bucket" {
  description = "Bucket the dashboard assets are uploaded to."
  value       = aws_s3_bucket.dashboard.id
}

output "dashboard_distribution_id" {
  description = "CloudFront distribution id, for cache invalidation after an upload."
  value       = aws_cloudfront_distribution.dashboard.id
}

output "user_pool_id" {
  description = "Cognito user pool id."
  value       = aws_cognito_user_pool.main.id
}

output "user_pool_domain" {
  description = "Cognito hosted domain prefix used for the login pages."
  value       = aws_cognito_user_pool_domain.main.domain
}

output "dashboard_client_id" {
  description = "Public Cognito client for the dashboard."
  value       = aws_cognito_user_pool_client.dashboard.id
}

output "cli_client_id" {
  description = "Public Cognito client for the CLI."
  value       = aws_cognito_user_pool_client.cli.id
}

output "api_scopes" {
  description = "Fully qualified OAuth scopes the API requires."
  value       = [for s in values(local.api_scopes) : "${aws_cognito_resource_server.api.identifier}/${s}"]
}

output "table_name" {
  description = "Name of the DynamoDB table."
  value       = aws_dynamodb_table.main.name
}

output "bucket_names" {
  description = "Names of the data buckets, keyed by purpose."
  value       = { for k, b in aws_s3_bucket.data : k => b.id }
}

output "topic_arn" {
  description = "ARN of the owner notification topic."
  value       = aws_sns_topic.owner.arn
}

output "api_function_name" {
  description = "Name of the control API Lambda function."
  value       = aws_lambda_function.api.function_name
}

output "ci_deploy_role_arn" {
  description = "Role the production environment of ci_deploy_repository assumes to deploy; null without ci_deploy_repository."
  value       = one(aws_iam_role.ci_deploy[*].arn)
}

output "lifecycle_role_arn" {
  description = "Role reserved for the lifecycle Lambda."
  value       = aws_iam_role.lifecycle.arn
}

output "controller_role_arn" {
  description = "Role the controller assumes. The worker machine has its own instance role."
  value       = aws_iam_role.controller.arn
}

output "issuer_url" {
  description = "Token issuer URL for the user pool."
  value       = local.issuer_url
}

output "auth_url" {
  description = "Hosted UI base URL for the login pages."
  value       = local.auth_url
}

output "cli_env" {
  description = "Settings file for the CLI, to save as ~/.relay/env: tofu output -raw cli_env."
  value = join("\n", [
    "RELAY_API_URL=${aws_apigatewayv2_api.main.api_endpoint}",
    "RELAY_AUTH_URL=${local.auth_url}",
    "RELAY_AUTH_ISSUER=${local.issuer_url}",
    "RELAY_CLI_CLIENT_ID=${aws_cognito_user_pool_client.cli.id}",
    "RELAY_AUTH_SCOPES=${join(" ", local.oauth_scopes)}",
    "",
  ])
}

output "worker_instance_id" {
  description = "Id of the worker instance; null while worker_enabled is false."
  value       = one(aws_instance.worker[*].id)
}

output "worker_data_volume_id" {
  description = "Id of the worker's data volume; null while worker_enabled is false. Its prevent_destroy ends with the module block, as do the guards on the data buckets: removing the block plans to destroy all of them, so take what you mean to keep out of the state first (tofu state rm)."
  value       = one(aws_ebs_volume.worker_data[*].id)
}

output "worker_zone" {
  description = "Availability zone chosen for the worker; set worker_availability_zone to this value to pin it. Null while worker_enabled is false."
  value       = var.worker_enabled ? local.worker_zone : null
}

output "lifecycle_function_name" {
  description = "Name of the lifecycle function; null while worker_enabled is false."
  value       = one(aws_lambda_function.lifecycle[*].function_name)
}

output "worker_ssm_parameters" {
  description = "Names of the SecureString parameters the worker reads, which tofu never creates: the owner creates them before the first boot, or `relay-cloud up` stores the provider key. The GitHub App and Pushover ones can be left out."
  value       = var.worker_enabled ? local.worker_secret_names : []
}

output "github_token_function_name" {
  description = "Name of the GitHub token function, the value of /relay/config/github_token_function and of --function when its package is deployed by hand; null while worker_enabled is false."
  value       = one(aws_lambda_function.broker[*].function_name)
}

output "module_digest" {
  description = "A digest of the module's own files, so `relay-cloud update` can tell that the infrastructure a stack applied fits the checkout's code."
  value       = sha256(join("\n", [for f in sort(fileset(path.module, "*")) : "${f} ${filesha256("${path.module}/${f}")}" if !startswith(f, ".")]))
}

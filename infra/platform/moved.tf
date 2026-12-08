moved {
  from = aws_acm_certificate.dashboard
  to   = module.relay.aws_acm_certificate.dashboard
}

moved {
  from = aws_acm_certificate_validation.dashboard
  to   = module.relay.aws_acm_certificate_validation.dashboard
}

moved {
  from = aws_apigatewayv2_api.main
  to   = module.relay.aws_apigatewayv2_api.main
}

moved {
  from = aws_apigatewayv2_authorizer.jwt
  to   = module.relay.aws_apigatewayv2_authorizer.jwt
}

moved {
  from = aws_apigatewayv2_integration.api
  to   = module.relay.aws_apigatewayv2_integration.api
}

moved {
  from = aws_apigatewayv2_route.api
  to   = module.relay.aws_apigatewayv2_route.api
}

moved {
  from = aws_apigatewayv2_route.health
  to   = module.relay.aws_apigatewayv2_route.health
}

moved {
  from = aws_apigatewayv2_stage.default
  to   = module.relay.aws_apigatewayv2_stage.default
}

moved {
  from = aws_budgets_budget.worker
  to   = module.relay.aws_budgets_budget.worker
}

moved {
  from = aws_cloudfront_distribution.dashboard
  to   = module.relay.aws_cloudfront_distribution.dashboard
}

moved {
  from = aws_cloudfront_function.spa_routes
  to   = module.relay.aws_cloudfront_function.spa_routes
}

moved {
  from = aws_cloudfront_origin_access_control.dashboard
  to   = module.relay.aws_cloudfront_origin_access_control.dashboard
}

moved {
  from = aws_cloudfront_response_headers_policy.dashboard
  to   = module.relay.aws_cloudfront_response_headers_policy.dashboard
}

moved {
  from = aws_cloudwatch_event_rule.lifecycle
  to   = module.relay.aws_cloudwatch_event_rule.lifecycle
}

moved {
  from = aws_cloudwatch_event_target.lifecycle
  to   = module.relay.aws_cloudwatch_event_target.lifecycle
}

moved {
  from = aws_cloudwatch_log_group.api
  to   = module.relay.aws_cloudwatch_log_group.api
}

moved {
  from = aws_cloudwatch_log_group.broker
  to   = module.relay.aws_cloudwatch_log_group.broker
}

moved {
  from = aws_cloudwatch_log_group.http_api
  to   = module.relay.aws_cloudwatch_log_group.http_api
}

moved {
  from = aws_cloudwatch_log_group.lifecycle
  to   = module.relay.aws_cloudwatch_log_group.lifecycle
}

moved {
  from = aws_cloudwatch_log_group.notify
  to   = module.relay.aws_cloudwatch_log_group.notify
}

moved {
  from = aws_cloudwatch_log_metric_filter.broker_issued
  to   = module.relay.aws_cloudwatch_log_metric_filter.broker_issued
}

moved {
  from = aws_cloudwatch_log_metric_filter.broker_refusals
  to   = module.relay.aws_cloudwatch_log_metric_filter.broker_refusals
}

moved {
  from = aws_cloudwatch_log_metric_filter.notify_dropped
  to   = module.relay.aws_cloudwatch_log_metric_filter.notify_dropped
}

moved {
  from = aws_cloudwatch_metric_alarm.broker_errors
  to   = module.relay.aws_cloudwatch_metric_alarm.broker_errors
}

moved {
  from = aws_cloudwatch_metric_alarm.broker_issued
  to   = module.relay.aws_cloudwatch_metric_alarm.broker_issued
}

moved {
  from = aws_cloudwatch_metric_alarm.broker_refusals
  to   = module.relay.aws_cloudwatch_metric_alarm.broker_refusals
}

moved {
  from = aws_cloudwatch_metric_alarm.lifecycle_errors
  to   = module.relay.aws_cloudwatch_metric_alarm.lifecycle_errors
}

moved {
  from = aws_cloudwatch_metric_alarm.notify_dropped
  to   = module.relay.aws_cloudwatch_metric_alarm.notify_dropped
}

moved {
  from = aws_cloudwatch_metric_alarm.notify_errors
  to   = module.relay.aws_cloudwatch_metric_alarm.notify_errors
}

moved {
  from = aws_cognito_resource_server.api
  to   = module.relay.aws_cognito_resource_server.api
}

moved {
  from = aws_cognito_user_pool.main
  to   = module.relay.aws_cognito_user_pool.main
}

moved {
  from = aws_cognito_user_pool_client.cli
  to   = module.relay.aws_cognito_user_pool_client.cli
}

moved {
  from = aws_cognito_user_pool_client.dashboard
  to   = module.relay.aws_cognito_user_pool_client.dashboard
}

moved {
  from = aws_cognito_user_pool_domain.main
  to   = module.relay.aws_cognito_user_pool_domain.main
}

moved {
  from = aws_default_security_group.worker
  to   = module.relay.aws_default_security_group.worker
}

moved {
  from = aws_dynamodb_table.main
  to   = module.relay.aws_dynamodb_table.main
}

moved {
  from = aws_ebs_volume.worker_data
  to   = module.relay.aws_ebs_volume.worker_data
}

moved {
  from = aws_iam_instance_profile.worker
  to   = module.relay.aws_iam_instance_profile.worker
}

moved {
  from = aws_iam_openid_connect_provider.github
  to   = module.relay.aws_iam_openid_connect_provider.github
}

moved {
  from = aws_iam_role.api
  to   = module.relay.aws_iam_role.api
}

moved {
  from = aws_iam_role.broker
  to   = module.relay.aws_iam_role.broker
}

moved {
  from = aws_iam_role.ci_deploy
  to   = module.relay.aws_iam_role.ci_deploy
}

moved {
  from = aws_iam_role.controller
  to   = module.relay.aws_iam_role.controller
}

moved {
  from = aws_iam_role.lifecycle
  to   = module.relay.aws_iam_role.lifecycle
}

moved {
  from = aws_iam_role.notify
  to   = module.relay.aws_iam_role.notify
}

moved {
  from = aws_iam_role.worker
  to   = module.relay.aws_iam_role.worker
}

moved {
  from = aws_iam_role_policy.api
  to   = module.relay.aws_iam_role_policy.api
}

moved {
  from = aws_iam_role_policy.api_guardrails
  to   = module.relay.aws_iam_role_policy.api_guardrails
}

moved {
  from = aws_iam_role_policy.api_nudge
  to   = module.relay.aws_iam_role_policy.api_nudge
}

moved {
  from = aws_iam_role_policy.api_routing
  to   = module.relay.aws_iam_role_policy.api_routing
}

moved {
  from = aws_iam_role_policy.broker
  to   = module.relay.aws_iam_role_policy.broker
}

moved {
  from = aws_iam_role_policy.broker_guardrails
  to   = module.relay.aws_iam_role_policy.broker_guardrails
}

moved {
  from = aws_iam_role_policy.ci_deploy
  to   = module.relay.aws_iam_role_policy.ci_deploy
}

moved {
  from = aws_iam_role_policy.ci_deploy_guardrails
  to   = module.relay.aws_iam_role_policy.ci_deploy_guardrails
}

moved {
  from = aws_iam_role_policy.ci_deploy_lifecycle
  to   = module.relay.aws_iam_role_policy.ci_deploy_lifecycle
}

moved {
  from = aws_iam_role_policy.ci_deploy_notify
  to   = module.relay.aws_iam_role_policy.ci_deploy_notify
}

moved {
  from = aws_iam_role_policy.controller
  to   = module.relay.aws_iam_role_policy.controller
}

moved {
  from = aws_iam_role_policy.controller_guardrails
  to   = module.relay.aws_iam_role_policy.controller_guardrails
}

moved {
  from = aws_iam_role_policy.lifecycle
  to   = module.relay.aws_iam_role_policy.lifecycle
}

moved {
  from = aws_iam_role_policy.lifecycle_guardrails
  to   = module.relay.aws_iam_role_policy.lifecycle_guardrails
}

moved {
  from = aws_iam_role_policy.lifecycle_worker
  to   = module.relay.aws_iam_role_policy.lifecycle_worker
}

moved {
  from = aws_iam_role_policy.notify
  to   = module.relay.aws_iam_role_policy.notify
}

moved {
  from = aws_iam_role_policy.notify_guardrails
  to   = module.relay.aws_iam_role_policy.notify_guardrails
}

moved {
  from = aws_iam_role_policy.worker
  to   = module.relay.aws_iam_role_policy.worker
}

moved {
  from = aws_iam_role_policy.worker_guardrails
  to   = module.relay.aws_iam_role_policy.worker_guardrails
}

moved {
  from = aws_instance.worker
  to   = module.relay.aws_instance.worker
}

moved {
  from = aws_internet_gateway.worker
  to   = module.relay.aws_internet_gateway.worker
}

moved {
  from = aws_lambda_alias.api_live
  to   = module.relay.aws_lambda_alias.api_live
}

moved {
  from = aws_lambda_alias.broker_live
  to   = module.relay.aws_lambda_alias.broker_live
}

moved {
  from = aws_lambda_alias.lifecycle_live
  to   = module.relay.aws_lambda_alias.lifecycle_live
}

moved {
  from = aws_lambda_alias.notify_live
  to   = module.relay.aws_lambda_alias.notify_live
}

moved {
  from = aws_lambda_function.api
  to   = module.relay.aws_lambda_function.api
}

moved {
  from = aws_lambda_function.broker
  to   = module.relay.aws_lambda_function.broker
}

moved {
  from = aws_lambda_function.lifecycle
  to   = module.relay.aws_lambda_function.lifecycle
}

moved {
  from = aws_lambda_function.notify
  to   = module.relay.aws_lambda_function.notify
}

moved {
  from = aws_lambda_function_event_invoke_config.broker_latest
  to   = module.relay.aws_lambda_function_event_invoke_config.broker_latest
}

moved {
  from = aws_lambda_function_event_invoke_config.broker_live
  to   = module.relay.aws_lambda_function_event_invoke_config.broker_live
}

moved {
  from = aws_lambda_function_event_invoke_config.lifecycle_latest
  to   = module.relay.aws_lambda_function_event_invoke_config.lifecycle_latest
}

moved {
  from = aws_lambda_function_event_invoke_config.lifecycle_live
  to   = module.relay.aws_lambda_function_event_invoke_config.lifecycle_live
}

moved {
  from = aws_lambda_function_event_invoke_config.notify_live
  to   = module.relay.aws_lambda_function_event_invoke_config.notify_live
}

moved {
  from = aws_lambda_permission.api_gateway
  to   = module.relay.aws_lambda_permission.api_gateway
}

moved {
  from = aws_lambda_permission.lifecycle_schedule
  to   = module.relay.aws_lambda_permission.lifecycle_schedule
}

moved {
  from = aws_lambda_permission.notify_owner_topic
  to   = module.relay.aws_lambda_permission.notify_owner_topic
}

moved {
  from = aws_route_table.worker
  to   = module.relay.aws_route_table.worker
}

moved {
  from = aws_route_table_association.worker
  to   = module.relay.aws_route_table_association.worker
}

moved {
  from = aws_s3_bucket.dashboard
  to   = module.relay.aws_s3_bucket.dashboard
}

moved {
  from = aws_s3_bucket.data
  to   = module.relay.aws_s3_bucket.data
}

moved {
  from = aws_s3_bucket_lifecycle_configuration.evidence
  to   = module.relay.aws_s3_bucket_lifecycle_configuration.evidence
}

moved {
  from = aws_s3_bucket_lifecycle_configuration.inputs
  to   = module.relay.aws_s3_bucket_lifecycle_configuration.inputs
}

moved {
  from = aws_s3_bucket_lifecycle_configuration.reports
  to   = module.relay.aws_s3_bucket_lifecycle_configuration.reports
}

moved {
  from = aws_s3_bucket_policy.dashboard
  to   = module.relay.aws_s3_bucket_policy.dashboard
}

moved {
  from = aws_s3_bucket_policy.data
  to   = module.relay.aws_s3_bucket_policy.data
}

moved {
  from = aws_s3_bucket_public_access_block.dashboard
  to   = module.relay.aws_s3_bucket_public_access_block.dashboard
}

moved {
  from = aws_s3_bucket_public_access_block.data
  to   = module.relay.aws_s3_bucket_public_access_block.data
}

moved {
  from = aws_s3_bucket_server_side_encryption_configuration.dashboard
  to   = module.relay.aws_s3_bucket_server_side_encryption_configuration.dashboard
}

moved {
  from = aws_s3_bucket_server_side_encryption_configuration.data
  to   = module.relay.aws_s3_bucket_server_side_encryption_configuration.data
}

moved {
  from = aws_s3_bucket_versioning.data
  to   = module.relay.aws_s3_bucket_versioning.data
}

moved {
  from = aws_security_group.worker
  to   = module.relay.aws_security_group.worker
}

moved {
  from = aws_sns_topic.notify_alarms
  to   = module.relay.aws_sns_topic.notify_alarms
}

moved {
  from = aws_sns_topic.owner
  to   = module.relay.aws_sns_topic.owner
}

moved {
  from = aws_sns_topic_subscription.notify
  to   = module.relay.aws_sns_topic_subscription.notify
}

moved {
  from = aws_sns_topic_subscription.notify_alarms_email
  to   = module.relay.aws_sns_topic_subscription.notify_alarms_email
}

moved {
  from = aws_sns_topic_subscription.owner_email
  to   = module.relay.aws_sns_topic_subscription.owner_email
}

moved {
  from = aws_ssm_parameter.worker_config
  to   = module.relay.aws_ssm_parameter.worker_config
}

moved {
  from = aws_ssm_parameter.worker_github_token_function
  to   = module.relay.aws_ssm_parameter.worker_github_token_function
}

moved {
  from = aws_ssm_parameter.worker_hand_edited
  to   = module.relay.aws_ssm_parameter.worker_hand_edited
}

moved {
  from = aws_ssm_parameter.worker_instance_id
  to   = module.relay.aws_ssm_parameter.worker_instance_id
}

moved {
  from = aws_ssm_parameter.worker_notice_topic
  to   = module.relay.aws_ssm_parameter.worker_notice_topic
}

moved {
  from = aws_subnet.worker
  to   = module.relay.aws_subnet.worker
}

moved {
  from = aws_volume_attachment.worker_data
  to   = module.relay.aws_volume_attachment.worker_data
}

moved {
  from = aws_vpc.worker
  to   = module.relay.aws_vpc.worker
}

moved {
  from = random_id.suffix
  to   = module.relay.random_id.suffix
}

moved {
  from = aws_s3_bucket_lifecycle_configuration.inputs_reports["inputs"]
  to   = module.relay.aws_s3_bucket_lifecycle_configuration.inputs
}

moved {
  from = aws_s3_bucket_lifecycle_configuration.inputs_reports["reports"]
  to   = module.relay.aws_s3_bucket_lifecycle_configuration.reports
}

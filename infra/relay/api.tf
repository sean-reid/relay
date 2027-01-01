resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/${var.name_prefix}-api"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "lifecycle" {
  name              = "/aws/lambda/${var.name_prefix}-lifecycle"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "http_api" {
  name              = "/aws/apigateway/${var.name_prefix}-api"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

resource "aws_lambda_function" "api" {
  function_name = "${var.name_prefix}-api"
  role          = aws_iam_role.api.arn
  runtime       = var.api_runtime
  handler       = var.api_handler
  architectures = ["arm64"]
  memory_size   = var.api_memory_mb
  timeout       = var.api_timeout_seconds
  publish       = true

  filename          = var.api_artifact.filename
  source_code_hash  = var.api_artifact.filename == null ? null : filebase64sha256(var.api_artifact.filename)
  s3_bucket         = var.api_artifact.s3_bucket
  s3_key            = var.api_artifact.s3_key
  s3_object_version = var.api_artifact.s3_object_version

  environment {
    variables = merge(
      {
        RELAY_TABLE_NAME      = aws_dynamodb_table.main.name
        RELAY_INPUTS_BUCKET   = aws_s3_bucket.data["inputs"].id
        RELAY_EVIDENCE_BUCKET = aws_s3_bucket.data["evidence"].id
        RELAY_REPORTS_BUCKET  = aws_s3_bucket.data["reports"].id
        RELAY_TOPIC_ARN       = aws_sns_topic.owner.arn

        RELAY_ROUTING_KEY_PARAMETER = local.routing_key_parameter
        RELAY_ANSWER_KEY_PARAMETER  = local.answer_link_key_parameter
        RELAY_ROUTING_REPOSITORIES  = join(",", var.routing_repositories)
      },
      var.month_limit_usd == null ? {} : { RELAY_MONTH_LIMIT_USD = var.month_limit_usd },
      var.worker_enabled ? { RELAY_LIFECYCLE_FUNCTION = local.lifecycle_name } : {},
      var.worker_enabled ? { RELAY_BROKER_REPOSITORIES_PARAMETER = aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].name } : {},
      var.routing_all_repositories ? { RELAY_ROUTING_ALL_REPOSITORIES = "1" } : {},
      length(var.routing_excluded_repositories) == 0 ? {} : { RELAY_ROUTING_EXCLUDED_REPOSITORIES = join(",", var.routing_excluded_repositories) },
      var.routing_daily_limit == 500 ? {} : { RELAY_ROUTING_DAILY_LIMIT = tostring(var.routing_daily_limit) },
      var.pass_chance_enabled ? { RELAY_PASS_CHANCE = "1", RELAY_PASS_CHANCE_DAILY_LIMIT = tostring(var.pass_chance_daily_limit) } : {},
    )
  }

  logging_config {
    log_format = "JSON"
    log_group  = aws_cloudwatch_log_group.api.name
  }

  tags = var.tags

  depends_on = [aws_iam_role_policy.api]

  lifecycle {
    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]
  }
}

resource "aws_lambda_alias" "api_live" {
  name             = "live"
  function_name    = aws_lambda_function.api.function_name
  function_version = aws_lambda_function.api.version

  lifecycle {
    ignore_changes = [function_version]
  }
}

resource "aws_apigatewayv2_api" "main" {
  name          = "${var.name_prefix}-api"
  protocol_type = "HTTP"

  cors_configuration {
    allow_origins  = [local.dashboard_origin]
    allow_methods  = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    allow_headers  = ["authorization", "content-type"]
    expose_headers = ["retry-after"]
    max_age        = 3600
  }

  tags = var.tags
}

resource "aws_apigatewayv2_authorizer" "jwt" {
  api_id           = aws_apigatewayv2_api.main.id
  name             = "cognito"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    issuer = local.issuer_url
    audience = [
      aws_cognito_user_pool_client.dashboard.id,
      aws_cognito_user_pool_client.cli.id,
    ]
  }
}

resource "aws_apigatewayv2_integration" "api" {
  api_id                 = aws_apigatewayv2_api.main.id
  integration_type       = "AWS_PROXY"
  integration_method     = "POST"
  integration_uri        = aws_lambda_alias.api_live.invoke_arn
  payload_format_version = "2.0"
}

locals {
  routes = {
    "GET /{proxy+}"    = local.api_scopes.read
    "POST /{proxy+}"   = local.api_scopes.write
    "PUT /{proxy+}"    = local.api_scopes.write
    "PATCH /{proxy+}"  = local.api_scopes.write
    "DELETE /{proxy+}" = local.api_scopes.write
  }
}

resource "aws_apigatewayv2_route" "api" {
  for_each = local.routes

  api_id               = aws_apigatewayv2_api.main.id
  route_key            = each.key
  target               = "integrations/${aws_apigatewayv2_integration.api.id}"
  authorization_type   = "JWT"
  authorizer_id        = aws_apigatewayv2_authorizer.jwt.id
  authorization_scopes = ["${aws_cognito_resource_server.api.identifier}/${each.value}"]
}

resource "aws_apigatewayv2_route" "health" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /health"
  target             = "integrations/${aws_apigatewayv2_integration.api.id}"
  authorization_type = "NONE"
}

# The two routes of an answer link. Each checks the signed token in the path before it reads the
# store; every other route stays behind the authorizer.
locals {
  answer_link_routes = ["GET /a/{token}", "POST /a/{token}/choose"]
}

resource "aws_apigatewayv2_route" "answer_link" {
  for_each = toset(local.answer_link_routes)

  api_id             = aws_apigatewayv2_api.main.id
  route_key          = each.key
  target             = "integrations/${aws_apigatewayv2_integration.api.id}"
  authorization_type = "NONE"
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.main.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_rate_limit  = var.api_throttle_rate
    throttling_burst_limit = var.api_throttle_burst
  }

  route_settings {
    route_key              = aws_apigatewayv2_route.health.route_key
    throttling_rate_limit  = 2
    throttling_burst_limit = 5
  }

  dynamic "route_settings" {
    for_each = aws_apigatewayv2_route.answer_link

    content {
      route_key              = route_settings.value.route_key
      throttling_rate_limit  = var.answer_link_throttle_rate
      throttling_burst_limit = var.answer_link_throttle_burst
    }
  }

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.http_api.arn
    format = jsonencode({
      requestId      = "$context.requestId"
      routeKey       = "$context.routeKey"
      status         = "$context.status"
      responseLength = "$context.responseLength"
      latencyMs      = "$context.responseLatency"
      sourceIp       = "$context.identity.sourceIp"
      authError      = "$context.authorizer.error"
    })
  }

  tags = var.tags
}

resource "aws_lambda_permission" "api_gateway" {
  statement_id  = "AllowHttpApi"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  qualifier     = aws_lambda_alias.api_live.name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.main.execution_arn}/*/*"
}

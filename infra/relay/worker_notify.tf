locals {
  notify_name              = "${var.name_prefix}-notify"
  pushover_token_parameter = "/relay/secrets/pushover-api-token"
  pushover_user_parameter  = "/relay/secrets/pushover-user-key"
  pushover_parameter_names = [local.pushover_token_parameter, local.pushover_user_parameter]
  pushover_parameter_arns = [
    for name in local.pushover_parameter_names :
    "${local.worker_arn_base}:ssm:${local.region}:${local.worker_account}:parameter${name}"
  ]
}

resource "aws_ssm_parameter" "worker_notice_topic" {
  count = local.worker_count

  name  = "/relay/config/notice_topic_arn"
  type  = "String"
  value = aws_sns_topic.owner.arn

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "notify" {
  count = local.worker_count

  name              = "/aws/lambda/${local.notify_name}"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

resource "aws_iam_role" "notify" {
  count = local.worker_count

  name               = local.notify_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

data "aws_iam_policy_document" "notify" {
  count = local.worker_count

  statement {
    sid = "WriteOwnLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.notify[0].arn}:log-stream:*"]
  }

  statement {
    sid       = "ReadTheTwoPushoverParameters"
    actions   = ["ssm:GetParameter"]
    resources = local.pushover_parameter_arns
  }

  statement {
    sid       = "CountForwardedNotices"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["NOTIFY"]
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "DecryptParametersWithTheDefaultKey"
    actions   = ["kms:Decrypt"]
    resources = [data.aws_kms_alias.worker_ssm[0].target_key_arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${local.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "notify" {
  count = local.worker_count

  name   = "notify"
  role   = aws_iam_role.notify[0].id
  policy = data.aws_iam_policy_document.notify[0].json
}

resource "aws_iam_role_policy" "notify_guardrails" {
  count = local.worker_count

  name   = "guardrails"
  role   = aws_iam_role.notify[0].id
  policy = data.aws_iam_policy_document.guardrails.json
}

resource "aws_lambda_function" "notify" {
  count = local.worker_count

  function_name = local.notify_name
  role          = aws_iam_role.notify[0].arn
  runtime       = var.api_runtime
  handler       = "relay_notify.handler.handle"
  architectures = ["arm64"]
  memory_size   = 128
  timeout       = 20
  publish       = true

  filename          = var.api_artifact.filename
  source_code_hash  = var.api_artifact.filename == null ? null : filebase64sha256(var.api_artifact.filename)
  s3_bucket         = var.api_artifact.s3_bucket
  s3_key            = var.api_artifact.s3_key
  s3_object_version = var.api_artifact.s3_object_version

  environment {
    variables = {
      RELAY_PUSHOVER_TOKEN_PARAMETER = local.pushover_token_parameter
      RELAY_PUSHOVER_USER_PARAMETER  = local.pushover_user_parameter
      RELAY_LINK_PREFIX              = "${local.dashboard_origin}/"
      RELAY_TABLE_NAME               = aws_dynamodb_table.main.name
    }
  }

  logging_config {
    log_format = "JSON"
    log_group  = aws_cloudwatch_log_group.notify[0].name
  }

  tags = var.tags

  depends_on = [aws_iam_role_policy.notify]

  lifecycle {
    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]
  }
}

resource "aws_lambda_alias" "notify_live" {
  count = local.worker_count

  name             = "live"
  function_name    = aws_lambda_function.notify[0].function_name
  function_version = aws_lambda_function.notify[0].version

  lifecycle {
    ignore_changes = [function_version]
  }
}

resource "aws_lambda_function_event_invoke_config" "notify_live" {
  count = local.worker_count

  function_name                = aws_lambda_function.notify[0].function_name
  qualifier                    = aws_lambda_alias.notify_live[0].name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 3600
}

resource "aws_lambda_permission" "notify_owner_topic" {
  count = local.worker_count

  statement_id  = "AllowOwnerTopic"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.notify[0].function_name
  qualifier     = aws_lambda_alias.notify_live[0].name
  principal     = "sns.amazonaws.com"
  source_arn    = aws_sns_topic.owner.arn
}

resource "aws_sns_topic_subscription" "notify" {
  count = local.worker_count

  topic_arn = aws_sns_topic.owner.arn
  protocol  = "lambda"
  endpoint  = aws_lambda_alias.notify_live[0].arn

  depends_on = [aws_lambda_permission.notify_owner_topic]
}

# The function's own alarms go to a second topic whose only subscriber is the owner's email, so a
# broken function never has to carry the message that it is broken.
resource "aws_sns_topic" "notify_alarms" {
  count = var.alarm_topic_arn == null ? local.worker_count : 0

  name = "${var.name_prefix}-owner-alarms"

  tags = var.tags
}

resource "aws_sns_topic_subscription" "notify_alarms_email" {
  count = var.alarm_topic_arn == null ? local.worker_count : 0

  topic_arn = aws_sns_topic.notify_alarms[0].arn
  protocol  = "email"
  endpoint  = var.owner_email
}

resource "aws_cloudwatch_metric_alarm" "notify_errors" {
  count = local.worker_count

  alarm_name          = "${local.notify_name}-errors"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.notify[0].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.notify_alarm_topic_arn]

  tags = var.tags
}

resource "aws_cloudwatch_log_metric_filter" "notify_dropped" {
  count = local.worker_count

  name           = "${local.notify_name}-dropped"
  log_group_name = aws_cloudwatch_log_group.notify[0].name
  pattern        = "{ $.level = \"ERROR\" && $.message = \"a notice was dropped*\" }"

  metric_transformation {
    name          = "NoticesDropped"
    namespace     = "relay/notify"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "notify_dropped" {
  count = local.worker_count

  alarm_name          = "${local.notify_name}-dropped"
  namespace           = "relay/notify"
  metric_name         = "NoticesDropped"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.notify_alarm_topic_arn]

  tags = var.tags

  depends_on = [aws_cloudwatch_log_metric_filter.notify_dropped]
}

data "aws_iam_policy_document" "ci_deploy_notify" {
  count = local.ci_deploy ? local.worker_count : 0

  statement {
    sid = "UpdateNotifyCode"
    actions = [
      "lambda:UpdateFunctionCode",
      "lambda:PublishVersion",
      "lambda:GetFunctionConfiguration",
    ]
    resources = [aws_lambda_function.notify[0].arn]
  }

  statement {
    sid       = "MoveNotifyAlias"
    actions   = ["lambda:UpdateAlias", "lambda:GetAlias"]
    resources = [aws_lambda_function.notify[0].arn, aws_lambda_alias.notify_live[0].arn]
  }
}

resource "aws_iam_role_policy" "ci_deploy_notify" {
  count = local.ci_deploy ? local.worker_count : 0

  name   = "ci-deploy-notify"
  role   = aws_iam_role.ci_deploy[0].id
  policy = data.aws_iam_policy_document.ci_deploy_notify[0].json
}

output "notify_function_name" {
  description = "Name of the function that posts owner topic messages to Pushover; null while worker_enabled is false."
  value       = one(aws_lambda_function.notify[*].function_name)
}

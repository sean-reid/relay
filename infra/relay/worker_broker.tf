locals {
  broker_artifact = var.broker_artifact == null ? var.api_artifact : var.broker_artifact
  broker_name     = "${var.name_prefix}-github-token"
  broker_parameter_names = [
    "/relay/secrets/github-app-id",
    "/relay/secrets/github-app-key",
  ]
  broker_parameter_arns = [
    for name in local.broker_parameter_names :
    "${local.worker_arn_base}:ssm:${local.region}:${local.worker_account}:parameter${name}"
  ]
}

resource "aws_cloudwatch_log_group" "broker" {
  count = local.worker_count

  name              = "/aws/lambda/${local.broker_name}"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

resource "aws_iam_role" "broker" {
  count = local.worker_count

  name               = "${var.name_prefix}-github-token"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

resource "aws_lambda_function" "broker" {
  count = local.worker_count

  function_name = local.broker_name
  role          = aws_iam_role.broker[0].arn
  runtime       = var.api_runtime
  handler       = var.broker_handler
  architectures = ["arm64"]
  memory_size   = 256
  timeout       = 15
  publish       = true

  filename          = local.broker_artifact.filename
  source_code_hash  = local.broker_artifact.filename == null ? null : filebase64sha256(local.broker_artifact.filename)
  s3_bucket         = local.broker_artifact.s3_bucket
  s3_key            = local.broker_artifact.s3_key
  s3_object_version = local.broker_artifact.s3_object_version

  environment {
    variables = {
      RELAY_TABLE_NAME                    = aws_dynamodb_table.main.name
      RELAY_INPUTS_BUCKET                 = aws_s3_bucket.data["inputs"].id
      RELAY_BROKER_REPOSITORIES_PARAMETER = aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].name
      RELAY_GITHUB_APP_ID_PARAMETER       = local.broker_parameter_names[0]
      RELAY_GITHUB_APP_KEY_PARAMETER      = local.broker_parameter_names[1]
      RELAY_BROKER_HOURLY_LIMIT           = tostring(var.broker_hourly_limit)
    }
  }

  logging_config {
    log_format = "JSON"
    log_group  = aws_cloudwatch_log_group.broker[0].name
  }

  tags = var.tags

  depends_on = [aws_iam_role_policy.broker]

  lifecycle {
    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]
  }
}

resource "aws_lambda_alias" "broker_live" {
  count = local.worker_count

  name             = "live"
  function_name    = aws_lambda_function.broker[0].function_name
  function_version = aws_lambda_function.broker[0].version

  lifecycle {
    ignore_changes = [function_version]
  }
}

resource "aws_lambda_function_event_invoke_config" "broker_latest" {
  count = local.worker_count

  function_name          = aws_lambda_function.broker[0].function_name
  maximum_retry_attempts = 0
}

resource "aws_lambda_function_event_invoke_config" "broker_live" {
  count = local.worker_count

  function_name          = aws_lambda_function.broker[0].function_name
  qualifier              = aws_lambda_alias.broker_live[0].name
  maximum_retry_attempts = 0
}

data "aws_iam_policy_document" "broker" {
  count = local.worker_count

  statement {
    sid = "WriteOwnLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.broker[0].arn}:log-stream:*"]
  }

  statement {
    sid       = "ReadItsThreeParameters"
    actions   = ["ssm:GetParameter"]
    resources = concat(local.broker_parameter_arns, [aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].arn])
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

  statement {
    sid       = "ReadRecords"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.main.arn]
  }

  statement {
    sid       = "WriteRateLimits"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["BROKER"]
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "ReadInputManifests"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.data["inputs"].arn}/inputs/*/manifest.json"]
  }
}

resource "aws_iam_role_policy" "broker" {
  count = local.worker_count

  name   = "broker"
  role   = aws_iam_role.broker[0].id
  policy = data.aws_iam_policy_document.broker[0].json
}

resource "aws_iam_role_policy" "broker_guardrails" {
  count = local.worker_count

  name   = "guardrails"
  role   = aws_iam_role.broker[0].id
  policy = data.aws_iam_policy_document.guardrails.json
}

resource "aws_ssm_parameter" "worker_github_token_function" {
  count = local.worker_count

  name  = "/relay/config/github_token_function"
  type  = "String"
  value = aws_lambda_function.broker[0].function_name

  tags = var.tags
}

resource "aws_cloudwatch_metric_alarm" "broker_errors" {
  count = local.worker_count

  alarm_name          = "${local.broker_name}-errors"
  alarm_description   = "The function that hands the relay worker its GitHub tokens crashed or timed out, so a run may be waiting to publish. The run page names the run and shows its publishing problem. Check the function's log group, /aws/lambda/${local.broker_name}."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.broker[0].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.alarm_topic_arn]

  tags = var.tags
}

resource "aws_cloudwatch_log_metric_filter" "broker_refusals" {
  count = local.worker_count

  name           = "${local.broker_name}-suspect-refusals"
  log_group_name = aws_cloudwatch_log_group.broker[0].name
  pattern        = "{ $.decision = \"refused\" && ($.reason = \"manifest_hash\" || $.reason = \"manifest_repository\" || $.reason = \"repository_not_listed\" || $.reason = \"repositories_unreadable\" || $.reason = \"key_unreadable\" || $.reason = \"counter_unreadable\" || $.reason = \"bad_request\") }"

  metric_transformation {
    name      = "SuspectRefusals"
    namespace = "${var.name_prefix}/GitHubToken"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "broker_refusals" {
  count = local.worker_count

  alarm_name          = "${local.broker_name}-suspect-refusals"
  alarm_description   = "relay refused to hand out a GitHub token for publishing. The usual cause is a run for a repository you haven't allowed yet: install the GitHub App on it, run relay cloud up --github-allow OWNER/NAME (uv run first in a clone; with your own stack, relay cloud finish --github-allow OWNER/NAME), then press Try again. The run page names the run and says why. If you know of no such run, read the reason and run_id in the log group /aws/lambda/${local.broker_name}."
  namespace           = "${var.name_prefix}/GitHubToken"
  metric_name         = "SuspectRefusals"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.alarm_topic_arn]

  tags = var.tags
}

resource "aws_cloudwatch_log_metric_filter" "broker_issued" {
  count = local.worker_count

  name           = "${local.broker_name}-issued"
  log_group_name = aws_cloudwatch_log_group.broker[0].name
  pattern        = "{ $.decision = \"allowed\" }"

  metric_transformation {
    name      = "Issued"
    namespace = "${var.name_prefix}/GitHubToken"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "broker_issued" {
  count = local.worker_count

  alarm_name          = "${local.broker_name}-issued"
  namespace           = "${var.name_prefix}/GitHubToken"
  metric_name         = "Issued"
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 6
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.alarm_topic_arn]

  tags = var.tags
}

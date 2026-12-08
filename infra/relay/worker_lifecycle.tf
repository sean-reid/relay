resource "aws_lambda_function" "lifecycle" {
  count = local.worker_count

  function_name = local.lifecycle_name
  role          = aws_iam_role.lifecycle.arn
  runtime       = var.api_runtime
  handler       = var.lifecycle_handler
  architectures = ["arm64"]
  memory_size   = 512
  timeout       = 30
  publish       = true

  reserved_concurrent_executions = -1

  filename          = var.api_artifact.filename
  source_code_hash  = var.api_artifact.filename == null ? null : filebase64sha256(var.api_artifact.filename)
  s3_bucket         = var.api_artifact.s3_bucket
  s3_key            = var.api_artifact.s3_key
  s3_object_version = var.api_artifact.s3_object_version

  environment {
    variables = {
      RELAY_TABLE_NAME            = aws_dynamodb_table.main.name
      RELAY_INPUTS_BUCKET         = aws_s3_bucket.data["inputs"].id
      RELAY_INSTANCE_ID_PARAMETER = aws_ssm_parameter.worker_instance_id[0].name
      RELAY_TOPIC_ARN             = aws_sns_topic.owner.arn
      RELAY_MONTH_LIMIT_PARAMETER = aws_ssm_parameter.worker_hand_edited["/relay/config/month_limit_usd"].name
    }
  }

  logging_config {
    log_format = "JSON"
    log_group  = aws_cloudwatch_log_group.lifecycle.name
  }

  tags = var.tags

  depends_on = [aws_iam_role_policy.lifecycle_worker, aws_ssm_parameter.worker_instance_id]

  lifecycle {
    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]
  }
}

resource "aws_lambda_alias" "lifecycle_live" {
  count = local.worker_count

  name             = "live"
  function_name    = aws_lambda_function.lifecycle[0].function_name
  function_version = aws_lambda_function.lifecycle[0].version

  lifecycle {
    ignore_changes = [function_version]
  }
}

data "aws_iam_policy_document" "lifecycle_worker" {
  count = local.worker_count

  statement {
    sid       = "StartTheWorker"
    actions   = ["ec2:StartInstances"]
    resources = [aws_instance.worker[0].arn]
  }

  statement {
    sid       = "StopTheWorker"
    actions   = ["ec2:StopInstances"]
    resources = [aws_instance.worker[0].arn]
  }

  statement {
    sid       = "DescribeInstances"
    actions   = ["ec2:DescribeInstances"]
    resources = ["*"]
  }

  statement {
    sid       = "ReadTable"
    actions   = ["dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.main.arn, "${aws_dynamodb_table.main.arn}/index/*"]
  }

  statement {
    sid       = "WriteLifecycleRecord"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["LIFECYCLE"]
    }
  }

  statement {
    sid     = "ReadInputManifests"
    actions = ["s3:GetObject"]
    resources = [
      "${aws_s3_bucket.data["inputs"].arn}/inputs/*/manifest.json",
      "${aws_s3_bucket.data["inputs"].arn}/inputs/*/bundle.json",
    ]
  }

  statement {
    sid       = "ListInputManifests"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.data["inputs"].arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["inputs/*"]
    }
  }

  statement {
    sid     = "ReadItsTwoParameters"
    actions = ["ssm:GetParameter"]
    resources = [
      aws_ssm_parameter.worker_hand_edited["/relay/config/month_limit_usd"].arn,
      aws_ssm_parameter.worker_instance_id[0].arn,
    ]
  }

  statement {
    sid       = "SeeSystemsManagerContact"
    actions   = ["ssm:DescribeInstanceInformation"]
    resources = ["*"]
  }

  statement {
    sid       = "PublishOwnerNotices"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.owner.arn]
  }
}

resource "aws_iam_role_policy" "lifecycle_worker" {
  count = local.worker_count

  name   = "worker"
  role   = aws_iam_role.lifecycle.id
  policy = data.aws_iam_policy_document.lifecycle_worker[0].json
}

resource "aws_cloudwatch_event_rule" "lifecycle" {
  count = local.worker_count

  name                = "${local.lifecycle_name}-schedule"
  description         = "Wakes the worker when the store has work"
  schedule_expression = "rate(5 minutes)"
  state               = var.lifecycle_schedule_enabled ? "ENABLED" : "DISABLED"

  tags = var.tags
}

resource "aws_lambda_function_event_invoke_config" "lifecycle_latest" {
  count = local.worker_count

  function_name          = aws_lambda_function.lifecycle[0].function_name
  maximum_retry_attempts = 0
}

resource "aws_lambda_function_event_invoke_config" "lifecycle_live" {
  count = local.worker_count

  function_name          = aws_lambda_function.lifecycle[0].function_name
  qualifier              = aws_lambda_alias.lifecycle_live[0].name
  maximum_retry_attempts = 0
}

resource "aws_cloudwatch_metric_alarm" "lifecycle_errors" {
  count = local.worker_count

  alarm_name          = "${local.lifecycle_name}-errors"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.lifecycle[0].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.alarm_topic_arn]

  tags = var.tags

  lifecycle {
    precondition {
      condition     = var.alarm_topic == null || split(":", var.alarm_topic.arn)[3] == local.region
      error_message = "alarm_topic is in another region than the provider (${local.region}); CloudWatch alarms can only publish to a topic in their own region."
    }
  }
}

resource "aws_cloudwatch_event_target" "lifecycle" {
  count = local.worker_count

  rule  = aws_cloudwatch_event_rule.lifecycle[0].name
  arn   = aws_lambda_alias.lifecycle_live[0].arn
  input = jsonencode({ source = "schedule" })
}

resource "aws_lambda_permission" "lifecycle_schedule" {
  count = local.worker_count

  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.lifecycle[0].function_name
  qualifier     = aws_lambda_alias.lifecycle_live[0].name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.lifecycle[0].arn
}

data "aws_iam_policy_document" "api_nudge" {
  count = local.worker_count

  statement {
    sid       = "NudgeLifecycle"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.lifecycle[0].arn, aws_lambda_alias.lifecycle_live[0].arn]
  }
}

resource "aws_iam_role_policy" "api_nudge" {
  count = local.worker_count

  name   = "nudge-lifecycle"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api_nudge[0].json
}

data "aws_iam_policy_document" "ci_deploy_lifecycle" {
  count = local.ci_deploy ? local.worker_count : 0

  statement {
    sid = "UpdateLifecycleCode"
    actions = [
      "lambda:UpdateFunctionCode",
      "lambda:PublishVersion",
      "lambda:GetFunctionConfiguration",
    ]
    resources = [aws_lambda_function.lifecycle[0].arn]
  }

  statement {
    sid       = "MoveLifecycleAlias"
    actions   = ["lambda:UpdateAlias", "lambda:GetAlias"]
    resources = [aws_lambda_function.lifecycle[0].arn, aws_lambda_alias.lifecycle_live[0].arn]
  }
}

resource "aws_iam_role_policy" "ci_deploy_lifecycle" {
  count = local.ci_deploy ? local.worker_count : 0

  name   = "ci-deploy-lifecycle"
  role   = aws_iam_role.ci_deploy[0].id
  policy = data.aws_iam_policy_document.ci_deploy_lifecycle[0].json
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "guardrails" {
  statement {
    sid    = "DenyPrivilegeAndAuditChanges"
    effect = "Deny"
    actions = [
      "iam:*",
      "organizations:*",
      "cloudtrail:*",
      "logs:PutRetentionPolicy",
      "logs:DeleteRetentionPolicy",
      "logs:DeleteLogGroup",
      "logs:DeleteLogStream",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role" "api" {
  name               = "${var.name_prefix}-api"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

data "aws_iam_policy_document" "api" {
  statement {
    sid = "WriteOwnLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.api.arn}:log-stream:*"]
  }

  statement {
    sid = "UseTable"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:BatchGetItem",
      "dynamodb:Query",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem",
      "dynamodb:BatchWriteItem",
      "dynamodb:ConditionCheckItem",
    ]
    resources = [aws_dynamodb_table.main.arn, "${aws_dynamodb_table.main.arn}/index/*"]
  }

  statement {
    sid       = "ListDataBuckets"
    actions   = ["s3:ListBucket"]
    resources = [for b in aws_s3_bucket.data : b.arn]
  }

  statement {
    sid = "ReadWriteInputs"
    actions = [
      "s3:GetObject",
      "s3:GetObjectVersion",
      "s3:PutObject",
    ]
    resources = ["${aws_s3_bucket.data["inputs"].arn}/*"]
  }

  statement {
    sid       = "DeleteStagedUploads"
    actions   = ["s3:DeleteObject"]
    resources = ["${aws_s3_bucket.data["inputs"].arn}/uploads/*"]
  }

  statement {
    sid       = "AbortInputUploads"
    actions   = ["s3:AbortMultipartUpload"]
    resources = ["${aws_s3_bucket.data["inputs"].arn}/*"]
  }

  statement {
    sid = "ReadEvidenceAndReports"
    actions = [
      "s3:GetObject",
      "s3:GetObjectVersion",
    ]
    resources = [
      "${aws_s3_bucket.data["evidence"].arn}/*",
      "${aws_s3_bucket.data["reports"].arn}/*",
    ]
  }

  statement {
    sid       = "PublishOwnerNotices"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.owner.arn]
  }

  dynamic "statement" {
    for_each = var.worker_enabled ? [aws_ssm_parameter.worker_hand_edited["/relay/config/broker_repositories"].arn] : []

    content {
      sid       = "ReadTheAllowedRepositories"
      actions   = ["ssm:GetParameter"]
      resources = [statement.value]
    }
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "api"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

resource "aws_iam_role_policy" "api_guardrails" {
  name   = "guardrails"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.guardrails.json
}

resource "aws_iam_role" "lifecycle" {
  name               = "${var.name_prefix}-lifecycle"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

data "aws_iam_policy_document" "lifecycle" {
  statement {
    sid = "WriteOwnLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.lifecycle.arn}:log-stream:*"]
  }
}

resource "aws_iam_role_policy" "lifecycle" {
  name   = "lifecycle"
  role   = aws_iam_role.lifecycle.id
  policy = data.aws_iam_policy_document.lifecycle.json
}

resource "aws_iam_role_policy" "lifecycle_guardrails" {
  name   = "guardrails"
  role   = aws_iam_role.lifecycle.id
  policy = data.aws_iam_policy_document.guardrails.json
}

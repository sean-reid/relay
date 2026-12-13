data "aws_iam_policy_document" "controller_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "AWS"
      identifiers = [var.controller_principal_arn]
    }
  }
}

resource "aws_iam_role" "controller" {
  name                 = "${var.name_prefix}-controller"
  assume_role_policy   = data.aws_iam_policy_document.controller_assume.json
  max_session_duration = 3600

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

data "aws_iam_policy_document" "controller" {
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
    resources = [
      aws_dynamodb_table.main.arn,
      "${aws_dynamodb_table.main.arn}/index/*",
    ]
  }

  statement {
    sid       = "ListInputsAndEvidence"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.data["inputs"].arn, aws_s3_bucket.data["evidence"].arn]
  }

  statement {
    sid       = "ReadInputs"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.data["inputs"].arn}/inputs/*"]
  }

  statement {
    sid       = "ReadWriteRunEvidence"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.data["evidence"].arn}/runs/*"]
  }

  statement {
    sid       = "WriteRunBundles"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.data["evidence"].arn}/bundles/*"]
  }

  statement {
    sid       = "ReadRunBundles"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.data["evidence"].arn}/bundles/*"]
  }

  statement {
    sid       = "ProbeConditionalWrites"
    actions   = ["s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.data["evidence"].arn}/probe/*"]
  }
}

resource "aws_iam_role_policy" "controller" {
  name   = "controller"
  role   = aws_iam_role.controller.id
  policy = data.aws_iam_policy_document.controller.json
}

resource "aws_iam_role_policy" "controller_guardrails" {
  name   = "guardrails"
  role   = aws_iam_role.controller.id
  policy = data.aws_iam_policy_document.guardrails.json
}

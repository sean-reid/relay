locals {
  ci_deploy          = var.ci_deploy_repository != ""
  ci_subject_prefix  = var.ci_deploy_subject_prefix != "" ? var.ci_deploy_subject_prefix : "repo:${var.ci_deploy_repository}"
  ci_oidc_url        = "token.actions.githubusercontent.com"
  ci_create_provider = local.ci_deploy && !var.ci_oidc_provider_exists
  ci_provider_arn = (
    !local.ci_deploy ? null :
    var.ci_oidc_provider_exists ? data.aws_iam_openid_connect_provider.github[0].arn :
    aws_iam_openid_connect_provider.github[0].arn
  )
}

resource "aws_iam_openid_connect_provider" "github" {
  count = local.ci_create_provider ? 1 : 0

  url            = "https://${local.ci_oidc_url}"
  client_id_list = ["sts.amazonaws.com"]

  tags = var.tags
}

data "aws_iam_openid_connect_provider" "github" {
  count = local.ci_deploy && var.ci_oidc_provider_exists ? 1 : 0

  url = "https://${local.ci_oidc_url}"
}

data "aws_iam_policy_document" "ci_deploy_assume" {
  count = local.ci_deploy ? 1 : 0

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.ci_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.ci_oidc_url}:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.ci_oidc_url}:sub"
      values   = ["${local.ci_subject_prefix}:environment:production"]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.ci_oidc_url}:job_workflow_ref"
      values   = ["${var.ci_deploy_repository}/.github/workflows/deploy.yml@refs/heads/main"]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.ci_oidc_url}:repository_id"
      values   = [var.ci_deploy_repository_id]
    }
  }
}

resource "aws_iam_role" "ci_deploy" {
  count = local.ci_deploy ? 1 : 0

  name                 = "${var.name_prefix}-ci-deploy"
  assume_role_policy   = data.aws_iam_policy_document.ci_deploy_assume[0].json
  max_session_duration = 3600

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

data "aws_iam_policy_document" "ci_deploy" {
  count = local.ci_deploy ? 1 : 0

  statement {
    sid       = "ListDashboardBucket"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.dashboard.arn]
  }

  statement {
    sid       = "PublishDashboardObjects"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.dashboard.arn}/*"]
  }

  statement {
    sid       = "InvalidateDashboard"
    actions   = ["cloudfront:CreateInvalidation"]
    resources = [aws_cloudfront_distribution.dashboard.arn]
  }

  statement {
    sid = "UpdateApiCode"
    actions = [
      "lambda:UpdateFunctionCode",
      "lambda:PublishVersion",
      "lambda:GetFunctionConfiguration",
    ]
    resources = [aws_lambda_function.api.arn]
  }

  statement {
    sid       = "MoveLiveAlias"
    actions   = ["lambda:UpdateAlias", "lambda:GetAlias"]
    resources = [aws_lambda_function.api.arn, aws_lambda_alias.api_live.arn]
  }
}

resource "aws_iam_role_policy" "ci_deploy" {
  count = local.ci_deploy ? 1 : 0

  name   = "ci-deploy"
  role   = aws_iam_role.ci_deploy[0].id
  policy = data.aws_iam_policy_document.ci_deploy[0].json
}

resource "aws_iam_role_policy" "ci_deploy_guardrails" {
  count = local.ci_deploy ? 1 : 0

  name   = "guardrails"
  role   = aws_iam_role.ci_deploy[0].id
  policy = data.aws_iam_policy_document.guardrails.json
}

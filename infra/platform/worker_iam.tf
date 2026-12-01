locals {
  worker_arn_base = var.worker_enabled ? "arn:${data.aws_partition.worker[0].partition}" : ""
  worker_account  = var.worker_enabled ? data.aws_caller_identity.worker[0].account_id : ""
  worker_secret_arns = [
    for name in [
      "/relay/secrets/provider-api-key",
      "/relay/secrets/pushover-api-token",
      "/relay/secrets/pushover-user-key",
    ] :
    "${local.worker_arn_base}:ssm:${var.region}:${local.worker_account}:parameter${name}"
  ]
  worker_parameter_arns = concat(local.worker_secret_arns, [
    for prefix in ["config", "host", "lifecycle"] :
    "${local.worker_arn_base}:ssm:${var.region}:${local.worker_account}:parameter/relay/${prefix}/*"
  ])
}

data "aws_kms_alias" "worker_ssm" {
  count = local.worker_count
  name  = "alias/aws/ssm"
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "worker" {
  count = local.worker_count

  name               = "${var.name_prefix}-worker"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_instance_profile" "worker" {
  count = local.worker_count

  name = "${var.name_prefix}-worker"
  role = aws_iam_role.worker[0].name
}

# The table and bucket statements are the controller role's, taken from its document so the two
# cannot drift. What differs: this role is assumed by the instance, not by a person's principal,
# and adds the Session Manager channels, parameter reads and the key to decrypt them.
data "aws_iam_policy_document" "worker" {
  count = local.worker_count

  source_policy_documents = [data.aws_iam_policy_document.controller.json]

  statement {
    sid = "SessionManagerAgent"
    actions = [
      "ssm:UpdateInstanceInformation",
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
      "ec2messages:AcknowledgeMessage",
      "ec2messages:DeleteMessage",
      "ec2messages:FailMessage",
      "ec2messages:GetEndpoint",
      "ec2messages:GetMessages",
      "ec2messages:SendReply",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "InvokeGitHubTokenFunction"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.broker[0].arn, aws_lambda_alias.broker_live[0].arn]
  }

  statement {
    sid       = "ReadRelayParameters"
    actions   = ["ssm:GetParameter"]
    resources = local.worker_parameter_arns
  }

  statement {
    sid       = "DecryptParametersWithTheDefaultKey"
    actions   = ["kms:Decrypt"]
    resources = [data.aws_kms_alias.worker_ssm[0].target_key_arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "worker" {
  count = local.worker_count

  name   = "worker"
  role   = aws_iam_role.worker[0].id
  policy = data.aws_iam_policy_document.worker[0].json
}

resource "aws_iam_role_policy" "worker_guardrails" {
  count = local.worker_count

  name   = "guardrails"
  role   = aws_iam_role.worker[0].id
  policy = data.aws_iam_policy_document.guardrails.json
}

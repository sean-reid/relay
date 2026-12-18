locals {
  worker_arn_base   = var.worker_enabled ? "arn:${data.aws_partition.worker[0].partition}" : ""
  worker_account    = var.worker_enabled ? data.aws_caller_identity.worker[0].account_id : ""
  worker_parameters = "${local.worker_arn_base}:ssm:${local.region}:${local.worker_account}:parameter/relay"
  worker_parameter_arns = concat(
    [for prefix in ["config", "host", "images", "lifecycle"] : "${local.worker_parameters}/${prefix}/*"],
    [
      "${local.worker_parameters}/secrets/provider-api-key",
    ],
  )
  worker_table_partitions = ["RUN#*", "STORE", "OUTBOX", "LIFECYCLE"]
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

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

resource "aws_iam_instance_profile" "worker" {
  count = local.worker_count

  name = "${var.name_prefix}-worker"
  role = aws_iam_role.worker[0].name

  tags = var.tags
}

# The table and bucket statements are limited to what relay-worker does: each table statement
# names the partitions its actions touch. Both buckets are listable without a prefix condition
# because S3 answers a missing key with 404 only to a caller who may list the bucket. This role is assumed by the instance and adds the Session Manager channels,
# parameter reads and the key to decrypt them.
data "aws_iam_policy_document" "worker" {
  count = local.worker_count

  statement {
    sid       = "ReadItems"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = local.worker_table_partitions
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "QueryRuns"
    actions   = ["dynamodb:Query"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["RUN#*"]
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "QueryRunIndex"
    actions   = ["dynamodb:Query"]
    resources = ["${aws_dynamodb_table.main.arn}/index/gsi1"]
  }

  statement {
    sid       = "ReadInBatches"
    actions   = ["dynamodb:BatchGetItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["RUN#*", "OUTBOX"]
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "WriteItems"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = local.worker_table_partitions
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "ChangeRunItems"
    actions   = ["dynamodb:UpdateItem", "dynamodb:ConditionCheckItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["RUN#*"]
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }

  statement {
    sid       = "ReleaseLoopLock"
    actions   = ["dynamodb:DeleteItem"]
    resources = [aws_dynamodb_table.main.arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["STORE"]
    }

    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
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
    resources = ["${aws_s3_bucket.data["evidence"].arn}/runs/*/evidence/*"]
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
    resources = [aws_lambda_alias.broker_live[0].arn]
  }

  statement {
    sid       = "ReadRelayParameters"
    actions   = ["ssm:GetParameter"]
    resources = local.worker_parameter_arns
  }

  statement {
    sid       = "LogInToEcr"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "PullTheImageRepositories"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]
    resources = local.image_repository_arns
  }

  statement {
    sid       = "PublishOwnerNotices"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.owner.arn]
  }

  statement {
    sid       = "PublishHostMetrics"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = [local.worker_metrics_namespace]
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

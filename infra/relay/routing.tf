locals {
  routing_key_parameter = "/relay/secrets/typesafe-api-key"
}

data "aws_caller_identity" "routing" {
  lifecycle {
    postcondition {
      condition     = var.expected_account_id == null || self.account_id == var.expected_account_id
      error_message = "These credentials are for account ${self.account_id}, and expected_account_id is ${coalesce(var.expected_account_id, "unset")}. Apply this in the account the block was made for."
    }
  }
}

data "aws_partition" "routing" {}

data "aws_kms_alias" "routing_ssm" {
  name = "alias/aws/ssm"
}

# The worker's role names each parameter it reads, and this one is not among them.
data "aws_iam_policy_document" "api_routing" {
  statement {
    sid       = "ReadTheRoutingKey"
    actions   = ["ssm:GetParameter"]
    resources = ["arn:${data.aws_partition.routing.partition}:ssm:${local.region}:${data.aws_caller_identity.routing.account_id}:parameter${local.routing_key_parameter}"]
  }

  statement {
    sid       = "DecryptParametersWithTheDefaultKey"
    actions   = ["kms:Decrypt"]
    resources = [data.aws_kms_alias.routing_ssm.target_key_arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${local.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "api_routing" {
  name   = "routing-key"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api_routing.json
}

locals {
  answer_link_key_parameter = "/relay/secrets/answer-link-key"
  answer_link_key_arn       = "arn:${data.aws_partition.routing.partition}:ssm:${local.region}:${data.aws_caller_identity.routing.account_id}:parameter${local.answer_link_key_parameter}"
}

# The key that signs the answer links in notices. It is made here, once, and never leaves SSM
# except to the API, which checks links, and the controller host, which makes them.
resource "random_id" "answer_link_key" {
  byte_length = 32
}

resource "aws_ssm_parameter" "answer_link_key" {
  name  = local.answer_link_key_parameter
  type  = "SecureString"
  value = sensitive(random_id.answer_link_key.b64_url)

  tags = var.tags
}

data "aws_iam_policy_document" "answer_link" {
  statement {
    sid       = "ReadTheAnswerLinkKey"
    actions   = ["ssm:GetParameter"]
    resources = [local.answer_link_key_arn]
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

resource "aws_iam_role_policy" "api_answer_link" {
  name   = "answer-link-key"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.answer_link.json
}

resource "aws_iam_role_policy" "worker_answer_link" {
  count = var.worker_enabled ? 1 : 0

  name   = "answer-link-key"
  role   = aws_iam_role.worker[0].id
  policy = data.aws_iam_policy_document.answer_link.json
}

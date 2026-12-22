locals {
  image_names = toset(["generic", "go", "lean", "lean-core", "node", "node-browser", "ops", "python", "rust", "tofu"])
  image_repositories = {
    for name, repository in aws_ecr_repository.image : name => repository.repository_url
  }
  image_repository_arns = [for repository in aws_ecr_repository.image : repository.arn]
  image_parameters      = "${local.worker_parameters}/images/*"
  image_build_name      = "${var.name_prefix}-images"
}

# One private repository per directory under images/. Tags are the content hash the worker
# computes, so a tag never changes meaning.
resource "aws_ecr_repository" "image" {
  for_each = var.worker_enabled ? local.image_names : toset([])

  name                 = "${var.name_prefix}-${each.key}"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = var.tags
}

# The build writes each digest here. Declaring the parameter lets the state remove it with the
# repository; the placeholder means nothing is published yet and the value is never read back.
resource "aws_ssm_parameter" "image" {
  for_each = var.worker_enabled ? local.image_names : toset([])

  name  = "/relay/images/${each.key}"
  type  = "String"
  value = "unpublished"

  tags = var.tags

  lifecycle {
    ignore_changes = [value]
  }
}

# A build that fails before it publishes leaves its record here, so the worker waiting for the
# release stops and `relay-cloud status` can say so.
resource "aws_ssm_parameter" "image_build_failed" {
  count = local.worker_count

  name  = "/relay/images/build-failed"
  type  = "String"
  value = "unpublished"

  tags = var.tags

  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_ecr_lifecycle_policy" "image" {
  for_each = aws_ecr_repository.image

  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the three newest images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 3
      }
      action = { type = "expire" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "image_build" {
  count = local.worker_count

  name              = "/aws/codebuild/${local.image_build_name}"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

data "aws_iam_policy_document" "codebuild_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "image_build" {
  count = local.worker_count

  name               = local.image_build_name
  assume_role_policy = data.aws_iam_policy_document.codebuild_assume.json

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

data "aws_iam_policy_document" "image_build" {
  count = local.worker_count

  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.image_build[0].arn}:log-stream:*"]
  }

  statement {
    sid       = "LogInToEcr"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "PushToTheImageRepositories"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:DescribeImages",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = local.image_repository_arns
  }

  statement {
    sid       = "ReadTheRelease"
    actions   = ["ssm:GetParameter"]
    resources = ["${local.worker_parameters}/host/release"]
  }

  statement {
    sid       = "ReadAndWriteTheDigests"
    actions   = ["ssm:GetParameter", "ssm:PutParameter"]
    resources = [local.image_parameters]
  }
}

resource "aws_iam_role_policy" "image_build" {
  count = local.worker_count

  name   = "build"
  role   = aws_iam_role.image_build[0].id
  policy = data.aws_iam_policy_document.image_build[0].json
}

resource "aws_iam_role_policy" "image_build_guardrails" {
  count = local.worker_count

  name   = "guardrails"
  role   = aws_iam_role.image_build[0].id
  policy = data.aws_iam_policy_document.guardrails.json
}

resource "aws_codebuild_project" "images" {
  count = local.worker_count

  name           = local.image_build_name
  description    = "Builds every sandbox image of the release in /relay/host/release and pushes each by digest"
  service_role   = aws_iam_role.image_build[0].arn
  build_timeout  = 300
  queued_timeout = 480

  artifacts {
    type = "NO_ARTIFACTS"
  }

  environment {
    type                        = "ARM_CONTAINER"
    compute_type                = "BUILD_GENERAL1_LARGE"
    image                       = "aws/codebuild/amazonlinux-aarch64-standard:3.0"
    image_pull_credentials_type = "CODEBUILD"
    privileged_mode             = true

    environment_variable {
      name  = "RELAY_IMAGE_REPOSITORIES"
      value = jsonencode(local.image_repositories)
    }

    environment_variable {
      name  = "RELAY_REPO_URL"
      value = var.image_build_repository_url
    }
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.image_build[0].name
    }
  }

  source {
    type      = "NO_SOURCE"
    buildspec = file("${path.module}/image-buildspec.yml")
  }

  tags = var.tags
}

data "aws_iam_policy_document" "events_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "image_build_start" {
  count = local.worker_count

  name               = "${local.image_build_name}-start"
  assume_role_policy = data.aws_iam_policy_document.events_assume.json

  permissions_boundary = var.permissions_boundary_arn

  tags = var.tags
}

data "aws_iam_policy_document" "image_build_start" {
  count = local.worker_count

  statement {
    sid       = "StartTheImageBuild"
    actions   = ["codebuild:StartBuild"]
    resources = [aws_codebuild_project.images[0].arn]
  }
}

resource "aws_iam_role_policy" "image_build_start" {
  count = local.worker_count

  name   = "start"
  role   = aws_iam_role.image_build_start[0].id
  policy = data.aws_iam_policy_document.image_build_start[0].json
}

# Any write to the release parameter starts a build, whether tofu, relay update or the owner made it.
resource "aws_cloudwatch_event_rule" "image_build" {
  count = local.worker_count

  name        = local.image_build_name
  description = "Builds the sandbox images when the worker's release changes"
  event_pattern = jsonencode({
    source        = ["aws.ssm"]
    "detail-type" = ["Parameter Store Change"]
    detail = {
      name      = ["/relay/host/release"]
      operation = ["Create", "Update"]
    }
  })

  tags = var.tags
}

resource "aws_cloudwatch_event_target" "image_build" {
  count = local.worker_count

  rule     = aws_cloudwatch_event_rule.image_build[0].name
  arn      = aws_codebuild_project.images[0].arn
  role_arn = aws_iam_role.image_build_start[0].arn

  depends_on = [
    aws_iam_role_policy.image_build,
    aws_iam_role_policy.image_build_guardrails,
    aws_iam_role_policy.image_build_start,
  ]
}

resource "aws_cloudwatch_metric_alarm" "image_build_failed" {
  count = local.worker_count

  alarm_name          = "${local.image_build_name}-failed"
  alarm_description   = "A sandbox image build failed, so the worker stays on the release it runs"
  namespace           = "AWS/CodeBuild"
  metric_name         = "FailedBuilds"
  dimensions          = { ProjectName = aws_codebuild_project.images[0].name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [local.alarm_topic_arn]

  tags = var.tags
}

# ECR serves image layers from S3.
resource "aws_vpc_endpoint" "image_layers" {
  count = local.worker_network_count

  vpc_id            = aws_vpc.worker[0].id
  service_name      = "com.amazonaws.${local.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.worker[0].id]

  tags = merge(var.tags, { Name = "${var.name_prefix}-image-layers" })
}

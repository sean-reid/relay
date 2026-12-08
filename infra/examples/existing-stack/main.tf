# The prevent_destroy guards on the worker's data volume and the data buckets end with the module
# block: removing the block plans to destroy all of them. Run tofu state rm on what you mean to
# keep first.
#
# A copy of this file needs the module's source as a git address, since the relative one below
# only works inside this repository:
#   source = "git::https://github.com/sean-reid/relay.git//infra/relay?ref=<commit or tag>"
data "aws_caller_identity" "here" {}

data "aws_partition" "here" {}

data "aws_availability_zones" "here" {
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

resource "aws_vpc" "app" {
  cidr_block           = "10.20.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = merge(var.tags, { Name = "app" })
}

resource "aws_internet_gateway" "app" {
  vpc_id = aws_vpc.app.id

  tags = merge(var.tags, { Name = "app" })
}

resource "aws_default_security_group" "app" {
  vpc_id = aws_vpc.app.id

  tags = merge(var.tags, { Name = "app-default" })
}

resource "aws_subnet" "relay" {
  vpc_id                  = aws_vpc.app.id
  cidr_block              = "10.20.1.0/28"
  availability_zone       = data.aws_availability_zones.here.names[0]
  map_public_ip_on_launch = true

  tags = merge(var.tags, { Name = "app-relay" })
}

resource "aws_route_table" "relay" {
  vpc_id = aws_vpc.app.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.app.id
  }

  tags = merge(var.tags, { Name = "app-relay" })
}

resource "aws_route_table_association" "relay" {
  subnet_id      = aws_subnet.relay.id
  route_table_id = aws_route_table.relay.id
}

resource "aws_security_group" "relay" {
  name        = "app-relay"
  description = "No inbound access; outbound open"
  vpc_id      = aws_vpc.app.id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(var.tags, { Name = "app-relay" })
}

resource "aws_sns_topic" "alarms" {
  name = "app-alarms"
  tags = var.tags
}

data "aws_iam_policy_document" "alarms" {
  statement {
    sid       = "AccountOwner"
    actions   = ["sns:Publish", "sns:Subscribe", "sns:GetTopicAttributes", "sns:SetTopicAttributes"]
    resources = [aws_sns_topic.alarms.arn]

    principals {
      type        = "AWS"
      identifiers = ["arn:${data.aws_partition.here.partition}:iam::${data.aws_caller_identity.here.account_id}:root"]
    }
  }

  statement {
    sid       = "AlarmsOfThisAccount"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alarms.arn]

    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.here.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.here.partition}:cloudwatch:${var.region}:${data.aws_caller_identity.here.account_id}:alarm:*"]
    }
  }
}

resource "aws_sns_topic_policy" "alarms" {
  arn    = aws_sns_topic.alarms.arn
  policy = data.aws_iam_policy_document.alarms.json
}

resource "aws_sns_topic_subscription" "alarms_email" {
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.owner_email
}

module "relay" {
  source = "../../relay"

  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }

  owner_email              = var.owner_email
  controller_principal_arn = var.controller_principal_arn
  api_artifact             = var.api_artifact

  worker_enabled = true
  worker_release = var.worker_release

  worker_network = {
    subnet_id         = aws_subnet.relay.id
    security_group_id = aws_security_group.relay.id
  }

  alarm_topic              = { arn = aws_sns_topic.alarms.arn }
  permissions_boundary_arn = var.permissions_boundary_arn
  tags                     = var.tags
}

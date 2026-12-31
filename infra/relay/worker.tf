locals {
  worker_count = var.worker_enabled ? 1 : 0
  worker_zone = (
    var.worker_network != null ? one(data.aws_subnet.worker_existing[*].availability_zone) :
    var.worker_availability_zone != "" ? var.worker_availability_zone :
    try(data.aws_availability_zones.worker[0].names[0], "")
  )
  worker_network_count = var.worker_enabled && var.worker_network == null ? 1 : 0
  worker_subnet        = var.worker_network != null ? var.worker_network.subnet_id : one(aws_subnet.worker[*].id)
  worker_security_group = (
    var.worker_network != null ? var.worker_network.security_group_id : one(aws_security_group.worker[*].id)
  )
  worker_cidr = "10.77.0.0/28"
  worker_secret_names = [
    "/relay/secrets/provider-api-key",
    "/relay/secrets/github-app-id",
    "/relay/secrets/github-app-key",
    "/relay/secrets/pushover-api-token",
    "/relay/secrets/pushover-user-key",
  ]
  lifecycle_name         = "${var.name_prefix}-lifecycle"
  alarm_topic_arn        = var.alarm_topic != null ? var.alarm_topic.arn : aws_sns_topic.owner.arn
  notify_alarm_topic_arn = var.alarm_topic != null ? var.alarm_topic.arn : one(aws_sns_topic.notify_alarms[*].arn)
}

data "aws_caller_identity" "worker" {
  count = local.worker_count
}

data "aws_partition" "worker" {
  count = local.worker_count
}

data "aws_availability_zones" "worker" {
  count = local.worker_count
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

data "aws_subnet" "worker_existing" {
  count = var.worker_enabled && var.worker_network != null ? 1 : 0

  id = var.worker_network.subnet_id
}

data "aws_security_group" "worker_existing" {
  count = var.worker_enabled && var.worker_network != null ? 1 : 0

  id = var.worker_network.security_group_id
}

data "aws_ssm_parameter" "worker_ami" {
  count = local.worker_count
  name  = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

# A public subnet with no inbound rule: the box needs outbound access to GitHub, the model
# provider, the package mirrors and the AWS APIs, and a NAT gateway for that costs about a
# dollar a day. Nothing can open a connection to it.
resource "aws_vpc" "worker" {
  count = local.worker_network_count

  cidr_block           = local.worker_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker" })
}

resource "aws_internet_gateway" "worker" {
  count = local.worker_network_count

  vpc_id = aws_vpc.worker[0].id

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker" })
}

resource "aws_subnet" "worker" {
  count = local.worker_network_count

  vpc_id                  = aws_vpc.worker[0].id
  cidr_block              = local.worker_cidr
  availability_zone       = local.worker_zone
  map_public_ip_on_launch = true

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker" })
}

resource "aws_route_table" "worker" {
  count = local.worker_network_count

  vpc_id = aws_vpc.worker[0].id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.worker[0].id
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker" })
}

resource "aws_route_table_association" "worker" {
  count = local.worker_network_count

  subnet_id      = aws_subnet.worker[0].id
  route_table_id = aws_route_table.worker[0].id
}

resource "aws_security_group" "worker" {
  count = local.worker_network_count

  name        = "${var.name_prefix}-worker"
  description = "No inbound access; outbound open"
  vpc_id      = aws_vpc.worker[0].id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker" })
}

resource "aws_default_security_group" "worker" {
  count = local.worker_network_count

  vpc_id = aws_vpc.worker[0].id

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker-default" })
}

resource "aws_ebs_volume" "worker_data" {
  count = local.worker_count

  availability_zone = local.worker_zone
  size              = var.worker_data_volume_gb
  type              = "gp3"
  encrypted         = true

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker-data" })

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = var.worker_network == null || var.worker_availability_zone == "" || var.worker_availability_zone == one(data.aws_subnet.worker_existing[*].availability_zone)
      error_message = "worker_availability_zone is not the zone of the worker_network subnet. Leave worker_availability_zone empty to use the subnet's zone."
    }
  }
}

resource "aws_instance" "worker" {
  count = local.worker_count

  ami                                  = nonsensitive(data.aws_ssm_parameter.worker_ami[0].value)
  instance_type                        = var.worker_instance_type
  subnet_id                            = local.worker_subnet
  vpc_security_group_ids               = [local.worker_security_group]
  iam_instance_profile                 = aws_iam_instance_profile.worker[0].name
  associate_public_ip_address          = true
  instance_initiated_shutdown_behavior = "stop"
  user_data = templatefile("${path.module}/user-data.sh.tftpl", {
    release = var.worker_release
    volume  = aws_ebs_volume.worker_data[0].id
    unit    = file("${path.module}/first-boot.service")
    script  = file("${path.module}/first-boot.sh")
  })

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_size = 8
    volume_type = "gp3"
    encrypted   = true
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-worker" })

  depends_on = [
    aws_internet_gateway.worker,
    aws_iam_role_policy.worker,
    aws_ssm_parameter.worker_config,
    aws_ssm_parameter.worker_hand_edited,
  ]

  lifecycle {
    precondition {
      condition     = var.worker_network == null || one(data.aws_security_group.worker_existing[*].vpc_id) == one(data.aws_subnet.worker_existing[*].vpc_id)
      error_message = "The worker_network security group is not in the same VPC as its subnet."
    }

    # A stopped instance has no public address, and a change to this attribute replaces the instance.
    ignore_changes = [ami, user_data, associate_public_ip_address]
  }
}

resource "aws_volume_attachment" "worker_data" {
  count = local.worker_count

  device_name                    = "/dev/sdf"
  volume_id                      = aws_ebs_volume.worker_data[0].id
  instance_id                    = aws_instance.worker[0].id
  stop_instance_before_detaching = true
}

locals {
  worker_config = {
    table_name      = aws_dynamodb_table.main.name
    inputs_bucket   = aws_s3_bucket.data["inputs"].id
    evidence_bucket = aws_s3_bucket.data["evidence"].id
    region          = local.region
    dashboard_url   = "${local.dashboard_origin}/"
  }
  worker_hand_edited = {
    "/relay/config/month_limit_usd"     = var.worker_month_limit_usd
    "/relay/config/broker_repositories" = length(var.broker_repositories) == 0 ? "," : join(",", var.broker_repositories)
    "/relay/host/release"               = var.worker_release
    "/relay/host/os_release"            = "latest"
    "/relay/lifecycle/keep_awake"       = "false"
  }
}

resource "aws_ssm_parameter" "worker_config" {
  for_each = var.worker_enabled ? local.worker_config : {}

  name  = "/relay/config/${each.key}"
  type  = "String"
  value = each.value

  tags = var.tags
}

resource "aws_ssm_parameter" "worker_hand_edited" {
  for_each = var.worker_enabled ? local.worker_hand_edited : {}

  name  = each.key
  type  = "String"
  value = each.value

  tags = var.tags

  depends_on = [aws_cloudwatch_event_target.image_build]

  lifecycle {
    ignore_changes = [value]

    precondition {
      condition     = each.key != "/relay/config/month_limit_usd" || can(regex("[1-9]", each.value))
      error_message = "worker_month_limit_usd must be above zero, or the worker's loop can't start. Set it above zero in your block, even if the parameter already holds another figure."
    }
  }
}

resource "aws_ssm_parameter" "worker_instance_id" {
  count = local.worker_count

  name  = "/relay/config/instance_id"
  type  = "String"
  value = aws_instance.worker[0].id

  tags = var.tags
}

resource "aws_budgets_budget" "worker" {
  count = var.worker_enabled && var.budget_usd > 0 ? 1 : 0

  name         = "${var.name_prefix}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.owner_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.owner_email]
  }

  tags = var.tags
}

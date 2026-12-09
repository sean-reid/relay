locals {
  dashboard_custom = var.dashboard_domain != ""
  dashboard_live   = local.dashboard_custom && var.dashboard_domain_live
}

resource "aws_acm_certificate" "dashboard" {
  count    = local.dashboard_custom ? 1 : 0
  provider = aws.us_east_1

  domain_name       = var.dashboard_domain
  validation_method = "DNS"

  tags = var.tags

  depends_on = [data.aws_region.east, data.aws_caller_identity.east]

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_acm_certificate_validation" "dashboard" {
  count    = local.dashboard_live ? 1 : 0
  provider = aws.us_east_1

  certificate_arn = aws_acm_certificate.dashboard[0].arn

  timeouts {
    create = "5m"
  }
}

locals {
  dashboard_origin = "https://${local.dashboard_live ? one(aws_cloudfront_distribution.dashboard.aliases) : aws_cloudfront_distribution.dashboard.domain_name}"

  api_scopes = {
    read  = "runs:read"
    write = "runs:write"
  }
}

resource "aws_cognito_user_pool" "main" {
  name                     = "${var.name_prefix}-owner"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  mfa_configuration        = "OPTIONAL"
  deletion_protection      = "ACTIVE"

  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  software_token_mfa_configuration {
    enabled = true
  }

  password_policy {
    minimum_length                   = 14
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 7
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  tags = var.tags
}

resource "aws_cognito_user_pool_domain" "main" {
  domain       = "${var.name_prefix}-${local.suffix}"
  user_pool_id = aws_cognito_user_pool.main.id
}

resource "aws_cognito_resource_server" "api" {
  identifier   = "${var.name_prefix}-api"
  name         = "${var.name_prefix} control API"
  user_pool_id = aws_cognito_user_pool.main.id

  scope {
    scope_name        = local.api_scopes.read
    scope_description = "Read runs, tasks, events, and reports"
  }

  scope {
    scope_name        = local.api_scopes.write
    scope_description = "Submit and change runs and tasks"
  }
}

locals {
  issuer_url = "https://${aws_cognito_user_pool.main.endpoint}"
  auth_url   = "https://${aws_cognito_user_pool_domain.main.domain}.auth.${local.region}.amazoncognito.com"

  oauth_scopes = concat(
    ["openid", "email"],
    [for s in values(local.api_scopes) : "${aws_cognito_resource_server.api.identifier}/${s}"],
  )
}

resource "aws_cognito_user_pool_client" "dashboard" {
  name                                 = "${var.name_prefix}-dashboard"
  user_pool_id                         = aws_cognito_user_pool.main.id
  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = local.oauth_scopes
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = ["${local.dashboard_origin}/"]
  logout_urls                          = ["${local.dashboard_origin}/"]
  explicit_auth_flows                  = ["ALLOW_REFRESH_TOKEN_AUTH"]
  prevent_user_existence_errors        = "ENABLED"
  enable_token_revocation              = true
  access_token_validity                = 60
  id_token_validity                    = 60
  refresh_token_validity               = 30

  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }
}

resource "aws_cognito_user_pool_client" "cli" {
  name                                 = "${var.name_prefix}-cli"
  user_pool_id                         = aws_cognito_user_pool.main.id
  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = local.oauth_scopes
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = [var.cli_callback_url]
  explicit_auth_flows                  = ["ALLOW_REFRESH_TOKEN_AUTH"]
  prevent_user_existence_errors        = "ENABLED"
  enable_token_revocation              = true
  access_token_validity                = 60
  id_token_validity                    = 60
  refresh_token_validity               = 30

  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }
}

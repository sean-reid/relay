terraform {
  required_version = "~> 1.12.4"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.74.0"
    }
  }

  backend "s3" {
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      project      = "relay"
      "managed-by" = "opentofu"
    }
  }
}

data "aws_caller_identity" "current" {}

locals {
  suffix = substr(sha256("${data.aws_caller_identity.current.account_id}-${var.region}"), 0, 8)
}

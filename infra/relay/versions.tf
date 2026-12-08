terraform {
  required_version = ">= 1.12.4, < 2.0.0"

  required_providers {
    aws = {
      source                = "hashicorp/aws"
      version               = ">= 6.74, < 7"
      configuration_aliases = [aws.us_east_1]
    }

    random = {
      source  = "hashicorp/random"
      version = ">= 3.9, < 4"
    }
  }
}

data "aws_region" "current" {
  lifecycle {
    postcondition {
      condition     = var.expected_region == null || self.region == var.expected_region
      error_message = "The aws provider is in ${self.region}, and expected_region is ${coalesce(var.expected_region, "unset")}. Pass the module a provider in that region."
    }
  }
}

data "aws_region" "east" {
  provider = aws.us_east_1

  lifecycle {
    postcondition {
      condition     = self.region == "us-east-1"
      error_message = "The us_east_1 provider is in ${self.region}. CloudFront certificates live in us-east-1, so pass the module a provider in that region as aws.us_east_1."
    }
  }
}

data "aws_caller_identity" "east" {
  provider = aws.us_east_1

  lifecycle {
    postcondition {
      condition     = self.account_id == data.aws_caller_identity.routing.account_id
      error_message = "The us_east_1 provider is for account ${self.account_id} and the default one for ${data.aws_caller_identity.routing.account_id}. Both must be in the same account."
    }
  }
}

resource "random_id" "suffix" {
  byte_length = 4
}

locals {
  region = data.aws_region.current.region
  suffix = random_id.suffix.hex
}

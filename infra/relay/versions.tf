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

data "aws_region" "current" {}

resource "random_id" "suffix" {
  byte_length = 4
}

locals {
  region = data.aws_region.current.region
  suffix = random_id.suffix.hex
}

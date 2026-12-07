terraform {
  required_version = ">= 1.12.4, < 2.0.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.74.0"
    }

    random = {
      source  = "hashicorp/random"
      version = "= 3.9.1"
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

resource "random_id" "suffix" {
  byte_length = 4
}

locals {
  suffix = random_id.suffix.hex
}

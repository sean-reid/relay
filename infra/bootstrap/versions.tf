terraform {
  required_version = ">= 1.12.4, < 2.0.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.74.0"
    }
  }

  # State stays local on purpose: this configuration creates the bucket that holds every other state.
  backend "local" {}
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

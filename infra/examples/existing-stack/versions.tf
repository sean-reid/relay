terraform {
  required_version = ">= 1.12.4"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.74, < 7"
    }
  }
}

provider "aws" {
  region = var.region
}

provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
}

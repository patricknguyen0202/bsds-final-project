# The Directory Lambda and the API Gateway HTTP API in front of it
# (specs/directory-api.yaml). Uses the DynamoDB tables (infra/dynamodb) and
# invokes the Fleet Manager (infra/fleet-manager) by name, so apply those first.

terraform {
  required_version = ">= 1.6"

  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.7" }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project = "bsds-quiz"
      Module  = "directory"
    }
  }
}

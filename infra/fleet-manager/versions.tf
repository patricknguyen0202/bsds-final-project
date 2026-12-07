# The Fleet Manager Lambda and the EventBridge rule that runs it every minute.
# Reads the game server ASG (infra/game-servers) and the DynamoDB tables
# (infra/dynamodb) by name, so apply those two modules first.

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
      Module  = "fleet-manager"
    }
  }
}

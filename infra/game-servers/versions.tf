# Data plane infrastructure: the network the game servers live in, and the
# Auto Scaling group that runs them. DynamoDB, the Directory API and the Fleet
# Manager are in separate modules; they read this module's outputs.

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
      Module  = "game-servers"
    }
  }
}

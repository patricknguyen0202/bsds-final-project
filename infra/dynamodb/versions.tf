# The four DynamoDB tables (docs/data-storage-spec.md) and the seed quiz. Kept
# separate from the game-servers module; the game servers, the Directory API
# and the Fleet Manager read the table names from this module's outputs.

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
      Module  = "dynamodb"
    }
  }
}

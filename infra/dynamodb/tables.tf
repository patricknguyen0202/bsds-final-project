# Keys, indexes and TTL come from docs/data-storage-spec.md. All tables are
# on-demand, so there is no capacity to size. Item attributes that are not keys
# (reserved, status, heartbeatAt, ...) are not declared here; DynamoDB is
# schemaless apart from key and index attributes.

resource "aws_dynamodb_table" "servers" {
  name         = "Servers"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "serverId"

  attribute {
    name = "serverId"
    type = "S"
  }
}

resource "aws_dynamodb_table" "games" {
  name         = "Games"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pin"

  attribute {
    name = "pin"
    type = "S"
  }
  attribute {
    name = "serverId"
    type = "S"
  }
  attribute {
    name = "status"
    type = "S"
  }
  attribute {
    name = "createdAt"
    type = "N"
  }

  # Server startup and the Fleet Manager fail a server's old or dead games.
  global_secondary_index {
    name            = "ServerIdIndex"
    projection_type = "ALL"
    key_schema {
      attribute_name = "serverId"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "createdAt"
      key_type       = "RANGE"
    }
  }

  # The Fleet Manager expires CREATED games older than t minutes.
  global_secondary_index {
    name            = "StatusCreatedAtIndex"
    projection_type = "ALL"
    key_schema {
      attribute_name = "status"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "createdAt"
      key_type       = "RANGE"
    }
  }

  # Set only when a game reaches ENDED, FAILED or EXPIRED (7 days later).
  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}

resource "aws_dynamodb_table" "quizzes" {
  name         = "Quizzes"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "quizId"

  attribute {
    name = "quizId"
    type = "S"
  }
}

# Top 100 players per game. position (1..100) is unique; rank can repeat for ties.
resource "aws_dynamodb_table" "results" {
  name         = "Results"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "gameId"
  range_key    = "position"

  attribute {
    name = "gameId"
    type = "S"
  }
  attribute {
    name = "position"
    type = "N"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}

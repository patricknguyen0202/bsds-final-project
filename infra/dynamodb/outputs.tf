# Read by the game servers (via the container's extra env vars), the Directory
# Lambda and the Fleet Manager.

output "table_names" {
  value = {
    servers = aws_dynamodb_table.servers.name
    games   = aws_dynamodb_table.games.name
    quizzes = aws_dynamodb_table.quizzes.name
    results = aws_dynamodb_table.results.name
  }
}

output "games_indexes" {
  value = {
    by_server = "ServerIdIndex"
    by_status = "StatusCreatedAtIndex"
  }
}

output "table_arns" {
  value = [
    aws_dynamodb_table.servers.arn,
    aws_dynamodb_table.games.arn,
    aws_dynamodb_table.quizzes.arn,
    aws_dynamodb_table.results.arn,
  ]
}

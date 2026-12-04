locals {
  asg_name = coalesce(var.asg_name, "${var.name}-game-servers")
}

# Fails the plan early if the game servers or tables are not deployed yet.
data "aws_autoscaling_group" "game_servers" {
  name = local.asg_name
}

data "aws_dynamodb_table" "servers" {
  name = var.servers_table
}

data "aws_dynamodb_table" "games" {
  name = var.games_table
}

data "aws_iam_role" "lambda" {
  name = var.lambda_role
}

resource "aws_cloudwatch_log_group" "fleet_manager" {
  name              = "/aws/lambda/${var.name}-fleet-manager"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "fleet_manager" {
  function_name    = "${var.name}-fleet-manager"
  role             = data.aws_iam_role.lambda.arn
  filename         = var.zip_path
  source_code_hash = filebase64sha256(var.zip_path)
  runtime          = "provided.al2023"
  handler          = "bootstrap"
  architectures    = ["x86_64"]
  memory_size      = 128
  timeout          = 30

  reserved_concurrent_executions = var.reserved_concurrency

  environment {
    variables = {
      ASG_NAME          = data.aws_autoscaling_group.game_servers.name
      SERVERS_TABLE     = data.aws_dynamodb_table.servers.name
      GAMES_TABLE       = data.aws_dynamodb_table.games.name
      SPARE_SERVERS     = tostring(var.spare_servers)
      FRESH_SEC         = tostring(var.thresholds_sec.fresh)
      DEAD_AFTER_SEC    = tostring(var.thresholds_sec.dead)
      CLAIM_TIMEOUT_SEC = tostring(var.thresholds_sec.claim_timeout)
      EMPTY_GRACE_SEC   = tostring(var.thresholds_sec.empty_grace)
      BOOT_GRACE_SEC    = tostring(var.thresholds_sec.boot_grace)
    }
  }

  depends_on = [aws_cloudwatch_log_group.fleet_manager]
}

# Async invokes (schedule and Directory) are retried by Lambda on error. One
# retry is enough: the next scheduled run is a minute away anyway.
resource "aws_lambda_function_event_invoke_config" "fleet_manager" {
  function_name                = aws_lambda_function.fleet_manager.function_name
  maximum_retry_attempts       = 1
  maximum_event_age_in_seconds = 120
}

resource "aws_cloudwatch_event_rule" "every_minute" {
  name                = "${var.name}-fleet-manager"
  description         = "Runs the Fleet Manager"
  schedule_expression = var.schedule
}

resource "aws_cloudwatch_event_target" "fleet_manager" {
  rule = aws_cloudwatch_event_rule.every_minute.name
  arn  = aws_lambda_function.fleet_manager.arn
}

resource "aws_lambda_permission" "events" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.fleet_manager.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.every_minute.arn
}

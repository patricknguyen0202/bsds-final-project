locals {
  asg_name = coalesce(var.asg_name, "${var.name}-game-servers")
  role_arn = coalesce(var.lab_role_arn, data.aws_iam_role.lab.arn)
}

# Fail the plan early if the game servers or tables are not deployed yet.
data "aws_autoscaling_group" "game_servers" {
  name = local.asg_name
}

data "aws_dynamodb_table" "servers" {
  name = var.tables.servers
}

data "aws_dynamodb_table" "games" {
  name = var.tables.games
}

data "aws_iam_role" "lab" {
  name = "LabRole"
}

resource "aws_cloudwatch_log_group" "fleet_manager" {
  name              = "/aws/lambda/${var.name}-fleet-manager"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "fleet_manager" {
  function_name    = "${var.name}-fleet-manager"
  role             = local.role_arn
  filename         = var.zip_path
  source_code_hash = filebase64sha256(var.zip_path)
  runtime          = "provided.al2023"
  handler          = "bootstrap"
  architectures    = ["x86_64"]
  memory_size      = 256
  timeout          = 60

  reserved_concurrent_executions = var.reserved_concurrency

  environment {
    variables = {
      ASG_NAME               = data.aws_autoscaling_group.game_servers.name
      SERVERS_TABLE          = data.aws_dynamodb_table.servers.name
      GAMES_TABLE            = data.aws_dynamodb_table.games.name
      GAMES_BY_SERVER_INDEX  = var.tables.games_by_server
      GAMES_BY_STATUS_INDEX  = var.tables.games_by_status
      SPARE_SERVERS          = tostring(var.settings.spare_servers)
      MAX_SERVERS            = tostring(var.settings.max_servers)
      HEARTBEAT_DEAD_SEC     = tostring(var.settings.heartbeat_dead_sec)
      BOOT_TIMEOUT_SEC       = tostring(var.settings.boot_timeout_sec)
      EMPTY_BEFORE_DRAIN_SEC = tostring(var.settings.empty_before_drain_sec)
      CLAIM_TIMEOUT_SEC      = tostring(var.settings.claim_timeout_sec)
      SCALE_IN_PER_RUN       = tostring(var.settings.scale_in_per_run)
      TERMINAL_TTL_SEC       = tostring(var.settings.terminal_ttl_sec)
      DRY_RUN                = tostring(var.settings.dry_run)
    }
  }

  depends_on = [aws_cloudwatch_log_group.fleet_manager]
}

# A failed run is repeated by the next scheduled run anyway.
resource "aws_lambda_function_event_invoke_config" "fleet_manager" {
  function_name                = aws_lambda_function.fleet_manager.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 120
}

resource "aws_cloudwatch_event_rule" "every_minute" {
  name                = "${var.name}-fleet-manager"
  description         = "Runs the Fleet Manager"
  schedule_expression = "rate(1 minute)"
  state               = var.enabled ? "ENABLED" : "DISABLED"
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

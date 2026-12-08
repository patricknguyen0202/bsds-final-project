locals {
  role_arn      = coalesce(var.lab_role_arn, data.aws_iam_role.lab.arn)
  fleet_manager = coalesce(var.fleet_manager_function_name, "${var.name}-fleet-manager")
  routes = toset([
    "GET /quizzes",
    "GET /quizzes/{quizId}",
    "POST /games",
    "GET /games/{pin}",
    "GET /games/{pin}/results",
  ])
}

data "aws_iam_role" "lab" {
  name = "LabRole"
}

resource "aws_lambda_function" "directory" {
  function_name    = "${var.name}-directory"
  role             = local.role_arn
  filename         = var.zip_path
  source_code_hash = filebase64sha256(var.zip_path)
  runtime          = "provided.al2023"
  handler          = "bootstrap"
  architectures    = ["x86_64"]
  memory_size      = 256
  timeout          = 10

  environment {
    variables = {
      SERVERS_TABLE               = var.tables.servers
      GAMES_TABLE                 = var.tables.games
      QUIZZES_TABLE               = var.tables.quizzes
      RESULTS_TABLE               = var.tables.results
      FLEET_MANAGER_FUNCTION      = local.fleet_manager
      HEARTBEAT_FRESH_SEC         = tostring(var.settings.heartbeat_fresh_sec)
      CLAIM_TIMEOUT_SEC           = tostring(var.settings.claim_timeout_sec)
      MAX_PLAYERS_LIMIT           = tostring(var.settings.max_players_limit)
      DEFAULT_MAX_PLAYERS         = tostring(var.settings.default_max_players)
      NO_CAPACITY_RETRY_AFTER_SEC = tostring(var.settings.no_capacity_retry_after_sec)
    }
  }
}

resource "aws_apigatewayv2_api" "directory" {
  name          = "${var.name}-directory"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "directory" {
  api_id                 = aws_apigatewayv2_api.directory.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.directory.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "directory" {
  for_each = local.routes

  api_id    = aws_apigatewayv2_api.directory.id
  route_key = each.key
  target    = "integrations/${aws_apigatewayv2_integration.directory.id}"
}

# The throttle caps spend during load tests; a throttled request gets API
# Gateway's own 429 (docs/known-issues.md).
resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.directory.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_rate_limit  = var.throttle_rate
    throttling_burst_limit = var.throttle_burst
  }
}

resource "aws_lambda_permission" "api_gateway" {
  statement_id  = "AllowAPIGateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.directory.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.directory.execution_arn}/*/*"
}

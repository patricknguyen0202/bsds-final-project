output "function_name" {
  description = "The Directory Lambda invokes this asynchronously (InvocationType=Event)."
  value       = aws_lambda_function.fleet_manager.function_name
}

output "function_arn" {
  value = aws_lambda_function.fleet_manager.arn
}

output "log_group" {
  value = aws_cloudwatch_log_group.fleet_manager.name
}

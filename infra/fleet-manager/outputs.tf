output "fleet_manager_function_name" {
  description = "infra/directory passes this to the Directory Lambda (FLEET_MANAGER_FUNCTION), which invokes it with InvocationType=Event."
  value       = aws_lambda_function.fleet_manager.function_name
}

output "fleet_manager_function_arn" {
  value = aws_lambda_function.fleet_manager.arn
}

output "log_group" {
  value = aws_cloudwatch_log_group.fleet_manager.name
}

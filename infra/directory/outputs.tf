output "directory_url" {
  description = "Base URL of the Directory API, without a trailing slash (for example https://abc123.execute-api.us-east-1.amazonaws.com)."
  value       = trimsuffix(aws_apigatewayv2_stage.default.invoke_url, "/")
}

output "function_name" {
  value = aws_lambda_function.directory.function_name
}

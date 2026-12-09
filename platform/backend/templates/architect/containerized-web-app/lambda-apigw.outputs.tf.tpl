# ---------------------------------------------------------------------------
# Curated recipe: containerized-web-app / variant: lambda-apigw - OUTPUTS
# Endpoint-first outputs: paste `api_invoke_url` into the client, and use
# `distribution_domain_name` once the edge is in front of the stage.
# ---------------------------------------------------------------------------

output "function_name" {
  description = "Deployed Lambda function name."
  value       = aws_lambda_function.this.function_name
}

output "function_qualified_arn" {
  description = "Published version ARN, useful for pinning rollback targets."
  value       = aws_lambda_function.this.qualified_arn
}

output "api_invoke_url" {
  description = "Regional API Gateway stage URL."
  value       = aws_api_gateway_stage.this.invoke_url
}

output "stage_name" {
  description = "Stage backing the deployment (equals the environment lane)."
  value       = aws_api_gateway_stage.this.stage_name
}

output "rest_api_id" {
  description = "REST API id for adding throttling or authorizers later."
  value       = aws_api_gateway_rest_api.this.id
}

output "edge_enabled" {
  description = "Whether the CloudFront distribution was created."
  value       = var.enable_https
}

output "distribution_domain_name" {
  description = "CloudFront domain when the edge is enabled, otherwise null."
  value       = var.enable_https ? aws_cloudfront_distribution.edge[0].domain_name : null
}

output "distribution_id" {
  description = "Distribution id for invalidations (`aws cloudfront create-invalidation`)."
  value       = var.enable_https ? aws_cloudfront_distribution.edge[0].id : null
}

output "log_group_name" {
  description = "Log group receiving structured invocation logs."
  value       = aws_cloudwatch_log_group.this.name
}

output "lambda_role_name" {
  description = "Execution role; extend it for queues, tables and secrets access."
  value       = aws_iam_role.lambda.name
}

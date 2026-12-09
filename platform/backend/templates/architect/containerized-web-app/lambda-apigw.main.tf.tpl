# ---------------------------------------------------------------------------
# Curated recipe: containerized-web-app / variant: lambda-apigw - RESOURCES.
# Function + REST API + stage + optional CloudFront edge. Linear on purpose:
# the edge is switched by its own boolean rather than tangled conditionals.
# ---------------------------------------------------------------------------
locals {
  prefix = "${var.app_name}-${var.environment}"
}
resource "aws_cloudwatch_log_group" "this" {
  name              = "/aws/lambda/${local.prefix}"
  retention_in_days = 14
}
resource "aws_iam_role" "lambda" {
  name = "${local.prefix}-lambda"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}
resource "aws_iam_role_policy_attachment" "basic" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}
resource "aws_lambda_function" "this" {
  function_name    = local.prefix
  description      = "Curated ${var.app_name} handler (${var.environment})"
  role             = aws_iam_role.lambda.arn
  runtime          = var.runtime
  handler          = var.handler
  memory_size      = var.memory_mb
  timeout          = var.timeout_seconds
  architectures    = ["arm64"]
  publish          = true
  s3_bucket        = var.artifact_bucket
  s3_key           = var.artifact_key
  logging_config {
    log_format = "JSON"
    applicationLogLevel = "INFO"
  }
  depends_on = [aws_cloudwatch_log_group.this, aws_iam_role_policy_attachment.basic]
}
resource "aws_api_gateway_rest_api" "this" {
  name        = "${local.prefix}-api"
  description = "Edge API for ${var.app_name}"
  endpoint_configuration {
    types = ["REGIONAL"]
  }
}
resource "aws_api_gateway_resource" "proxy" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_rest_api.this.root_resource_id
  path_part   = "{proxy+}"
}
resource "aws_api_gateway_method" "any" {
  rest_api_id   = aws_api_gateway_rest_api.this.id
  resource_id   = aws_api_gateway_resource.proxy.id
  http_method   = "ANY"
  authorization = "NONE"
}
resource "aws_api_gateway_integration" "lambda" {
  rest_api_id             = aws_api_gateway_rest_api.this.id
  resource_id             = aws_api_gateway_resource.proxy.id
  http_method             = aws_api_gateway_method.any.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.this.invoke_arn
}
resource "aws_lambda_permission" "apigw" {
  statement_id  = "AllowInvokeFromApiGateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.this.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.this.execution_arn}/*/*"
}
resource "aws_api_gateway_deployment" "this" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  triggers = {
    integration = aws_api_gateway_integration.lambda.id
    method      = aws_api_gateway_method.any.id
  }
  depends_on = [aws_api_gateway_integration.lambda]
}
resource "aws_api_gateway_stage" "this" {
  rest_api_id   = aws_api_gateway_rest_api.this.id
  deployment_id = aws_api_gateway_deployment.this.id
  stage_name    = var.environment
  variables = {
    environment = var.environment
  }
}
resource "aws_cloudfront_distribution" "edge" {
  count               = var.enable_https ? 1 : 0
  enabled             = true
  is_ipv6_enabled     = true
  comment             = "Edge for ${var.app_name}"
  default_root_object = "index.html"
  origin {
    domain_name = trimprefix(aws_api_gateway_stage.this.invoke_url, "https://")
    origin_id   = "api"
    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "match-viewer"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }
  default_cache_behavior {
    target_origin_id       = "api"
    viewer_protocol_policy = "allow-all"
    allowed_methods        = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods         = ["GET", "HEAD"]
    compress               = true
    forwarded_values {
      query_string = true
      headers      = ["Authorization", "Origin"]
      cookies { forward = "none" }
    }
  }
  restrictions {
    geo_restriction { restriction_type = "none" }
  }
  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

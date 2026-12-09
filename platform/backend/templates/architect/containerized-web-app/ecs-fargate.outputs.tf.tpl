# ---------------------------------------------------------------------------
# Curated recipe: containerized-web-app / variant: ecs-fargate - OUTPUTS
#
# Outputs are the contract between this stack and whoever operates it: the
# dashboard link, the CI deploy target and the autoscaling hooks all read from
# here. They are deliberately sensitive-free - nothing in this variant creates a
# credential, so no output needs `sensitive = true`.
# ---------------------------------------------------------------------------

output "alb_dns_name" {
  description = "Public hostname of the application load balancer."
  value       = aws_lb.this.dns_name
}

output "alb_zone_id" {
  description = "Route53 zone id for aliasing the load balancer."
  value       = aws_lb.this.zone_id
}

output "service_url" {
  description = "URL to browse once the service has healthy targets."
  value       = var.enable_https ? "https://${aws_lb.this.dns_name}" : "http://${aws_lb.this.dns_name}"
}

output "ecs_cluster_name" {
  description = "Cluster receiving subsequent task revisions."
  value       = aws_ecs_cluster.this.name
}

output "ecs_service_name" {
  description = "Service scaled by `aws ecs update-service --desired-count`."
  value       = aws_ecs_service.this.name
}

output "task_definition_family" {
  description = "Family to register new task definition revisions against."
  value       = aws_ecs_task_definition.this.family
}

output "target_group_arn" {
  description = "Target group wired to the listener actions."
  value       = aws_lb_target_group.this.arn
}

output "vpc_id" {
  description = "VPC owning the public subnets."
  value       = aws_vpc.this.id
}

output "public_subnet_ids" {
  description = "Subnets currently backing the service placement strategy."
  value       = aws_subnet.public[*].id
}

output "log_group_name" {
  description = "CloudWatch log group collecting container stdout/stderr."
  value       = aws_cloudwatch_log_group.this.name
}

output "execution_role_name" {
  description = "IAM role granting image pull and log write permissions."
  value       = aws_iam_role.execution.name
}

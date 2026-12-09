# ---------------------------------------------------------------------------
# Curated recipe: containerized-web-app / variant: ec2-asg - OUTPUTS
# Fleet-oriented outputs: the scaling hook, the launch template and the browser
# URL. No credential-bearing value is exposed, so nothing is flagged sensitive.
# ---------------------------------------------------------------------------

output "service_url" {
  description = "Browse this once the group reports healthy targets."
  value       = var.enable_https ? "https://${aws_lb.this.dns_name}" : "http://${aws_lb.this.dns_name}"
}

output "alb_dns_name" {
  description = "Public hostname of the application load balancer."
  value       = aws_lb.this.dns_name
}

output "autoscaling_group_name" {
  description = "Group to retarget with `aws autoscaling set-desired-capacity`."
  value       = aws_autoscaling_group.this.name
}

output "launch_template_id" {
  description = "Template referenced by the group; new versions roll the fleet."
  value       = aws_launch_template.this.id
}

output "resolved_ami_id" {
  description = "AMI actually launched - pin it in CI to freeze the fleet image."
  value       = local.resolved_ami
}

output "instance_profile_note" {
  description = "Instances inherit the default instance role; attach a richer one via the launch template when needed."
  value       = "no bespoke IAM instance profile is created by this variant"
}

output "target_group_arn" {
  description = "Target group registered by the autoscaling group."
  value       = aws_lb_target_group.this.arn
}

output "vpc_id" {
  description = "VPC owning the public subnets."
  value       = aws_vpc.this.id
}

output "public_subnet_ids" {
  description = "AZ spread of the fleet."
  value       = aws_subnet.public[*].id
}

output "capacity" {
  description = "Min, max and desired instance counts as configured."
  value = {
    min = aws_autoscaling_group.this.min_size
    max = aws_autoscaling_group.this.max_size
    desired = aws_autoscaling_group.this.desired_capacity
  }
}

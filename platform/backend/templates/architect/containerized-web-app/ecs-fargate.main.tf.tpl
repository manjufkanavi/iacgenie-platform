# Curated recipe: containerized-web-app / variant: ecs-fargate - RESOURCES.
# VPC-lite + ALB + Fargate service. Two PUBLIC subnets across two AZs survive an
# AZ loss; no NAT gateway (about 32 USD/month buys nothing for a public-registry
# image pull). Small repetitive blocks stay on one line to keep scanning cheap.
locals {
  az_suffixes = ["a", "b"]
  az_names    = length(var.availability_zones) > 0 ? var.availability_zones : [for s in local.az_suffixes : "${var.region}${s}"]
  prefix      = "${var.app_name}-${var.environment}"
}
resource "aws_vpc" "this" {
  cidr_block = var.vpc_cidr
  enable_dns_support = true
  enable_dns_hostnames = true
  tags = { Name = "${local.prefix}-vpc" }
}
resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = "${local.prefix}-igw" }
}
resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.this.id
  cidr_block              = cidrsubnet(var.vpc_cidr, 8, count.index)
  availability_zone       = local.az_names[count.index]
  map_public_ip_on_launch = true
  tags                    = { Name = "${local.prefix}-public-${count.index + 1}" }
}
resource "aws_default_route_table" "public" {
  default_route_table_id = aws_vpc.this.default_route_table_id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }
  tags = { Name = "${local.prefix}-rt" }
}
resource "aws_security_group" "alb" {
  name_prefix = "${local.prefix}-alb-"
  description = "Public web ingress for ${var.app_name}"
  vpc_id      = aws_vpc.this.id
  ingress {
    description = "HTTP"
    from_port = 80
    to_port = 80
    protocol = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    description = "HTTPS"
    from_port = 443
    to_port = 443
    protocol = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port = 0
    to_port = 0
    protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags    = { Name = "${local.prefix}-alb-sg" }
  lifecycle { create_before_destroy = true }
}
resource "aws_security_group" "service" {
  name_prefix = "${local.prefix}-svc-"
  description = "Only the ALB may reach application tasks"
  vpc_id      = aws_vpc.this.id
  ingress {
    description     = "Container port from the ALB only"
    from_port       = var.container_port
    to_port         = var.container_port
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }
  egress {
    from_port = 0
    to_port = 0
    protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags      = { Name = "${local.prefix}-svc-sg" }
  lifecycle { create_before_destroy = true }
}
resource "aws_lb" "this" {
  name               = substr("${local.prefix}-alb", 0, 32)
  load_balancer_type = "application"
  subnets            = aws_subnet.public[*].id
  tags               = { Name = "${local.prefix}-alb" }
}
resource "aws_lb_target_group" "this" {
  name        = substr("${local.prefix}-tg", 0, 32)
  port        = var.container_port
  protocol    = "HTTP"
  vpc_id      = aws_vpc.this.id
  target_type = "ip"
  health_check {
    path = "/"
    matcher = "200-399"
    interval = 30
    healthy_threshold = 2
    unhealthy_threshold = 3
  }
  tags = { Name = "${local.prefix}-tg" }
}
resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"
  dynamic "default_action" {
    for_each = var.enable_https ? [] : [1]
    content {
      type = "forward"
      target_group_arn = aws_lb_target_group.this.arn
    }
  }
  dynamic "default_action" {
    for_each = var.enable_https ? [1] : []
    content {
      type = "redirect"
      redirect {
        port = "443"
        protocol = "HTTPS"
        status_code = "HTTP_301"
      }
    }
  }
}
resource "aws_lb_listener" "https" {
  count             = var.enable_https ? 1 : 0
  load_balancer_arn = aws_lb.this.arn
  port              = 443
  protocol          = "HTTPS"
  certificate_arn   = var.certificate_arn
  default_action {
    type = "forward"
    target_group_arn = aws_lb_target_group.this.arn
  }
}
resource "aws_ecs_cluster" "this" {
  name = "${local.prefix}-cluster"
}
resource "aws_iam_role" "execution" {
  name = "${local.prefix}-exec"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" } }]
  })
}
resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}
resource "aws_cloudwatch_log_group" "this" {
  name              = "/ecs/${local.prefix}"
  retention_in_days = 14
}
resource "aws_ecs_task_definition" "this" {
  family                   = local.prefix
  cpu                      = var.cpu
  memory                   = var.memory_mb
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  execution_arn            = aws_iam_role.execution.arn
  container_definitions = jsonencode([{
    name      = var.app_name
    image     = var.container_image
    essential = true
    portMappings = [{ containerPort = var.container_port, hostPort = var.container_port, protocol = "tcp" }]
    logConfiguration = {
      logDriver = "awslogs"
      options = { "awslogs-group" = aws_cloudwatch_log_group.this.name, "awslogs-region" = var.region, "awslogs-stream-prefix" = "app" }
    }
  }])
}
resource "aws_ecs_service" "this" {
  name            = "${local.prefix}-svc"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.this.arn
  desired_count   = var.desired_capacity
  launch_type     = "FARGATE"
  network_configuration {
    subnets = aws_subnet.public[*].id
    security_groups = [aws_security_group.service.id]
    assign_public_ip = true
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.this.arn
    container_name = var.app_name
    container_port = var.container_port
  }
  depends_on = [aws_lb_listener.http]
}

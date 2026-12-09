# ---------------------------------------------------------------------------
# Curated recipe: containerized-web-app / variant: ec2-asg - RESOURCES.
# VPC-lite + ALB + launch template + Auto Scaling group. Instances run the
# container directly; the group replaces unhealthy hosts instead of healing them.
# ---------------------------------------------------------------------------
locals {
  az_suffixes = ["a", "b"]
  az_names    = length(var.availability_zones) > 0 ? var.availability_zones : [for s in local.az_suffixes : "${var.region}${s}"]
  prefix      = "${var.app_name}-${var.environment}"
}
data "aws_ami" "ubuntu" {
  count       = var.ami_id == "" ? 1 : 0
  most_recent = true
  owners      = ["099720109477"]
  filter {
    name   = "name"
    values = ["ubuntu-minimal/images/*jammy-amd64"]
  }
  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}
locals {
  resolved_ami = var.ami_id != "" ? var.ami_id : data.aws_ami.ubuntu[0].id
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
resource "aws_security_group" "lb" {
  name_prefix = "${local.prefix}-lb-"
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
  tags    = { Name = "${local.prefix}-lb-sg" }
  lifecycle { create_before_destroy = true }
}
resource "aws_security_group" "host" {
  name_prefix = "${local.prefix}-host-"
  description = "SSH-free host tier reachable only from the load balancer"
  vpc_id      = aws_vpc.this.id
  ingress {
    description     = "Container port from the ALB only"
    from_port       = var.container_port
    to_port         = var.container_port
    protocol        = "tcp"
    security_groups = [aws_security_group.lb.id]
  }
  egress {
    from_port = 0
    to_port = 0
    protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags      = { Name = "${local.prefix}-host-sg" }
  lifecycle { create_before_destroy = true }
}
resource "aws_lb" "this" {
  name               = substr("${local.prefix}-alb", 0, 32)
  load_balancer_type = "application"
  subnets            = aws_subnet.public[*].id
  tags               = { Name = "${local.prefix}-alb" }
}
resource "aws_lb_target_group" "this" {
  name     = substr("${local.prefix}-tg", 0, 32)
  port     = var.container_port
  protocol = "HTTP"
  vpc_id   = aws_vpc.this.id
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
  default_action {
    type = "forward"
    target_group_arn = aws_lb_target_group.this.arn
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
resource "aws_launch_template" "this" {
  name_prefix            = "${local.prefix}-lt-"
  image_id               = local.resolved_ami
  instance_type          = var.instance_type
  vpc_security_group_ids = [aws_security_group.host.id]
  update_default_version = true
  user_data = base64encode(<<-EOT
    #!/bin/bash
    set -eux
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y docker.io
    systemctl enable --now docker
    docker run -d --restart unless-stopped -p ${var.container_port}:${var.container_port} ${var.container_image}
    EOT
  )
  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${local.prefix}-host" }
  }
}
resource "aws_autoscaling_group" "this" {
  name                = "${local.prefix}-asg"
  min_size            = var.desired_capacity
  max_size            = var.desired_capacity
  desired_capacity    = var.desired_capacity
  vpc_zone_identifier = aws_subnet.public[*].id
  target_group_arns   = [aws_lb_target_group.this.arn]
  health_check_type   = "ELB"
  launch_template {
    id      = aws_launch_template.this.id
    version = "$Latest"
  }
  tag {
    key                 = "Name"
    value               = "${local.prefix}-host"
    propagate_at_launch = true
  }
}

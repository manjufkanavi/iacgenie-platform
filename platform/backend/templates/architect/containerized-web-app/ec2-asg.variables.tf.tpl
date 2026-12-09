# ---------------------------------------------------------------------------
# Curated recipe: containerized-web-app / variant: ec2-asg
# Layer: input contract (provider wiring + tunables)
#
# Chosen when steady-state hours beat per-request pricing: a fleet of reserved-
# scale instances amortises better than Fargate once utilisation climbs past
# roughly 65 percent. The instance type is a real lever here, unlike Fargate.
# ---------------------------------------------------------------------------

terraform {
  required_version = ">= 1.6"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      project     = var.app_name
      environment = var.environment
      recipe      = "containerized-web-app"
      variant     = "ec2-asg"
      managed_by  = "iacgenie-architect"
    }
  }
}

variable "region" {
  description = "AWS region hosting the whole stack."
  type        = string
  default     = "@@region@@"
}

variable "app_name" {
  description = "Lowercase, DNS-friendly application name used for naming and tags."
  type        = string
  default     = "@@app_name@@"
}

variable "environment" {
  description = "Deployment lane: dev, staging or prod."
  type        = string
  default     = "@@environment@@"
}

variable "container_port" {
  description = "Port the container publishes on each EC2 host."
  type        = number
  default     = @@container_port@@
}

variable "desired_capacity" {
  description = "Instance count the group maintains (also min and max)."
  type        = number
  default     = @@desired_capacity@@
}

variable "enable_https" {
  description = "Attach an additional 443 listener fronted by an ACM certificate."
  type        = bool
  default     = @@enable_https@@
}

variable "instance_type" {
  description = "EC2 instance type powering every member of the fleet."
  type        = string
  default     = "@@instance_type@@"
}

variable "container_image" {
  description = "Public container image started by the instance user data."
  type        = string
  default     = "public.ecr.aws/nginx/nginx:1.27"
}

variable "ami_id" {
  description = "Pin a specific AMI; when empty the newest Ubuntu 22.04 LTS is resolved."
  type        = string
  default     = ""
}

variable "certificate_arn" {
  description = "ACM certificate for the HTTPS listener; required when enable_https is true."
  type        = string
  default     = ""
}

variable "vpc_cidr" {
  description = "CIDR block for the lightweight VPC carved out for this application."
  type        = string
  default     = "10.41.0.0/16"
}

variable "availability_zones" {
  description = "Explicit AZ names; when empty two AZs are derived from the region."
  type        = list(string)
  default     = []
}

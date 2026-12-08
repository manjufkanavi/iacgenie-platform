terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = "eu-west-1"
}

resource "aws_iam_role" "cluster" {
  name = "vfy32-fixture-b-cluster-role"
  assume_role_policy = "{}"
}

resource "aws_eks_cluster" "demo" {
  name     = "vfy32-fixture-b"
  role_arn = aws_iam_role.cluster.arn
  version  = "1.29"

  vpc_config {
    subnet_ids         = ["subnet-0aaaaaaaAAAAAAAAA", "subnet-0bbbbbbbBBBBBBBBB"]
    security_group_ids = ["sg-0cccccccCCCCCCCCC"]
  }
}

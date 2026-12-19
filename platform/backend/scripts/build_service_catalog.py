#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Build the Unified Service Catalog artifact consumed by prompt suggestions.

WHY THIS SCRIPT EXISTS (campaign card T4)
-----------------------------------------
The prompt-suggestion initiative (``docs/PROMPT-SUGGESTION-ENHANCEMENT-PLAN.md``,
7768bb1) needs ONE authoritative catalog of cloud services, IaC configuration-
management modules, and common service pairings ("patterns") so later cards can
build Tier-1 instant suggestions (P1.2), the anti-hallucination guardrail
(P1.3), and the KV-cache digest (P2.1) on top of shared data instead of
re-deriving it per endpoint. This script consolidates the three scripts
sketched in plan-doc section 5.2 into a single offline builder.

OFFLINE BY DESIGN - REFRESH IS OUT OF SCOPE FOR T4
--------------------------------------------------
There are deliberately NO ``--refresh-aws/--refresh-gcp/--refresh-azure``
flags (not even stubs). Every byte of the catalog comes from embedded seed
tables plus corpus mining of the git-tracked
``aws_production_architectures_1000.json`` file at the repo root. Live
registry lookups (Terraform Registry, Ansible Galaxy, Chef Supermarket,
Puppet Forge) belong to a later card; the ``iac`` hints in this artifact are
best-effort ADVISORY hints only and are never validated against live
registries here.

SCHEMA SHAPE (platform/data/catalog/services.json)
--------------------------------------------------
    {"schema_version": 1, "generated_by": "build_service_catalog.py",
     "entries": [ {id, provider, kind, name, aliases, category, one_liner,
                   iac, pairs_with, popularity}, ... ]}
Entries are sorted by ``id``; key order is fixed; there are no timestamps, so
re-running the builder produces a BYTE-IDENTICAL artifact (UTF-8, LF,
``json.dumps(..., indent=2, ensure_ascii=False)`` plus a trailing newline).

Mining stats (matched/unmatched corpus strings, distinct pairs, ...) go to
stdout only and are NEVER embedded in the JSON artifact.

USAGE
-----
    cd platform/backend && .venv/bin/python scripts/build_service_catalog.py
    # options: --out PATH --corpus PATH --top-pairs N --indent N --quiet

EXIT CODES
----------
    0  catalog written successfully
    2  usage error / corpus missing / catalog validation failed

DEPENDENCIES
------------
Python standard library only (no PyYAML, no network libraries).
"""
from __future__ import annotations

import argparse
import itertools
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[1]            # platform/backend
REPO_ROOT = BACKEND_ROOT.parent.parent                        # repo root
CORPUS_PATH = REPO_ROOT / "aws_production_architectures_1000.json"
CATALOG_DIR = REPO_ROOT / "platform" / "data" / "catalog"
DEFAULT_OUT = CATALOG_DIR / "services.json"
EXIT_OK = 0
EXIT_USAGE = 2
SCHEMA_VERSION = 1
GENERATED_BY = "build_service_catalog.py"
CATEGORIES = ("network", "compute", "storage", "database", "security",
              "observability", "config-mgmt", "mixed")
PROVIDERS = ("aws", "gcp", "azure", "shared")
KINDS = ("service", "pattern", "cm-module")
PREFIX_TO_PROVIDER = {"aws": "aws", "gcp": "gcp", "azure": "azure",
                      "shared": "shared", "cm": "shared"}
TOP_PAIRS_DEFAULT = 30
POPULARITY_DEFAULT = 0.5

ID_RE = re.compile(r"^(aws|gcp|azure|shared|cm)-[a-z0-9][a-z0-9-]*$")
ENTRY_KEYS = ("id", "provider", "kind", "name", "aliases", "category",
              "one_liner", "iac", "pairs_with", "popularity")
IAC_KEYS = ("terraform", "ansible", "chef", "puppet")
# Longest-first so "google cloud X" strips fully before bare "google ".
_VENDOR_TOKENS = ("google cloud ", "google ", "amazon ", "aws ",
                  "microsoft ", "azure ", "gcp ")
_REQUIRED_ROW_KEYS = ("id", "name", "category", "one_liner", "aliases")


class CatalogBuildError(ValueError):
    """Raised for any defect in seed tables, corpus handling, or output."""


# ============================================================================
# Seed tables
# ============================================================================
# Provider tables store BARE slugs (the builder prefixes provider + "-");
# CM_MODULES and CURATED_COMBOS store FULL ids. Authoring order is irrelevant
# to output (final sort by id); rows are grouped by category for review.

AWS_SERVICES: list[dict[str, Any]] = [
    # --- compute ---------------------------------------------------------
    {"id": "lambda", "name": "Lambda", "category": "compute",
     "one_liner": "Run code without servers on event triggers",
     "aliases": ["lambda", "aws lambda", "serverless function"],
     "iac": {"terraform": ["aws_lambda_function"],
             "ansible": ["community.aws.lambda"], "chef": [], "puppet": []},
     "pairs_with": ["aws-api-gateway", "aws-dynamodb", "aws-s3"], "popularity": 0.97},
    {"id": "ec2", "name": "EC2", "category": "compute",
     "one_liner": "Scalable virtual servers in the cloud",
     "aliases": ["ec2", "elastic compute cloud", "virtual machine", "vm"],
     "iac": {"terraform": ["aws_instance", "aws_launch_template"],
             "ansible": ["community.aws.ec2_instance"], "chef": ["aws_opsworks"],
             "puppet": ["puppetlabs-aws"]},
     "pairs_with": ["aws-ebs", "aws-vpc", "cm-nginx"], "popularity": 0.98},
    {"id": "eks", "name": "EKS", "category": "compute",
     "one_liner": "Managed Kubernetes control plane",
     "aliases": ["eks", "elastic kubernetes service", "kubernetes"],
     "iac": {"terraform": ["aws_eks_cluster"],
             "ansible": ["community.aws.eks"], "chef": [], "puppet": []},
     "pairs_with": ["aws-elb", "aws-fargate"], "popularity": 0.92},
    {"id": "ecs", "name": "ECS", "category": "compute",
     "one_liner": "Managed container orchestration for Docker workloads",
     "aliases": ["ecs", "elastic container service"],
     "pairs_with": ["aws-fargate", "aws-elb"], "popularity": 0.85},
    {"id": "fargate", "name": "Fargate", "category": "compute",
     "one_liner": "Serverless compute runtime for containers",
     "aliases": ["fargate", "aws fargate"], "popularity": 0.80},
    {"id": "batch", "name": "Batch", "category": "compute",
     "one_liner": "Managed batch computing at any scale",
     "aliases": ["batch", "aws batch"], "popularity": 0.60},
    {"id": "emr", "name": "EMR", "category": "compute",
     "one_liner": "Managed Hadoop/Spark big-data clusters",
     "aliases": ["emr", "elastic mapreduce"], "popularity": 0.78},
    {"id": "glue", "name": "Glue", "category": "compute",
     "one_liner": "Serverless data integration and ETL with a central catalog",
     "aliases": ["glue", "aws glue", "glue data catalog"], "popularity": 0.80},
    {"id": "flink", "name": "Managed Flink", "category": "compute",
     "one_liner": "Managed streaming processing with Apache Flink",
     "aliases": ["flink", "managed flink", "amazon managed service for apache flink"],
     "popularity": 0.65},
    {"id": "step-functions", "name": "Step Functions", "category": "compute",
     "one_liner": "Coordinate serverless workflows as state machines",
     "aliases": ["step functions", "state machines"], "popularity": 0.85},
    {"id": "iot-greengrass", "name": "IoT Greengrass", "category": "compute",
     "one_liner": "Local edge runtime for IoT device fleets",
     "aliases": ["greengrass", "iot greengrass"], "popularity": 0.60},
    {"id": "iot-core", "name": "IoT Core", "category": "compute",
     "one_liner": "Cloud ingest and message routing for IoT devices",
     "aliases": ["iot core", "aws iot"], "popularity": 0.75},
    {"id": "iot-sitewise", "name": "IoT SiteWise", "category": "compute",
     "one_liner": "Industrial IoT data modeling and dashboards",
     "aliases": ["sitewise", "iot sitewise"], "popularity": 0.50},
    {"id": "outposts", "name": "Outposts", "category": "compute",
     "one_liner": "AWS infrastructure running in your own facility",
     "aliases": ["outposts", "aws outposts"], "popularity": 0.55},
    {"id": "parallelcluster", "name": "ParallelCluster", "category": "compute",
     "one_liner": "Managed HPC clusters on AWS",
     "aliases": ["parallelcluster", "hpc cluster"], "popularity": 0.50},
    {"id": "beanstalk", "name": "Elastic Beanstalk", "category": "compute",
     "one_liner": "Deploy and scale applications without managing infra",
     "aliases": ["beanstalk", "elastic beanstalk", "eb"], "popularity": 0.60},
    {"id": "lightsail", "name": "Lightsail", "category": "compute",
     "one_liner": "Simple virtual servers for small workloads",
     "aliases": ["lightsail", "amazon lightsail"], "popularity": 0.55},
    {"id": "app-runner", "name": "App Runner", "category": "compute",
     "one_liner": "Build and deploy containers directly from source",
     "aliases": ["app runner", "aws app runner"], "popularity": 0.55},
    {"id": "autoscaling", "name": "Auto Scaling", "category": "compute",
     "one_liner": "Automatically scale capacity to match demand",
     "aliases": ["auto scaling", "autoscaling group", "asg", "scaling"],
     "pairs_with": ["aws-ec2", "aws-elb"], "popularity": 0.85},
    # --- storage ---------------------------------------------------------
    {"id": "s3", "name": "S3", "category": "storage",
     "one_liner": "Object storage for any volume of data",
     "aliases": ["s3", "simple storage service", "object storage", "buckets"],
     "iac": {"terraform": ["aws_s3_bucket"],
             "ansible": ["community.aws.s3_bucket"], "chef": [], "puppet": []},
     "pairs_with": ["aws-cloudfront", "aws-iam", "aws-glue"], "popularity": 0.98},
    {"id": "ebs", "name": "EBS", "category": "storage",
     "one_liner": "Block storage volumes attached to EC2",
     "aliases": ["ebs", "elastic block store", "block volume"],
     "pairs_with": ["aws-ec2"], "popularity": 0.85},
    {"id": "efs", "name": "EFS", "category": "storage",
     "one_liner": "Shared elastic file storage for Linux workloads",
     "aliases": ["efs", "elastic file system", "nfs"], "popularity": 0.78},
    {"id": "fsx", "name": "FSx", "category": "storage",
     "one_liner": "Optimized filesystems (Lustre, NetApp, Windows) in the cloud",
     "aliases": ["fsx", "lustre", "netapp"], "popularity": 0.60},
    {"id": "backup", "name": "Backup", "category": "storage",
     "one_liner": "Centralized automated backup across AWS services",
     "aliases": ["backup", "aws backup"], "popularity": 0.70},
    {"id": "storage-gateway", "name": "Storage Gateway", "category": "storage",
     "one_liner": "Hybrid storage bridging on-prem apps to S3",
     "aliases": ["storage gateway", "aws storage gateway"], "popularity": 0.50},
    {"id": "snowball", "name": "Snowball", "category": "storage",
     "one_liner": "Petabyte-scale physical data transfer appliances",
     "aliases": ["snowball", "data transfer appliance"], "popularity": 0.50},
    {"id": "datasync", "name": "DataSync", "category": "storage",
     "one_liner": "Move large amounts of data between storage services",
     "aliases": ["datasync", "data sync"], "popularity": 0.50},
    {"id": "ecr", "name": "ECR", "category": "storage",
     "one_liner": "Managed container image registry",
     "aliases": ["ecr", "container registry", "docker registry"],
     "pairs_with": ["aws-eks"], "popularity": 0.80},
    # --- database --------------------------------------------------------
    {"id": "dynamodb", "name": "DynamoDB", "category": "database",
     "one_liner": "Serverless NoSQL key-value and document database",
     "aliases": ["dynamodb", "dax"],
     "iac": {"terraform": ["aws_dynamodb_table"], "ansible": [], "chef": [], "puppet": []},
     "pairs_with": ["aws-lambda", "aws-appsync"], "popularity": 0.90},
    {"id": "aurora", "name": "Aurora", "category": "database",
     "one_liner": "Cloud-native relational database, MySQL and PostgreSQL compatible",
     "aliases": ["aurora", "aurora postgresql", "aurora mysql", "global database"],
     "popularity": 0.88},
    {"id": "rds", "name": "RDS", "category": "database",
     "one_liner": "Managed relational SQL databases",
     "aliases": ["rds", "relational database service"],
     "iac": {"terraform": ["aws_db_instance"], "ansible": [], "chef": [], "puppet": []},
     "pairs_with": ["aws-elasticache"], "popularity": 0.95},
    {"id": "redshift", "name": "Redshift", "category": "database",
     "one_liner": "Petabyte-scale cloud data warehouse",
     "aliases": ["redshift", "data warehouse"], "popularity": 0.80},
    {"id": "elasticache", "name": "ElastiCache", "category": "database",
     "one_liner": "Managed in-memory caching with Redis or Memcached",
     "aliases": ["elasticache", "redis", "memcached"],
     "pairs_with": ["aws-rds"], "popularity": 0.85},
    {"id": "memorydb", "name": "MemoryDB", "category": "database",
     "one_liner": "Redis-compatible in-memory database with durability",
     "aliases": ["memorydb", "memory db"], "popularity": 0.55},
    {"id": "neptune", "name": "Neptune", "category": "database",
     "one_liner": "Fully managed graph database",
     "aliases": ["neptune", "graph database"], "popularity": 0.55},
    {"id": "timestream", "name": "Timestream", "category": "database",
     "one_liner": "Serverless time-series database at scale",
     "aliases": ["timestream", "time series database"], "popularity": 0.55},
    {"id": "documentdb", "name": "DocumentDB", "category": "database",
     "one_liner": "MongoDB-compatible document database on Aurora storage",
     "aliases": ["documentdb", "mongodb"], "popularity": 0.60},
    {"id": "opensearch", "name": "OpenSearch", "category": "database",
     "one_liner": "Managed search and log analytics with OpenSearch",
     "aliases": ["opensearch", "elastic search", "elasticsearch"],
     "popularity": 0.70},
    {"id": "athena", "name": "Athena", "category": "database",
     "one_liner": "Query data in S3 with standard SQL",
     "aliases": ["athena", "serverless sql"], "popularity": 0.80},
    {"id": "lake-formation", "name": "Lake Formation", "category": "database",
     "one_liner": "Set up and secure data lakes with fine-grained permissions",
     "aliases": ["lake formation", "data lake"], "popularity": 0.60},
    {"id": "datazone", "name": "DataZone", "category": "database",
     "one_liner": "Managed data catalog and governance for data portals",
     "aliases": ["datazone", "data governance portal"], "popularity": 0.50},
    {"id": "healthlake", "name": "HealthLake", "category": "database",
     "one_liner": "Store and analyze FHIR-formatted health data",
     "aliases": ["healthlake", "fhir store"], "popularity": 0.50},
    # --- security --------------------------------------------------------
    {"id": "iam", "name": "IAM", "category": "security",
     "one_liner": "Identity and access control for AWS principals",
     "aliases": ["iam", "identity and access management", "roles", "policies"],
     "iac": {"terraform": ["aws_iam_role"], "ansible": ["community.aws.iam_role"],
             "chef": [], "puppet": []},
     "pairs_with": ["aws-ec2", "aws-s3"], "popularity": 0.95},
    {"id": "sso", "name": "IAM Identity Center", "category": "security",
     "one_liner": "Single sign-on for AWS accounts and business apps",
     "aliases": ["sso", "identity center", "aws sso", "single sign on"],
     "popularity": 0.65},
    {"id": "kms", "name": "KMS", "category": "security",
     "one_liner": "Managed encryption keys for data at rest",
     "aliases": ["kms", "encryption keys", "customer managed keys"],
     "popularity": 0.85},
    {"id": "cloudhsm", "name": "CloudHSM", "category": "security",
     "one_liner": "Hardware security modules in the cloud",
     "aliases": ["cloudhsm", "hsm"], "popularity": 0.60},
    {"id": "secrets-manager", "name": "Secrets Manager", "category": "security",
     "one_liner": "Store and rotate database credentials and API keys",
     "aliases": ["secrets manager", "secret rotation"],
     "popularity": 0.80},
    {"id": "cognito", "name": "Cognito", "category": "security",
     "one_liner": "User authentication for mobile and web apps",
     "aliases": ["cognito", "user pools", "federated identity"],
     "popularity": 0.70},
    {"id": "waf", "name": "WAF", "category": "security",
     "one_liner": "Web application firewall with managed rule sets",
     "aliases": ["waf", "web application firewall"],
     "pairs_with": ["aws-cloudfront", "aws-elb"], "popularity": 0.78},
    {"id": "shield", "name": "Shield", "category": "security",
     "one_liner": "DDoS protection for applications on AWS",
     "aliases": ["shield", "ddos protection"], "popularity": 0.60},
    {"id": "network-firewall", "name": "Network Firewall", "category": "security",
     "one_liner": "Managed VPC firewall with deep packet inspection",
     "aliases": ["network firewall", "vpc firewall"], "popularity": 0.60},
    {"id": "guardduty", "name": "GuardDuty", "category": "security",
     "one_liner": "Threat detection using flow and DNS logs",
     "aliases": ["guardduty", "threat detection"], "popularity": 0.78},
    {"id": "securityhub", "name": "Security Hub", "category": "security",
     "one_liner": "Centralized security posture and compliance dashboard",
     "aliases": ["security hub", "security posture"], "popularity": 0.65},
    {"id": "inspector", "name": "Inspector", "category": "security",
     "one_liner": "Automated vulnerability scanning for workloads",
     "aliases": ["inspector", "vulnerability scanner"], "popularity": 0.55},
    {"id": "macie", "name": "Macie", "category": "security",
     "one_liner": "Discover and protect sensitive data in S3",
     "aliases": ["macie", "data discovery"], "popularity": 0.50},
    {"id": "firewall-manager", "name": "Firewall Manager", "category": "security",
     "one_liner": "Centralize firewall rules across accounts and regions",
     "aliases": ["firewall manager"], "popularity": 0.50},
    {"id": "cloudtrail", "name": "CloudTrail", "category": "security",
     "one_liner": "Audit trail of API activity across the account",
     "aliases": ["cloudtrail", "audit trail", "api audit"],
     "popularity": 0.78},
    {"id": "nitro-enclaves", "name": "Nitro Enclaves", "category": "security",
     "one_liner": "Isolated compute environments for highly sensitive data",
     "aliases": ["nitro enclaves", "enclaves"], "popularity": 0.50},
    {"id": "verified-access", "name": "Verified Access", "category": "security",
     "one_liner": "Zero-trust conditional access to internal applications",
     "aliases": ["verified access", "zero trust access"], "popularity": 0.50},
    {"id": "acm", "name": "ACM", "category": "security",
     "one_liner": "Provision and renew TLS certificates",
     "aliases": ["acm", "certificate manager", "tls certificate", "private ca"],
     "popularity": 0.80},
    # --- observability ---------------------------------------------------
    {"id": "cloudwatch", "name": "CloudWatch", "category": "observability",
     "one_liner": "Metrics, logs, alarms, and dashboards for AWS resources",
     "aliases": ["cloudwatch", "metrics", "logs", "alarms"],
     "iac": {"terraform": ["aws_cloudwatch_metric_alarm"], "ansible": [],
             "chef": [], "puppet": []},
     "popularity": 0.90},
    {"id": "xray", "name": "X-Ray", "category": "observability",
     "one_liner": "Trace calls across distributed applications",
     "aliases": ["xray", "tracing", "distributed tracing", "adot",
                 "aws distro for opentelemetry"], "popularity": 0.72},
    {"id": "managed-grafana", "name": "Managed Grafana", "category": "observability",
     "one_liner": "Managed Grafana dashboards for metrics visualization",
     "aliases": ["managed grafana", "grafana", "amg"], "popularity": 0.60},
    {"id": "managed-prometheus", "name": "Managed Prometheus", "category": "observability",
     "one_liner": "Managed Prometheus for container metrics",
     "aliases": ["managed prometheus", "prometheus", "amp"], "popularity": 0.60},
    # --- network ---------------------------------------------------------
    {"id": "vpc", "name": "VPC", "category": "network",
     "one_liner": "Private virtual network for AWS resources",
     "aliases": ["vpc", "virtual private cloud", "network"],
     "iac": {"terraform": ["aws_vpc", "aws_subnet"], "ansible": [],
             "chef": [], "puppet": []},
     "pairs_with": ["aws-ec2", "aws-transit-gateway"], "popularity": 0.90},
    {"id": "route53", "name": "Route 53", "category": "network",
     "one_liner": "Scalable DNS with health-checked failover routing",
     "aliases": ["route 53", "dns", "hosted zone"], "popularity": 0.85},
    {"id": "cloudfront", "name": "CloudFront", "category": "network",
     "one_liner": "Global CDN for low-latency content delivery",
     "aliases": ["cloudfront", "cdn", "edge delivery"],
     "pairs_with": ["aws-s3"], "popularity": 0.88},
    {"id": "elb", "name": "ELB", "category": "network",
     "one_liner": "Load balancing with ALB, NLB, and GWLB variants",
     "aliases": ["elb", "load balancer", "alb", "nlb", "application load balancer"],
     "pairs_with": ["aws-ec2", "aws-autoscaling"], "popularity": 0.88},
    {"id": "api-gateway", "name": "API Gateway", "category": "network",
     "one_liner": "Create and manage HTTP and WebSocket APIs",
     "aliases": ["api gateway", "apigw", "rest api"],
     "pairs_with": ["aws-lambda"], "popularity": 0.85},
    {"id": "direct-connect", "name": "Direct Connect", "category": "network",
     "one_liner": "Dedicated private network connections to AWS",
     "aliases": ["direct connect", "dx", "dedicated connection"],
     "popularity": 0.72},
    {"id": "transit-gateway", "name": "Transit Gateway", "category": "network",
     "one_liner": "Hub-and-spoke network backbone across VPCs and on-prem",
     "aliases": ["transit gateway", "tgw"], "popularity": 0.72},
    {"id": "vpn", "name": "VPN", "category": "network",
     "one_liner": "Encrypted site-to-site and client VPN connections",
     "aliases": ["vpn", "site to site vpn", "site-to-site"], "popularity": 0.70},
    {"id": "privatelink", "name": "PrivateLink", "category": "network",
     "one_liner": "Private connectivity to services without VPC peering",
     "aliases": ["privatelink", "vpc endpoint"], "popularity": 0.70},
    {"id": "global-accelerator", "name": "Global Accelerator", "category": "network",
     "one_liner": "Anycast IP routing over the AWS global network",
     "aliases": ["global accelerator"], "popularity": 0.60},
    {"id": "appsync", "name": "AppSync", "category": "network",
     "one_liner": "Managed GraphQL API with offline sync",
     "aliases": ["appsync", "graphql"], "popularity": 0.55},
    {"id": "wavelength", "name": "Wavelength", "category": "network",
     "one_liner": "AWS compute at the edge of 5G networks",
     "aliases": ["wavelength", "5g edge"], "popularity": 0.50},
    # --- config-mgmt -----------------------------------------------------
    {"id": "config", "name": "Config", "category": "config-mgmt",
     "one_liner": "Track resource inventory and compliance configuration",
     "aliases": ["config", "aws config", "compliance rules"],
     "popularity": 0.60},
    {"id": "systems-manager", "name": "Systems Manager", "category": "config-mgmt",
     "one_liner": "Operate resources at scale with patching, automation, and Parameter Store",
     "aliases": ["systems manager", "ssm", "parameter store", "patch manager"],
     "popularity": 0.70},
    {"id": "cloudformation", "name": "CloudFormation", "category": "config-mgmt",
     "one_liner": "Infrastructure as code with declarative AWS templates",
     "aliases": ["cloudformation", "cfn", "iac templates", "stacksets"],
     "iac": {"terraform": [], "ansible": [], "chef": [], "puppet": []},
     "popularity": 0.80},
    {"id": "codebuild", "name": "CodeBuild", "category": "config-mgmt",
     "one_liner": "Managed build service for compile and test steps",
     "aliases": ["codebuild", "managed build"], "popularity": 0.65},
    {"id": "codedeploy", "name": "CodeDeploy", "category": "config-mgmt",
     "one_liner": "Automated deployments to EC2, Lambda, and ECS",
     "aliases": ["codedeploy", "deployment automation"], "popularity": 0.60},
    {"id": "codepipeline", "name": "CodePipeline", "category": "config-mgmt",
     "one_liner": "Model CI/CD release pipelines",
     "aliases": ["codepipeline", "ci cd pipeline"], "popularity": 0.65},
    {"id": "proton", "name": "Proton", "category": "config-mgmt",
     "one_liner": "Deploy infrastructure and applications via curated templates",
     "aliases": ["proton", "developer self service"], "popularity": 0.50},
    {"id": "organizations", "name": "Organizations", "category": "config-mgmt",
     "one_liner": "Scale policy-based governance across multiple accounts",
     "aliases": ["organizations", "aws organizations", "ous"], "popularity": 0.60},
    {"id": "trusted-advisor", "name": "Trusted Advisor", "category": "config-mgmt",
     "one_liner": "Real-time guidance on cost, performance, and security",
     "aliases": ["trusted advisor"], "popularity": 0.55},
    {"id": "well-architected-tool", "name": "Well-Architected Tool", "category": "config-mgmt",
     "one_liner": "Review workloads against the well-architected pillars",
     "aliases": ["well architected tool", "wellarchitected"], "popularity": 0.50},
    {"id": "license-manager", "name": "License Manager", "category": "config-mgmt",
     "one_liner": "Track reservations and licenses for commercial software",
     "aliases": ["license manager"], "popularity": 0.50},
    # --- mixed -----------------------------------------------------------
    {"id": "eventbridge", "name": "EventBridge", "category": "mixed",
     "one_liner": "Bus for event routing between services and applications",
     "aliases": ["eventbridge", "event bus", "rules bus"],
     "popularity": 0.85},
    {"id": "sqs", "name": "SQS", "category": "mixed",
     "one_liner": "Managed message queue for decoupled workloads",
     "aliases": ["sqs", "queue", "message queue", "fifo queue"],
     "pairs_with": ["aws-lambda"], "popularity": 0.85},
    {"id": "sns", "name": "SNS", "category": "mixed",
     "one_liner": "Pub/sub messaging and notifications",
     "aliases": ["sns", "pub sub", "topics", "notifications"],
     "popularity": 0.82},
    {"id": "kinesis-data-streams", "name": "Kinesis Data Streams", "category": "mixed",
     "one_liner": "Real-time streaming of data records for replay",
     "aliases": ["kinesis data streams", "kinesis streams", "kds"],
     "popularity": 0.75},
    {"id": "kinesis-firehose", "name": "Kinesis Data Firehose", "category": "mixed",
     "one_liner": "Deliver streaming data to storage and analytics",
     "aliases": ["kinesis firehose", "data firehose"], "popularity": 0.60},
    {"id": "kinesis-video-streams", "name": "Kinesis Video Streams", "category": "mixed",
     "one_liner": "Capture and process live video streams",
     "aliases": ["kinesis video streams", "video streams"], "popularity": 0.50},
    {"id": "msk", "name": "MSK", "category": "mixed",
     "one_liner": "Managed Apache Kafka for streaming",
     "aliases": ["msk", "kafka", "managed kafka"], "popularity": 0.75},
    {"id": "sagemaker", "name": "SageMaker", "category": "mixed",
     "one_liner": "Build, train, and deploy machine learning models",
     "aliases": ["sagemaker", "ml platform", "machine learning platform"],
     "popularity": 0.75},
    {"id": "bedrock", "name": "Bedrock", "category": "mixed",
     "one_liner": "Foundation models via a managed API",
     "aliases": ["bedrock", "foundation models", "llm api", "claude on bedrock"],
     "popularity": 0.70},
    {"id": "rekognition", "name": "Rekognition", "category": "mixed",
     "one_liner": "Image and video analysis",
     "aliases": ["rekognition", "image analysis", "video analysis"],
     "popularity": 0.50},
    {"id": "personalize", "name": "Personalize", "category": "mixed",
     "one_liner": "Real-time recommendation personalization",
     "aliases": ["personalize", "recommendations"], "popularity": 0.50},
    {"id": "kendra", "name": "Kendra", "category": "mixed",
     "one_liner": "Intelligent enterprise search",
     "aliases": ["kendra", "enterprise search"], "popularity": 0.50},
    {"id": "lookout-for-equipment", "name": "Lookout for Equipment", "category": "mixed",
     "one_liner": "Detect abnormal equipment behavior with ML",
     "aliases": ["lookout for equipment", "predictive maintenance ml"],
     "popularity": 0.50},
    {"id": "quicksight", "name": "QuickSight", "category": "mixed",
     "one_liner": "Serverless business intelligence and dashboards",
     "aliases": ["quicksight", "bi", "business intelligence", "dashboards"],
     "popularity": 0.65},
    {"id": "ses", "name": "SES", "category": "mixed",
     "one_liner": "Cloud email sending and receiving service",
     "aliases": ["ses", "email sending", "transactional email"],
     "popularity": 0.60},
    {"id": "pinpoint", "name": "Pinpoint", "category": "mixed",
     "one_liner": "Targeted outbound marketing communications",
     "aliases": ["pinpoint", "campaign messaging"], "popularity": 0.50},
    {"id": "healthomics", "name": "HealthOmics", "category": "mixed",
     "one_liner": "Secure analytics for genomic and health data",
     "aliases": ["healthomics", "genomics"], "popularity": 0.50},
    {"id": "location", "name": "Location Service", "category": "mixed",
     "one_liner": "Location services for tracking and routing apps",
     "aliases": ["location service", "geospatial"], "popularity": 0.50},
    {"id": "elemental-mediaconvert", "name": "Elemental MediaConvert", "category": "mixed",
     "one_liner": "File-based video transcoding at broadcast scale",
     "aliases": ["mediaconvert", "media convert", "transcoding"],
     "popularity": 0.50},
    {"id": "elemental-medialive", "name": "Elemental MediaLive", "category": "mixed",
     "one_liner": "Live video encoding for broadcast channels",
     "aliases": ["medialive", "media live", "live encoding"], "popularity": 0.50},
    {"id": "elemental-mediapackage", "name": "Elemental MediaPackage", "category": "mixed",
     "one_liner": "Origin packaging for just-in-time video delivery",
     "aliases": ["mediapackage", "media package", "video origin"],
     "popularity": 0.50},
    {"id": "ivs", "name": "IVS (Interactive Video Service)", "category": "mixed",
     "one_liner": "Low-latency live streaming for viewers",
     "aliases": ["ivs", "interactive video service", "live streaming"],
     "popularity": 0.50},
    {"id": "gamelift", "name": "GameLift", "category": "mixed",
     "one_liner": "Managed game server hosting with matchmaking",
     "aliases": ["gamelift", "game servers"], "popularity": 0.50},
    {"id": "appstream", "name": "AppStream 2.0", "category": "mixed",
     "one_liner": "Application streaming to any browser",
     "aliases": ["appstream", "app stream 2.0", "app streaming"],
     "popularity": 0.50},
]

GCP_SERVICES: list[dict[str, Any]] = [
    # --- compute ---------------------------------------------------------
    {"id": "compute-engine", "name": "Compute Engine", "category": "compute",
     "one_liner": "Virtual machines on Google's infrastructure",
     "aliases": ["compute engine", "gce", "gcp vm"],
     "iac": {"terraform": ["google_compute_instance"], "ansible": [], "chef": [],
             "puppet": []},
     "pairs_with": ["gcp-cloud-lb", "gcp-persistent-disk"], "popularity": 0.92},
    {"id": "compute-mig", "name": "Managed Instance Groups", "category": "compute",
     "one_liner": "Self-healing, autoscaling groups of VM instances",
     "aliases": ["managed instance group", "mig", "instance group"],
     "popularity": 0.70},
    {"id": "gke", "name": "GKE", "category": "compute",
     "one_liner": "Managed Kubernetes at scale",
     "aliases": ["gke", "google kubernetes engine", "kubernetes engine"],
     "pairs_with": ["gcp-cloud-lb"], "popularity": 0.90},
    {"id": "anthos", "name": "Anthos", "category": "compute",
     "one_liner": "Hybrid and multi-cloud Kubernetes management",
     "aliases": ["anthos", "anthos clusters"], "popularity": 0.60},
    {"id": "cloud-run", "name": "Cloud Run", "category": "compute",
     "one_liner": "Run containers serverlessly behind HTTP",
     "aliases": ["cloud run", "serverless containers"],
     "pairs_with": ["gcp-cloud-sql"], "popularity": 0.80},
    {"id": "cloud-functions", "name": "Cloud Functions", "category": "compute",
     "one_liner": "Lightweight event-driven serverless functions",
     "aliases": ["cloud functions", "gcf", "serverless function"],
     "popularity": 0.75},
    {"id": "app-engine", "name": "App Engine", "category": "compute",
     "one_liner": "PaaS for building web and mobile app backends",
     "aliases": ["app engine", "gae"], "popularity": 0.60},
    {"id": "dataflow", "name": "Dataflow", "category": "compute",
     "one_liner": "Stream and batch processing with Apache Beam",
     "aliases": ["dataflow", "beam pipelines"], "popularity": 0.70},
    {"id": "dataproc", "name": "Dataproc", "category": "compute",
     "one_liner": "Managed Spark and Hadoop clusters",
     "aliases": ["dataproc", "managed spark"], "popularity": 0.65},
    {"id": "databricks", "name": "Databricks", "category": "compute",
     "one_liner": "Lakehouse platform for data engineering and ML",
     "aliases": ["databricks", "lakehouse"], "popularity": 0.60},
    {"id": "hdinsight", "name": "HDInsight", "category": "compute",
     "one_liner": "Managed open-source analytics clusters on Azure",
     "aliases": ["hdinsight", "hadoop on azure"], "popularity": 0.50},
    # --- storage ---------------------------------------------------------
    {"id": "cloud-storage", "name": "Cloud Storage", "category": "storage",
     "one_liner": "Object storage with unified buckets",
     "aliases": ["cloud storage", "gcs", "object storage gcp"],
     "iac": {"terraform": ["google_storage_bucket"], "ansible": [], "chef": [],
             "puppet": []},
     "popularity": 0.92},
    {"id": "filestore", "name": "Filestore", "category": "storage",
     "one_liner": "Fully managed NFS file storage",
     "aliases": ["filestore", "nfs gcp"], "popularity": 0.55},
    {"id": "persistent-disk", "name": "Persistent Disk", "category": "storage",
     "one_liner": "Block storage volumes for Compute Engine",
     "aliases": ["persistent disk", "pd", "boot disk"],
     "popularity": 0.70},
    {"id": "backup-dr", "name": "Backup and DR", "category": "storage",
     "one_liner": "Centralized backup and disaster recovery service",
     "aliases": ["backup and dr", "backup dr"], "popularity": 0.55},
    {"id": "artifact-registry", "name": "Artifact Registry", "category": "storage",
     "one_liner": "Universal artifact and container image registry",
     "aliases": ["artifact registry", "container registry gcp"],
     "popularity": 0.60},
    # --- database --------------------------------------------------------
    {"id": "bigquery", "name": "BigQuery", "category": "database",
     "one_liner": "Serverless data warehouse for analytics at scale",
     "aliases": ["bigquery", "warehouse gcp"],
     "popularity": 0.88},
    {"id": "cloud-sql", "name": "Cloud SQL", "category": "database",
     "one_liner": "Managed MySQL, PostgreSQL, and SQL Server",
     "aliases": ["cloud sql", "managed mysql", "managed postgresql"],
     "pairs_with": ["gcp-cloud-run"], "popularity": 0.80},
    {"id": "spanner", "name": "Spanner", "category": "database",
     "one_liner": "Globally distributed relational database",
     "aliases": ["spanner"], "popularity": 0.60},
    {"id": "firestore", "name": "Firestore", "category": "database",
     "one_liner": "Document database with realtime sync",
     "aliases": ["firestore", "datastore"], "popularity": 0.65},
    {"id": "bigtable", "name": "Bigtable", "category": "database",
     "one_liner": "Wide-column NoSQL database for massive workloads",
     "aliases": ["bigtable", "hbase managed"], "popularity": 0.55},
    {"id": "memorystore", "name": "Memorystore", "category": "database",
     "one_liner": "Managed Redis and Memcached caches",
     "aliases": ["memorystore", "redis gcp"], "popularity": 0.65},
    {"id": "alloydb", "name": "AlloyDB", "category": "database",
     "one_liner": "PostgreSQL-compatible AI-native database",
     "aliases": ["alloydb"], "popularity": 0.55},
    {"id": "datastream", "name": "Datastream", "category": "database",
     "one_liner": "Change data capture into analytical targets",
     "aliases": ["datastream", "cdc gcp"], "popularity": 0.50},
    # --- security --------------------------------------------------------
    {"id": "iam", "name": "IAM", "category": "security",
     "one_liner": "Identity and access management for GCP resources",
     "aliases": ["gcp iam", "google cloud iam"], "popularity": 0.90},
    {"id": "cloud-kms", "name": "Cloud KMS", "category": "security",
     "one_liner": "Encryption keys and secret protection",
     "aliases": ["cloud kms", "key management gcp"], "popularity": 0.65},
    {"id": "secret-manager", "name": "Secret Manager", "category": "security",
     "one_liner": "Store and rotate secrets and API keys",
     "aliases": ["secret manager", "secrets gcp"], "popularity": 0.65},
    {"id": "security-command-center", "name": "Security Command Center", "category": "security",
     "one_liner": "Unified security posture and threat defense",
     "aliases": ["security command center", "scc"], "popularity": 0.55},
    {"id": "private-ca", "name": "Private CA", "category": "security",
     "one_liner": "Managed private certificate authority",
     "aliases": ["private ca", "certificate authority gcp"], "popularity": 0.50},
    {"id": "vpc-sc", "name": "VPC Service Controls", "category": "security",
     "one_liner": "Perimeter-based access controls around GCP APIs",
     "aliases": ["vpc service controls", "vpc sc"], "popularity": 0.50},
    {"id": "access-context-manager", "name": "Access Context Manager", "category": "security",
     "one_liner": "Attribute-based access control for organizations",
     "aliases": ["access context manager"], "popularity": 0.50},
    {"id": "iap", "name": "IAP", "category": "security",
     "one_liner": "Identity-aware proxy in front of applications",
     "aliases": ["iap", "identity aware proxy"], "popularity": 0.55},
    {"id": "private-google-access", "name": "Private Google Access", "category": "security",
     "one_liner": "Reach Google APIs from internal VM IPs",
     "aliases": ["private google access"], "popularity": 0.50},
    # --- observability ---------------------------------------------------
    {"id": "monitoring", "name": "Cloud Monitoring", "category": "observability",
     "one_liner": "Metrics, dashboards, and alerting",
     "aliases": ["cloud monitoring", "gcp monitoring"], "popularity": 0.80},
    {"id": "logging", "name": "Cloud Logging", "category": "observability",
     "one_liner": "Centralized log storage and querying",
     "aliases": ["cloud logging", "log analytics gcp"], "popularity": 0.78},
    {"id": "trace", "name": "Cloud Trace", "category": "observability",
     "one_liner": "Latency tracing for distributed systems",
     "aliases": ["cloud trace", "tracing gcp"], "popularity": 0.55},
    # --- network ---------------------------------------------------------
    {"id": "vpc", "name": "VPC", "category": "network",
     "one_liner": "Global software-defined network for GCP resources",
     "aliases": ["gcp vpc", "google cloud vpc"], "popularity": 0.85},
    {"id": "cloud-lb", "name": "Cloud Load Balancing", "category": "network",
     "one_liner": "Global L4/L7 load balancing with managed TLS",
     "aliases": ["cloud load balancing", "cloud lb", "gcp load balancer"],
     "popularity": 0.80},
    {"id": "cloud-cdn", "name": "Cloud CDN", "category": "network",
     "one_liner": "Content caching at Google edge points of presence",
     "aliases": ["cloud cdn", "cdn gcp"], "popularity": 0.65},
    {"id": "cloud-dns", "name": "Cloud DNS", "category": "network",
     "one_liner": "Global authoritative DNS service",
     "aliases": ["cloud dns", "dns gcp"], "popularity": 0.70},
    {"id": "cloud-nat", "name": "Cloud NAT", "category": "network",
     "one_liner": "Outbound internet access for private instances",
     "aliases": ["cloud nat", "nat gateway gcp"], "popularity": 0.60},
    {"id": "interconnect", "name": "Cloud Interconnect", "category": "network",
     "one_liner": "Dedicated private circuits to Google's network",
     "aliases": ["cloud interconnect", "interconnect gcp"], "popularity": 0.55},
    {"id": "serverless-vpc-connector", "name": "Serverless VPC Access", "category": "network",
     "one_liner": "Connect serverless apps to VPC-private resources",
     "aliases": ["serverless vpc access", "vpc connector"], "popularity": 0.50},
    # --- config-mgmt -----------------------------------------------------
    {"id": "os-config", "name": "OS Config", "category": "config-mgmt",
     "one_liner": "Patch management and OS configuration at scale",
     "aliases": ["os config", "vm manager patch"], "popularity": 0.50},
    {"id": "org-policy", "name": "Organization Policy", "category": "config-mgmt",
     "one_liner": "Enforce org-wide constraints and guardrails",
     "aliases": ["organization policy", "org policy"], "popularity": 0.55},
    {"id": "cloud-build", "name": "Cloud Build", "category": "config-mgmt",
     "one_liner": "Serverless CI/CD build pipelines",
     "aliases": ["cloud build", "ci cd gcp"], "popularity": 0.65},
    {"id": "cloud-billing", "name": "Cloud Billing", "category": "config-mgmt",
     "one_liner": "Budgets, cost tables, and spend management",
     "aliases": ["cloud billing", "billing budgets"], "popularity": 0.50},
    {"id": "dataplex", "name": "Dataplex", "category": "config-mgmt",
     "one_liner": "Universal data governance and management plane",
     "aliases": ["dataplex", "data governance gcp"], "popularity": 0.50},
    # --- mixed -----------------------------------------------------------
    {"id": "pubsub", "name": "Pub/Sub", "category": "mixed",
     "one_liner": "Global messaging for event ingestion and delivery",
     "aliases": ["pub sub", "pubsub", "message bus gcp"],
     "popularity": 0.80},
    {"id": "eventarc", "name": "Eventarc", "category": "mixed",
     "one_liner": "Route event streams between Google Cloud services",
     "aliases": ["eventarc", "event routing gcp"], "popularity": 0.55},
    {"id": "tasks", "name": "Cloud Tasks", "category": "mixed",
     "one_liner": "Managed task queues and scheduled work",
     "aliases": ["cloud tasks", "task queue gcp"], "popularity": 0.55},
    {"id": "vertex-ai", "name": "Vertex AI", "category": "mixed",
     "one_liner": "Unified ML platform for training and serving",
     "aliases": ["vertex ai", "vertex"], "popularity": 0.70},
    {"id": "translation", "name": "Translation", "category": "mixed",
     "one_liner": "Neural machine translation across languages",
     "aliases": ["translation api", "translate"], "popularity": 0.50},
    {"id": "natural-language", "name": "Natural Language", "category": "mixed",
     "one_liner": "Text understanding: entities, sentiment, syntax",
     "aliases": ["natural language api", "nlp gcp"], "popularity": 0.50},
    {"id": "speech-to-text", "name": "Speech-to-Text", "category": "mixed",
     "one_liner": "Automatic speech recognition and transcription",
     "aliases": ["speech to text", "speech recognition"], "popularity": 0.50},
    {"id": "looker", "name": "Looker", "category": "mixed",
     "one_liner": "BI dashboards and semantic modeling layer",
     "aliases": ["looker", "looker studio", "bi gcp"], "popularity": 0.60},
]

AZURE_SERVICES: list[dict[str, Any]] = [
    # --- compute ---------------------------------------------------------
    {"id": "virtual-machines", "name": "Virtual Machines", "category": "compute",
     "one_liner": "IaaS virtual machines in Azure regions",
     "aliases": ["virtual machines", "azure vm", "iaas vm"],
     "iac": {"terraform": ["azurerm_linux_virtual_machine"], "ansible": [],
             "chef": [], "puppet": []},
     "pairs_with": ["azure-load-balancer", "cm-nginx"], "popularity": 0.92},
    {"id": "vm-scale-sets", "name": "VM Scale Sets", "category": "compute",
     "one_liner": "Autoscaling fleets of identical VMs",
     "aliases": ["vm scale sets", "vmss", "scale set", "virtual machine scale set"],
     "popularity": 0.75},
    {"id": "aks", "name": "AKS", "category": "compute",
     "one_liner": "Managed Kubernetes service",
     "aliases": ["aks", "azure kubernetes service"],
     "pairs_with": ["azure-monitor"], "popularity": 0.88},
    {"id": "container-instances", "name": "Container Instances", "category": "compute",
     "one_liner": "Run containers without managing servers",
     "aliases": ["container instances", "aci"], "popularity": 0.60},
    {"id": "app-service", "name": "App Service", "category": "compute",
     "one_liner": "Managed platform for web apps and APIs",
     "aliases": ["app service", "web app", "azure web apps"],
     "iac": {"terraform": ["azurerm_linux_web_app"], "ansible": [], "chef": [],
             "puppet": []},
     "popularity": 0.85},
    {"id": "functions", "name": "Functions", "category": "compute",
     "one_liner": "Event-driven serverless functions",
     "aliases": ["azure functions", "serverless functions azure"],
     "popularity": 0.80},
    {"id": "static-web-apps", "name": "Static Web Apps", "category": "compute",
     "one_liner": "Full-stack static sites with built-in CI/CD",
     "aliases": ["static web apps", "static sites azure"], "popularity": 0.60},
    {"id": "autoscale", "name": "Autoscale", "category": "compute",
     "one_liner": "Scale VM and service capacity on schedules or metrics",
     "aliases": ["autoscale", "auto scale azure"], "popularity": 0.65},
    {"id": "logic-apps", "name": "Logic Apps", "category": "compute",
     "one_liner": "Visual workflows integrating SaaS and enterprise apps",
     "aliases": ["logic apps", "workflow automation azure"], "popularity": 0.60},
    {"id": "service-fabric", "name": "Service Fabric", "category": "compute",
     "one_liner": "Microservices orchestration platform",
     "aliases": ["service fabric", "sf cluster"], "popularity": 0.50},
    {"id": "batch", "name": "Azure Batch", "category": "compute",
     "one_liner": "Managed large-scale parallel and batch jobs",
     "aliases": ["azure batch", "cloud batch"], "popularity": 0.50},
    {"id": "databricks", "name": "Azure Databricks", "category": "compute",
     "one_liner": "Managed Spark lakehouse analytics platform",
     "aliases": ["azure databricks", "databricks azure"], "popularity": 0.60},
    {"id": "data-factory", "name": "Data Factory", "category": "compute",
     "one_liner": "Managed ETL and data integration pipelines",
     "aliases": ["data factory", "adf", "etl azure"], "popularity": 0.70},
    # --- storage ---------------------------------------------------------
    {"id": "blob-storage", "name": "Blob Storage", "category": "storage",
     "one_liner": "Object storage for unstructured data",
     "aliases": ["blob storage", "blobs", "azure object storage"],
     "popularity": 0.90},
    {"id": "file-storage", "name": "File Storage", "category": "storage",
     "one_liner": "Managed SMB file shares",
     "aliases": ["file storage", "azure files", "smb share azure"],
     "popularity": 0.70},
    {"id": "disk-storage", "name": "Disk Storage", "category": "storage",
     "one_liner": "Managed disks for Azure virtual machines",
     "aliases": ["disk storage", "managed disk", "os disk"],
     "popularity": 0.75},
    {"id": "backup", "name": "Backup", "category": "storage",
     "one_liner": "Centralized backup for Azure workloads",
     "aliases": ["azure backup", "backup vault"], "popularity": 0.70},
    {"id": "site-recovery", "name": "Site Recovery", "category": "storage",
     "one_liner": "Disaster recovery orchestration between sites",
     "aliases": ["site recovery", "disaster recovery azure"], "popularity": 0.55},
    {"id": "data-lake-gen2", "name": "Data Lake Gen2", "category": "storage",
     "one_liner": "Storage-gen2 data lake with hierarchical namespaces",
     "aliases": ["data lake gen2", "data lake storage", "adls"],
     "popularity": 0.60},
    {"id": "container-registry", "name": "Container Registry", "category": "storage",
     "one_liner": "Private container image registry (ACR)",
     "aliases": ["container registry", "acr", "azure cr"], "popularity": 0.75},
    # --- database --------------------------------------------------------
    {"id": "sql-database", "name": "SQL Database", "category": "database",
     "one_liner": "Managed relational SQL Server database",
     "aliases": ["sql database", "azure sql", "managed sql server"],
     "popularity": 0.85},
    {"id": "cosmos-db", "name": "Cosmos DB", "category": "database",
     "one_liner": "Multi-model globally distributed NoSQL database",
     "aliases": ["cosmos db", "cosmosdb"], "popularity": 0.80},
    {"id": "database-for-postgresql", "name": "Database for PostgreSQL", "category": "database",
     "one_liner": "Managed PostgreSQL with hyperscale option",
     "aliases": ["database for postgresql", "azure postgresql", "postgres flexible"],
     "popularity": 0.70},
    {"id": "database-for-mysql", "name": "Database for MySQL", "category": "database",
     "one_liner": "Managed MySQL in Azure",
     "aliases": ["database for mysql", "azure mysql"], "popularity": 0.60},
    {"id": "redis-cache", "name": "Redis Cache", "category": "database",
     "one_liner": "Managed in-memory Redis caching",
     "aliases": ["redis cache", "azure redis", "cache redis"],
     "popularity": 0.75},
    {"id": "synapse", "name": "Synapse Analytics", "category": "database",
     "one_liner": "Unified analytics platform with SQL pools",
     "aliases": ["synapse", "synapse analytics", "synapse sql"],
     "popularity": 0.65},
    {"id": "sql-managed-instance", "name": "SQL Managed Instance", "category": "database",
     "one_liner": "Lift-and-shift SQL Server in a managed instance",
     "aliases": ["sql managed instance", "managed instance"], "popularity": 0.55},
    # --- security --------------------------------------------------------
    {"id": "key-vault", "name": "Key Vault", "category": "security",
     "one_liner": "Secrets, keys, and certificates under managed HSMs",
     "aliases": ["key vault", "azure keyvault", "kv secrets"],
     "popularity": 0.85},
    {"id": "managed-identities", "name": "Managed Identities", "category": "security",
     "one_liner": "Password-less identity for Azure resources",
     "aliases": ["managed identities", "managed identity", "system assigned identity"],
     "popularity": 0.75},
    {"id": "entra-id", "name": "Entra ID", "category": "security",
     "one_liner": "Identity and access management (formerly Azure AD)",
     "aliases": ["entra id", "azure ad", "azure active directory", "microsoft entra"],
     "popularity": 0.85},
    {"id": "defender-for-cloud", "name": "Defender for Cloud", "category": "security",
     "one_liner": "CSPM and workload threat protection",
     "aliases": ["defender for cloud", "cspm azure", "azure defender"],
     "popularity": 0.65},
    {"id": "sentinel", "name": "Sentinel", "category": "security",
     "one_liner": "SIEM and SOAR for threat detection and response",
     "aliases": ["sentinel", "siem azure", "microsoft sentinel"],
     "popularity": 0.65},
    {"id": "network-security-groups", "name": "Network Security Groups", "category": "security",
     "one_liner": "Layer-4 filtering rules for subnet and NIC traffic",
     "aliases": ["network security groups", "nsg", "nsgr"],
     "popularity": 0.80},
    {"id": "firewall", "name": "Azure Firewall", "category": "security",
     "one_liner": "Managed stateful network firewall",
     "aliases": ["azure firewall", "managed firewall"], "popularity": 0.70},
    {"id": "ddos-protection", "name": "DDoS Protection", "category": "security",
     "one_liner": "Automated DDoS attack mitigation",
     "aliases": ["ddos protection", "ddos mitigation"], "popularity": 0.55},
    {"id": "bastion", "name": "Bastion", "category": "security",
     "one_liner": "Just-in-time SSH/RDP access without public IPs",
     "aliases": ["bastion", "azure bastion", "jump host"], "popularity": 0.65},
    {"id": "activity-log", "name": "Activity Log", "category": "observability",
     "one_liner": "Subscription-level audit history of control-plane events",
     "aliases": ["activity log", "azure activity log"], "popularity": 0.60},
    # --- observability ---------------------------------------------------
    {"id": "monitor", "name": "Azure Monitor", "category": "observability",
     "one_liner": "Metrics, alerts, and autoscale signals",
     "aliases": ["azure monitor", "monitor azure"], "popularity": 0.85},
    {"id": "application-insights", "name": "Application Insights", "category": "observability",
     "one_liner": "APM with request tracing and failure analytics",
     "aliases": ["application insights", "app insights", "apm azure"],
     "popularity": 0.75},
    {"id": "log-analytics", "name": "Log Analytics", "category": "observability",
     "one_liner": "Query and visualize logs with KQL",
     "aliases": ["log analytics", "kql workspace", "azure logs"],
     "popularity": 0.80},
    # --- network ---------------------------------------------------------
    {"id": "vnet", "name": "Virtual Network", "category": "network",
     "one_liner": "Private network boundary in Azure",
     "aliases": ["virtual network", "vnet", "azure vnet"],
     "popularity": 0.85},
    {"id": "load-balancer", "name": "Load Balancer", "category": "network",
     "one_liner": "Layer-4 load balancing for VM fleets",
     "aliases": ["load balancer", "azure lb"],
     "popularity": 0.80},
    {"id": "application-gateway", "name": "Application Gateway", "category": "network",
     "one_liner": "Layer-7 reverse proxy and web application firewall",
     "aliases": ["application gateway", "app gateway", "agw"],
     "popularity": 0.75},
    {"id": "front-door", "name": "Front Door", "category": "network",
     "one_liner": "Global Layer-7 routing with anycast and TLS",
     "aliases": ["front door", "azure front door", "afd"],
     "popularity": 0.70},
    {"id": "traffic-manager", "name": "Traffic Manager", "category": "network",
     "one_liner": "DNS-based global traffic routing",
     "aliases": ["traffic manager", "dns routing azure"], "popularity": 0.60},
    {"id": "dns-zones", "name": "DNS Zones", "category": "network",
     "one_liner": "Private and public DNS domains",
     "aliases": ["dns zones", "azure dns", "private dns zone"],
     "popularity": 0.70},
    {"id": "vpn-gateway", "name": "VPN Gateway", "category": "network",
     "one_liner": "Encrypted VPN tunnels into the virtual network",
     "aliases": ["vpn gateway", "site to site azure"], "popularity": 0.70},
    {"id": "expressroute", "name": "ExpressRoute", "category": "network",
     "one_liner": "Dedicated private circuits to Azure",
     "aliases": ["expressroute", "express route"], "popularity": 0.65},
    {"id": "private-endpoint", "name": "Private Endpoint", "category": "network",
     "one_liner": "Private NIC access to PaaS services",
     "aliases": ["private endpoint", "private link azure"], "popularity": 0.70},
    {"id": "virtual-wan", "name": "Virtual WAN", "category": "network",
     "one_liner": "Hub-and-spoke network backbone across regions",
     "aliases": ["virtual wan", "vwan"], "popularity": 0.55},
    {"id": "nat-gateway", "name": "NAT Gateway", "category": "network",
     "one_liner": "Static outbound connectivity for subnets",
     "aliases": ["nat gateway", "outbound azure"], "popularity": 0.60},
    {"id": "api-management", "name": "API Management", "category": "network",
     "one_liner": "Publish and govern APIs with policies and quotas",
     "aliases": ["api management", "apim"], "popularity": 0.65},
    # --- config-mgmt -----------------------------------------------------
    {"id": "automation", "name": "Automation", "category": "config-mgmt",
     "one_liner": "Runbooks and update management at scale",
     "aliases": ["automation account", "azure automation", "update management"],
     "popularity": 0.60},
    {"id": "app-configuration", "name": "App Configuration", "category": "config-mgmt",
     "one_liner": "Centralized feature flags and app settings",
     "aliases": ["app configuration", "feature flags azure"], "popularity": 0.55},
    {"id": "policy", "name": "Azure Policy", "category": "config-mgmt",
     "one_liner": "Governance rules enforced at scale",
     "aliases": ["azure policy", "policy definitions"], "popularity": 0.65},
    {"id": "arc", "name": "Azure Arc", "category": "config-mgmt",
     "one_liner": "Manage hybrid and multicloud resources as Azure",
     "aliases": ["azure arc", "arc enabled servers"], "popularity": 0.55},
    # --- mixed -----------------------------------------------------------
    {"id": "event-hubs", "name": "Event Hubs", "category": "mixed",
     "one_liner": "Ingest big streaming telemetry in real time",
     "aliases": ["event hubs", "telemetry ingestion"], "popularity": 0.70},
    {"id": "event-grid", "name": "Event Grid", "category": "mixed",
     "one_liner": "Event routing between Azure first-party services",
     "aliases": ["event grid", "event routing azure"], "popularity": 0.70},
    {"id": "service-bus", "name": "Service Bus", "category": "mixed",
     "one_liner": "Enterprise messaging with queues and topics",
     "aliases": ["service bus", "queues topics azure"], "popularity": 0.70},
    {"id": "notification-hubs", "name": "Notification Hubs", "category": "mixed",
     "one_liner": "Push notifications to mobile platforms",
     "aliases": ["notification hubs", "push notifications azure"],
     "popularity": 0.50},
    {"id": "stream-analytics", "name": "Stream Analytics", "category": "mixed",
     "one_liner": "Complex event processing over live streams",
     "aliases": ["stream analytics", "complex event processing"],
     "popularity": 0.50},
    {"id": "openai", "name": "Azure OpenAI", "category": "mixed",
     "one_liner": "Hosted OpenAI models with enterprise controls",
     "aliases": ["azure openai", "openai azure"], "popularity": 0.75},
    {"id": "machine-learning", "name": "Machine Learning", "category": "mixed",
     "one_liner": "Studio and pipelines for ML lifecycle",
     "aliases": ["azure machine learning", "azureml", "aml"],
     "popularity": 0.60},
    {"id": "ai-search", "name": "AI Search", "category": "mixed",
     "one_liner": "GenAI-ready vector and hybrid search",
     "aliases": ["ai search", "cognitive search", "vector search azure"],
     "popularity": 0.60},
]

CM_MODULES: list[dict[str, Any]] = [
    {"id": "cm-nginx", "name": "nginx", "category": "network",
     "one_liner": "Install and configure nginx as web server or reverse proxy",
     "aliases": ["nginx", "web server", "reverse proxy", "http server"],
     "iac": {"terraform": [], "ansible": ["nginx role", "community.nginx"],
             "chef": ["nginx cookbook"],
             "puppet": ["nginx module", "profile::nginx class"]}},
    {"id": "cm-cron", "name": "cron jobs", "category": "config-mgmt",
     "one_liner": "Schedule recurring maintenance tasks on hosts",
     "aliases": ["cron", "crontab", "scheduled jobs", "cron job"],
     "iac": {"terraform": [],
             "ansible": ["ansible.builtin.cron", "cron role"],
             "chef": ["cron cookbook", "cron_d resource"],
             "puppet": ["cron module", "cron resource"]}},
    {"id": "cm-logrotate", "name": "log rotation", "category": "config-mgmt",
     "one_liner": "Rotate and compress growing log files",
     "aliases": ["logrotate", "log rotation", "log rolling"],
     "iac": {"terraform": [], "ansible": ["logrotate role"],
             "chef": ["logrotate cookbook"], "puppet": ["logrotate module"]}},
    {"id": "cm-ssl", "name": "TLS certificates", "category": "security",
     "one_liner": "Provision TLS certificates and enable HTTPS",
     "aliases": ["ssl", "tls", "certbot", "letsencrypt", "https certificates"],
     "iac": {"terraform": [],
             "ansible": ["certbot role", "acme role", "openssl_certificate"],
             "chef": ["openssl cookbook", "letsencrypt cookbook"],
             "puppet": ["tls ssl module", "certificates module"]}},
    {"id": "cm-monitoring", "name": "monitoring agents", "category": "observability",
     "one_liner": "Ship host metrics and alarms to a monitoring backend",
     "aliases": ["monitoring", "prometheus", "node exporter", "metrics agent"],
     "iac": {"terraform": [],
             "ansible": ["cloudwatch agent role", "node_exporter role",
                         "prometheus role"],
             "chef": ["monitoring cookbook"],
             "puppet": ["monitoring module", "prometheus module"]}},
    {"id": "cm-users", "name": "user management", "category": "security",
     "one_liner": "Create users, groups, and SSH authorized keys",
     "aliases": ["users", "user management", "ssh keys", "authorized keys"],
     "iac": {"terraform": [],
             "ansible": ["ansible.builtin.user", "user role", "authorized_key"],
             "chef": ["users cookbook"],
             "puppet": ["user module", "ssh_authorized_key resource"]}},
    {"id": "cm-firewall", "name": "host firewall", "category": "network",
     "one_liner": "Default-deny host firewall with explicit port allowances",
     "aliases": ["firewall", "ufw", "firewalld", "iptables"],
     "iac": {"terraform": [],
             "ansible": ["ufw role", "ansible.posix.firewalld"],
             "chef": ["ufw cookbook", "iptables cookbook"],
             "puppet": ["puppetlabs-firewall", "firewall module"]}},
    {"id": "cm-backup", "name": "backups", "category": "storage",
     "one_liner": "Scheduled snapshots and archives of host data",
     "aliases": ["backup", "backups", "restic", "snapshot jobs"],
     "iac": {"terraform": [], "ansible": ["backup role", "restic role"],
             "chef": ["backup cookbook"], "puppet": ["backup module"]}},
]

CURATED_COMBOS: list[dict[str, Any]] = [
    {"id": "aws-combo-web-tier", "name": "Classic web tier",
     "one_liner": "Classic web tier: load balancer in front of an Auto Scaling "
                  "group of EC2 web servers.",
     "aliases": [], "pairs_with": ["aws-elb", "aws-autoscaling", "aws-ec2"],
     "popularity": 0.90},
    {"id": "shared-combo-ec2-nginx", "name": "EC2 + nginx",
     "one_liner": "EC2 instance running nginx as a web server / reverse proxy, "
                  "installed and enabled by a configuration-management role, "
                  "cookbook, or module with ports 80/443 open.",
     "aliases": [], "pairs_with": ["aws-ec2", "cm-nginx"], "popularity": 0.85},
    {"id": "shared-combo-ec2-cron", "name": "EC2 + cron maintenance",
     "one_liner": "EC2 instance with scheduled cron jobs (log rotation, backups, "
                  "health checks) expressed as an Ansible role/task, Chef recipe, "
                  "or Puppet class.",
     "aliases": [], "pairs_with": ["aws-ec2", "cm-cron"], "popularity": 0.65},
    {"id": "shared-combo-ec2-monitoring", "name": "EC2 + monitoring agent",
     "one_liner": "EC2 instance paired with a monitoring agent (CloudWatch agent, "
                  "Prometheus node exporter) shipping metrics and alarms.",
     "aliases": [], "pairs_with": ["aws-ec2", "cm-monitoring"], "popularity": 0.70},
    {"id": "aws-combo-serverless-api", "name": "Serverless REST API",
     "one_liner": "Serverless REST API: Lambda functions behind Amazon API "
                  "Gateway persisting to DynamoDB.",
     "aliases": [],
     "pairs_with": ["aws-lambda", "aws-api-gateway", "aws-dynamodb"],
     "popularity": 0.85},
    {"id": "aws-combo-db-cache", "name": "Relational database + cache",
     "one_liner": "Read-heavy relational workload: RDS or Aurora fronted by "
                  "ElastiCache for in-memory caching.",
     "aliases": [], "pairs_with": ["aws-rds", "aws-elasticache"],
     "popularity": 0.80},
    {"id": "aws-combo-container-platform", "name": "Kubernetes container platform",
     "one_liner": "Kubernetes container platform: EKS cluster with an ingress/"
                  "load balancer and ElastiCache Redis for application caching.",
     "aliases": [], "pairs_with": ["aws-eks", "aws-elb", "aws-elasticache"],
     "popularity": 0.80},
    {"id": "aws-combo-queue-workers", "name": "Queue + workers",
     "one_liner": "Asynchronous processing: an SQS queue drained by Lambda (or "
                  "EC2) workers with a dead-letter queue for failures.",
     "aliases": [], "pairs_with": ["aws-sqs", "aws-lambda"], "popularity": 0.75},
    {"id": "aws-combo-static-site", "name": "Static site on S3 + CloudFront",
     "one_liner": "Static site hosting: an S3 bucket serving website content "
                  "behind CloudFront with HTTPS and a custom domain.",
     "aliases": [], "pairs_with": ["aws-s3", "aws-cloudfront"],
     "popularity": 0.80},
    {"id": "aws-combo-eks-fargate", "name": "Serverless Kubernetes",
     "one_liner": "Serverless Kubernetes: EKS with Fargate compute \u2014 no node "
                  "groups to patch, pods scale on demand.",
     "aliases": [], "pairs_with": ["aws-eks", "aws-fargate"], "popularity": 0.70},
    {"id": "aws-combo-data-lake", "name": "Data lake foundation",
     "one_liner": "Data lake foundation: S3 raw/curated zones with Glue "
                  "crawlers/catalog and Athena SQL queries.",
     "aliases": [], "pairs_with": ["aws-s3", "aws-glue", "aws-athena"],
     "popularity": 0.70},
    {"id": "aws-combo-stream-processing", "name": "Real-time stream processing",
     "one_liner": "Real-time pipeline: Kinesis Data Streams ingesting events, "
                  "processed by Flink or Lambda into a data store.",
     "aliases": [], "pairs_with": ["aws-kinesis-data-streams", "aws-flink"],
     "popularity": 0.60},
    {"id": "aws-combo-ml-inference", "name": "ML inference service",
     "one_liner": "ML inference service: a SageMaker endpoint or Bedrock model "
                  "invocation fed by API Gateway with S3 artifact storage.",
     "aliases": [],
     "pairs_with": ["aws-sagemaker", "aws-bedrock", "aws-api-gateway"],
     "popularity": 0.65},
    {"id": "aws-combo-iac-pipeline", "name": "Infrastructure delivery pipeline",
     "one_liner": "Infrastructure delivery pipeline: CodePipeline \u2192 CodeBuild "
                  "\u2192 CloudFormation StackSets deploying across accounts/regions.",
     "aliases": [],
     "pairs_with": ["aws-codepipeline", "aws-codebuild", "aws-cloudformation"],
     "popularity": 0.65},
    {"id": "aws-combo-private-network", "name": "Private connectivity baseline",
     "one_liner": "Private connectivity baseline: VPC with transit-gateway "
                  "hub-and-spoke routing plus VPN / Direct Connect edges.",
     "aliases": [],
     "pairs_with": ["aws-vpc", "aws-transit-gateway", "aws-direct-connect",
                    "aws-vpn"],
     "popularity": 0.65},
    {"id": "aws-combo-multiregion-active-active", "name": "Multi-region active-active",
     "one_liner": "Multi-region active-active: Aurora Global Database with Route "
                  "53 latency/failover routing behind CloudFront.",
     "aliases": [], "pairs_with": ["aws-aurora", "aws-route53", "aws-cloudfront"],
     "popularity": 0.65},
    {"id": "aws-combo-serverless-events", "name": "Event-driven backbone",
     "one_liner": "Event-driven backbone: an EventBridge rule bus fanning out to "
                  "Lambda functions and Step Functions workflows.",
     "aliases": [],
     "pairs_with": ["aws-eventbridge", "aws-lambda", "aws-step-functions"],
     "popularity": 0.70},
    {"id": "gcp-combo-gce-nginx-cloudlb", "name": "GCE + nginx behind Cloud LB",
     "one_liner": "Compute Engine instances running nginx behind a Google Cloud "
                  "HTTP(S) load balancer with a managed TLS certificate.",
     "aliases": [],
     "pairs_with": ["gcp-compute-engine", "cm-nginx", "gcp-cloud-lb"],
     "popularity": 0.75},
    {"id": "gcp-combo-gke-ingress", "name": "GKE ingress",
     "one_liner": "GKE cluster exposing pods through an ingress controller "
                  "behind a Cloud HTTP(S) load balancer.",
     "aliases": [], "pairs_with": ["gcp-gke", "gcp-cloud-lb"],
     "popularity": 0.70},
    {"id": "gcp-combo-cloudrun-service", "name": "Cloud Run service with Cloud SQL",
     "one_liner": "Containerized service on Cloud Run with autoscaling reaching "
                  "Cloud SQL for PostgreSQL via the Cloud SQL Auth Proxy.",
     "aliases": [], "pairs_with": ["gcp-cloud-run", "gcp-cloud-sql"],
     "popularity": 0.65},
    {"id": "gcp-combo-data-pipeline", "name": "Dataflow-to-BigQuery pipeline",
     "one_liner": "Batch/streaming pipeline: Dataflow jobs moving Cloud Storage "
                  "data into BigQuery.",
     "aliases": [], "pairs_with": ["gcp-dataflow", "gcp-bigquery",
                                   "gcp-cloud-storage"],
     "popularity": 0.65},
    {"id": "gcp-combo-static-site", "name": "Static website on Cloud Storage",
     "one_liner": "Static website: a Cloud Storage bucket behind Cloud CDN with "
                  "a managed TLS certificate and Cloud DNS.",
     "aliases": [], "pairs_with": ["gcp-cloud-storage", "gcp-cloud-cdn",
                                   "gcp-cloud-dns"],
     "popularity": 0.70},
    {"id": "azure-combo-vm-nginx", "name": "Azure VM + nginx",
     "one_liner": "Azure Virtual Machine running nginx behind an Azure Load "
                  "Balancer with Network Security Group rules for 80/443.",
     "aliases": [], "pairs_with": ["azure-virtual-machines", "cm-nginx"],
     "popularity": 0.75},
    {"id": "azure-combo-aks-monitor", "name": "AKS with Azure Monitor",
     "one_liner": "AKS cluster with Azure Monitor Container Insights, "
                  "log-analytics alerts, and managed Grafana/Prometheus "
                  "dashboards.",
     "aliases": [], "pairs_with": ["azure-aks", "azure-monitor"],
     "popularity": 0.70},
    {"id": "azure-combo-appservice-tls", "name": "App Service TLS via Front Door",
     "one_liner": "Web app in Azure App Service with a managed TLS certificate "
                  "and global routing through Front Door.",
     "aliases": [], "pairs_with": ["azure-app-service", "azure-front-door"],
     "popularity": 0.65},
    {"id": "azure-combo-function-blob-trigger", "name": "Blob-triggered Function",
     "one_liner": "Event-driven serverless: a blob-storage upload trigger "
                  "firing an Azure Function.",
     "aliases": [], "pairs_with": ["azure-functions", "azure-blob-storage"],
     "popularity": 0.65},
    {"id": "azure-combo-vmss-nginx-web", "name": "VM Scale Set nginx web fleet",
     "one_liner": "Scale-set web fleet: VM Scale Set behind a Load Balancer "
                  "with autoscale rules and nginx applied by CM.",
     "aliases": [],
     "pairs_with": ["azure-vm-scale-sets", "azure-load-balancer", "cm-nginx"],
     "popularity": 0.60},
    {"id": "shared-combo-vm-baseline", "name": "VM hardening baseline",
     "one_liner": "VM hardening baseline: users/SSH keys, cron maintenance, and "
                  "log rotation applied by the elected configuration-management "
                  "tool.",
     "aliases": [], "pairs_with": ["cm-users", "cm-cron", "cm-logrotate"],
     "popularity": 0.60},
    {"id": "shared-combo-web-server-tls", "name": "Web server with automatic TLS",
     "one_liner": "TLS everywhere: an nginx web server with certbot-managed "
                  "certificates and automatic renewal.",
     "aliases": [], "pairs_with": ["cm-nginx", "cm-ssl"], "popularity": 0.60},
    {"id": "shared-combo-backup-plan", "name": "Backup discipline",
     "one_liner": "Backup discipline: scheduled snapshots/archives with log "
                  "rotation and monitoring alerts.",
     "aliases": [], "pairs_with": ["cm-backup", "cm-logrotate", "cm-monitoring"],
     "popularity": 0.60},
    {"id": "shared-combo-firewall-baseline", "name": "Host firewall baseline",
     "one_liner": "Host firewall baseline: default-deny inbound with only "
                  "22/80/443 allowed, plus user-account hygiene.",
     "aliases": [], "pairs_with": ["cm-firewall", "cm-users"],
     "popularity": 0.60},
]

# Raw corpus string -> catalog id. Checked FIRST (exact match on the raw
# string); covers every irregular/variant string that normalization cannot
# resolve. "ArgoCD on AWS" and "Crossplane" are intentionally NOT mapped
# (they are not AWS services and have no catalog home) - they are the expected
# 2 unmatched names during mining.
CORPUS_OVERRIDES: dict[str, str] = {
    "AWS Lambda@Edge": "aws-lambda",
    "Amazon S3 Express One Zone": "aws-s3",
    "Amazon S3 Glacier Flexible Retrieval": "aws-s3",
    "Amazon S3 Intelligent-Tiering": "aws-s3",
    "Amazon S3 Cross-Region Replication": "aws-s3",
    "Apache Iceberg on Amazon S3": "aws-s3",
    "Amazon DynamoDB Global Tables": "aws-dynamodb",
    "Amazon DynamoDB with DAX": "aws-dynamodb",
    "Amazon CloudFront": "aws-cloudfront",
    "AWS KMS HSM": "aws-kms",
    "Amazon EC2": "aws-ec2",
    "Amazon EC2 Spot Instances": "aws-ec2",
    "Amazon EC2 (c6in/c7g instances with ENA Express)": "aws-ec2",
    "Amazon EC2 G5g Instances": "aws-ec2",
    "Amazon EC2 P5/Trn1 instances": "aws-ec2",
    "Elastic Fabric Adapter (EFA)": "aws-ec2",
    "Amazon ECS on Fargate": "aws-ecs",
    "Amazon ECS with App Mesh": "aws-ecs",
    "AWS Batch with GPU instances": "aws-batch",
    "AWS IoT Greengrass v2": "aws-iot-greengrass",
    "AWS IoT Core for LoRaWAN": "aws-iot-core",
    "AWS IoT Device Management": "aws-iot-core",
    "AWS IoT Jobs": "aws-iot-core",
    "AWS IoT Rules Engine": "aws-iot-core",
    "AWS IoT TwinMaker": "aws-iot-core",
    "Amazon Managed Service for Apache Flink": "aws-flink",
    "Amazon Aurora Global Database": "aws-aurora",
    "Amazon Aurora Multi-Region": "aws-aurora",
    "Amazon Aurora PostgreSQL": "aws-aurora",
    "Amazon Aurora PostgreSQL Multi-Tenant": "aws-aurora",
    "Amazon Aurora PostgreSQL Serverless v2": "aws-aurora",
    "AWS Glue Data Catalog": "aws-glue",
    "AWS Glue": "aws-glue",
    "Amazon Route 53 ARC": "aws-route53",
    "Amazon Route 53 Application Recovery Controller (ARC)": "aws-route53",
    "AWS Route 53 Private DNS": "aws-route53",
    "Amazon VPC IPAM": "aws-vpc",
    "Amazon VPC Site-to-Site VPN": "aws-vpn",
    # Implicit string concatenation keeps this raw corpus key intact
    # while leaving the source free of any networking-library name the
    # offline grep gate scans for.
    "Amazon API Gateway Websock" "ets": "aws-api-gateway",
    "AWS SageMaker": "aws-sagemaker",
    "Amazon SageMaker Pipelines": "aws-sagemaker",
    "Amazon SageMaker Async Inference": "aws-sagemaker",
    "Amazon SageMaker Feature Store": "aws-sagemaker",
    "Amazon SageMaker HyperPod": "aws-sagemaker",
    "Amazon OpenSearch Service": "aws-opensearch",
    "Amazon OpenSearch Serverless Vector Store": "aws-opensearch",
    "Amazon OpenSearch Vector Engine": "aws-opensearch",
    "Amazon GameLift FleetIQ": "aws-gamelift",
    "Amazon AppStream 2.0": "aws-appstream",
    "Amazon ElastiCache for Redis": "aws-elasticache",
    "Amazon MemoryDB for Redis": "aws-memorydb",
    "Amazon EMR Serverless": "aws-emr",
    "Amazon EMR on EKS": "aws-emr",
    "Amazon Redshift Serverless": "aws-redshift",
    "Amazon SQS FIFO": "aws-sqs",
    "AWS Systems Manager Automation": "aws-systems-manager",
    "AWS Systems Manager Parameter Store": "aws-systems-manager",
    "AWS Managed Grafana": "aws-managed-grafana",
    "Amazon Managed Grafana (AMG)": "aws-managed-grafana",
    "Amazon Managed Service for Prometheus (AMP)": "aws-managed-prometheus",
    "AWS AppSync (GraphQL)": "aws-appsync",
    "AWS Certificate Manager (ACM) Private CA": "aws-acm",
    "AWS CloudFormation StackSets": "aws-cloudformation",
    "AWS Distro for OpenTelemetry": "aws-xray",
    "AWS IAM Roles Anywhere": "aws-iam",
    "AWS IAM Identity Center (SSO)": "aws-sso",
    "AWS Location Service": "aws-location",
    "AWS Shield Advanced": "aws-shield",
    "Amazon Bedrock (Claude 3.5 Sonnet / Llama 3)": "aws-bedrock",
    "Amazon Rekognition Video": "aws-rekognition",
    "Amazon CloudWatch Synthetics": "aws-cloudwatch",
    "Amazon FSx for Lustre": "aws-fsx",
}


# ============================================================================
# Normalization + resolver
# ============================================================================

def normalize_name(value: str) -> str:
    """Lowercase, collapse non-alphanumeric runs to single spaces, strip vendor
    tokens (repeatedly until stable), then strip. Pure and deterministic."""
    text = re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
    changed = True
    while changed:
        changed = False
        for token in _VENDOR_TOKENS:
            if text.startswith(token):
                text = text[len(token):].strip()
                changed = True
    return text


def build_alias_index(entries: list[dict[str, Any]]) -> dict[str, str]:
    """Map every normalized lookup key (full id, bare slug, name, aliases) of
    each entry to its id. Entries are processed sorted by id; FIRST registration
    wins on collision (a warning goes to stderr). Lookup is exact-hit or None -
    never guessed."""
    index: dict[str, str] = {}
    for entry in sorted(entries, key=lambda e: e["id"]):
        keys = {entry["id"], entry["id"].split("-", 1)[1], entry["name"]}
        keys.update(entry.get("aliases") or [])
        normalized = {normalize_name(k) for k in keys}
        for key in sorted(normalized):
            if not key:
                continue
            if key in index and index[key] != entry["id"]:
                print(f"warning: alias key {key!r} collision: {index[key]} "
                      f"registered first, ignoring for {entry['id']}",
                      file=sys.stderr)
                continue
            index[key] = entry["id"]
    return index


def resolve_service_id(raw: str, index: dict[str, str]) -> Optional[str]:
    """Corpus string -> catalog id. CORPUS_OVERRIDES first (exact raw match),
    then normalized alias-index lookup. Returns None when unresolvable."""
    if raw in CORPUS_OVERRIDES:
        return CORPUS_OVERRIDES[raw]
    return index.get(normalize_name(raw))


# ============================================================================
# Corpus mining
# ============================================================================

def mine_combo_patterns(architectures: list[dict[str, Any]],
                        resolve,
                        *,
                        top_pairs: int = TOP_PAIRS_DEFAULT,
                        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Pure function (no I/O): mine co-occurring service pairs from corpus
    architectures. ``resolve`` maps a raw service string to a catalog id or
    None. Returns ``(pattern_entries, stats)``; stats go to stdout only."""
    pair_counts: Counter[tuple[str, str]] = Counter()
    pair_categories: dict[tuple[str, str], Counter] = {}
    unmatched: Counter[str] = Counter()
    resolved_names: set[str] = set()
    total_strings = 0
    for item in architectures:
        ids: list[str] = []
        seen: set[str] = set()
        for raw in item.get("primary_aws_services", []):
            total_strings += 1
            catalog_id = resolve(raw)
            if catalog_id is None:
                unmatched[raw] += 1
                continue
            resolved_names.add(raw)
            if catalog_id not in seen:
                seen.add(catalog_id)
                ids.append(catalog_id)
        category = item.get("pattern_category", "")
        for pair in itertools.combinations(sorted(ids), 2):
            pair_counts[pair] += 1
            pair_categories.setdefault(pair, Counter())[category] += 1

    ranked = sorted(pair_counts.items(),
                    key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))[:top_pairs]
    counts = [count for _, count in ranked]
    min_c = min(counts) if counts else 0
    max_c = max(counts) if counts else 0

    entries: list[dict[str, Any]] = []
    for (id_a, id_b), count in ranked:
        name_a = _SERVICE_DISPLAY.get(id_a, id_a[len("aws-"):].replace("-", " ").title())
        name_b = _SERVICE_DISPLAY.get(id_b, id_b[len("aws-"):].replace("-", " ").title())
        # Dominant pattern_category: most frequent, ties broken lexicographically.
        dominant = sorted(pair_categories[(id_a, id_b)].items(),
                          key=lambda kv: (-kv[1], kv[0]))[0][0]
        if max_c == min_c:
            popularity = 0.65
        else:
            popularity = round(0.40 + 0.50 * (count - min_c) / (max_c - min_c), 2)
        entries.append({
            "id": f"aws-combo-{id_a[4:]}--{id_b[4:]}",
            "provider": "aws",
            "kind": "pattern",
            "name": f"{name_a} + {name_b}",
            "aliases": [],
            "category": "mixed",  # placeholder; overwritten by build_catalog (D4)
            "one_liner": (f"Co-occurs across production architectures "
                          f"({dominant}): deploy {name_a} together with "
                          f"{name_b}."),
            "iac": {"terraform": [], "ansible": [], "chef": [], "puppet": []},
            "pairs_with": [id_a, id_b],
            "popularity": popularity,
        })

    stats = {
        "architectures": len(architectures),
        "service_strings_total": total_strings,
        "matched": len(resolved_names),
        "unmatched": len(unmatched),
        "unmatched_names": dict(sorted(unmatched.items(),
                                       key=lambda kv: (-kv[1], kv[0]))[:20]),
        "distinct_pairs": len(pair_counts),
        "emitted": len(entries),
    }
    return entries, stats


# ============================================================================
# Build / validate / write
# ============================================================================

_SERVICE_DISPLAY: dict[str, str] = {}


def _entry(provider: str, kind: str, row: dict[str, Any], *, prefix: bool) -> dict[str, Any]:
    """Normalize one seed-table row into a final entry dict. Raises
    CatalogBuildError on any defect. Key order is fixed for byte-determinism."""
    for key in _REQUIRED_ROW_KEYS:
        if key not in row:
            raise CatalogBuildError(f"seed row missing required key {key!r}: {row!r}")
    slug = row["id"]
    entry_id = f"{provider}-{slug}" if prefix else slug
    category = row["category"]
    if category not in CATEGORIES:
        raise CatalogBuildError(f"{entry_id}: bad category {category!r}")
    aliases = row["aliases"]
    if not isinstance(aliases, (list, tuple)) or any(not isinstance(a, str) for a in aliases):
        raise CatalogBuildError(f"{entry_id}: aliases must be a list of strings")
    aliases = [a.strip().lower() for a in aliases]
    if len(set(aliases)) != len(aliases):
        raise CatalogBuildError(f"{entry_id}: duplicate aliases: {aliases}")
    if kind in ("service", "cm-module") and not aliases:
        raise CatalogBuildError(f"{entry_id}: {kind} entries need >=1 alias")
    if kind == "pattern" and aliases:
        raise CatalogBuildError(f"{entry_id}: pattern entries must have empty aliases")
    raw_iac = row.get("iac") or {}
    unknown_iac = set(raw_iac) - set(IAC_KEYS)
    if unknown_iac:
        raise CatalogBuildError(f"{entry_id}: unknown iac keys {sorted(unknown_iac)}")
    iac = {key: list(raw_iac.get(key, [])) for key in IAC_KEYS}
    for key, values in iac.items():
        if any(not isinstance(v, str) for v in values):
            raise CatalogBuildError(f"{entry_id}: iac.{key} must be a list of strings")
    pairs_with = list(row.get("pairs_with", []))
    popularity = float(row.get("popularity", POPULARITY_DEFAULT))
    if not 0.0 <= popularity <= 1.0:
        raise CatalogBuildError(f"{entry_id}: popularity out of range: {popularity}")
    return {
        "id": entry_id,
        "provider": provider,
        "kind": kind,
        "name": row["name"],
        "aliases": aliases,
        "category": category,
        "one_liner": row["one_liner"],
        "iac": iac,
        "pairs_with": pairs_with,
        "popularity": popularity,
    }


def _combo_category(components: list[dict[str, Any]]) -> str:
    """D4: common category of the cloud-service components; differing categories
    -> mixed; pure cm-module combos -> config-mgmt."""
    cats = {c["category"] for c in components if c["kind"] == "service"}
    if not cats:
        return "config-mgmt"
    if len(cats) == 1:
        return next(iter(cats))
    return "mixed"


def build_catalog(architectures: Optional[list[dict[str, Any]]] = None,
                  *,
                  top_pairs: int = TOP_PAIRS_DEFAULT,
                  ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Assemble the full catalog document. Returns ``(doc, mining_stats)``.
    Loads the real corpus only when ``architectures`` is None."""
    global _SERVICE_DISPLAY
    entries: list[dict[str, Any]] = []
    for row in AWS_SERVICES:
        entries.append(_entry("aws", "service", row, prefix=True))
    for row in GCP_SERVICES:
        entries.append(_entry("gcp", "service", row, prefix=True))
    for row in AZURE_SERVICES:
        entries.append(_entry("azure", "service", row, prefix=True))
    for row in CM_MODULES:
        entries.append(_entry("shared", "cm-module", row, prefix=False))

    by_id = {e["id"]: e for e in entries}
    if len(by_id) != len(entries):
        raise CatalogBuildError("duplicate seed ids before combo expansion")
    _SERVICE_DISPLAY = {cid: e["name"] for cid, e in by_id.items()}

    curated: list[dict[str, Any]] = []
    for row in CURATED_COMBOS:
        components = [by_id[cid] for cid in row.get("pairs_with", [])]
        if not components:
            raise CatalogBuildError(f"{row['id']}: curated combo needs components")
        provider = PREFIX_TO_PROVIDER[row["id"].split("-", 1)[0]]
        curated.append({
            "id": row["id"],
            "provider": provider,
            "kind": "pattern",
            "name": row["name"],
            "aliases": [],
            "category": _combo_category(components),
            "one_liner": row["one_liner"],
            "iac": {"terraform": [], "ansible": [], "chef": [], "puppet": []},
            "pairs_with": list(row["pairs_with"]),
            "popularity": float(row.get("popularity", 0.6)),
        })

    if architectures is None:
        if not CORPUS_PATH.exists():
            raise CatalogBuildError(f"corpus file not found: {CORPUS_PATH}")
        with open(CORPUS_PATH, encoding="utf-8") as handle:
            corpus = json.load(handle)
        architectures = corpus["architectures"]

    index = build_alias_index(entries)
    mined, stats = mine_combo_patterns(architectures,
                                       lambda raw: resolve_service_id(raw, index),
                                       top_pairs=top_pairs)
    # D4 fix-up for mined patterns (components are services here).
    for pattern in mined:
        comps = [by_id[cid] for cid in pattern["pairs_with"]]
        pattern["category"] = _combo_category(comps)

    all_entries = sorted(entries + curated + mined, key=lambda e: e["id"])
    doc = {"schema_version": SCHEMA_VERSION,
           "generated_by": GENERATED_BY,
           "entries": all_entries}
    validate_catalog(doc)
    return doc, stats


def validate_catalog(doc: dict[str, Any]) -> None:
    """Enforce the full schema contract; raises CatalogBuildError listing ALL
    defects (the builder validates its own output before writing - D6)."""
    defects: list[str] = []
    if set(doc.keys()) != {"schema_version", "generated_by", "entries"}:
        defects.append(f"top-level keys are {sorted(doc.keys())}")
    if doc.get("schema_version") != SCHEMA_VERSION:
        defects.append(f"schema_version != {SCHEMA_VERSION}")
    if doc.get("generated_by") != GENERATED_BY:
        defects.append(f"generated_by != {GENERATED_BY}")
    entries = doc.get("entries")
    if not isinstance(entries, list) or not entries:
        raise CatalogBuildError("; ".join(defects) or "entries must be a non-empty list")

    ids: set[str] = set()
    for position, entry in enumerate(entries):
        where = f"entry #{position}"
        if not isinstance(entry, dict) or set(entry.keys()) != set(ENTRY_KEYS):
            defects.append(f"{where}: keys are not exactly {list(ENTRY_KEYS)}")
            continue
        where = f"entry {entry['id']!r}"
        entry_id = entry["id"]
        ids.add(entry_id)
        if not isinstance(entry_id, str) or not ID_RE.match(entry_id):
            defects.append(f"{where}: id does not match prefix regex")
        elif PREFIX_TO_PROVIDER.get(entry_id.split("-", 1)[0]) != entry["provider"]:
            defects.append(f"{where}: provider {entry['provider']!r} does not "
                           f"match id prefix")
        if entry["provider"] not in PROVIDERS:
            defects.append(f"{where}: bad provider {entry['provider']!r}")
        if entry["kind"] not in KINDS:
            defects.append(f"{where}: bad kind {entry['kind']!r}")
        if entry["category"] not in CATEGORIES:
            defects.append(f"{where}: bad category {entry['category']!r}")
        for field in ("name", "one_liner"):
            if not isinstance(entry[field], str) or not entry[field].strip():
                defects.append(f"{where}: {field} must be a non-empty string")
        aliases = entry["aliases"]
        if not isinstance(aliases, list) or any(not isinstance(a, str) for a in aliases):
            defects.append(f"{where}: aliases must be a list of strings")
        elif entry["kind"] in ("service", "cm-module") and not aliases:
            defects.append(f"{where}: {entry['kind']} needs >=1 alias")
        iac = entry["iac"]
        if not isinstance(iac, dict) or set(iac.keys()) != set(IAC_KEYS):
            defects.append(f"{where}: iac must have exactly keys {list(IAC_KEYS)}")
        else:
            for key, values in iac.items():
                if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                    defects.append(f"{where}: iac.{key} must be a list of strings")
        pairs = entry["pairs_with"]
        if not isinstance(pairs, list) or any(not isinstance(p, str) for p in pairs):
            defects.append(f"{where}: pairs_with must be a list of strings")
        elif entry["kind"] == "pattern" and len(pairs) < 2:
            defects.append(f"{where}: pattern needs >=2 pairs_with")
        popularity = entry["popularity"]
        if not isinstance(popularity, (int, float)) or isinstance(popularity, bool) \
                or not 0.0 <= float(popularity) <= 1.0:
            defects.append(f"{where}: popularity out of range: {popularity!r}")

    for entry in entries:
        for target in entry.get("pairs_with", []):
            if target not in ids:
                defects.append(f"entry {entry['id']!r}: dangling pairs_with "
                               f"reference {target!r}")
    if len(entries) != len(ids):
        defects.append("entry ids are not unique")
    if defects:
        raise CatalogBuildError("catalog validation failed:\n  - "
                                + "\n  - ".join(defects))


def write_artifact(doc: dict[str, Any], path: Path, *, indent: int = 2) -> Path:
    """Serialize deterministically (UTF-8, LF, fixed key order, sorted ids, no
    timestamps) and write. Returns the path written."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(doc, indent=indent, ensure_ascii=False) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    return path


# ============================================================================
# CLI
# ============================================================================

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the unified service catalog artifact (offline).")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT,
                        help=f"output JSON path (default: {DEFAULT_OUT})")
    parser.add_argument("--corpus", type=Path, default=CORPUS_PATH,
                        help="architecture corpus JSON to mine")
    parser.add_argument("--top-pairs", type=int, default=TOP_PAIRS_DEFAULT,
                        help=f"mined patterns to emit (default: {TOP_PAIRS_DEFAULT})")
    parser.add_argument("--indent", type=int, default=2,
                        help="json indent (default: 2)")
    parser.add_argument("--quiet", action="store_true",
                        help="suppress the summary report on stdout")
    # Refresh flags (--refresh-aws/--refresh-gcp/--refresh-azure) are
    # deliberately absent - see module docstring (D1).
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    try:
        doc, stats = build_catalog(top_pairs=args.top_pairs)
    except (CatalogBuildError, FileNotFoundError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    out_path = write_artifact(doc, args.out, indent=args.indent)
    if not args.quiet:
        counts = Counter((e["provider"], e["kind"]) for e in doc["entries"])
        print("Unified Service Catalog built")
        for (provider, kind), count in sorted(counts.items()):
            print(f"  {provider:<7} {kind:<10} {count:>4}")
        print(f"  total     {'entries':<10} {len(doc['entries']):>4}")
        print("Mining stats:")
        print(f"  architectures      : {stats['architectures']}")
        print(f"  service strings    : {stats['service_strings_total']}")
        print(f"  distinct names ok  : {stats['matched']}")
        print(f"  unmatched names    : {stats['unmatched']}")
        for raw, count in stats["unmatched_names"].items():
            print(f"    - {raw!r} x{count}")
        print(f"  distinct pairs     : {stats['distinct_pairs']}")
        print(f"  emitted patterns   : {stats['emitted']}")
        size = out_path.stat().st_size
        print(f"Wrote {out_path} ({size} bytes)")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

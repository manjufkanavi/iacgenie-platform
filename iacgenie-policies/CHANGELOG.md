# Changelog — iacgenie-policies

All notable changes to the policy bundle. The bundle version is `VERSION` (semver);
production tracks this repo by git tag `v<VERSION>`. Every IaCGenie gate result
records the version + git HEAD it was judged against.

## [0.1.0] — 2026-12-10

Initial bootstrap baseline (EVOLUTION-PLAN F7.12), authored for conftest's hcl2
parser in Rego v1:

- **baseline/encryption** — deny unencrypted `aws_s3_bucket` (companion
  `aws_s3_bucket_server_side_encryption_configuration` or inline block),
  `aws_ebs_volume` without `encrypted = true`, `aws_db_instance` /
  `aws_rds_cluster` without `storage_encrypted = true`.
- **baseline/public_ingress** — deny `0.0.0.0/0` / `::/0` ingress on sensitive
  ports (22, 23, 445, 3389) for standalone `aws_security_group_rule` and inline
  `aws_security_group.ingress` blocks; warn on other public ingress.
- **baseline/tagging** — warn when taggable resource types carry no tags.
- **baseline/region_allowlist** — deny provider regions outside the org
  allow-list (`us-east-1`, `us-west-2`, `eu-west-1`, `eu-central-1`,
  `ap-south-1`); warn when the region cannot be resolved statically.
- **strict/** — selected automatically for security-severity drift: ANY public
  ingress denied; `Name` + `Environment` tags required (denial); IMDSv2
  `http_tokens = "required"` on EC2; no public S3 ACLs; no `publicly_accessible`
  RDS.
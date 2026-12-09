package iacgenie.strict.encryption

# Strict bundle — encryption floor (EVOLUTION-PLAN F7.12).
# Identical to the baseline floor: encryption is non-negotiable at every
# severity; the strict bundle ADDS hardening.rego on top, it does not relax.
#
# Explainable denials: every message names the resource address, the missing
# property, and the corrective action. Targets are conftest hcl2-parser output
# (--combine): input.resource.<type>.<label>[] are attribute objects; nested
# blocks arrive as arrays; references appear as "${...}" strings.

# --- S3 buckets ------------------------------------------------------------

deny contains msg if {
	some name
	attrs := input.resource.aws_s3_bucket[name][_]
	not s3_encrypted(name, attrs)
	msg := sprintf(
		"S3 bucket aws_s3_bucket.%v has no server-side encryption: add an aws_s3_bucket_server_side_encryption_configuration resource (bucket = aws_s3_bucket.%v.id) or an inline server_side_encryption_configuration block",
		[name, name],
	)
}

# Inline nested block (provider-managed legacy style).
s3_encrypted(_name, attrs) if {
	attrs.server_side_encryption_configuration
}

# Companion SSE resource referencing this bucket by expression.
s3_encrypted(name, _attrs) if {
	cfgs := input.resource.aws_s3_bucket_server_side_encryption_configuration
	some cfg_name
	cfg := cfgs[cfg_name][_]
	ref_references_bucket(object.get(cfg, "bucket", ""), name)
}

# A companion-SSE `bucket` attribute either literally equals the bucket name
# (handled by the caller) or references it. References render as
# "${aws_s3_bucket.X.id}" (braced) or "aws_s3_bucket.X.id" (bare); prefix
# matching on the address INCLUDING the trailing dot avoids both the closing
# "}" trap and neighbour-label false positives ("mylogs" vs "logs"). NOTE:
# this OPA build has no `strings` module — top-level builtins only.
ref_references_bucket(ref, name) if {
	startswith(ref, sprintf("${aws_s3_bucket.%v.", [name]))
}

ref_references_bucket(ref, name) if {
	startswith(ref, sprintf("aws_s3_bucket.%v.", [name]))
}

# Companion SSE resource referencing this bucket by literal name.
s3_encrypted(name, attrs) if {
	literal := object.get(attrs, "bucket", "")
	literal != ""
	literal != "${"
	not startswith(literal, "${")
	cfgs := input.resource.aws_s3_bucket_server_side_encryption_configuration
	some cfg_name
	cfg := cfgs[cfg_name][_]
	object.get(cfg, "bucket", "") == literal
}

# --- EBS volumes -------------------------------------------------------------

deny contains msg if {
	some name
	attrs := input.resource.aws_ebs_volume[name][_]
	not truthy_flag(attrs, "encrypted")
	msg := sprintf("EBS volume aws_ebs_volume.%v is not encrypted: set encrypted = true", [name])
}

# --- RDS instances / clusters ------------------------------------------------

deny contains msg if {
	some name
	attrs := input.resource.aws_db_instance[name][_]
	not truthy_flag(attrs, "storage_encrypted")
	msg := sprintf("RDS instance aws_db_instance.%v does not encrypt storage: set storage_encrypted = true", [name])
}

deny contains msg if {
	some name
	attrs := input.resource.aws_rds_cluster[name][_]
	not truthy_flag(attrs, "storage_encrypted")
	msg := sprintf("RDS cluster aws_rds_cluster.%v does not encrypt storage: set storage_encrypted = true", [name])
}

# --- shared helpers -----------------------------------------------------------

truthy_flag(attrs, key) if {
	attrs[key] == true
}

truthy_flag(attrs, key) if {
	attrs[key] == "true"
}
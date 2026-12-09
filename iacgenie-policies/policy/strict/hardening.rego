package iacgenie.strict.hardening

# STRICT bundle — extra hardening (EVOLUTION-PLAN F7.12/F7.4).
#
# Applied on top of the strict topic bundles for security-severity drift:
# credential-theft and exposure controls beyond the baseline floor.

# --- IMDSv2 required on EC2 ----------------------------------------------------

deny contains msg if {
	some name
	attrs := input.resource.aws_instance[name][_]
	not imdsv2_required(attrs)
	msg := sprintf("EC2 instance aws_instance.%v does not require IMDSv2: set metadata_options { http_tokens = \"required\" } (SSRF credential theft protection)", [name])
}

imdsv2_required(attrs) if {
	opts := attrs.metadata_options
	o := opts[_]
	o.http_tokens == "required"
}

# --- no public S3 ACLs ----------------------------------------------------------

public_acls := ["public-read", "public-read-write", "authenticated-read"]

deny contains msg if {
	some name
	attrs := input.resource.aws_s3_bucket[name][_]
	acl := object.get(attrs, "acl", "")
	public_acls[_] == acl
	msg := sprintf("S3 bucket aws_s3_bucket.%v uses public ACL %q: serve content via CloudFront/OAI or presigned URLs instead of bucket ACLs", [name, acl])
}

# --- no publicly accessible RDS ---------------------------------------------------

deny contains msg if {
	some name
	attrs := input.resource.aws_db_instance[name][_]
	object.get(attrs, "publicly_accessible", false) == true
	msg := sprintf("RDS instance aws_db_instance.%v is publicly accessible: place it in private subnets and reach it via bastion/VPN/PrivateLink", [name])
}

deny contains msg if {
	some name
	attrs := input.resource.aws_rds_cluster[name][_]
	object.get(attrs, "publicly_accessible", false) == true
	msg := sprintf("RDS cluster aws_rds_cluster.%v is publicly accessible: place it in private subnets and reach it via bastion/VPN/PrivateLink", [name])
}
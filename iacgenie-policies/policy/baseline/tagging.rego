package iacgenie.baseline.tagging

# Baseline tagging rule (EVOLUTION-PLAN F7.12).
#
# At baseline, missing tags on commonly-tagged resource types is a WARNING
# (operability signal). The STRICT bundle escalates this to a denial requiring
# both Name and Environment tags. The type list is deliberately conservative —
# extend it here (a human act) as coverage proves out.

taggable_types := [
	"aws_instance",
	"aws_ebs_volume",
	"aws_s3_bucket",
	"aws_db_instance",
	"aws_rds_cluster",
	"aws_security_group",
	"aws_lambda_function",
	"aws_iam_role",
	"aws_eks_cluster",
	"aws_ecs_cluster",
	"aws_secretsmanager_secret",
]

warn contains msg if {
	t := taggable_types[_]
	resources := object.get(object.get(input, "resource", {}), t, {})
	some name
	attrs := resources[name][_]
	not has_any_tags(attrs)
	msg := sprintf("%s.%v carries no tags: add at least a Name tag for operability (the strict bundle requires Name + Environment)", [t, name])
}

has_any_tags(attrs) if {
	tags := attrs.tags
	is_object(tags)
	count(tags) > 0
}
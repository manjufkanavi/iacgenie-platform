package iacgenie.strict.tagging

# STRICT bundle — tagging (EVOLUTION-PLAN F7.12/F7.4).
#
# Baseline WARNS about missing tags; strict DENIES unless every taggable
# resource carries both Name and Environment. Cost allocation, on-call routing
# and drift attribution all depend on these two keys.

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

deny contains msg if {
	t := taggable_types[_]
	resources := object.get(object.get(input, "resource", {}), t, {})
	some name
	attrs := resources[name][_]
	not has_required_tags(attrs)
	msg := sprintf("%s.%v is missing required tags: the strict bundle demands both Name and Environment (cost allocation + on-call routing depend on them)", [t, name])
}

has_required_tags(attrs) if {
	tags := attrs.tags
	is_object(tags)
	tags.Name
	tags.Environment
}
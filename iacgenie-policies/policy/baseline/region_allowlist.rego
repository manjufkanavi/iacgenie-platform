package iacgenie.baseline.region_allowlist

# Organization region allow-list (EVOLUTION-PLAN F7.12).
#
# Changing this list is a HUMAN act in the policies repo — agents proposing
# infrastructure cannot widen their own allowed regions. Deny when the provider
# region resolves to a literal outside the list; warn when it cannot be
# resolved statically (variables without literal defaults, data sources, ...).

allowed_regions := [
	"us-east-1",
	"us-west-2",
	"eu-west-1",
	"eu-central-1",
	"ap-south-1",
]

deny contains msg if {
	blk := input.provider.aws[_]
	raw := object.get(blk, "region", "")
	not startswith(raw, "${")
	raw != ""
	not region_allowed(raw)
	msg := sprintf("AWS provider region %q is outside the organization allow-list %v: deploy into an approved region or ask a policy owner to extend the allow-list", [raw, allowed_regions])
}

region_allowed(region) if {
	allowed_regions[_] == region
}

# region = var.<name> whose default literal is disallowed.
deny contains msg if {
	blk := input.provider.aws[_]
	raw := object.get(blk, "region", "")
	startswith(raw, "${var.")
	var_name := trim_prefix(trim_suffix(raw, "}"), "${var.")
	vars := object.get(input, "variable", {})
	some vname
	vname == var_name
	d := vars[vname][_]
	vdefault := object.get(d, "default", "")
	not startswith(vdefault, "${")
	vdefault != ""
	not region_allowed(vdefault)
	msg := sprintf("AWS provider region resolves to variable %s (default %q), which is outside the organization allow-list %v", [var_name, vdefault, allowed_regions])
}

warn contains msg if {
	blk := input.provider.aws[_]
	raw := object.get(blk, "region", "")
	startswith(raw, "${var.")
	var_name := trim_prefix(trim_suffix(raw, "}"), "${var.")
	vars := object.get(input, "variable", {})
	not vars[var_name]
	msg := sprintf("AWS provider region is variable %s with no static default: region allow-list could not be enforced for this stack", [var_name])
}

warn contains msg if {
	blk := input.provider.aws[_]
	raw := object.get(blk, "region", "")
	startswith(raw, "${")
	not startswith(raw, "${var.")
	msg := sprintf("AWS provider region %q is computed dynamically: region allow-list could not be enforced for this stack", [raw])
}

warn contains msg if {
	blk := input.provider.aws[_]
	object.get(blk, "region", "") == ""
	msg := "AWS provider block declares no region: region allow-list could not be enforced for this stack"
}
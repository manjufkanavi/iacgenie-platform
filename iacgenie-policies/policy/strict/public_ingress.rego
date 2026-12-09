package iacgenie.strict.public_ingress

# STRICT bundle — public ingress (EVOLUTION-PLAN F7.12/F7.4).
#
# Selected automatically for security-severity drift. Where baseline denies
# only sensitive ports, strict denies ANY whole-internet ingress
# (0.0.0.0/0 or ::/0), sensitive or not. Public services belong behind a
# load balancer / CDN / VPN with an explicit, reviewed exception in the
# policies repo — never smuggled in per-stack.

# --- standalone aws_security_group_rule --------------------------------------

deny contains msg if {
	some name
	attrs := input.resource.aws_security_group_rule[name][_]
	object.get(attrs, "type", "ingress") == "ingress"
	has_public_cidr(attrs)
	msg := sprintf(
		"Security group rule aws_security_group_rule.%v allows whole-internet ingress on port(s) %v-%v: the strict bundle denies ALL public ingress — front the service with a load balancer/CDN or restrict cidr_blocks/ipv6_cidr_blocks to trusted ranges",
		[name, object.get(attrs, "from_port", "?"), object.get(attrs, "to_port", "?")],
	)
}

# --- inline aws_security_group.ingress blocks ---------------------------------

deny contains msg if {
	some name
	sg := input.resource.aws_security_group[name][_]
	block := sg.ingress[_]
	has_public_cidr(block)
	msg := sprintf(
		"Security group aws_security_group.%v has an inline ingress block allowing whole-internet ingress on port(s) %v-%v: the strict bundle denies ALL public ingress — front the service with a load balancer/CDN or restrict cidr_blocks/ipv6_cidr_blocks to trusted ranges",
		[name, object.get(block, "from_port", "?"), object.get(block, "to_port", "?")],
	)
}

# --- shared helpers -----------------------------------------------------------

has_public_cidr(attrs) if {
	list := object.get(attrs, "cidr_blocks", [])
	is_array(list)
	cidr := list[_]
	cidr == "0.0.0.0/0"
}

has_public_cidr(attrs) if {
	list := object.get(attrs, "ipv6_cidr_blocks", [])
	is_array(list)
	cidr := list[_]
	cidr == "::/0"
}
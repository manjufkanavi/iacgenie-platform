package iacgenie.baseline.public_ingress

# Baseline public-ingress rules (EVOLUTION-PLAN F7.12).
#
# Deny: whole-internet ingress (0.0.0.0/0 or ::/0) on sensitive ports.
# Warn: any OTHER whole-internet ingress (informational — confirm intent).
# Handles both standalone aws_security_group_rule resources and inline
# aws_security_group.ingress blocks.

sensitive_ports := [22, 23, 445, 3389]

# --- standalone aws_security_group_rule --------------------------------------

deny contains msg if {
	some name
	attrs := input.resource.aws_security_group_rule[name][_]
	object.get(attrs, "type", "ingress") == "ingress"
	has_public_cidr(attrs)
	touches_sensitive_port(attrs)
	msg := sprintf(
		"Security group rule aws_security_group_rule.%v exposes sensitive port(s) %v-%v to the entire internet: restrict cidr_blocks/ipv6_cidr_blocks to trusted ranges (VPN, bastion, corporate NAT)",
		[name, object.get(attrs, "from_port", "?"), object.get(attrs, "to_port", "?")],
	)
}

warn contains msg if {
	some name
	attrs := input.resource.aws_security_group_rule[name][_]
	object.get(attrs, "type", "ingress") == "ingress"
	has_public_cidr(attrs)
	not touches_sensitive_port(attrs)
	msg := sprintf(
		"Security group rule aws_security_group_rule.%v allows whole-internet ingress on port(s) %v-%v: confirm this is intended (the strict bundle denies ALL public ingress)",
		[name, object.get(attrs, "from_port", "?"), object.get(attrs, "to_port", "?")],
	)
}

# --- inline aws_security_group.ingress blocks ---------------------------------

deny contains msg if {
	some name
	sg := input.resource.aws_security_group[name][_]
	block := sg.ingress[_]
	has_public_cidr(block)
	touches_sensitive_port(block)
	msg := sprintf(
		"Security group aws_security_group.%v has an inline ingress block exposing sensitive port(s) %v-%v to the entire internet: restrict cidr_blocks/ipv6_cidr_blocks to trusted ranges",
		[name, object.get(block, "from_port", "?"), object.get(block, "to_port", "?")],
	)
}

warn contains msg if {
	some name
	sg := input.resource.aws_security_group[name][_]
	block := sg.ingress[_]
	has_public_cidr(block)
	not touches_sensitive_port(block)
	msg := sprintf(
		"Security group aws_security_group.%v has an inline ingress block allowing whole-internet ingress on port(s) %v-%v: confirm this is intended (the strict bundle denies ALL public ingress)",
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

# True when [from_port, to_port] overlaps any sensitive port. AWS uses -1 for
# "all ports" (protocol -1 rules), which overlaps everything.
touches_sensitive_port(attrs) if {
	from := port_value(object.get(attrs, "from_port", 0))
	to := port_value(object.get(attrs, "to_port", 0))
	p := sensitive_ports[_]
	from <= p
	to >= p
}

touches_sensitive_port(attrs) if {
	object.get(attrs, "from_port", 0) == -1
}

touches_sensitive_port(attrs) if {
	object.get(attrs, "to_port", 0) == -1
}

port_value(v) := n if {
	is_number(v)
	n := v
}

port_value(v) := n if {
	is_string(v)
	not startswith(v, "${")
	n := to_number(v)
}
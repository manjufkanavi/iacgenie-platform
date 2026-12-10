# SPDX-License-Identifier: MPL-2.0
"""F2.6 address parser - PURE leg: state ``resources[]`` -> address records.

The counterpart to ``test_drift_events_parser.py``: no database, no filesystem
(except where a test explicitly plants a sandbox), no network. Everything here
runs on hand-written state dictionaries, which is the entire point of splitting
:func:`services.state_addresses.parse_state_resources` out of the persistence
leg - a parser that needs a Postgres to be tested is a parser nobody tests.

Properties pinned, roughly in order of how badly they would mislead someone:

  * SPELLINGS - ``count`` indices render ``[0]``, ``for_each`` string keys render
    ``["prod"]``, module-nested resources gain a canonical ``module.<path>.``
    prefix. These strings are the JOIN KEY against ``drift_events.resource_address``;
    a cosmetic difference here breaks correlation silently.
  * DATA SOURCES ARE NOT INFRASTRUCTURE - ``mode: "data"`` entries never appear.
  * NOTHING IS INVENTED - a resource whose attributes carry no id/arn/tag ends up
    with ``None`` identity fields, never a placeholder and never a name
    synthesised from its address.
  * GARBAGE YIELDS ``[]`` - the honesty rule :mod:`services.cm_inventory` set:
    missing or corrupt state is an empty result, not an exception.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_addresses_parser.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.state_addresses import (  # noqa: E402
    CM_NODE_SOURCE_DERIVED,
    extract_from_workspace,
    parse_state_resources,
)

#: Minimal but REALISTIC state document: one count-indexed instance with a rich
#: attribute set, one for_each family, one module-nested cluster, one data source
#: (must be ignored) and one bare resource with no identity attributes at all.
STATE: Dict[str, Any] = {
    "version": 4,
    "terraform_version": "1.12.5",
    "serial": 7,
    "resources": [
        {
            "mode": "managed",
            "type": "aws_instance",
            "name": "web",
            "provider": 'provider["registry.opentofu.org/hashicorp/aws"]',
            "instances": [
                {
                    "index_key": 0,
                    "schema_version": 1,
                    "attributes": {
                        "id": "i-0abc123",
                        "arn": "arn:aws:ec2:eu-west-1:111122223333:instance/i-0abc123",
                        "instance_type": "t3.micro",
                        "public_ip": "52.1.2.3",
                        "private_ip": "10.0.0.9",
                        "tags": {"Name": "web-alpha", "Role": "frontend"},
                    },
                }
            ],
        },
        {
            "mode": "managed",
            "type": "aws_instance",
            "name": "worker",
            "provider": 'provider["registry.opentofu.org/hashicorp/aws"]',
            "instances": [
                {"index_key": "batch", "schema_version": 1, "attributes": {"id": "i-batch"}},
                {"index_key": "reporting", "schema_version": 1, "attributes": {"id": "i-report"}},
            ],
        },
        {
            "mode": "managed",
            "type": "aws_db_cluster",
            "name": "main",
            "module": "module.db",
            "instances": [
                {"schema_version": 0, "attributes": {"id": "cluster-1", "engine": "aurora"}}
            ],
        },
        {
            "mode": "data",
            "type": "aws_ami",
            "name": "ubuntu",
            "instances": [{"attributes": {"id": "ami-0deadbee", "owners": ["self"]}}],
        },
        {
            "mode": "managed",
            "type": "aws_s3_bucket",
            "name": "logs",
            "instances": [{"schema_version": 0, "attributes": {}}],
        },
    ],
    "outputs": {"web_public_ips": {"value": ["52.1.2.3"]}},
}


def _by_address(records: list) -> Dict[str, Dict[str, Any]]:
    return {record["resource_address"]: record for record in records}


# ---------------------------------------------------------------------------
# Address spelling
# ---------------------------------------------------------------------------


def test_count_indexed_instance_gets_bracket_zero():
    records = parse_state_resources(STATE)

    assert "aws_instance.web[0]" in _by_address(records)


def test_for_each_string_index_keeps_the_terraform_quoting():
    """``["batch"]`` is the spelling drift_events will carry, so it must match."""
    addresses = {record["resource_address"] for record in parse_state_resources(STATE)}

    assert 'aws_instance.worker["batch"]' in addresses
    assert 'aws_instance.worker["reporting"]' in addresses


def test_module_nested_resource_is_canonically_prefixed():
    records = _by_address(parse_state_resources(STATE))

    assert "module.db.aws_db_cluster.main" in records


def test_nested_module_paths_do_not_double_the_qualifier():
    """Modern state repeats ``module.`` per hop; a naive prefix would not."""
    state = {
        "resources": [
            {
                "mode": "managed",
                "type": "aws_subnet",
                "name": "pub",
                "module": "module.vpc.module.public",
                "instances": [{"attributes": {"id": "subnet-1"}}],
            }
        ]
    }

    addresses = {record["resource_address"] for record in parse_state_resources(state)}

    assert addresses == {"module.vpc.module.public.aws_subnet.pub"}


def test_legacy_module_spellings_normalize_to_the_same_address():
    """``"db"`` and ``"module.db"`` describe one module - one address either way."""
    def address_for(module_field: Any) -> str:
        state = {
            "resources": [
                {
                    "mode": "managed",
                    "type": "aws_instance",
                    "name": "web",
                    "module": module_field,
                    "instances": [{"attributes": {"id": "i-1"}}],
                }
            ]
        }
        return parse_state_resources(state)[0]["resource_address"]

    assert address_for("db") == address_for("module.db") == "module.db.aws_instance.web"


def test_every_instance_of_a_resource_yields_its_own_row():
    records = parse_state_resources(STATE)

    workers = [record for record in records if record["resource_type"] == "aws_instance"
               and record["resource_address"].startswith('aws_instance.worker')]
    assert len(workers) == 2
    assert {record["cloud_id"] for record in workers} == {"i-batch", "i-report"}


# ---------------------------------------------------------------------------
# What is deliberately IGNORED
# ---------------------------------------------------------------------------


def test_data_sources_are_not_infrastructure():
    addresses = {record["resource_address"] for record in parse_state_resources(STATE)}

    assert not any("aws_ami" in address for address in addresses)
    assert not any("ubuntu" in address for address in addresses)


def test_entries_without_type_or_name_cannot_be_spelled_and_are_skipped():
    state = {
        "resources": [
            {"mode": "managed", "type": "", "name": "web", "instances": [{"attributes": {}}]},
            {"mode": "managed", "type": "aws_instance", "name": "", "instances": [{"attributes": {}}]},
            {"mode": "managed", "type": "aws_instance", "name": "ok", "instances": [{"attributes": {}}]},
        ]
    }

    assert [record["resource_address"] for record in parse_state_resources(state)] == [
        "aws_instance.ok"
    ]


def test_absent_mode_is_treated_as_managed():
    """Pre-field / hand-seeded states still describe real infrastructure."""
    state = {"resources": [{"type": "aws_instance", "name": "web", "instances": [{"attributes": {"id": "i-1"}}]}]}

    assert [record["resource_address"] for record in parse_state_resources(state)] == [
        "aws_instance.web"
    ]


# ---------------------------------------------------------------------------
# Identity: disclosed, or NULL - never manufactured
# ---------------------------------------------------------------------------


def test_disclosed_identity_lands_in_the_right_columns():
    records = _by_address(parse_state_resources(STATE))
    web = records["aws_instance.web[0]"]

    assert web["cloud_id"] == "i-0abc123"
    assert web["arn"] == "arn:aws:ec2:eu-west-1:111122223333:instance/i-0abc123"
    assert web["resource_type"] == "aws_instance"


def test_resource_without_any_identity_keeps_nulls_instead_of_guessing():
    """No id, no arn, no tags => NULL everywhere. A placeholder would outlive us."""
    records = _by_address(parse_state_resources(STATE))
    bucket = records["aws_s3_bucket.logs"]

    assert bucket["cloud_id"] is None
    assert bucket["arn"] is None
    assert bucket["cm_node"] is None
    assert bucket["cm_node_source"] == CM_NODE_SOURCE_DERIVED
    # Evidence is limited to what the state actually carried (schema version).
    assert bucket["details"] == {"schema_version": 0}


def test_blank_strings_are_not_identities():
    state = {
        "resources": [
            {
                "mode": "managed",
                "type": "aws_instance",
                "name": "web",
                "instances": [{"attributes": {"id": "", "arn": "   "}}],
            }
        ]
    }

    record = parse_state_resources(state)[0]

    assert record["cloud_id"] is None
    assert record["arn"] is None


def test_tags_name_wins_over_loose_attributes_for_the_cm_node():
    """A deliberate tag label outranks an incidental ``hostname`` attribute."""
    state = {
        "resources": [
            {
                "mode": "managed",
                "type": "aws_instance",
                "name": "web",
                "instances": [
                    {
                        "attributes": {
                            "id": "i-1",
                            "hostname": "ip-10-0-0-9",
                            "tags": {"Name": "web-alpha"},
                        }
                    }
                ],
            }
        ]
    }

    assert parse_state_resources(state)[0]["cm_node"] == "web-alpha"


def test_lowercase_tag_spelling_is_also_honoured():
    state = {
        "resources": [
            {
                "mode": "managed",
                "type": "aws_instance",
                "name": "web",
                "instances": [{"attributes": {"id": "i-1", "tags": {"name": "web-beta"}}}],
            }
        ]
    }

    assert parse_state_resources(state)[0]["cm_node"] == "web-beta"


def test_name_attributes_fall_back_when_there_are_no_tags():
    state = {
        "resources": [
            {
                "mode": "managed",
                "type": "google_compute_instance",
                "name": "web",
                "instances": [{"attributes": {"id": "inst-1", "name": "web-eu"}}],
            }
        ]
    }

    assert parse_state_resources(state)[0]["cm_node"] == "web-eu"


def test_a_cm_node_is_NEVER_synthesized_from_the_address():
    """Rule 2: the address is a coordinate, not a name anyone chose."""
    state = {
        "resources": [
            {"mode": "managed", "type": "aws_instance", "name": "webalpha",
             "instances": [{"attributes": {"id": "i-1"}}]}
        ]
    }

    assert parse_state_resources(state)[0]["cm_node"] is None


def test_derived_rows_always_declare_their_source():
    for record in parse_state_resources(STATE):
        assert record["cm_node_source"] == CM_NODE_SOURCE_DERIVED


# ---------------------------------------------------------------------------
# Evidence (details)
# ---------------------------------------------------------------------------


def test_details_keep_small_evidence_only():
    records = _by_address(parse_state_resources(STATE))
    web = records["aws_instance.web[0]"]

    assert web["details"]["public_ip"] == "52.1.2.3"
    assert web["details"]["private_ip"] == "10.0.0.9"
    assert web["details"]["tags_name"] == "web-alpha"
    assert "hashicorp/aws" in web["details"]["provider"]
    assert web["details"]["schema_version"] == 1
    # Instance sizing is NOT reachability evidence and stays out of the column.
    assert "instance_type" not in web["details"]


def test_schema_version_zero_survives_its_falsiness():
    records = _by_address(parse_state_resources(STATE))

    assert records["module.db.aws_db_cluster.main"]["details"]["schema_version"] == 0


# ---------------------------------------------------------------------------
# Garbage in, nothing out
# ---------------------------------------------------------------------------


def test_unparsable_inputs_yield_an_empty_list():
    for payload in (None, [], "not a state", 42, {}, {"resources": "oops"}, {"resources": None}):
        assert parse_state_resources(payload) == []


def test_instances_that_are_not_mappings_are_skipped():
    state = {"resources": [{"mode": "managed", "type": "aws_instance", "name": "web",
                            "instances": ["junk", {"attributes": {"id": "i-ok"}}]}]}

    assert [record["resource_address"] for record in parse_state_resources(state)] == [
        "aws_instance.web"
    ]


def test_state_without_resources_block_is_uninteresting_rather_than_fatal():
    assert parse_state_resources({"version": 4, "outputs": {"a": {"value": 1}}}) == []


# ---------------------------------------------------------------------------
# extract_from_workspace - the filesystem leg
# ---------------------------------------------------------------------------


def _plant(tmp_path: Path, name: str, state: Any) -> Path:
    workspace = tmp_path / name
    workspace.mkdir(parents=True)
    (workspace / "main.tf").write_text("# sandbox\n", encoding="utf-8")
    (workspace / "terraform.tfstate").write_text(json.dumps(state), encoding="utf-8")
    return workspace


def test_extract_stamps_every_record_with_the_sandbox_name(tmp_path):
    workspace = _plant(tmp_path, "sess-alpha", STATE)

    records = extract_from_workspace(workspace)

    assert records, "the planted state describes resources"
    assert {record["workspace_id"] for record in records} == {"sess-alpha"}


def test_extract_accepts_a_plain_string_path(tmp_path):
    workspace = _plant(tmp_path, "sess-str", STATE)

    assert extract_from_workspace(str(workspace))[0]["workspace_id"] == "sess-str"


def test_missing_state_is_an_empty_result_not_an_error(tmp_path):
    empty = tmp_path / "sess-empty"
    empty.mkdir()

    assert extract_from_workspace(empty) == []


def test_corrupt_state_is_an_empty_result(tmp_path):
    workspace = tmp_path / "sess-bad"
    workspace.mkdir()
    (workspace / "terraform.tfstate").write_text("{not json", encoding="utf-8")

    assert extract_from_workspace(workspace) == []


def test_extracting_nothing_at_all_is_safe(tmp_path):
    assert extract_from_workspace(tmp_path / "nowhere") == []
    assert extract_from_workspace("") == []

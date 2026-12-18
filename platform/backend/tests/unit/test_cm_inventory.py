# SPDX-License-Identifier: MPL-2.0
"""F1.3 inventory building - tofu outputs -> configuration-management hosts.

Pure filesystem tests: a ``terraform.tfstate`` fixture is written into
``tmp_path`` and read back by :mod:`services.cm_inventory`. Nothing shells out to
``tofu`` (that is the whole point of reading the state file) and no cloud API is
contacted.

Covered:
  * ``extract_outputs`` on a realistic AWS-shaped state, plus every dishonest
    input (missing file, corrupt JSON, wrong top-level shape, no outputs block,
    no workspace at all) which must all answer ``{}`` rather than raise;
  * ``build_inventory`` on structured nodes, flat maps, flat lists and scalars,
    including duplicate-host merging and the "zero hosts" warning;
  * interoperability with :func:`services.cm_runner.normalize_hosts`, the
    consumer that renders ``inventory.ini`` / Bolt nodes.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_inventory.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import cm_inventory  # noqa: E402
from services import cm_runner  # noqa: E402


#: A believable post-apply state: EC2 instances with tags, a private-ip map and
#: a couple of exports that are definitely NOT machines.
AWS_STATE: Dict[str, Any] = {
    "version": 4,
    "terraform_version": "1.9.0",
    "resources": [],
    "outputs": {
        "web_instances": {
            "value": [
                {
                    "id": "i-0aaa",
                    "public_ip": "52.10.0.10",
                    "private_ip": "10.0.1.10",
                    "tags": {"Name": "web-1", "Role": "web"},
                },
                {
                    "id": "i-0bbb",
                    "public_dns": "web-2.example.com",
                    "tags": {"Name": "web-2", "Role": "web"},
                },
            ],
            "type": ["tuple", [["map", "string"]]],
        },
        "db_endpoints": {
            "value": {"db-primary": "10.0.2.20", "db-replica": "10.0.2.21"},
            "type": ["map", "string"],
        },
        "cache_addresses": {"value": ["10.0.3.30"], "type": ["tuple", ["string"]]},
        "region": {"value": "eu-west-1", "type": "string"},
        "instance_count": {"value": 3, "type": "number"},
    },
}


@pytest.fixture
def applied_workspace(tmp_path: Path) -> Path:
    """A workspace that has been applied (state file present)."""
    (tmp_path / cm_inventory.TFSTATE_FILENAME).write_text(
        json.dumps(AWS_STATE), encoding="utf-8"
    )
    return tmp_path


def write_state(directory: Path, payload: Any, *, raw: str | None = None) -> Path:
    """Write a state file verbatim (``raw``) or as JSON (``payload``)."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / cm_inventory.TFSTATE_FILENAME).write_text(
        raw if raw is not None else json.dumps(payload), encoding="utf-8"
    )
    return directory


# ---------------------------------------------------------------------------
# extract_outputs
# ---------------------------------------------------------------------------


def test_extracts_outputs_from_an_applied_stack(applied_workspace: Path) -> None:
    outputs = cm_inventory.extract_outputs(str(applied_workspace))
    assert set(outputs) == set(AWS_STATE["outputs"])
    assert outputs["region"]["value"] == "eu-west-1"


def test_missing_state_is_an_empty_inventory(tmp_path: Path) -> None:
    assert cm_inventory.extract_outputs(str(tmp_path)) == {}


def test_corrupt_state_is_an_empty_inventory(tmp_path: Path) -> None:
    write_state(tmp_path, None, raw="{ this is not json")
    assert cm_inventory.extract_outputs(str(tmp_path)) == {}


def test_state_that_is_not_an_object_is_an_empty_inventory(tmp_path: Path) -> None:
    write_state(tmp_path, ["surprise"])
    assert cm_inventory.extract_outputs(str(tmp_path)) == {}


def test_state_without_an_outputs_block_is_empty(tmp_path: Path) -> None:
    write_state(tmp_path, {"version": 4, "resources": []})
    assert cm_inventory.extract_outputs(str(tmp_path)) == {}


def test_absent_workspace_needs_no_directory() -> None:
    assert cm_inventory.extract_outputs(None) == {}
    assert cm_inventory.extract_outputs("") == {}


# ---------------------------------------------------------------------------
# build_inventory
# ---------------------------------------------------------------------------


def test_structural_nodes_become_named_hosts(applied_workspace: Path) -> None:
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )
    hosts = {host["hostname"]: host for host in inventory["hosts"]}

    assert "web-1" in hosts and "web-2" in hosts
    assert hosts["web-1"]["address"] == "52.10.0.10"
    assert hosts["web-2"]["address"] == "web-2.example.com"
    # Tag-declared groups beat the output-stem fallback.
    assert hosts["web-1"]["groups"] == ["web"]
    # Transport facts the state did not publish stay UNKNOWN - never invented.
    assert hosts["web-1"]["port"] is None
    assert hosts["web-1"]["user"] is None


def test_flat_maps_and_lists_are_recognised(applied_workspace: Path) -> None:
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )
    hosts = {host["hostname"]: host for host in inventory["hosts"]}

    assert hosts["db-primary"]["address"] == "10.0.2.20"
    assert hosts["db-primary"]["groups"] == ["db_endpoints"]
    # Ordinal-named entries are flagged so a reviewer knows we coined the name.
    assert hosts["cache_addresses-0"]["address"] == "10.0.3.30"
    assert hosts["cache_addresses-0"]["synthetic_hostname"] is True


def test_scalar_exports_do_not_become_machines(applied_workspace: Path) -> None:
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )
    hostnames = {host["hostname"] for host in inventory["hosts"]}
    assert "eu-west-1" not in hostnames
    assert "3" not in hostnames
    assert inventory["meta"]["ignored_outputs"] >= 2


def test_identity_only_nodes_fall_back_to_the_resource_id() -> None:
    inventory = cm_inventory.build_inventory(
        {"boxes": {"value": [{"instance_id": "i-no-tags"}]}}
    )
    assert [host["hostname"] for host in inventory["hosts"]] == ["i-no-tags"]
    assert inventory["hosts"][0]["address"] is None


def test_duplicates_are_merged_not_duplicated() -> None:
    inventory = cm_inventory.build_inventory(
        {
            "alpha": {"value": [{"id": "i-1", "public_ip": "10.0.0.1", "tags": {"Name": "box"}}]},
            "beta": {"value": [{"id": "i-1", "private_ip": "10.0.0.9", "tags": {"Name": "box"}}]},
        }
    )
    assert len(inventory["hosts"]) == 1
    host = inventory["hosts"][0]
    assert host["address"] == "10.0.0.1"  # first truth wins, gaps filled later
    assert set(host["groups"]) == {"alpha", "beta"}


def test_explicit_port_and_user_are_honoured() -> None:
    inventory = cm_inventory.build_inventory(
        {
            "lab": {
                "value": [
                    {
                        "id": "i-lab",
                        "address": "lab.example.com",
                        "port": "2222",
                        "user": "ops",
                    }
                ]
            }
        }
    )
    host = inventory["hosts"][0]
    assert host["port"] == 2222
    assert host["user"] == "ops"


def test_no_hosts_is_legal_but_warned(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        inventory = cm_inventory.build_inventory({"region": {"value": "eu-west-1"}})
    assert inventory["hosts"] == []
    assert inventory["groups"] == {}
    assert "ZERO machines" in caplog.text


def test_build_inventory_survives_nonsense_input() -> None:
    for payload in (None, "not-a-mapping", 42, [], {}):
        assert cm_inventory.build_inventory(payload)["hosts"] == []


def test_summary_reports_counts_only(applied_workspace: Path) -> None:
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )
    summary = cm_inventory.inventory_summary(inventory)
    assert summary == {"hosts": len(inventory["hosts"]), "groups": len(inventory["groups"])}
    assert "address" not in json.dumps(summary)


# ---------------------------------------------------------------------------
# Interoperability with the runner that consumes the inventory
# ---------------------------------------------------------------------------


def test_inventory_feeds_normalize_hosts(applied_workspace: Path) -> None:
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )
    normalized = cm_runner.normalize_hosts(inventory)
    assert [host["hostname"] for host in normalized] == [
        host["hostname"] for host in inventory["hosts"]
    ]
    web = next(host for host in normalized if host["hostname"] == "web-1")
    assert web["address"] == "52.10.0.10"
    assert "web" in web["groups"]


def test_rendered_ansible_inventory_contains_every_host(applied_workspace: Path) -> None:
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )
    rendered = cm_runner._render_ini(cm_runner.normalize_hosts(inventory))
    for host in inventory["hosts"]:
        assert host["hostname"] in rendered
    assert "ansible_host=52.10.0.10" in rendered


# ---------------------------------------------------------------------------
# Card P4.1: output_hosts meta + build_target_refs (drift-event correlation)
# ---------------------------------------------------------------------------


def test_meta_exposes_output_hosts_per_stem(applied_workspace: Path) -> None:
    """P4.1: ``meta["output_hosts"]`` maps each host-bearing stem to its
    identities (address-when-present else hostname); scalar exports stay out."""
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )

    output_hosts = inventory["meta"]["output_hosts"]
    assert output_hosts["web_instances"] == ["52.10.0.10", "web-2.example.com"]
    assert output_hosts["db_endpoints"] == ["10.0.2.20", "10.0.2.21"]
    assert output_hosts["cache_addresses"] == ["10.0.3.30"]
    # Scalars describe the stack, not hosts - they never became records.
    assert "region" not in output_hosts
    assert "instance_count" not in output_hosts


def _ansible_spec(selector: str) -> dict:
    return {
        "components": [
            {"id": "infra", "tool": "opentofu", "resources": []},
            {
                "id": "webcfg",
                "tool": "ansible",
                "targets": {"from_component": "infra", "selector": selector},
            },
        ]
    }


def test_build_target_refs_maps_selector_to_hosts_without_a_workspace(
    applied_workspace: Path,
) -> None:
    """No ``work_dir``: the guarded R2 name-token path still resolves
    ``aws_instance.web[0]`` against the ``web_instances`` export."""
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )

    refs = cm_inventory.build_target_refs(inventory, _ansible_spec("aws_instance.web[0]"))

    assert refs == {"aws_instance.web": ["52.10.0.10", "web-2.example.com"]}


def test_build_target_refs_uses_expression_bodies_when_present(tmp_path: Path) -> None:
    """With ``.tf`` sources, R1 expression refs win: the selector resolves via
    the referencing output body, not merely a similar name."""
    (tmp_path / "outputs.tf").write_text(
        'output "web_public_ips" {\n'
        "  value = aws_instance.web[*].public_ip\n"
        "}\n",
        encoding="utf-8",
    )
    inventory = {
        "meta": {"output_hosts": {"web_public_ips": ["52.10.0.10"], "other": ["h"]}}
    }

    refs = cm_inventory.build_target_refs(
        inventory, _ansible_spec("aws_instance.web"), work_dir=str(tmp_path)
    )

    assert refs == {"aws_instance.web": ["52.10.0.10"]}


def test_build_target_refs_omits_unresolvable_selectors(applied_workspace: Path) -> None:
    """Honesty rule: a selector that matches nothing is OMITTED, never invented."""
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )

    refs = cm_inventory.build_target_refs(inventory, _ansible_spec("aws_vpc.main"))

    assert refs == {}


@pytest.mark.parametrize("junk", [None, "", "plain string", 7, [], "not-json{"])
def test_build_target_refs_tolerates_junk_specs(junk: object) -> None:
    """Parse-tolerance contract: junk/None specs degrade to ``{}``, never raise."""
    inventory = {"meta": {"output_hosts": {"web_instances": ["52.10.0.10"]}}}

    assert cm_inventory.build_target_refs(inventory, junk) == {}


def test_build_target_refs_accepts_a_json_string_spec(applied_workspace: Path) -> None:
    """Persisted ``refined_spec`` columns arrive as JSON strings; both shapes work."""
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )

    refs = cm_inventory.build_target_refs(
        inventory, json.dumps(_ansible_spec("aws_instance.web"))
    )

    assert refs == {"aws_instance.web": ["52.10.0.10", "web-2.example.com"]}


def test_build_target_refs_survives_a_missing_or_broken_inventory() -> None:
    """An inventory without ``meta.output_hosts`` yields no hosts - ``{}``."""
    spec = _ansible_spec("aws_instance.web")

    assert cm_inventory.build_target_refs({}, spec) == {}
    assert cm_inventory.build_target_refs(None, spec) == {}


def test_build_target_refs_warns_when_declared_selectors_resolve_to_nothing(
    applied_workspace: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Q1 decision: composite runs whose declared selectors resolve to nothing
    log at WARNING (honesty made visible) - and never fail."""
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )

    with caplog.at_level("WARNING", logger="services.cm_inventory"):
        refs = cm_inventory.build_target_refs(inventory, _ansible_spec("aws_vpc.main"))

    assert refs == {}
    assert any(
        "resolved to nothing" in record.message for record in caplog.records
    ), "the degradation must be visible at WARNING"


def test_build_target_refs_is_quiet_when_no_selector_is_declared(
    applied_workspace: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A legacy/spec-less run declares nothing: no warning, ``{}`` (no noise)."""
    inventory = cm_inventory.build_inventory(
        cm_inventory.extract_outputs(str(applied_workspace))
    )

    with caplog.at_level("WARNING", logger="services.cm_inventory"):
        refs = cm_inventory.build_target_refs(inventory, {"resources": []})

    assert refs == {}
    assert not any("resolved to nothing" in record.message for record in caplog.records)

# SPDX-License-Identifier: MPL-2.0
"""F2.7 Layer-B PARSERS - pure functions over CM tool output, no I/O whatsoever.

``services/drift/cm_events.py`` splits the same way :mod:`services.drift.events`
does: a PURE half (tool output -> verdict + attributed entries, plus fact deltas)
and a CONTAINED persistence half (exercised by ``test_drift_cm_recording.py``).
This file covers the former, which is the half worth exhausting: three different
vendors' human-readable output, scraped best-effort, so the behaviour on partial,
mislabelled and hostile input IS the specification.

Fixtures are string constants shaped like what the tools really print (chef
InSpec JSON + why-run log, bolt noop, puppet agent noop, ansible check+diff).
Every assertion states what the OUTPUT MEANS - especially ``advisory_only``, the
one field that separates a MEASUREMENT from a PREDICTION.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_cm_parsers.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift import cm_events  # noqa: E402
from services.drift.scheduler import (  # noqa: E402
    CLASSIFICATION_DRIFT_DETECTED,
    CLASSIFICATION_FAILED,
    CLASSIFICATION_IN_SYNC,
)


# ---------------------------------------------------------------------------
# Fixtures (shapes the tools actually emit)
# ---------------------------------------------------------------------------

#: InSpec report with MIXED results: one control passed, one failed. The
#: profile-nested layout is the one a multi-profile scan produces.
INSPEC_REPORT = json.dumps(
    {
        "version": "7.0.0",
        "profiles": [
            {
                "name": "cis_linux",
                "controls": [
                    {
                        "id": "cis-1.1.1",
                        "results": [
                            {"control_id": "cis-1.1.1", "status": "passed", "code_desc": "perm"}
                        ],
                    },
                    {
                        "id": "cis-1.1.2",
                        "results": [
                            {"control_id": "cis-1.1.2", "status": "failed", "code_desc": "owner"}
                        ],
                    },
                ],
            }
        ],
        "statistics": {"duration": 1.42, "controls": {"passed": 1, "failed": 1}},
    }
)

#: Flat reporter layout: status lives on the CONTROL, not on its results.
INSPEC_FLAT_REPORT = json.dumps(
    {"controls": [{"id": "ssh-root", "status": "failed"}, {"id": "ssh-agent", "status": "passed"}]}
)

#: A why-run client run. Chef announces what it WOULD do; nothing is measured.
CHEF_WHY_RUN = """Chef Client 19.1.63 (arm64 linux)
Starting Chef Client, version 19.1.63
Running in why-run mode
resolving cookbooks for run list: ["base::hardening"]
* recipe[base::hardening] action nothing
* package[htop] action install would be updated
* file[/etc/motd] action create will be created
* user[deploy] action remove would be deleted
Chef Client finished, 0/4 resources updated in 3.11 seconds
"""

#: A why-run run that announced NOTHING - a real clean bill of health.
CHEF_WHY_RUN_CLEAN = """Starting Chef Client, version 19.1.63
Running in why-run mode
Chef Client finished, 0/4 resources updated in 1.02 seconds
"""

#: ``bolt plan show --noop`` result block.
BOLT_NOOP = """Started on web01.example.com...
Running plan iacgenie_show in noop mode (run 1)
Planned tasks:
  Task show => Succeeded
Changes:
  File[/etc/motd]: content changed '{md5}aaa' to '{md5}bbb'
  Package[nginx]: ensure changed 'present' to 'latest'
  User[bob]: ensure: returns: present, should => absent
Successful plan on 1 node
"""

#: A bolt noop that changed nothing.
BOLT_NOOP_CLEAN = """Started on web01.example.com...
Running plan iacgenie_show in noop mode (run 1)
Nothing to change
Successful plan on 1 node
"""

#: ``puppet`` agent noop transactions: catalog paths nest brackets, and the
#: resource is the INNERMOST pair - never the stage.
PUPPET_AGENT_NOOP = """Notice: Compiled catalogue for configuration test (12 resources)
Notice: /Stage[main]/Base::Hardening/File[/etc/motd]/content: content changed '{md5}aaa' to '{md5}bbb'
Notice: /Stage[main]/Base::Hardening/Cron[cleanup]/minute: defined '0' as '*/5'
Notice: /Stage[main]/Base::Hardening/Package[legacy]: ensure: returns: present, should => absent
Notice: Applied catalogue in 0.42 seconds
Changed 3 resources:
"""

#: ``ansible-playbook --check --diff`` output: recap, changed hosts, two diffs
#: (one modification, one file appearing from nowhere).
ANSIBLE_CHECK_DIFF = """PLAY [configure sshd] *********************************************************

TASK [harden sshd_config] *****************************************************
changed: [web01, web02]

--- before:/etc/ssh/sshd_config
+++ after:/etc/ssh/sshd_config
@@ -10,6 +10,7 @@
-PermitRootLogin yes
+PermitRootLogin no
+MaxAuthTries 3

--- /dev/null
+++ b/etc/motd
@@ -0,0 +1,2 @@
+Welcome to iacgenie-managed hosts

PLAY RECAP *********************************************************************
web01                       : ok=3    changed=2    unreachable=0    failed=0
"""

#: A check run that changed nothing but reached every host.
ANSIBLE_CHECK_CLEAN = """PLAY [configure sshd] *********************************************************
PLAY RECAP *********************************************************************
web01                       : ok=3    changed=0    unreachable=0    failed=0
"""

#: Reachable-count lies: nodes nobody spoke to invalidate the verdict.
ANSIBLE_UNREACHABLE = """PLAY [configure sshd] *********************************************************
PLAY RECAP *********************************************************************
web01                       : ok=1    changed=0    unreachable=2    failed=0
"""

#: Output no adapter can read. The floor, not silence.
GARBAGE_SAMPLES = (
    "",
    "   ",
    "Segmentation fault (core dumped)",
    "!!! not even close to any grammar !!!",
    '{"truncated": ',
    "[[[",
)


def _addresses(entries: List[Dict[str, Any]]) -> List[Any]:
    return [entry["resource_address"] for entry in entries]


def _actions(entries: List[Dict[str, Any]]) -> List[Any]:
    return [entry["action"] for entry in entries]


# ---------------------------------------------------------------------------
# Registry hygiene
# ---------------------------------------------------------------------------


def test_registry_maps_every_supported_cm_type_onto_a_classifier():
    """One map, three vendors - and it agrees with the source vocabulary."""
    assert set(cm_events.CLASSIFY_BY_SOURCE) == {"chef", "puppet", "ansible"}
    assert cm_events.CLASSIFY_BY_SOURCE["chef"] is cm_events.classify_chef
    assert cm_events.CLASSIFY_BY_SOURCE["puppet"] is cm_events.classify_puppet
    assert cm_events.CLASSIFY_BY_SOURCE["ansible"] is cm_events.classify_ansible
    assert set(cm_events.SOURCE_BY_CM_TYPE) == set(cm_events.CLASSIFY_BY_SOURCE)
    assert set(cm_events.SOURCE_BY_CM_TYPE.values()) == {
        cm_events.SOURCE_CHEF,
        cm_events.SOURCE_PUPPET,
        cm_events.SOURCE_ANSIBLE,
    }
    assert cm_events.SCAN_LAYER_B == "b"


@pytest.mark.parametrize("classifier", list(cm_events.CLASSIFY_BY_SOURCE.values()))
@pytest.mark.parametrize("sample", GARBAGE_SAMPLES)
def test_no_classifier_raises_on_any_input(classifier, sample):
    """Never raises - a scraper that crashes takes the whole lane down."""
    classification, entries = classifier(sample)
    assert classification in {
        CLASSIFICATION_DRIFT_DETECTED,
        CLASSIFICATION_IN_SYNC,
        CLASSIFICATION_FAILED,
    }
    assert isinstance(entries, list)


@pytest.mark.parametrize("classifier", list(cm_events.CLASSIFY_BY_SOURCE.values()))
def test_classifiers_accept_none_and_non_strings(classifier):
    """Absent output is a legitimate input, not a programming error."""
    for value in (None, 123, object(), b"bytes"):
        classification, entries = classifier(value)  # type: ignore[arg-type]
        assert classification == CLASSIFICATION_DRIFT_DETECTED
        assert entries == []


# ---------------------------------------------------------------------------
# chef
# ---------------------------------------------------------------------------


def test_inspec_report_scores_each_failed_control():
    classification, entries = cm_events.classify_chef(INSPEC_REPORT)

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert _addresses(entries) == ["control:cis-1.1.2"]
    assert _actions(entries) == ["update"]
    assert entries[0]["changes"] == [{"attribute": "status", "before": "passed", "after": "failed"}]
    # A control that BREACHED an assertion measured something concrete.
    assert entries[0]["advisory_only"] is False


def test_inspec_flat_layout_reads_the_controls_own_status():
    """Reporters disagree about who carries the verdict; both spellings count."""
    classification, entries = cm_events.classify_chef(INSPEC_FLAT_REPORT)

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert _addresses(entries) == ["control:ssh-root"]


def test_clean_inspec_report_is_in_sync_not_a_floor():
    """Parsed AND healthy is a real answer, not an unreadable one."""
    clean = json.dumps({"controls": [{"id": "ok-1", "status": "passed"}]})

    assert cm_events.classify_chef(clean) == (CLASSIFICATION_IN_SYNC, [])


def test_json_without_control_structure_hits_the_aggregate_floor():
    """Unreadable output must not masquerade as 'nothing drifted'."""
    classification, entries = cm_events.classify_chef(json.dumps({"hello": "world"}))

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert entries == []


def test_why_run_announcements_are_advisory_everywhere():
    """Chef engineering stance: why-run SIMULATES, it does not prove."""
    classification, entries = cm_events.classify_chef(CHEF_WHY_RUN)

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert _addresses(entries) == ["package[htop]", "file[/etc/motd]", "user[deploy]"]
    assert _actions(entries) == ["update", "create", "delete"]
    assert all(entry["advisory_only"] is True for entry in entries)


def test_why_run_that_changed_nothing_is_in_sync():
    classification, entries = cm_events.classify_chef(CHEF_WHY_RUN_CLEAN)

    assert (classification, entries) == (CLASSIFICATION_IN_SYNC, [])


def test_plain_converge_log_is_unreadable_and_falls_back():
    """A converge log is not a verify signal; saying so loudly beats guessing."""
    classification, entries = cm_events.classify_chef(
        "Chef Client finished, 3/12 resources updated in 40.2 seconds"
    )

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert entries == []


# ---------------------------------------------------------------------------
# puppet
# ---------------------------------------------------------------------------


def test_bolt_noop_attributes_each_changed_resource():
    classification, entries = cm_events.classify_puppet(BOLT_NOOP)

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert _addresses(entries) == ["File[/etc/motd]", "Package[nginx]", "User[bob]"]
    assert _actions(entries) == ["update", "update", "delete"]
    # Noop is computed from the LIVE system's properties: a truthful simulation.
    assert all(entry["advisory_only"] is False for entry in entries)


def test_bolt_noop_keeps_the_property_delta_when_the_tool_offered_one():
    _, entries = cm_events.classify_puppet(BOLT_NOOP)

    assert entries[0]["changes"] == [
        {"attribute": "content", "before": "{md5}aaa", "after": "{md5}bbb"}
    ]
    assert entries[2]["changes"] == [
        {"attribute": "ensure", "before": "present", "after": "absent"}
    ]


def test_puppet_catalog_address_is_the_innermost_resource():
    """/Stage[main]/.../File[/etc/motd] is about the FILE, not the stage."""
    classification, entries = cm_events.classify_puppet(PUPPET_AGENT_NOOP)

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert _addresses(entries) == ["File[/etc/motd]", "Cron[cleanup]", "Package[legacy]"]
    assert _actions(entries) == ["update", "update", "delete"]
    assert entries[1]["changes"] == [{"attribute": "property", "before": "0", "after": "*/5"}]


def test_bolt_noop_with_no_changes_is_in_sync():
    assert cm_events.classify_puppet(BOLT_NOOP_CLEAN) == (CLASSIFICATION_IN_SYNC, [])


def test_puppet_tally_without_attributable_lines_falls_back():
    """The tool counted changes it did not spell out: record SOMETHING."""
    classification, entries = cm_events.classify_puppet("noop run finished\nChanged 3 resources:\n")

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert entries == []


# ---------------------------------------------------------------------------
# ansible
# ---------------------------------------------------------------------------


def test_ansible_harvests_diffs_and_changed_hosts():
    classification, entries = cm_events.classify_ansible(ANSIBLE_CHECK_DIFF)

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert "host:web01" in _addresses(entries)
    assert "host:web02" in _addresses(entries)
    assert "/etc/ssh/sshd_config" in _addresses(entries)
    assert "etc/motd" in _addresses(entries)
    assert all(entry["advisory_only"] is False for entry in entries)


def test_ansible_diff_actions_follow_the_shape_of_the_patch():
    _, entries = cm_events.classify_ansible(ANSIBLE_CHECK_DIFF)
    by_path = {entry["resource_address"]: entry for entry in entries}

    modified = by_path["/etc/ssh/sshd_config"]
    assert modified["action"] == "update"
    assert modified["changes"] == [{"attribute": "diff_lines", "before": "-1", "after": "+2"}]

    newborn = by_path["etc/motd"]
    assert newborn["action"] == "create"
    assert newborn["changes"] == [{"attribute": "diff_lines", "before": "-0", "after": "+1"}]


def test_ansible_host_aggregates_carry_no_fabricated_deltas():
    """A task result says 'these hosts moved'; it does not say HOW."""
    _, entries = cm_events.classify_ansible(ANSIBLE_CHECK_DIFF)
    hosts = [entry for entry in entries if str(entry["resource_address"]).startswith("host:")]

    assert len(hosts) == 2
    assert all(entry["action"] == "update" for entry in hosts)
    assert all(entry["changes"] == [] for entry in hosts)


def test_ansible_clean_recap_is_in_sync():
    assert cm_events.classify_ansible(ANSIBLE_CHECK_CLEAN) == (CLASSIFICATION_IN_SYNC, [])


def test_unreachable_hosts_make_the_verdict_unsound_rather_than_quiet():
    """Claiming 'in_sync' about machines nobody spoke to would be a lie."""
    classification, entries = cm_events.classify_ansible(ANSIBLE_UNREACHABLE)

    assert classification == CLASSIFICATION_FAILED
    assert entries == []


def test_ansible_recap_reporting_changes_without_a_diff_falls_back():
    classification, entries = cm_events.classify_ansible(
        "PLAY RECAP *****\nweb01 : ok=3 changed=1 unreachable=0 failed=0\n"
    )

    assert classification == CLASSIFICATION_DRIFT_DETECTED
    assert entries == []


# ---------------------------------------------------------------------------
# fact deltas
# ---------------------------------------------------------------------------


def test_fact_delta_flattens_nested_mappings_to_dotted_paths():
    entries = cm_events.compute_fact_delta(
        {"network": {"interfaces": {"eth0": {"mtu": 1500}}}},
        {"network": {"interfaces": {"eth0": {"mtu": 9001}}}},
    )

    assert _addresses(entries) == ["fact:network.interfaces.eth0.mtu"]
    assert entries[0]["action"] == "update"
    assert entries[0]["changes"] == [
        {"attribute": "network.interfaces.eth0.mtu", "before": "1500", "after": "9001"}
    ]
    assert entries[0]["advisory_only"] is False


def test_fact_delta_reports_added_removed_and_changed():
    entries = cm_events.compute_fact_delta(
        {"kept": "same", "changed": "old", "gone": "bye"},
        {"kept": "same", "changed": "new", "added": "hi"},
    )

    by_action = {entry["action"]: entry["resource_address"] for entry in entries}
    assert by_action == {"delete": "fact:gone", "update": "fact:changed", "create": "fact:added"}
    assert "fact:kept" not in by_action.values()


def test_fact_delta_compares_lists_by_repr_and_types_are_never_inferred():
    entries = cm_events.compute_fact_delta({"ports": [80, 443]}, {"ports": ["80", "443"]})

    assert entries == []  # rendered identically: no drift the tools did not report

    changed = cm_events.compute_fact_delta({"ports": [80]}, {"ports": [80, 443]})
    assert changed[0]["action"] == "update"
    assert changed[0]["changes"][0]["before"] == "['80']"


def test_fact_delta_survives_missing_and_malformed_inputs():
    assert cm_events.compute_fact_delta(None, None) == []
    assert cm_events.compute_fact_delta({}, {}) == []
    assert len(cm_events.compute_fact_delta({"a": 1}, {"a": 2})) == 1


def test_fact_delta_depth_ceiling_stops_pathological_nesting():
    deep_before = {"l1": {"l2": {"l3": {"l4": {"l5": "deep"}}}}}
    deep_after = {"l1": {"l2": {"l3": {"l4": {"l5": "different"}}}}}

    entries = cm_events.compute_fact_delta(deep_before, deep_after)

    # Beyond FACT_MAX_DEPTH the subtree is compared WHOLE, so the change is
    # still reported - just at the granularity where truncation happened.
    assert len(entries) == 1
    assert entries[0]["action"] == "update"
    assert entries[0]["resource_address"].startswith("fact:l1.")


def test_entry_shape_is_a_superset_of_the_layer_a_shape():
    """Every entry carries the four members the recorder reads."""
    _, entries = cm_events.classify_ansible(ANSIBLE_CHECK_DIFF)

    for entry in entries:
        assert set(entry) == {"resource_address", "action", "changes", "advisory_only"}
        assert isinstance(entry["changes"], list)

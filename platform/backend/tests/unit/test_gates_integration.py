# SPDX-License-Identifier: MPL-2.0
"""F7.4 G1/G2 gates — REAL docker integration (marked slow; opt-in).

These tests exercise the FULL engine path — ToolLauncher → ``docker run``
against the pinned ``iacgenie-runner-base`` image → conftest 0.71 judging the
committed bootstrap bundle → trivy 0.77 cross-check → checkov cross-check —
against fixture stacks that violate (and comply with) the baseline/strict
policies, plus the cm-ansible image for the G1 ansible-lint leg (F7.4-
followup: ansible-lint + checkov are now PROVISIONED in the runner images,
so neither check may SKIP or announce a degradation any more).

Skipped automatically when docker or the runner image is unavailable, so the
default suite stays hermetic. Run explicitly with::

    cd platform/backend && python3 -m pytest tests/unit/test_gates_integration.py -q -m slow
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.gates import gate_runner as gr  # noqa: E402
from services.gates.models import Verdict  # noqa: E402

BAD_STACK = '''
variable "region" {
  default = "eu-north-1"
}

provider "aws" {
  region = var.region
}

resource "aws_s3_bucket" "assets" {
  bucket = "acme-assets"
}

resource "aws_ebs_volume" "data" {
  size = 20
}

resource "aws_db_instance" "app" {
  identifier        = "app-db"
  allocated_storage = 50
}

resource "aws_security_group_rule" "ssh_world" {
  type        = "ingress"
  from_port   = 22
  to_port     = 22
  cidr_blocks = ["0.0.0.0/0"]
}

resource "aws_instance" "untagged" {
  ami           = "ami-0123456789abcdef0"
  instance_type = "t3.medium"
}
'''

GOOD_STACK = '''
provider "aws" {
  region = "us-east-1"
}

resource "aws_s3_bucket" "assets" {
  bucket = "acme-assets-good"
}

resource "aws_s3_bucket_server_side_encryption_configuration" "assets_enc" {
  bucket = aws_s3_bucket.assets.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "aws:kms"
    }
  }
}

resource "aws_ebs_volume" "data" {
  size      = 20
  encrypted = true
}

resource "aws_db_instance" "app" {
  identifier        = "app-db"
  allocated_storage = 50
  storage_encrypted = true

  tags = {
    Name        = "app-db"
    Environment = "prod"
  }
}
'''


def _docker_ready(base_image: str) -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            return False
        proc = subprocess.run(["docker", "image", "inspect", base_image], capture_output=True, text=True, timeout=20)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def base_image() -> str:
    image = gr.runner_images()["base"]
    if not _docker_ready(image):
        pytest.skip(f"docker daemon or runner image '{image}' unavailable — integration gates need both")
    return image


@pytest.fixture(scope="module")
def ansible_image() -> str:
    """cm-ansible image — needed by the G1 ansible-lint leg (F7.4-followup)."""
    image = gr.runner_images()["ansible"]
    if not _docker_ready(image):
        pytest.skip(f"docker daemon or runner image '{image}' unavailable — build it with scripts/build-runner-images.sh --only cm-ansible")
    return image


@pytest.fixture()
def bad_ws(tmp_path):
    ws = tmp_path / "bad"
    ws.mkdir()
    (ws / "main.tf").write_text(BAD_STACK)
    return ws


@pytest.fixture()
def good_ws(tmp_path):
    ws = tmp_path / "good"
    ws.mkdir()
    (ws / "main.tf").write_text(GOOD_STACK)
    return ws


PLAYBOOK = """---
- name: Demo playbook
  hosts: localhost
  gather_facts: false

  tasks:
    - name: Say hello
      ansible.builtin.debug:
        msg: hello
"""


@pytest.fixture()
def ansible_ws(tmp_path):
    ws = tmp_path / "ansible-ws"
    ws.mkdir()
    (ws / "site.yml").write_text(PLAYBOOK)
    return ws


def _check(report, name):
    matches = [c for c in report.checks if c.check == name]
    assert matches, f"check '{name}' missing from {report.gate} report"
    return matches[0]


class TestRealGates:
    def test_bad_stack_fails_g2_with_explainable_denials(self, base_image, bad_ws, monkeypatch):
        # G1 tofu validate would need provider downloads; force kinds to a
        # family absent from the fixture so G1 SKIPs and G2 is the subject.
        monkeypatch.setenv("IACGENIE_GATES_ALLOW_LOCAL", "0")
        reports = gr.run_gates(bad_ws, kinds=["puppet"])
        g1, g2 = reports
        assert g1.verdict is Verdict.SKIP  # no puppet manifests, honestly reported

        conftest = _check(g2, "conftest")
        assert conftest.verdict is Verdict.FAIL
        messages = " | ".join(r.message for r in conftest.reasons)
        # baseline bundle denials, verbatim from the policies repo:
        assert "aws_s3_bucket.assets has no server-side encryption" in messages
        assert "aws_ebs_volume.data is not encrypted" in messages
        assert "aws_db_instance.app does not encrypt storage" in messages
        assert "ssh_world exposes sensitive port(s) 22-22" in messages
        assert "eu-north-1" in messages and "allow-list" in messages
        # reproducibility metadata: which bundle version judged this?
        assert conftest.meta["bundle"] == "baseline"
        assert conftest.meta["bundle_version"]

        trivy = _check(g2, "trivy_config")
        assert trivy.verdict is Verdict.FAIL  # independent cross-check agrees
        assert trivy.meta.get("severity_counts", {}).get("HIGH", 0) >= 1

        checkov = _check(g2, "checkov")
        # F7.4-followup: checkov is PROVISIONED in iacgenie-runner-base — the
        # verdict must come from a real run, never the provisioning-gap SKIP.
        assert checkov.verdict is not Verdict.SKIP
        assert checkov.verdict is not Verdict.ERROR
        summary = checkov.meta.get("failed_passed_summary") or {}
        assert summary, "checkov ran but produced no failed/passed summary meta"
        assert checkov.verdict is Verdict.FAIL  # the bad stack trips checkov too
        assert summary.get("failed_checks", 0) >= 1

    def test_strict_bundle_selected_for_security_severity(self, base_image, bad_ws, monkeypatch):
        monkeypatch.setenv("IACGENIE_GATES_ALLOW_LOCAL", "0")
        _, g2 = gr.run_gates(bad_ws, kinds=["puppet"], severity="high")
        conftest = _check(g2, "conftest")
        assert conftest.meta["bundle"] == "strict"
        messages = " | ".join(r.message for r in conftest.reasons)
        assert "IMDSv2" in messages  # strict-only hardening rule fired
        assert "missing required tags" in messages

    def test_good_stack_gets_no_policy_denials(self, base_image, good_ws, monkeypatch):
        monkeypatch.setenv("IACGENIE_GATES_ALLOW_LOCAL", "0")
        _, g2 = gr.run_gates(good_ws, kinds=["puppet"])
        conftest = _check(g2, "conftest")
        assert conftest.verdict in (Verdict.PASS, Verdict.WARN)
        assert not any("no server-side encryption" in r.message for r in conftest.reasons)
        assert not any("is not encrypted" in r.message for r in conftest.reasons)
        # F7.4-followup: checkov must RUN (not SKIP) on the compliant stack too
        checkov = _check(g2, "checkov")
        assert checkov.verdict is not Verdict.SKIP
        assert checkov.verdict is not Verdict.ERROR


class TestRealGatesAnsible:
    """G1 ansible leg — ansible-lint PROVISIONED in cm-ansible (F7.4-followup).

    Before the followup the check honestly degraded to
    ``ansible-playbook --syntax-check`` and announced it via
    ``meta={"mode": "syntax-check-fallback", "note": ...}``. With the binary
    baked into the image the engine picks ansible-lint up automatically —
    no gate-engine code changed — and the mode/meta must prove it.
    """

    def test_ansible_judged_by_ansible_lint_without_degradation(self, ansible_image, ansible_ws, monkeypatch):
        monkeypatch.setenv("IACGENIE_GATES_ALLOW_LOCAL", "0")
        reports = gr.run_gates(ansible_ws, kinds=["ansible"])
        g1, _g2 = reports

        chk = _check(g1, "ansible_lint")
        assert chk.verdict is not Verdict.SKIP
        assert chk.verdict is not Verdict.ERROR
        assert chk.tool == "ansible-lint"
        assert chk.meta.get("mode") == "ansible-lint"
        # the degradation note belonged to the fallback path only
        assert "note" not in chk.meta
        assert chk.meta.get("playbooks") == ["site.yml"]
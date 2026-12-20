# SPDX-License-Identifier: MPL-2.0
"""P1a session security scan — hermetic unit tests (no docker, no network).

Mirrors ``tests/unit/test_gates.py`` conventions: a scripted FakeLauncher
monkeypatched onto :mod:`services.gates.session_scan`, captured real-world
scanner JSON shapes (trivy 0.77 config report, checkov summary), and the
cache reset between tests so ordering never matters.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_session_scan.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.gates import session_scan  # noqa: E402
from services.gates.executors import CommandOutcome  # noqa: E402
from services.gates.gate_runner import GateInputError  # noqa: E402
from services.gates.launcher import ToolMissing  # noqa: E402


# ---------------------------------------------------------------------------
# Captured real-world output fixtures
# ---------------------------------------------------------------------------

TRIVY_CLEAN_JSON = json.dumps(
    {
        "SchemaVersion": 2,
        "Trivy": {"Version": "0.77.0"},
        "Results": [
            {
                "Target": "/workspace/main.tf",
                "Class": "config",
                "Type": "terraform",
                "Misconfigurations": [],
            }
        ],
    }
)

# Extended shape of the captured trivy 0.77 report from test_gates.py: some
# Misconfigurations carry StartLine/EndLine ints, others omit them entirely.
TRIVY_FINDINGS_JSON = json.dumps(
    {
        "SchemaVersion": 2,
        "Trivy": {"Version": "0.77.0"},
        "Results": [
            {
                "Target": "/workspace/main.tf",
                "Class": "config",
                "Type": "terraform",
                "Misconfigurations": [
                    {
                        "ID": "AWS-0026",
                        "Title": "EBS volumes must be encrypted",
                        "Message": "EBS volume is not encrypted.",
                        "Resolution": "Enable encryption of EBS volumes",
                        "Severity": "HIGH",
                        "PrimaryURL": "https://avd.aquasec.com/misconfig/aws-0026",
                        "StartLine": 5,
                        "EndLine": 9,
                        "Status": "FAIL",
                    },
                    {
                        "ID": "AWS-0001",
                        "Title": "Ensure MFA removal",
                        "Message": "MFA is not enabled.",
                        "Severity": "MEDIUM",
                        "Status": "FAIL",
                    },
                    {
                        "ID": "AWS-0999",
                        "Title": "Informational only",
                        "Severity": "LOW",
                        "Status": "FAIL",
                    },
                ],
            }
        ],
    }
)

CHECKOV_CLEAN_JSON = json.dumps(
    {
        "results": {
            "failed_checks": [],
            "passed_checks_count": 42,
            "failed_checks_count": 0,
        },
        "summary": {"failed_checks": 0, "passed_checks": 42},
    }
)

CHECKOV_FAILED_JSON = json.dumps(
    {
        "results": {
            "failed_checks": [
                {
                    "check_id": "CKV_AWS_26",
                    "check_name": "Ensure S3 bucket has server side encryption enabled",
                    "filePath": "/workspace/s3.tf",
                    "file_line_range": [7, 15],
                    "line_number": 7,
                    "severity": "MEDIUM",
                    "check_result": {"result_encoding": "s3_bucket.s3_bucket does not have server side encryption"},
                    "guideline": "https://www.checkov.io/guidelines/CKV_AWS_26",
                },
                {
                    # No line_number, no severity, no filePath — exercises every
                    # fallback (severity fails closed to HIGH; line stays None).
                    "check_id": "CKV2_AWS_5",
                    "check_name": "Ensure SG is not attached to an EC2 instance",
                    "check_result": {"result_encoding": ""},
                },
            ],
            "passed_checks_count": 40,
            "failed_checks_count": 2,
        }
    }
)


def outcome(exit_code, stdout: str = "", stderr: str = "", *, error=None, timed_out: bool = False) -> CommandOutcome:
    return CommandOutcome(argv=["x"], exit_code=exit_code, stdout=stdout, stderr=stderr, error=error, timed_out=timed_out, duration_ms=5)


def _trivy_json(entries, *, version="0.77.0", target="/workspace/main.tf") -> str:
    return json.dumps(
        {
            "SchemaVersion": 2,
            "Trivy": {"Version": version},
            "Results": [{"Target": target, "Class": "config", "Type": "terraform", "Misconfigurations": entries}],
        }
    )


def _trivy_entry(check_id: str, severity: str, *, start_line=None) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"ID": check_id, "Title": f"Title for {check_id}", "Message": f"{check_id} body", "Severity": severity}
    if start_line is not None:
        entry["StartLine"] = start_line
        entry["EndLine"] = start_line + 1
    return entry


def _checkov_json(severity: str = "HIGH", *, line_number=None) -> str:
    entry: Dict[str, Any] = {
        "check_id": "CKV_AWS_26",
        "check_name": "Ensure S3 bucket has server side encryption enabled",
        "filePath": "/workspace/s3.tf",
        "check_result": {"result_encoding": "missing encryption"},
    }
    if severity:
        entry["severity"] = severity
    if line_number is not None:
        entry["line_number"] = line_number
    return json.dumps({"results": {"failed_checks": [entry], "passed_checks_count": 1, "failed_checks_count": 1}})


CLEAN_SCRIPT = {"trivy": outcome(0, TRIVY_CLEAN_JSON), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}


# ---------------------------------------------------------------------------
# Scripted launcher harness (mirrors test_gates.py FakeLauncher)
# ---------------------------------------------------------------------------


class FakeLauncher:
    """Stand-in for ToolLauncher: scripts outcomes/raises per tool name."""

    def __init__(self, workspace, *, allow_local=True, policies=None, script=None):
        self.workspace = Path(workspace)
        self.allow_local = allow_local
        self.policies = policies
        self.script: Dict[str, Any] = script or {}
        self.calls: List[Dict[str, Any]] = []

    def launch(self, *, tool, image, argv, timeout_s, **kwargs):
        self.calls.append({"tool": tool, "image": image, "argv": list(argv), "timeout_s": timeout_s})
        behaviour = self.script.get(tool)
        if behaviour is None:
            raise AssertionError(f"unexpected launch of {tool}")
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour


def _install_fake_launcher(monkeypatch, script):
    holder: Dict[str, Any] = {"launchers": []}

    def factory(workspace, *, allow_local=True, policies=None):
        launcher = FakeLauncher(workspace, allow_local=allow_local, policies=policies, script=script)
        holder["launchers"].append(launcher)
        return launcher

    monkeypatch.setattr(session_scan, "ToolLauncher", factory)
    monkeypatch.setattr(session_scan, "runner_images", lambda: {"base": "img:1", "ansible": "img-a:1", "puppet": "img-p:1"})
    return holder


@pytest.fixture()
def tf_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "main.tf").write_text('provider "aws" {\n  region = "us-east-1"\n}\n')
    return ws


@pytest.fixture(autouse=True)
def _reset_scan_cache():
    session_scan.clear_scan_cache()
    yield
    session_scan.clear_scan_cache()


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_clean_pass_with_meta(self, monkeypatch, tf_workspace):
        holder = _install_fake_launcher(monkeypatch, CLEAN_SCRIPT)
        result = session_scan.run_session_security_scan(tf_workspace)
        assert result.verdict == "pass"
        assert result.findings == []
        assert result.meta["trivy_version"] in ("0.77.0", session_scan._scanner_versions()[0])
        assert result.meta["checkov_version"] == session_scan._scanner_versions()[1]
        assert result.meta["duration_s"] >= 0
        assert result.meta["cache_hit"] is False
        assert result.meta["workspace"] == str(tf_workspace.resolve())
        assert result.meta["images"]["base"] == "img:1"
        assert result.meta["skipped"] == []
        payload = json.dumps(result.to_dict())  # must be JSON-clean
        assert json.loads(payload)["verdict"] == "pass"
        assert len(holder["launchers"]) == 1
        tools = [call["tool"] for call in holder["launchers"][0].calls]
        assert tools == ["trivy", "checkov"]  # trivy first, then checkov

    def test_findings_normalized(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, TRIVY_FINDINGS_JSON), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        trivy_findings = [f for f in result.findings if f.scanner == "trivy"]
        assert len(trivy_findings) == 3
        aws26 = [f for f in trivy_findings if f.check_id == "AWS-0026"][0]
        assert aws26.severity == "HIGH"
        assert aws26.file == "main.tf"  # leading /workspace/ stripped
        assert aws26.line == 5  # from StartLine
        assert "AWS-0026" in aws26.message and "EBS volume is not encrypted." in aws26.message
        checkov_findings = [f for f in result.findings if f.scanner == "checkov"]
        assert checkov_findings == []

    def test_line_fallbacks_are_none(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, TRIVY_FINDINGS_JSON), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        by_id = {f.check_id: f for f in result.findings}
        assert by_id["AWS-0001"].line is None  # no StartLine in the raw report
        assert by_id["AWS-0999"].line is None
        assert result.severity_counts == {"HIGH": 1, "MEDIUM": 1, "LOW": 1}

    def test_checkov_findings_normalized(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, TRIVY_CLEAN_JSON), "checkov": outcome(1, CHECKOV_FAILED_JSON)}
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        by_id = {f.check_id: f for f in result.findings}
        ckv = by_id["CKV_AWS_26"]
        assert ckv.scanner == "checkov"
        assert ckv.file == "s3.tf"  # leading /workspace/ stripped
        assert ckv.line == 7  # from line_number
        assert ckv.severity == "MEDIUM"
        fallback = by_id["CKV2_AWS_5"]
        assert fallback.line is None  # no line_number, no file_line_range
        assert fallback.file is None  # no filePath at all
        assert fallback.severity == "HIGH"  # absent severity fails closed to HIGH

    def test_empty_results_pass(self, monkeypatch, tf_workspace):
        script = {
            "trivy": outcome(0, json.dumps({"Results": []})),
            "checkov": outcome(0, json.dumps({"results": {"failed_checks": []}})),
        }
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        assert result.verdict == "pass"
        assert result.findings == []


# ---------------------------------------------------------------------------
# Verdict matrix
# ---------------------------------------------------------------------------


class TestVerdictMatrix:
    def _run(self, monkeypatch, tf_workspace, script):
        _install_fake_launcher(monkeypatch, script)
        return session_scan.run_session_security_scan(tf_workspace)

    def test_high_finding_fails(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, _trivy_json([_trivy_entry("AWS-0026", "HIGH", start_line=3)])), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}
        assert self._run(monkeypatch, tf_workspace, script).verdict == "fail"

    def test_critical_finding_fails(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, _trivy_json([_trivy_entry("AWS-0001", "CRITICAL")])), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}
        assert self._run(monkeypatch, tf_workspace, script).verdict == "fail"

    def test_medium_and_low_only_pass_with_warnings(self, monkeypatch, tf_workspace):
        script = {
            "trivy": outcome(0, _trivy_json([_trivy_entry("A-1", "MEDIUM"), _trivy_entry("A-2", "MEDIUM"), _trivy_entry("A-3", "LOW")])),
            "checkov": outcome(0, CHECKOV_CLEAN_JSON),
        }
        result = self._run(monkeypatch, tf_workspace, script)
        assert result.verdict == "pass"
        assert result.warnings
        assert any("trivy" in w and "advisory" in w for w in result.warnings)

    def test_mixed_high_and_medium_fails(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, _trivy_json([_trivy_entry("A-1", "HIGH"), _trivy_entry("A-2", "MEDIUM")])), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}
        assert self._run(monkeypatch, tf_workspace, script).verdict == "fail"


# ---------------------------------------------------------------------------
# Skips, spawn failures, missing binaries — fail-closed discipline
# ---------------------------------------------------------------------------


class TestFailureModes:
    def test_both_scanners_missing_skips(self, monkeypatch, tf_workspace):
        script = {
            "trivy": ToolMissing("image iacgenie-runner-base:1.0.0 not found locally — build with scripts/build-runner-images.sh"),
            "checkov": ToolMissing("image iacgenie-runner-base:1.0.0 not found locally — build with scripts/build-runner-images.sh"),
        }
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        assert result.verdict == "skip"
        assert result.findings == []
        codes = {r.code for r in result.reasons}
        assert codes == {"trivy_missing", "checkov_missing"}
        blob = " ".join(r.message for r in result.reasons).lower()
        assert "build" in blob or "image" in blob  # loud, actionable explanation

    def test_one_scanner_missing_is_not_overall_skip(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, TRIVY_CLEAN_JSON), "checkov": ToolMissing("checkov image leg missing")}
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        assert result.verdict == "pass"  # judged by what RAN
        assert "checkov_missing" in {r.code for r in result.reasons}
        assert any("checkov" in w and "skip" in w.lower() for w in result.warnings)

    def test_unparsable_trivy_fails_closed(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(1, "<html>proxy error</html>", ""), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        assert result.verdict == "fail"  # never pass on unparsable output
        assert any(r.code == "trivy_unparsable" for r in result.reasons)

    def test_spawn_failure_fails_closed(self, monkeypatch, tf_workspace):
        script = {
            "trivy": outcome(None, error="spawn failed: no such file"),
            "checkov": outcome(0, CHECKOV_CLEAN_JSON),
        }
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        assert result.verdict == "fail"
        trivy_reasons = [r for r in result.reasons if r.code == "trivy_error"]
        assert trivy_reasons and "spawn failed" in trivy_reasons[0].message

    def test_missing_binary_marker_skips_that_scanner(self, monkeypatch, tf_workspace):
        # exit 127 trips syntax_g1._is_missing_binary — defensive skip branch.
        script = {
            "trivy": outcome(127, "", "/bin/sh: trivy: command not found\n"),
            "checkov": outcome(0, CHECKOV_CLEAN_JSON),
        }
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        assert result.verdict == "pass"  # checkov ran clean; trivy defensively skipped
        assert "trivy_missing" in {r.code for r in result.reasons}
        assert result.meta["skipped"] == ["trivy"]


# ---------------------------------------------------------------------------
# Cache (decision D6)
# ---------------------------------------------------------------------------


class TestCache:
    def test_cache_hit_skips_second_run(self, monkeypatch, tf_workspace):
        holder = _install_fake_launcher(monkeypatch, CLEAN_SCRIPT)
        first = session_scan.run_session_security_scan(tf_workspace)
        calls_after_first = len(holder["launchers"][0].calls)
        second = session_scan.run_session_security_scan(tf_workspace)
        # NO new launcher/calls for the cached run.
        assert len(holder["launchers"]) == 1
        assert len(holder["launchers"][0].calls) == calls_after_first
        assert first.meta["cache_hit"] is False
        assert second.meta["cache_hit"] is True
        assert second.verdict == first.verdict
        assert second.findings == first.findings

    def test_cache_invalidated_by_content_change(self, monkeypatch, tf_workspace):
        holder = _install_fake_launcher(monkeypatch, CLEAN_SCRIPT)
        session_scan.run_session_security_scan(tf_workspace)
        (tf_workspace / "main.tf").write_text('provider "aws" {\n  region = "eu-west-1"\n}\n')
        second = session_scan.run_session_security_scan(tf_workspace)
        assert len(holder["launchers"]) == 2  # scanned again
        assert second.meta["cache_hit"] is False

    def test_cache_key_includes_scanner_versions(self, monkeypatch, tf_workspace):
        holder = _install_fake_launcher(monkeypatch, CLEAN_SCRIPT)
        session_scan.run_session_security_scan(tf_workspace)
        monkeypatch.setattr(session_scan, "_scanner_versions", lambda: ("9.9.9", "8.8.8"))
        session_scan.run_session_security_scan(tf_workspace)
        assert len(holder["launchers"]) == 2  # different pins => different key
        monkeypatch.undo()
        # The restored pins still hit the FIRST entry.
        third = session_scan.run_session_security_scan(tf_workspace)
        assert third.meta["cache_hit"] is True
        assert len(holder["launchers"]) == 2

    def test_use_cache_false_never_hits(self, monkeypatch, tf_workspace):
        holder = _install_fake_launcher(monkeypatch, CLEAN_SCRIPT)
        session_scan.run_session_security_scan(tf_workspace, use_cache=False)
        session_scan.run_session_security_scan(tf_workspace, use_cache=False)
        assert len(holder["launchers"]) == 2


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


class TestValidation:
    def test_missing_workspace_rejected(self, tmp_path):
        with pytest.raises(GateInputError):
            session_scan.run_session_security_scan(tmp_path / "ghost")

    def test_file_not_directory_rejected(self, tmp_path):
        stray = tmp_path / "stray.tf"
        stray.write_text("{}\n")
        with pytest.raises(GateInputError):
            session_scan.run_session_security_scan(stray)


# ---------------------------------------------------------------------------
# Parser-reason merge + module contract
# ---------------------------------------------------------------------------


class TestParserMergeAndContract:
    def test_checkov_guideline_merged_into_finding(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, TRIVY_CLEAN_JSON), "checkov": outcome(1, CHECKOV_FAILED_JSON)}
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        ckv = [f for f in result.findings if f.check_id == "CKV_AWS_26"][0]
        assert "https://www.checkov.io/guidelines/CKV_AWS_26" in ckv.message

    def test_trivy_resolution_merged_into_finding(self, monkeypatch, tf_workspace):
        script = {"trivy": outcome(0, TRIVY_FINDINGS_JSON), "checkov": outcome(0, CHECKOV_CLEAN_JSON)}
        _install_fake_launcher(monkeypatch, script)
        result = session_scan.run_session_security_scan(tf_workspace)
        aws26 = [f for f in result.findings if f.check_id == "AWS-0026"][0]
        assert "Enable encryption of EBS volumes" in aws26.message
        assert len(aws26.message) <= 600

    def test_no_forbidden_imports(self):
        source = Path(session_scan.__file__).read_text(encoding="utf-8")
        lowered = source.lower()
        for forbidden in ("import fastapi", "from fastapi", "import sqlalchemy", "from sqlalchemy", "import subprocess"):
            assert forbidden not in lowered
        assert source.startswith("# SPDX-License-Identifier: MPL-2.0")

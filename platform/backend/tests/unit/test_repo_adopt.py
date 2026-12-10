# SPDX-License-Identifier: MPL-2.0
"""F6.5 code-adoption path tests: selection, provider report, sandbox, router.

NO docker, NO tofu, NO forge, NO DB, NO broker. Doubling strategy cloned from
``tests/unit/test_import_generate.py`` (F6.3): a STRICT fake adapter that
recognises every statement the service AND the router issue by a distinctive
substring (anything else raises AssertionError - a query that grows without
being taught here must fail loudly), a fake fetcher + fake sandbox-runner seam
standing in for Gitea and the container, and a TestClient whose only mounted
router is F6.5's.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_repo_adopt.py -q
"""

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.repo_adopt as adopt_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import repo_adopt as svc  # noqa: E402
from services.repo_adopt import (  # noqa: E402
    DecisionInvalid,
    EvaluationNotPending,
    EvaluationNotFound,
    RepoAdoptError,
)

MIGRATION_FILE = BACKEND_ROOT / "migrations" / "versions" / "037_repo_adoption.py"
MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"

OWNER = {"uid": "uid-owner", "email": "owner@example.com"}
MEMBER = {"uid": "uid-member", "email": "member@example.com"}

EVAL_ID = "eval-1"
PROJECT = "proj-1"
REPO = "acme/widgets"
BRANCH = "main"
TARGET_PATH = "."
REGION = "us-east-1"
ACCOUNT_REF = "aws-prod-reader"


# ---------------------------------------------------------------------------
# Fixture HCL (three flavours the parser must survive)
# ---------------------------------------------------------------------------

FULL_HCL = '''# IaC brought in from acme/widgets
terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    random = {
      source = "hashicorp/random"
    }
  }
}

resource "aws_s3_bucket" "logs" {
  bucket = "acme-widget-logs"
}
'''

SHORTHAND_HCL = '''terraform {
  required_providers {
    aws = "~> 4.9"
  }
}
'''

COMMENTED_HCL = '''# The team deleted this block last quarter - a parser that still reads it
# would report a provider the code no longer declares.
# terraform {
#   required_providers {
#     google = {
#       source  = "hashicorp/google"
#       version = "~> 4.0"
#     }
#   }
# }
terraform {
  required_version = ">= 1.2.0"
}
'''

OUTDATED_HCL = '''terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 3.75"
    }
  }
}
'''

UNKNOWN_SOURCE_HCL = '''terraform {
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.0"
    }
  }
}
'''

#: Meets every baseline: the "nothing to report" control case.
ALIGNED_HCL = '''terraform {
  required_version = ">= 1.5.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}
'''

#: One blocking finding AND one cautionary finding in the SAME block, so the
#: overallVerdict precedence rule can be observed rather than argued about.
MIXED_HCL = '''terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 3.75"
    }
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.0"
    }
  }
}
'''

NETWORK_MAIN_TF = '''resource "aws_vpc" "core" {
  cidr_block = "10.0.0.0/16"
}
'''

RULES_TOFU = '''resource "aws_security_group_rule" "egress" {
  from_port   = 443
  to_port     = 443
  protocol    = "tcp"
  cidr_blocks = ["0.0.0.0/0"]
}
'''

#: Flat recursive tree as ``gitea_client.fetch_tree`` would hand it back.
TREE_ENTRIES: List[Dict[str, Any]] = [
    {"path": "main.tf", "type": "blob"},
    {"path": "modules/network/main.tf", "type": "blob"},
    {"path": "modules/network/rules.tofu", "type": "blob"},
    {"path": "modules/network/prod.tfvars", "type": "blob"},
    {"path": "modules/network/.hidden.tf", "type": "blob"},
    {"path": ".terraform/modules/ghost.tf", "type": "blob"},
    {"path": "prod.tfstate", "type": "blob"},
    {"path": "docs/readme.md", "type": "blob"},
    {"path": "modules", "type": "tree"},
]

FILE_BODIES: Dict[str, bytes] = {
    "main.tf": FULL_HCL.encode("utf-8"),
    "modules/network/main.tf": NETWORK_MAIN_TF.encode("utf-8"),
    "modules/network/rules.tofu": RULES_TOFU.encode("utf-8"),
}

REALISTIC_LEDGER: List[Dict[str, str]] = [
    {"path": ".terraform/modules/ghost.tf", "reason": "terraform-cache"},
    {"path": "modules/network/.hidden.tf", "reason": "hidden-path"},
]

IMPORT_SESSION_ROWS: List[Dict[str, Any]] = [
    {"id": "sess-1", "region": REGION, "status": "scanned", "total_resources": 12},
]


def _sandbox_section(verdict: str = "valid_and_planned") -> Dict[str, Any]:
    """A plausible three-leg section; only the verdict varies between tests."""
    ok = {"ran": True, "exitCode": 0, "stdoutTail": "OK", "stderrTail": "",
          "status": "ok", "durationSeconds": 1.25}
    skipped = {"ran": False, "exitCode": None, "stdoutTail": "", "stderrTail": "",
               "status": "skipped", "durationSeconds": 0.0}
    plan = dict(ok, planSummary="Plan: 3 to add, 0 to change, 0 to destroy.")
    if verdict == "valid_plan_needs_credentials":
        plan = {"ran": True, "exitCode": 1, "stdoutTail": "", "stderrTail": "AccessDenied",
                "status": "blocked_credentials", "durationSeconds": 2.0, "planSummary": None}
    elif verdict == "init_failed":
        plan = dict(skipped, planSummary=None)
        return {"image": "iacgenie-runner-base:test", "verdict": verdict,
                "init": {"ran": True, "exitCode": 1, "stdoutTail": "", "stderrTail": "boom",
                         "status": "failed", "durationSeconds": 0.5},
                "validate": dict(skipped), "plan": plan}
    return {"image": "iacgenie-runner-base:test", "verdict": verdict,
            "init": dict(ok), "validate": dict(ok), "plan": plan}


# ---------------------------------------------------------------------------
# Fake seams (stand-ins for Gitea and for docker)
# ---------------------------------------------------------------------------


class FakeFetcher:
    """Hands back canned bytes; records the coordinates it was asked for."""

    def __init__(self, *, files: Optional[Dict[str, bytes]] = None,
                 ledger: Optional[List[Dict[str, str]]] = None,
                 error: Optional[Exception] = None):
        self.files = dict(FILE_BODIES if files is None else files)
        self.ledger = list(REALISTIC_LEDGER if ledger is None else ledger)
        self.error = error
        self.calls: List[Dict[str, str]] = []

    async def __call__(self, repo: str, branch: str, path: str):
        self.calls.append({"repo": repo, "branch": branch, "path": path})
        if self.error is not None:
            raise self.error
        return dict(self.files), list(self.ledger)


class FakeSandbox:
    """Returns a canned sandbox section; records the workspace it was shown."""

    def __init__(self, verdict: str = "valid_and_planned"):
        self.verdict = verdict
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, workspace, *, image=None, timeout_seconds=None):
        self.calls.append({"workspace": workspace, "image": image,
                           "timeout_seconds": timeout_seconds})
        return _sandbox_section(self.verdict)


# ---------------------------------------------------------------------------
# STRICT fake adapter
# ---------------------------------------------------------------------------


def _evaluation_row(**overrides: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "id": EVAL_ID,
        "project_id": PROJECT,
        "repo": REPO,
        "branch": BRANCH,
        "path": TARGET_PATH,
        "cloud_account_ref": ACCOUNT_REF,
        "region": REGION,
        "status": svc.STATUS_PENDING,
        "files_collected": None,
        "report_json": None,
        "decision": None,
        "decided_by": None,
        "decided_at": None,
        "decision_notes": None,
        "errors": None,
        "created_by": OWNER["uid"],
        "created_at": datetime(2026, 12, 10, 5, 0, 0),
        "updated_at": None,
    }
    row.update(overrides)
    return row


class FakeAdapter:
    """Recognises every statement the F6.5 family issues; screams about others."""

    def __init__(self, *, evaluation: Optional[Dict[str, Any]] = None,
                 sessions: Optional[List[Dict[str, Any]]] = None,
                 role_probe: str = "owner"):
        self.rows: Dict[str, Dict[str, Any]] = {}
        if evaluation is not None:
            self.rows[evaluation["id"]] = dict(evaluation)
        self.sessions = list(IMPORT_SESSION_ROWS if sessions is None else sessions)
        self.role_probe = role_probe
        self.audits: List[Dict[str, Any]] = []
        self.writes: List[Dict[str, Any]] = []
        self.queries: List[Dict[str, Any]] = []
        self.status_updates: List[str] = []

    # -- adapter verbs ------------------------------------------------------
    async def execute_query(self, sql: str, params: Dict[str, Any]):
        return self._route(sql, params, write=False)

    async def execute_command(self, sql: str, params: Dict[str, Any]):
        return self._route(sql, params, write=True)

    # -- audit sink (typed path, so audits stay ASSERTABLE) -----------------
    async def create_audit_log(self, user_id: str, payload: Dict[str, Any]):
        self.audits.append({"user_id": user_id, **(payload or {})})
        return {"id": f"audit-{len(self.audits)}"}

    # -- RBAC probes (duck-typed attributes, not SQL) -----------------------
    async def get_project(self, uid: str, project_id: str):
        if self.role_probe == "owner":
            return {"id": project_id}
        return None

    async def list_team_members(self, uid: str, project_id: str):
        if self.role_probe == "member":
            return [{"user_id": "uid-member", "role": "member", "email": "member@example.com"}]
        return []

    # -- routing ------------------------------------------------------------
    def _apply_write(self, sql: str, params: Dict[str, Any]) -> None:
        self.writes.append({"sql": sql, "params": dict(params)})
        if "INSERT INTO repo_adoption_evaluations" in sql:
            self.rows[str(params["id"])] = dict(params)
            return
        if "UPDATE repo_adoption_evaluations SET status" in sql:
            self.status_updates.append(str(params.get("status")))
            row = self.rows.get(str(params.get("id")))
            if row is not None:
                row["status"] = params.get("status")
                if params.get("errors") is not None:
                    row["errors"] = params.get("errors")
                if params.get("report_json") is not None:
                    row["report_json"] = params.get("report_json")
                    row["files_collected"] = params.get("files_collected")
            return
        if "UPDATE repo_adoption_evaluations SET decision" in sql:
            row = self.rows.get(str(params.get("id")))
            if row is not None:
                row["decision"] = params.get("decision")
                row["decided_by"] = params.get("decided_by")
                row["decided_at"] = params.get("decided_at")
                row["decision_notes"] = params.get("decision_notes")
            return
        raise AssertionError(f"FakeAdapter met an untaught write: {sql!r}")

    def _route(self, sql: str, params: Dict[str, Any], *, write: bool):
        if write:
            self._apply_write(sql, params)
            return []
        self.queries.append({"sql": sql, "params": dict(params)})
        if "FROM repo_adoption_evaluations WHERE id" in sql:
            row = self.rows.get(str(params.get("id")))
            return [dict(row)] if row else []
        if "FROM import_sessions" in sql:
            return [dict(row) for row in self.sessions]
        raise AssertionError(f"FakeAdapter met an untaught statement: {sql!r}")


# ---------------------------------------------------------------------------
# Minimal app for router tests
# ---------------------------------------------------------------------------


def _make_client(adapter: FakeAdapter, user: Dict[str, Any]) -> TestClient:
    app = FastAPI()
    app.include_router(adopt_router_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user)
    app.dependency_overrides[adopt_router_mod.get_repo_adopt_adapter] = lambda: adapter
    return TestClient(app)


@pytest.fixture()
def tmp_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "adoptions"
    root.mkdir()
    monkeypatch.setenv("REPO_ADOPTION_ROOT", str(root))
    return root


def _adopt_request(**overrides: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "projectId": PROJECT,
        "repo": REPO,
        "branch": BRANCH,
        "path": ".",
        "cloudAccountRef": ACCOUNT_REF,
        "region": REGION,
    }
    body.update(overrides)
    return body


def _run(coro):
    return asyncio.run(coro)


def _happy_evaluation(
    *, sessions: Optional[List[Dict[str, Any]]] = None, **row_overrides: Any
):
    """Adapter + fake seams wired for a successful evaluation."""
    adapter = FakeAdapter(
        evaluation=_evaluation_row(**row_overrides),
        sessions=IMPORT_SESSION_ROWS if sessions is None else sessions,
    )
    return adapter, FakeFetcher(), FakeSandbox()


def _persisted_report(adapter: FakeAdapter, evaluation_id: str = EVAL_ID) -> Dict[str, Any]:
    return json.loads(adapter.rows[evaluation_id]["report_json"])


# ---------------------------------------------------------------------------
# PURE: selection
# ---------------------------------------------------------------------------


class TestSelectIacFiles:
    def test_nested_path_selects_only_that_subtree(self):
        candidates, excluded = svc.select_iac_files(TREE_ENTRIES, "modules/network")
        assert [c["path"] for c in candidates] == [
            "modules/network/main.tf",
            "modules/network/rules.tofu",
        ]
        # the dot-file inside the SAME directory is disclosed, not silently dropped
        assert excluded == [{"path": "modules/network/.hidden.tf", "reason": "hidden-path"}]

    def test_sibling_prefix_trap_infra_vs_infrastructure(self):
        tree = [
            {"path": "infra/main.tf", "type": "blob"},
            {"path": "infrastructure/main.tf", "type": "blob"},
            {"path": "infrainfo/main.tf", "type": "blob"},
        ]
        candidates, _ = svc.select_iac_files(tree, "infra")
        assert [c["path"] for c in candidates] == ["infra/main.tf"]

    def test_root_path_means_whole_repository(self):
        dotted, dotted_excluded = svc.select_iac_files(TREE_ENTRIES, ".")
        empty, empty_excluded = svc.select_iac_files(TREE_ENTRIES, "")
        paths = [c["path"] for c in dotted]
        assert "main.tf" in paths and "modules/network/rules.tofu" in paths
        assert [c["path"] for c in dotted] == sorted(paths)
        # "." and "" are the SAME request (repository root), spelled two ways
        assert dotted == empty and dotted_excluded == empty_excluded

    def test_tofu_suffix_is_first_class(self):
        candidates, _ = svc.select_iac_files(TREE_ENTRIES, "modules/network")
        assert "modules/network/rules.tofu" in [c["path"] for c in candidates]

    def test_tfvars_and_state_never_become_candidates(self):
        candidates, _ = svc.select_iac_files(TREE_ENTRIES, ".")
        paths = [c["path"] for c in candidates]
        assert "modules/network/prod.tfvars" not in paths
        assert "prod.tfstate" not in paths
        assert "docs/readme.md" not in paths

    def test_hidden_and_cached_paths_are_ledgered_with_reasons(self):
        _, excluded = svc.select_iac_files(TREE_ENTRIES, ".")
        reasons = {(entry["path"], entry["reason"]) for entry in excluded}
        assert (".terraform/modules/ghost.tf", "terraform-cache") in reasons
        assert ("modules/network/.hidden.tf", "hidden-path") in reasons

    def test_directories_and_trees_are_ignored(self):
        candidates, _ = svc.select_iac_files(
            [{"path": "modules", "type": "tree"}, {"path": "modules/", "type": "blob"}], "."
        )
        assert candidates == []

    def test_cap_truncates_and_flags(self):
        tree = [{"path": f"f{i:03d}.tf", "type": "blob"} for i in range(svc.MAX_FILES + 7)]
        candidates, excluded, truncated = svc._scan_iac_candidates(tree, ".")
        assert len(candidates) == svc.MAX_FILES
        assert truncated is True
        assert excluded == []
        small, _, not_truncated = svc._scan_iac_candidates(tree[:3], ".")
        assert len(small) == 3 and not_truncated is False


# ---------------------------------------------------------------------------
# PURE: declaration parsing
# ---------------------------------------------------------------------------


class TestParseProviderRequirements:
    def test_full_block_yields_source_and_version(self):
        parsed = svc.parse_provider_requirements({"main.tf": FULL_HCL})
        assert parsed["requiredVersion"] == ">= 1.5.0"
        aws = next(p for p in parsed["providers"] if p["name"] == "aws")
        assert aws["source"] == "hashicorp/aws"
        assert aws["versionConstraint"] == "~> 5.0"
        assert aws["sourceInferred"] is False

    def test_shorthand_infers_registry_namespace(self):
        parsed = svc.parse_provider_requirements({"main.tf": SHORTHAND_HCL})
        assert parsed["providers"] == [{
            "name": "aws",
            "source": "hashicorp/aws",
            "versionConstraint": "~> 4.9",
            "sourceInferred": True,
        }]

    def test_commented_out_block_is_ignored(self):
        parsed = svc.parse_provider_requirements({"main.tf": COMMENTED_HCL})
        assert parsed["providers"] == []
        assert parsed["requiredVersion"] == ">= 1.2.0"
        assert parsed["parseWarnings"] == []

    def test_multi_file_merge_is_sorted_and_deterministic(self):
        parsed = svc.parse_provider_requirements({
            "z.tf": OUTDATED_HCL,
            "a.tf": UNKNOWN_SOURCE_HCL,
            "m.tf": FULL_HCL,
        })
        assert [p["name"] for p in parsed["providers"]] == ["aws", "azurerm", "random"]
        # files are visited in SORTED order and the first spelling of a name wins
        assert next(p for p in parsed["providers"] if p["name"] == "aws")["versionConstraint"] == "~> 5.0"
        assert next(p for p in parsed["providers"] if p["name"] == "azurerm")["source"] == "hashicorp/azurerm"

    def test_single_quotes_and_odd_spacing_parse(self):
        parsed = svc.parse_provider_requirements({
            "odd.tf": "terraform{required_providers{aws={source='hashicorp/aws'"
                      "   version='>= 5.0'}}}",
        })
        assert parsed["providers"][0]["versionConstraint"] == ">= 5.0"

    def test_unterminated_block_warns_instead_of_guessing(self):
        parsed = svc.parse_provider_requirements({
            "broken.tf": 'terraform { required_providers { aws = { source = "hashicorp/aws"',
        })
        assert parsed["providers"] == []
        assert any("not terminated" in warning for warning in parsed["parseWarnings"])

    def test_empty_input_is_an_empty_answer(self):
        parsed = svc.parse_provider_requirements({})
        assert parsed == {"requiredVersion": None, "providers": [], "parseWarnings": []}


# ---------------------------------------------------------------------------
# PURE: constraint floor
# ---------------------------------------------------------------------------


class TestConstraintFloor:
    @pytest.mark.parametrize(
        "constraint,expected",
        [
            ("~> 5.0", (5, 0, 0)),
            (">= 5.0, < 6.0", (5, 0, 0)),
            (">= 5.0", (5, 0, 0)),
            ("= 5.1.0", (5, 1, 0)),
            ("> 5.0", (5, 0, 0)),
            ("1.5", (1, 5, 0)),
            ("!= 5.1.0", None),          # an exclusion proves no floor
            ("< 6.0", None),             # an upper bound proves no floor
            ("banana", None),            # garbage
            ("", None),
            (None, None),
        ],
    )
    def test_floor_table(self, constraint, expected):
        assert svc._constraint_floor(constraint) == expected

    def test_lowest_clause_wins(self):
        assert svc._constraint_floor(">= 5.0, >= 4.0, < 7.0") == (4, 0, 0)


# ---------------------------------------------------------------------------
# PURE: provider assessment
# ---------------------------------------------------------------------------


class TestAssessProviderReport:
    def _assess(self, hcl: str, *, platform: str = "1.12.5") -> Dict[str, Any]:
        return svc.assess_provider_report(
            svc.parse_provider_requirements({"main.tf": hcl}), platform_tofu_version=platform
        )

    def test_aligned_code_passes_cleanly(self):
        report = self._assess(ALIGNED_HCL)
        assert report["tofu"]["verdict"] == "compatible"
        assert report["tofu"]["platformVersion"] == "1.12.5"
        assert report["tofu"]["floor"] == svc.PLATFORM_TOFU_FLOOR
        aws = next(p for p in report["providers"] if p["name"] == "aws")
        assert aws["verdict"] == "compatible"
        assert aws["baselineFloor"] == ">= 5.0"
        assert report["overallVerdict"] == "aligned"
        assert report["summary"]

    def test_outdated_provider_is_a_mismatch(self):
        report = self._assess(OUTDATED_HCL)
        aws = report["providers"][0]
        assert aws["verdict"] == "outdated"
        assert "below the platform baseline" in aws["advice"]
        assert report["overallVerdict"] == "mismatches"

    def test_unpinned_provider_is_a_warning(self):
        report = self._assess(
            'terraform { required_providers { aws = { source = "hashicorp/aws" } } }'
        )
        assert report["providers"][0]["verdict"] == "unpinned"
        assert report["overallVerdict"] == "warnings"

    def test_unknown_source_says_so_plainly(self):
        report = self._assess(UNKNOWN_SOURCE_HCL)
        azure = report["providers"][0]
        assert azure["verdict"] == "unknown_source"
        assert azure["advice"] == "no platform baseline for 'hashicorp/azurerm'; review manually"
        assert report["overallVerdict"] == "warnings"

    def test_tofu_requirement_above_platform_is_a_mismatch(self):
        report = self._assess('terraform { required_version = ">= 9.0.0" }')
        assert report["tofu"]["verdict"] == "mismatch"
        assert report["overallVerdict"] == "mismatches"

    def test_platform_below_the_import_blocks_floor_is_a_mismatch(self):
        report = self._assess(COMMENTED_HCL, platform="1.6.0")
        assert report["tofu"]["verdict"] == "mismatch"

    def test_unparsable_requirement_is_unknown_not_a_pass(self):
        report = self._assess('terraform { required_version = "whenever" }')
        assert report["tofu"]["verdict"] == "unknown"
        assert report["overallVerdict"] == "warnings"

    def test_precedence_mismatches_beat_warnings(self):
        report = self._assess(MIXED_HCL)
        verdicts = {p["name"]: p["verdict"] for p in report["providers"]}
        assert verdicts == {"aws": "outdated", "azurerm": "unknown_source"}
        assert report["overallVerdict"] == "mismatches"

    def test_custom_baseline_and_floor_are_honoured(self):
        parsed = svc.parse_provider_requirements({"main.tf": FULL_HCL})
        report = svc.assess_provider_report(
            parsed,
            platform_tofu_version="1.12.5",
            provider_baseline={"hashicorp/aws": ">= 6.0"},
            tofu_floor="1.8.0",
        )
        assert next(p for p in report["providers"] if p["name"] == "aws")["verdict"] == "outdated"
        assert report["tofu"]["floor"] == "1.8.0"

    def test_parse_warnings_travel_into_the_report(self):
        parsed = svc.parse_provider_requirements({"broken.tf": "terraform { required_providers {"})
        report = svc.assess_provider_report(parsed, platform_tofu_version="1.12.5")
        assert report["parseWarnings"] == parsed["parseWarnings"]


class TestAssembleReport:
    def test_shape_carries_schema_version_and_every_section(self):
        report = svc.assemble_report(
            evaluation_id=EVAL_ID,
            repo=REPO,
            branch=BRANCH,
            path=TARGET_PATH,
            collected=[{"path": "main.tf", "bytes": 3, "sha256": "deadbeef"}],
            provider_report={"overallVerdict": "aligned"},
            sandbox_section={"verdict": "valid_and_planned"},
            import_offer={"eligible": False},
            collection_ledger=REALISTIC_LEDGER,
            truncated=True,
        )
        assert report["schemaVersion"] == 1
        assert report["evaluationId"] == EVAL_ID
        assert report["truncated"] is True
        assert report["collectionLedger"] == REALISTIC_LEDGER
        assert report["collectedFiles"][0]["path"] == "main.tf"
        assert report["generatedAt"]  # naive UTC ISO string
        assert "T" in report["generatedAt"]


# ---------------------------------------------------------------------------
# Seam: the forge fetcher
# ---------------------------------------------------------------------------


class _FakeGitea:
    """Installs canned tree/raw readers onto ``services.gitea_client``."""

    def __init__(self, *, tree=TREE_ENTRIES, bodies=FILE_BODIES, missing=()):
        self.tree = tree
        self.bodies = bodies
        self.missing = set(missing)
        self.raw_calls: List[str] = []

    def install(self, monkeypatch) -> None:
        async def fake_configured() -> bool:
            return True

        async def fake_tree(repo: str, branch: str):
            return list(self.tree)

        async def fake_raw(repo: str, branch: str, path: str):
            self.raw_calls.append(path)
            if path in self.missing:
                return None
            body = self.bodies.get(path)
            return body.decode("utf-8") if isinstance(body, bytes) else body

        monkeypatch.setattr(svc._gitea, "configured", fake_configured)
        monkeypatch.setattr(svc._gitea, "fetch_tree", fake_tree)
        monkeypatch.setattr(svc._gitea, "fetch_raw", fake_raw)


class TestDefaultFetcher:
    def test_unconfigured_gitea_is_a_loud_error(self, monkeypatch):
        monkeypatch.delenv("GITEA_URL", raising=False)
        monkeypatch.delenv("GITEA_TOKEN", raising=False)
        with pytest.raises(RepoAdoptError) as excinfo:
            _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert "Gitea is not configured" in str(excinfo.value)

    def test_absent_tree_is_a_loud_error(self, monkeypatch):
        async def no_tree(repo: str, branch: str):
            return None

        monkeypatch.setattr(svc._gitea, "configured", lambda: True)
        monkeypatch.setattr(svc._gitea, "fetch_tree", no_tree)
        with pytest.raises(RepoAdoptError) as excinfo:
            _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert "no tree" in str(excinfo.value)

    def test_directory_without_iac_is_a_loud_error(self, monkeypatch):
        _FakeGitea(tree=[{"path": "docs/readme.md", "type": "blob"}]).install(monkeypatch)
        with pytest.raises(RepoAdoptError) as excinfo:
            _run(svc.default_fetcher(REPO, BRANCH, "charts"))
        assert "no .tf/.tofu files found under 'charts'" in str(excinfo.value)

    def test_happy_fetch_returns_bytes_plus_honest_ledger(self, monkeypatch):
        gitea = _FakeGitea()
        gitea.install(monkeypatch)
        files, ledger = _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert set(files) == set(FILE_BODIES)
        assert files["main.tf"] == FULL_HCL.encode("utf-8")
        reasons = {(entry["path"], entry["reason"]) for entry in ledger}
        assert (".terraform/modules/ghost.tf", "terraform-cache") in reasons
        assert ("modules/network/.hidden.tf", "hidden-path") in reasons
        # tfvars never even reach the forge read: secrets stay outside
        assert "modules/network/prod.tfvars" not in gitea.raw_calls

    def test_unreadable_file_is_ledgered_and_skipped(self, monkeypatch):
        _FakeGitea(missing={"modules/network/rules.tofu"}).install(monkeypatch)
        files, ledger = _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert "modules/network/rules.tofu" not in files
        assert {"path": "modules/network/rules.tofu", "reason": "fetch-failed"} in ledger

    def test_oversize_file_is_refused(self, monkeypatch):
        _FakeGitea(
            tree=[{"path": "small.tf", "type": "blob"}, {"path": "huge.tf", "type": "blob"}],
            bodies={"small.tf": b"{}\n", "huge.tf": b"x" * 64},
        ).install(monkeypatch)
        monkeypatch.setattr(svc, "MAX_PER_FILE_BYTES", 32)
        files, ledger = _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert list(files) == ["small.tf"]
        assert {"path": "huge.tf", "reason": "oversize"} in ledger

    def test_total_budget_stops_the_collection(self, monkeypatch):
        _FakeGitea(
            tree=[{"path": "a.tf", "type": "blob"}, {"path": "b.tf", "type": "blob"}],
            bodies={"a.tf": b"abcd", "b.tf": b"efghijk"},
        ).install(monkeypatch)
        monkeypatch.setattr(svc, "MAX_TOTAL_BYTES", 6)
        files, ledger = _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert list(files) == ["a.tf"]
        assert {"path": "b.tf", "reason": "budget"} in ledger

    def test_selection_cap_is_disclosed_in_the_ledger(self, monkeypatch):
        tree = [{"path": f"f{i:03d}.tf", "type": "blob"} for i in range(svc.MAX_FILES + 3)]
        bodies = {entry["path"]: b"{}\n" for entry in tree}
        _FakeGitea(tree=tree, bodies=bodies).install(monkeypatch)
        files, ledger = _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert len(files) == svc.MAX_FILES
        assert svc._ledger_reports_truncation(ledger) is True

    def test_everything_unusable_is_a_loud_error(self, monkeypatch):
        # every candidate vanishes between the listing and the read
        _FakeGitea(bodies={}).install(monkeypatch)
        with pytest.raises(RepoAdoptError) as excinfo:
            _run(svc.default_fetcher(REPO, BRANCH, TARGET_PATH))
        assert "nothing was evaluated" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Seam: the sandbox legs (argv contract, no docker required)
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self, data: bytes):
        self.data = data

    async def read(self, _n: int):
        return self.data


class _FakeProc:
    def __init__(self, returncode: int = 0, out: bytes = b"", err: bytes = b""):
        self.returncode = returncode
        self.stdout = _FakeStream(out)
        self.stderr = _FakeStream(err)

    async def wait(self):
        return self.returncode


def _tofu_verb(argv: List[str]) -> str:
    """The tofu sub-command inside a ``docker run ... <image> tofu <verb> ...`` argv."""
    return argv[argv.index("tofu") + 1]


def _install_fake_spawn(monkeypatch, responder):
    spawned: List[List[str]] = []

    async def fake_spawn(argv, *, timeout_seconds=None):
        spawned.append(list(argv))
        return responder(list(argv))

    monkeypatch.setattr(svc, "_spawn", fake_spawn)
    return spawned


class TestDefaultSandboxRunner:
    def test_missing_docker_is_a_loud_error(self, monkeypatch):
        monkeypatch.setenv("DOCKER_BIN", "/nonexistent/docker-cli")
        with pytest.raises(RepoAdoptError) as excinfo:
            _run(svc.default_sandbox_runner(Path("/tmp/ws")))
        assert "docker CLI not found" in str(excinfo.value)

    def test_absent_image_is_a_loud_error(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")
        _install_fake_spawn(monkeypatch, lambda argv: _FakeProc(1))
        with pytest.raises(RepoAdoptError) as excinfo:
            _run(svc.default_sandbox_runner(tmp_path, image="iacgenie-runner-base:nope"))
        assert "not present locally" in str(excinfo.value)

    def test_three_legs_run_in_order_with_argv_only_invocation(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")
        spawned = _install_fake_spawn(
            monkeypatch,
            lambda argv: _FakeProc(0, out=b"Plan: 3 to add, 0 to change, 0 to destroy.\n"),
        )
        section = _run(svc.default_sandbox_runner(tmp_path, image="img:test"))

        assert section["image"] == "img:test"
        assert section["verdict"] == "valid_and_planned"
        assert section["plan"]["planSummary"] == "Plan: 3 to add, 0 to change, 0 to destroy."
        probe, init, validate, plan = spawned
        assert probe[1:3] == ["image", "inspect"]
        assert Path(probe[0]).name == "docker"
        for argv, tail in (
            (init, ["tofu", "init", "-backend=false", "-input=false", "-no-color"]),
            (validate, ["tofu", "validate", "-no-color"]),
            (plan, ["tofu", "plan", "-input=false", "-no-color"]),
        ):
            assert argv[1:3] == ["run", "--rm"]
            assert f"{tmp_path}:/workspace" in argv
            assert argv[argv.index("-w") + 1] == "/workspace"
            assert argv[-len(tail):] == tail
            # NO credential plumbing whatsoever: no env flag, no secret in argv
            assert "-e" not in argv and "--env" not in argv
            assert not any("AWS_" in arg.upper() for arg in argv)
            assert not any("TOKEN" in arg.upper() for arg in argv)

    def test_only_read_only_tofu_verbs_are_ever_spoken(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")
        spawned = _install_fake_spawn(monkeypatch, lambda argv: _FakeProc(0))
        _run(svc.default_sandbox_runner(tmp_path, image="img:test"))
        verbs = {_tofu_verb(argv) for argv in spawned if "tofu" in argv}
        assert verbs == {"init", "validate", "plan"}

    def test_credential_wall_maps_to_its_own_verdict(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")

        def respond(argv):
            if argv[1] == "image" or _tofu_verb(argv) != "plan":
                return _FakeProc(0, out=b"ok")
            return _FakeProc(1, err=b"operation error Sts: AssumeRole: AccessDenied")

        _install_fake_spawn(monkeypatch, respond)
        section = _run(svc.default_sandbox_runner(tmp_path, image="img:test"))
        assert section["plan"]["status"] == "blocked_credentials"
        assert section["verdict"] == "valid_plan_needs_credentials"

    def test_invalid_config_short_circuits_the_plan(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")

        def respond(argv):
            if argv[1] == "image":
                return _FakeProc(0)
            if _tofu_verb(argv) == "validate":
                return _FakeProc(1, err=b"Error: Unsupported argument")
            return _FakeProc(0)

        _install_fake_spawn(monkeypatch, respond)
        section = _run(svc.default_sandbox_runner(tmp_path, image="img:test"))
        assert section["validate"]["status"] == "failed"
        assert section["plan"]["status"] == "skipped" and section["plan"]["ran"] is False
        assert section["verdict"] == "invalid_config"

    def test_init_failure_skips_everything_behind_it(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")

        def respond(argv):
            if argv[1] == "image":
                return _FakeProc(0)
            if _tofu_verb(argv) == "init":
                return _FakeProc(1, err=b"Error: provider missing")
            return _FakeProc(0)

        _install_fake_spawn(monkeypatch, respond)
        section = _run(svc.default_sandbox_runner(tmp_path, image="img:test"))
        assert section["init"]["status"] == "failed"
        assert section["validate"]["status"] == "skipped"
        assert section["plan"]["status"] == "skipped"
        assert section["verdict"] == "init_failed"

    def test_timeout_surfaces_as_a_fault(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")

        async def exploding_spawn(argv, *, timeout_seconds=None):
            if argv[1] == "image":
                return _FakeProc(0)
            raise TimeoutError("sandbox leg exceeded 5s and was abandoned")

        monkeypatch.setattr(svc, "_spawn", exploding_spawn)
        with pytest.raises(RepoAdoptError) as excinfo:
            _run(svc.default_sandbox_runner(tmp_path, image="img:test", timeout_seconds=5))
        assert "abandoned" in str(excinfo.value)

    def test_output_tails_are_capped(self, monkeypatch, tmp_path: Path):
        monkeypatch.setenv("DOCKER_BIN", "docker")
        _install_fake_spawn(monkeypatch, lambda argv: _FakeProc(0, out=b"y" * 20000))
        section = _run(svc.default_sandbox_runner(tmp_path, image="img:test"))
        assert len(section["init"]["stdoutTail"]) <= svc.TAIL_CHARACTERS


# ---------------------------------------------------------------------------
# Workspace materialisation (traversal defence)
# ---------------------------------------------------------------------------


class TestPrepareWorkspace:
    def test_relative_layout_is_preserved(self, tmp_path: Path):
        workspace = svc.prepare_workspace(
            tmp_path, EVAL_ID, {"main.tf": b"a", "modules/network/main.tf": b"b"}
        )
        assert (workspace / "main.tf").read_bytes() == b"a"
        assert (workspace / "modules" / "network" / "main.tf").read_bytes() == b"b"

    @pytest.mark.parametrize(
        "relative", ["../escape.tf", "modules/../../escape.tf", "/absolute.tf", "a/../b.tf"]
    )
    def test_traversal_attempts_are_refused(self, tmp_path: Path, relative: str):
        with pytest.raises(RepoAdoptError):
            svc.prepare_workspace(tmp_path, EVAL_ID, {relative: b"x"})

    def test_exotic_filenames_are_refused(self, tmp_path: Path):
        with pytest.raises(RepoAdoptError):
            svc.prepare_workspace(tmp_path, EVAL_ID, {"we ird $(rm).tf": b"x"})

    def test_unsafe_evaluation_id_is_refused(self, tmp_path: Path):
        with pytest.raises(RepoAdoptError):
            svc.prepare_workspace(tmp_path, "../escape", {"main.tf": b"x"})


# ---------------------------------------------------------------------------
# Orchestration: run_evaluation
# ---------------------------------------------------------------------------


class BrokenSessionAdapter(FakeAdapter):
    """Database that chokes on the import-offer probe ONLY."""

    def _route(self, sql: str, params: Dict[str, Any], *, write: bool):
        if not write and "FROM import_sessions" in sql:
            raise RuntimeError("connection reset by peer")
        return super()._route(sql, params, write=write)


class TestRunEvaluation:
    def test_happy_path_flips_the_row_and_persists_the_report(self, tmp_root: Path):
        adapter, fetcher, sandbox = _happy_evaluation()
        result = _run(
            svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher, sandbox_runner=sandbox,
                               root=tmp_root)
        )

        assert result["status"] == "evaluated"
        assert result["evaluationId"] == EVAL_ID
        assert adapter.status_updates == ["evaluating", "evaluated"]
        assert fetcher.calls == [{"repo": REPO, "branch": BRANCH, "path": TARGET_PATH}]

        report = _persisted_report(adapter)
        assert report["schemaVersion"] == 1
        assert report["repo"] == REPO and report["branch"] == BRANCH
        assert [entry["path"] for entry in report["collectedFiles"]] == sorted(FILE_BODIES)
        assert all(set(entry) == {"path", "bytes", "sha256"} for entry in report["collectedFiles"])
        assert report["collectionLedger"] == REALISTIC_LEDGER
        assert report["truncated"] is False
        verdicts = {p["name"]: p["verdict"] for p in report["providerReport"]["providers"]}
        assert verdicts == {"aws": "compatible", "random": "unknown_source"}
        assert report["sandbox"]["verdict"] == "valid_and_planned"
        assert report["importOffer"]["eligible"] is True
        assert report["importOffer"]["candidateSessions"][0]["sessionId"] == "sess-1"

        # the sandbox really was shown a populated workspace mirroring the repo
        workspace = Path(sandbox.calls[0]["workspace"])
        assert workspace.name == "workspace"
        assert (workspace / "main.tf").read_bytes() == FULL_HCL.encode("utf-8")
        assert (workspace / "modules" / "network" / "rules.tofu").exists()

    def test_knobs_reach_the_sandbox_runner(self, tmp_root: Path):
        adapter, fetcher, sandbox = _happy_evaluation()
        _run(svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher, sandbox_runner=sandbox,
                                root=tmp_root, image="iacgenie-runner-base:pinned",
                                timeout_seconds=42))
        assert sandbox.calls[0]["image"] == "iacgenie-runner-base:pinned"
        assert sandbox.calls[0]["timeout_seconds"] == 42

    def test_blank_cloud_coordinates_withhold_the_offer(self, tmp_root: Path):
        adapter, fetcher, sandbox = _happy_evaluation(cloud_account_ref="", region=None)
        result = _run(
            svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher, sandbox_runner=sandbox,
                               root=tmp_root)
        )
        offer = result["importOffer"]
        assert offer["eligible"] is False
        assert offer["reasons"] == [svc.IMPORT_OFFER_NO_COORDINATES]
        assert offer["candidateSessions"] == [] and offer["hint"] is None

    def test_no_live_scans_means_no_offer(self, tmp_root: Path):
        adapter, fetcher, sandbox = _happy_evaluation(sessions=[])
        result = _run(
            svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher, sandbox_runner=sandbox,
                               root=tmp_root)
        )
        assert result["importOffer"]["reasons"] == [svc.IMPORT_OFFER_NO_SCANS]

    def test_a_dead_database_does_not_sink_the_evaluation(self, tmp_root: Path):
        adapter = BrokenSessionAdapter(evaluation=_evaluation_row())
        result = _run(
            svc.run_evaluation(adapter, EVAL_ID, fetcher=FakeFetcher(),
                               sandbox_runner=FakeSandbox(), root=tmp_root)
        )
        assert result["status"] == "evaluated"
        assert result["importOffer"]["eligible"] is False
        assert "import-offer probe failed" in result["importOffer"]["reasons"][0]

    def test_fetch_fault_marks_the_row_failed_and_raises(self, tmp_root: Path):
        adapter = FakeAdapter(evaluation=_evaluation_row())
        fetcher = FakeFetcher(error=RepoAdoptError("Gitea returned no tree for acme/widgets@main"))
        with pytest.raises(RepoAdoptError):
            _run(svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher,
                                    sandbox_runner=FakeSandbox(), root=tmp_root))
        assert adapter.status_updates == ["evaluating", "failed"]
        failed = next(w for w in adapter.writes if w["params"].get("status") == "failed")
        ledger = json.loads(failed["params"]["errors"])
        assert ledger[0]["phase"] == "evaluate"
        assert "no tree" in ledger[0]["error"]

    def test_unexpected_fault_also_lands_in_the_ledger(self, tmp_root: Path):
        adapter = FakeAdapter(evaluation=_evaluation_row())

        async def exploding_sandbox(workspace, *, image=None, timeout_seconds=None):
            raise ZeroDivisionError("bug nobody planned for")

        with pytest.raises(ZeroDivisionError):
            _run(svc.run_evaluation(adapter, EVAL_ID, fetcher=FakeFetcher(),
                                    sandbox_runner=exploding_sandbox, root=tmp_root))
        assert adapter.status_updates == ["evaluating", "failed"]

    def test_traversing_repo_paths_abort_before_any_container(self, tmp_root: Path):
        adapter = FakeAdapter(evaluation=_evaluation_row())
        fetcher = FakeFetcher(files={"../escape.tf": b"resource {}", "main.tf": b"{}"})
        sandbox = FakeSandbox()
        with pytest.raises(RepoAdoptError):
            _run(svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher,
                                    sandbox_runner=sandbox, root=tmp_root))
        assert sandbox.calls == []  # never reached the container
        assert adapter.status_updates == ["evaluating", "failed"]

    def test_missing_row_raises_lookup(self, tmp_root: Path):
        adapter = FakeAdapter()
        with pytest.raises(EvaluationNotFound):
            _run(svc.run_evaluation(adapter, "nope", fetcher=FakeFetcher(),
                                    sandbox_runner=FakeSandbox(), root=tmp_root))

    def test_decided_row_is_not_re_evaluable(self, tmp_root: Path):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED))
        with pytest.raises(EvaluationNotPending) as excinfo:
            _run(svc.run_evaluation(adapter, EVAL_ID, fetcher=FakeFetcher(),
                                    sandbox_runner=FakeSandbox(), root=tmp_root))
        assert excinfo.value.http_status == 409
        assert adapter.status_updates == []  # never flipped before the guard

    def test_an_already_claimed_row_may_be_retried(self, tmp_root: Path):
        adapter, fetcher, sandbox = _happy_evaluation(status=svc.STATUS_EVALUATING)
        result = _run(
            svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher, sandbox_runner=sandbox,
                               root=tmp_root)
        )
        assert result["status"] == "evaluated"
        assert adapter.status_updates == ["evaluating", "evaluated"]

    def test_pruning_is_best_effort_and_never_fatal(self, tmp_root: Path):
        stale = tmp_root / "older-row" / "run-old"
        stale.mkdir(parents=True)
        (stale / "main.tf").write_text("{}")
        import os
        import time

        stamp = time.time() - 48 * 3600
        os.utime(stale, (stamp, stamp))
        adapter, fetcher, sandbox = _happy_evaluation()
        _run(svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher, sandbox_runner=sandbox,
                                root=tmp_root))
        assert not stale.exists()


# ---------------------------------------------------------------------------
# Import offer + decision recording
# ---------------------------------------------------------------------------


class TestComputeImportOffer:
    def test_eligible_when_completed_scans_exist(self):
        offer = _run(svc.compute_import_offer(FakeAdapter(), project_id=PROJECT,
                                              cloud_account_ref=ACCOUNT_REF, region=REGION))
        assert offer["eligible"] is True
        assert offer["candidateSessions"] == [{"sessionId": "sess-1", "region": REGION,
                                               "status": "scanned", "totalResources": 12}]
        assert offer["hint"] == svc.IMPORT_OFFER_HINT

    def test_missing_region_alone_is_enough_to_withhold(self):
        offer = _run(svc.compute_import_offer(FakeAdapter(), project_id=PROJECT,
                                              cloud_account_ref=ACCOUNT_REF, region=""))
        assert offer["eligible"] is False and offer["reasons"] == [svc.IMPORT_OFFER_NO_COORDINATES]

    def test_probe_explosion_degrades_with_an_explanation(self):
        offer = _run(svc.compute_import_offer(BrokenSessionAdapter(), project_id=PROJECT,
                                              cloud_account_ref=ACCOUNT_REF, region=REGION))
        assert offer["eligible"] is False
        assert offer["reasons"][0].startswith("import-offer probe failed:")


class TestRecordDecision:
    def test_nonsense_word_is_a_400(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED))
        with pytest.raises(DecisionInvalid) as excinfo:
            _run(svc.record_decision(adapter, EVAL_ID, "shrug", actor=OWNER["uid"]))
        assert excinfo.value.http_status == 400
        assert adapter.writes == []

    def test_pending_row_cannot_be_decided(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_PENDING))
        with pytest.raises(DecisionInvalid) as excinfo:
            _run(svc.record_decision(adapter, EVAL_ID, svc.DECISION_REGENERATE,
                                     actor=OWNER["uid"]))
        assert excinfo.value.http_status == 409
        assert "completed evaluation" in str(excinfo.value)

    def test_second_decision_is_refused_louder_than_the_first(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(
            status=svc.STATUS_EVALUATED, decision=svc.DECISION_ADOPT_AS_IS,
            decided_by="uid-other", decided_at=datetime(2026, 12, 10, 6, 0, 0)))
        with pytest.raises(DecisionInvalid) as excinfo:
            _run(svc.record_decision(adapter, EVAL_ID, svc.DECISION_REGENERATE,
                                     actor=OWNER["uid"]))
        assert excinfo.value.http_status == 409
        assert "immutable" in str(excinfo.value)
        assert "uid-other" in str(excinfo.value)

    def test_unknown_row_raises_lookup(self):
        with pytest.raises(EvaluationNotFound):
            _run(svc.record_decision(FakeAdapter(), "nope", svc.DECISION_REGENERATE,
                                     actor=OWNER["uid"]))

    def test_happy_path_records_who_when_and_why(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED))
        row = _run(svc.record_decision(adapter, EVAL_ID, svc.DECISION_ADOPT_AS_IS,
                                       actor=OWNER["uid"], notes="matches the live VPC"))
        assert row["decision"] == svc.DECISION_ADOPT_AS_IS
        assert row["decided_by"] == OWNER["uid"]
        assert row["decision_notes"] == "matches the live VPC"
        assert row["status"] == svc.STATUS_EVALUATED
        write = next(w for w in adapter.writes if "SET decision" in w["sql"])
        assert write["params"]["id"] == EVAL_ID
        assert adapter.rows[EVAL_ID]["decision"] == svc.DECISION_ADOPT_AS_IS

    def test_long_notes_are_trimmed_not_rejected_here(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED))
        row = _run(svc.record_decision(adapter, EVAL_ID, svc.DECISION_REGENERATE,
                                       actor=OWNER["uid"], notes="x" * 5000))
        assert len(row["decision_notes"]) == 2000


# ---------------------------------------------------------------------------
# Router surface
# ---------------------------------------------------------------------------


class TestRouterAdoptRepo:
    def test_async_post_inserts_the_row_and_queues_work(self, monkeypatch):
        adapter = FakeAdapter()
        client = _make_client(adapter, OWNER)
        dispatched: List[Dict[str, Any]] = []
        monkeypatch.setattr(
            adopt_router_mod, "_dispatch_task",
            lambda name, *, kwargs: dispatched.append({"name": name, **kwargs}),
        )
        resp = client.post("/api/import/adopt-repo", json=_adopt_request())
        assert resp.status_code == 202
        body = resp.json()
        assert body["status"] == "evaluating"
        assert body["asyncMode"] is True
        assert body["taskId"] == "celery_worker.repo_adopt_evaluate"
        assert body["repo"] == REPO and body["branch"] == BRANCH and body["path"] == "."

        evaluation_id = body["evaluationId"]
        assert dispatched[0]["name"] == "celery_worker.repo_adopt_evaluate"
        assert dispatched[0]["evaluation_id"] == evaluation_id
        row = adapter.rows[evaluation_id]
        assert row["status"] == "pending"
        assert row["project_id"] == PROJECT and row["created_by"] == OWNER["uid"]
        assert row["cloud_account_ref"] == ACCOUNT_REF and row["region"] == REGION
        assert [audit["action"] for audit in adapter.audits] == ["import.adopt_repo.started"]

    def test_path_is_normalized_before_it_is_stored(self, monkeypatch):
        adapter = FakeAdapter()
        client = _make_client(adapter, OWNER)
        monkeypatch.setattr(adopt_router_mod, "_dispatch_task", lambda name, *, kwargs: None)
        resp = client.post("/api/import/adopt-repo",
                           json=_adopt_request(path="./modules//network/"))
        assert resp.status_code == 202
        assert resp.json()["path"] == "modules/network"

    def test_dispatch_failure_marks_the_row_failed(self, monkeypatch):
        adapter = FakeAdapter()
        client = _make_client(adapter, OWNER)

        def boom(name, *, kwargs):
            raise ConnectionError("broker down")

        monkeypatch.setattr(adopt_router_mod, "_dispatch_task", boom)
        resp = client.post("/api/import/adopt-repo", json=_adopt_request())
        assert resp.status_code == 502
        assert resp.json()["detail"]["code"] == "ADOPT_REPO_DISPATCH_FAILED"
        assert adapter.status_updates == ["failed"]

    @pytest.mark.parametrize(
        "override,field",
        [
            ({"repo": "widgets"}, "repo"),
            ({"repo": "acme/widgets/extra"}, "repo"),
            ({"projectId": "  "}, "projectId"),
            ({"branch": ""}, "branch"),
            ({"branch": "b" * 256}, "branch"),
            ({"path": "../escape"}, "path"),
            ({"path": "/etc/passwd"}, "path"),
            ({"path": "modules\\network"}, "path"),
            ({"path": "p" * 513}, "path"),
        ],
    )
    def test_bad_coordinates_are_structured_422s(self, monkeypatch, override, field):
        adapter = FakeAdapter()
        client = _make_client(adapter, OWNER)
        monkeypatch.setattr(adopt_router_mod, "_dispatch_task", lambda name, *, kwargs: None)
        resp = client.post("/api/import/adopt-repo", json=_adopt_request(**override))
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["code"] == "ADOPT_REPO_INVALID_TARGET"
        assert detail["field"] == field
        assert adapter.rows == {}  # nothing was written for a bad request

    def test_member_cannot_point_the_platform_at_a_repo(self, monkeypatch):
        adapter = FakeAdapter(role_probe="member")
        client = _make_client(adapter, MEMBER)
        monkeypatch.setattr(adopt_router_mod, "_dispatch_task", lambda name, *, kwargs: None)
        resp = client.post("/api/import/adopt-repo", json=_adopt_request())
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "ADOPT_REPO_MANAGER_REQUIRED"

    def test_no_database_is_a_503(self, monkeypatch):
        app = FastAPI()
        app.include_router(adopt_router_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(OWNER)
        app.dependency_overrides[adopt_router_mod.get_repo_adopt_adapter] = lambda: None
        monkeypatch.setattr(adopt_router_mod, "_dispatch_task", lambda name, *, kwargs: None)
        resp = TestClient(app).post("/api/import/adopt-repo", json=_adopt_request())
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"

    def test_sync_mode_answers_with_the_report(self, tmp_root: Path, monkeypatch):
        adapter = FakeAdapter()
        client = _make_client(adapter, OWNER)
        monkeypatch.setattr(svc, "default_fetcher", FakeFetcher())
        monkeypatch.setattr(svc, "default_sandbox_runner", FakeSandbox())
        resp = client.post("/api/import/adopt-repo", json=_adopt_request(asyncMode=False))
        assert resp.status_code == 202  # route-level code; the BODY is the report
        body = resp.json()
        assert body["status"] == "evaluated"
        assert body["schemaVersion"] == 1
        assert body["providerReport"]["overallVerdict"] in ("aligned", "warnings", "mismatches")
        evaluation_id = body["evaluationId"]
        assert adapter.rows[evaluation_id]["status"] == "evaluated"
        assert [audit["action"] for audit in adapter.audits] == [
            "import.adopt_repo.started",
            "import.adopt_repo.completed",
        ]

    def test_inline_evaluation_fault_is_a_502(self, tmp_root: Path, monkeypatch):
        adapter = FakeAdapter()
        client = _make_client(adapter, OWNER)

        async def dead_fetcher(repo, branch, path):
            raise RepoAdoptError("Gitea is not configured")

        monkeypatch.setattr(svc, "default_fetcher", dead_fetcher)
        resp = client.post("/api/import/adopt-repo", json=_adopt_request(asyncMode=False))
        assert resp.status_code == 502
        assert resp.json()["detail"]["code"] == "ADOPT_REPO_EVALUATION_FAILED"
        assert adapter.status_updates == ["evaluating", "failed"]


class TestRouterReads:
    def test_summary_projection(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(
            status=svc.STATUS_EVALUATED, decision=svc.DECISION_ADOPT_AS_IS,
            decided_by=OWNER["uid"], decided_at=datetime(2026, 12, 10, 6, 0, 0),
            errors=json.dumps([{"phase": "evaluate", "error": "transient"}])))
        resp = _make_client(adapter, OWNER).get(f"/api/import/adopt-repo/{EVAL_ID}")
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "evaluationId": EVAL_ID,
            "projectId": PROJECT,
            "repo": REPO,
            "branch": BRANCH,
            "path": TARGET_PATH,
            "status": "evaluated",
            "cloudAccountRef": ACCOUNT_REF,
            "region": REGION,
            "decision": "adopt_as_is",
            "decidedBy": OWNER["uid"],
            "decidedAt": "2026-12-10 06:00:00",
            "createdAt": "2026-12-10 05:00:00",
            "updatedAt": None,
            "errorCount": 1,
        }

    def test_unknown_evaluation_404s_on_every_read(self):
        client = _make_client(FakeAdapter(), OWNER)
        assert client.get("/api/import/adopt-repo/nope").status_code == 404
        resp = client.get("/api/import/adopt-repo/nope/report")
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "ADOPT_EVALUATION_NOT_FOUND"

    def test_report_while_working_is_a_409(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATING))
        resp = _make_client(adapter, OWNER).get(f"/api/import/adopt-repo/{EVAL_ID}/report")
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["code"] == "ADOPT_EVALUATION_NOT_COMPLETE"
        assert detail["currentStatus"] == "evaluating"

    def test_failed_row_answers_200_with_its_ledger(self, tmp_root: Path):
        adapter = FakeAdapter(evaluation=_evaluation_row())
        with pytest.raises(RepoAdoptError):
            _run(svc.run_evaluation(adapter, EVAL_ID,
                                    fetcher=FakeFetcher(error=RepoAdoptError("boom")),
                                    sandbox_runner=FakeSandbox(), root=tmp_root))
        resp = _make_client(adapter, OWNER).get(f"/api/import/adopt-repo/{EVAL_ID}/report")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        assert body["report"] is None
        assert body["errors"][0]["phase"] == "evaluate"

    def test_completed_report_is_served_verbatim(self, tmp_root: Path):
        adapter, fetcher, sandbox = _happy_evaluation()
        _run(svc.run_evaluation(adapter, EVAL_ID, fetcher=fetcher, sandbox_runner=sandbox,
                                root=tmp_root))
        resp = _make_client(adapter, OWNER).get(f"/api/import/adopt-repo/{EVAL_ID}/report")
        assert resp.status_code == 200
        body = resp.json()
        assert body["evaluationId"] == EVAL_ID and body["status"] == "evaluated"
        assert body["decision"] is None
        assert body["report"]["schemaVersion"] == 1
        assert body["report"]["sandbox"]["verdict"] == "valid_and_planned"
        assert body["report"]["importOffer"]["eligible"] is True


class TestRouterDecision:
    def test_happy_decision_is_recorded_and_audited(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED))
        resp = _make_client(adapter, OWNER).post(
            f"/api/import/adopt-repo/{EVAL_ID}/decision",
            json={"decision": "adopt_as_is", "notes": "matches the live VPC"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["evaluationId"] == EVAL_ID and body["status"] == "evaluated"
        assert body["decision"]["decision"] == "adopt_as_is"
        assert body["decision"]["decidedBy"] == OWNER["uid"]
        assert body["decision"]["notes"] == "matches the live VPC"
        assert [audit["action"] for audit in adapter.audits] == ["import.adopt_repo.decision"]
        assert adapter.audits[0]["details"] == {"project_id": PROJECT,
                                                "decision": "adopt_as_is",
                                                "notes_length": len("matches the live VPC")}

    def test_unknown_evaluation_404s(self):
        resp = _make_client(FakeAdapter(), OWNER).post(
            "/api/import/adopt-repo/nope/decision", json={"decision": "regenerate"})
        assert resp.status_code == 404

    def test_double_decision_is_a_409(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(
            status=svc.STATUS_EVALUATED, decision=svc.DECISION_REGENERATE,
            decided_by="uid-other", decided_at=datetime(2026, 12, 10, 6, 0, 0)))
        resp = _make_client(adapter, OWNER).post(
            f"/api/import/adopt-repo/{EVAL_ID}/decision", json={"decision": "adopt_as_is"})
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "ADOPT_DECISION_INVALID"
        assert "immutable" in resp.json()["detail"]["message"]

    def test_undecided_lifecycle_is_a_409(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_PENDING))
        resp = _make_client(adapter, OWNER).post(
            f"/api/import/adopt-repo/{EVAL_ID}/decision", json={"decision": "adopt_as_is"})
        assert resp.status_code == 409

    def test_nonsense_decision_is_a_400(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED))
        resp = _make_client(adapter, OWNER).post(
            f"/api/import/adopt-repo/{EVAL_ID}/decision", json={"decision": "maybe"})
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "ADOPT_DECISION_INVALID"

    def test_runaway_notes_are_a_400(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED))
        resp = _make_client(adapter, OWNER).post(
            f"/api/import/adopt-repo/{EVAL_ID}/decision",
            json={"decision": "adopt_as_is", "notes": "x" * 2001},
        )
        assert resp.status_code == 400
        assert adapter.writes == []

    def test_member_may_watch_but_not_sign(self):
        adapter = FakeAdapter(evaluation=_evaluation_row(status=svc.STATUS_EVALUATED),
                              role_probe="member")
        client = _make_client(adapter, MEMBER)
        assert client.get(f"/api/import/adopt-repo/{EVAL_ID}").status_code == 200
        resp = client.post(f"/api/import/adopt-repo/{EVAL_ID}/decision",
                           json={"decision": "adopt_as_is"})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "ADOPT_REPO_MANAGER_REQUIRED"


# ---------------------------------------------------------------------------
# Migration sanity (filesystem-walked chain, single head invariant)
# ---------------------------------------------------------------------------


def _revision_literals(path: Path):
    """Pull the scalar ``revision`` / ``down_revision`` literals out of a file."""
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    revision = down_revision = None
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        if not isinstance(target, ast.Name) or target.id not in {"revision", "down_revision"}:
            continue
        literal = value.value if isinstance(value, ast.Constant) else None
        if target.id == "revision":
            revision = literal
        else:
            down_revision = literal
    return revision, down_revision


def _graph():
    revisions: Dict[str, str] = {}
    revises: Dict[str, Optional[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down_revision = _revision_literals(path)
        if not revision:
            continue
        revisions[revision] = path.name
        revises[revision] = down_revision
    return revisions, revises


class TestMigration037:
    def test_file_exists_and_chains_onto_zero_three_six(self):
        assert MIGRATION_FILE.exists(), "migration 037 must exist for the chain test"
        revision, down_revision = _revision_literals(MIGRATION_FILE)
        assert revision == "037"
        assert down_revision == "036"

    def test_graph_has_a_single_head_and_it_is_this_one(self):
        revisions, revises = _graph()
        heads = sorted(revision for revision in revisions if revision not in set(revises.values()))
        # Successor migrations (e.g. F2.7's 038) legitimately extend the chain, so
        # assert the INVARIANT (exactly one head) instead of pinning the numeral —
        # house style per the drift chain tests ("the head is deliberately NOT pinned").
        assert len(heads) == 1, f"expected exactly one head, got {heads}"
        assert "037" in revisions, "037_repo_adoption must remain in the chain"
        assert revisions["037"] == MIGRATION_FILE.name

    def test_ddl_carries_the_table_indexes_and_checks(self):
        text = MIGRATION_FILE.read_text(encoding="utf-8")
        assert "CREATE TABLE IF NOT EXISTS repo_adoption_evaluations" in text
        assert "PRIMARY KEY (id)" in text
        for column in ("project_id", "repo", "branch", "path", "cloud_account_ref", "region",
                       "files_collected", "report_json", "decision", "decided_by", "decided_at",
                       "decision_notes", "errors", "created_by", "created_at", "updated_at"):
            assert column in text
        assert "CONSTRAINT repo_adoption_statusKnown" in text
        assert "CONSTRAINT repo_adoption_decisionKnown" in text
        assert "decision IS NULL OR decision IN ('adopt_as_is', 'regenerate')" in text
        assert "CREATE INDEX IF NOT EXISTS idx_repo_adoption_project" in text
        assert "ON repo_adoption_evaluations (project_id, created_at DESC)" in text
        # downgrade tears down in reverse order, guarded throughout
        assert text.index("DROP INDEX IF EXISTS idx_repo_adoption_project") < text.index(
            "DROP TABLE IF EXISTS repo_adoption_evaluations"
        )

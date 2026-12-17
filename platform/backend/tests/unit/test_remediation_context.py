# SPDX-License-Identifier: MPL-2.0
"""F7.3 RAG context assembly - offline, no DB, no cloud, no LLM.

The section that matters most in this suite is the one that is NOT available: a
context assembler that invents evidence is worse than one that admits ignorance,
so most tests here assert the SHAPE OF AN ABSENCE (``available: false`` plus an
honest ``reason``) rather than the shape of a success.

Fixture notes:
  * repositories are built under ``tmp_path``; a real ``git init`` + commit runs
    when the git CLI exists, and the git-specific assertions skip themselves when
    it does not (CI images differ, and a skipped probe beats a flaky one);
  * the DB double mimics the two shapes the assembler tolerates - positional
    tuples and mappings - and can be told the table is missing, which is what a
    fresh database looks like.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_remediation_context.py -q
"""

import asyncio
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.remediation import context_assembler as ca  # noqa: E402
from services.remediation import well_architected  # noqa: E402

PROJECT = "proj-ctx"
FIXED_NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Doubles / fixtures
# ---------------------------------------------------------------------------


class FakeAssemblerAdapter:
    """Answers the two SELECTs the assembler issues; everything else explodes."""

    def __init__(
        self,
        *,
        audit_rows: Optional[List[Dict[str, Any]]] = None,
        prior_rows: Optional[List[Dict[str, Any]]] = None,
        missing_prior_table: bool = False,
        explode_on: Optional[str] = None,
    ) -> None:
        self.audit_rows = audit_rows or []
        self.prior_rows = prior_rows or []
        self.missing_prior_table = missing_prior_table
        self.explode_on = explode_on
        self.calls: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params or {})})
        if self.explode_on and self.explode_on in statement:
            raise RuntimeError(f"{self.explode_on} exploded")
        if "FROM audit_logs" in statement:
            return [
                (row["id"], row["user_id"], row["action"], row["resource_type"], row["resource_id"], row["created_at"])
                for row in self.audit_rows
            ]
        if "FROM remediation_proposals" in statement:
            if self.missing_prior_table:
                raise RuntimeError('relation "remediation_proposals" does not exist')
            wanted = {
                value
                for key, value in (params or {}).items()
                if key.startswith("prior_status_")
            }
            return [
                (row["id"], row["status"], row["title"], row["expected_outcome"], row["created_at"])
                for row in self.prior_rows
                if row["status"] in wanted
            ]
        raise AssertionError(f"unexpected SQL: {statement}")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A small IaC checkout, initialised as a git repo when git is available."""
    root = tmp_path / "sandboxes" / PROJECT
    (root / "modules").mkdir(parents=True)
    (root / "main.tf").write_text(
        'resource "aws_security_group" "web" {\n  ingress {\n    cidr_blocks = ["0.0.0.0/0"]\n  }\n}\n',
        encoding="utf-8",
    )
    (root / "modules" / "s3.tf").write_text('resource "aws_s3_bucket" "logs" {}\n', encoding="utf-8")
    (root / "playbook_site.yml").write_text("- hosts: all\n", encoding="utf-8")
    (root / ".git").mkdir()  # presence marker; real git below when available
    (root / ".terraform").mkdir()
    (root / ".terraform" / "bloody.hcl").write_text("// cached provider\n", encoding="utf-8")
    return root


def _have_git() -> bool:
    return shutil.which("git") is not None


def _run_git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(root.parent),
            "GIT_AUTHOR_NAME": "tester",
            "GIT_AUTHOR_EMAIL": "tester@example.com",
            "GIT_COMMITTER_NAME": "tester",
            "GIT_COMMITTER_EMAIL": "tester@example.com",
        },
    )


def _assemble(**kwargs: Any) -> Dict[str, Any]:
    kwargs.setdefault("now", FIXED_NOW)
    return asyncio.run(ca.assemble_context(kwargs.pop("project_id", PROJECT), **kwargs))


@pytest.fixture(autouse=True)
def _neutral_environment(monkeypatch: pytest.MonkeyPatch):
    """Nobody's accidental env vars may decide what a test observes."""
    for name in (ca.REPO_DIR_ENV, ca.POLICIES_DIR_ENV, ca.WORKSPACE_ROOT_ENV):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Skeleton
# ---------------------------------------------------------------------------


def test_context_has_exactly_the_documented_shape():
    context = _assemble()

    assert context["project_id"] == PROJECT
    assert context["generated_at"].startswith("2026-03-01T12:00:00")
    assert set(context["manifest"]) == set(ca.SECTION_ORDER)
    for name in ca.SECTION_ORDER:
        assert name in context
        entry = context["manifest"][name]
        assert set(entry) == {"section", "available", "source", "note"}
        assert isinstance(entry["available"], bool)


def test_every_unsourcable_section_reports_an_honest_reason():
    """Nothing here has a repo, a database, a policies checkout or live creds."""
    context = _assemble(adapter=None)

    for name in ("state_summary", "live_attributes", "change_history", "policy_pack", "past_resolutions"):
        section = context[name]
        assert section["available"] is False, name
        assert section["reason"].strip(), f"{name} must explain itself"
        assert context["manifest"][name]["available"] is False


def test_manual_trigger_is_labelled_as_such():
    context = _assemble(drift_event=None)

    assert context["trigger"]["available"] is True
    assert context["trigger"]["event"]["source"] == "manual"


def test_supplied_drift_event_is_echoed_verbatim():
    event = {"resource_type": "aws_security_group", "notes": "opened 22/tcp to the world"}

    context = _assemble(drift_event=event)

    assert context["trigger"]["event"] == event


# ---------------------------------------------------------------------------
# repo_head
# ---------------------------------------------------------------------------


def test_repo_head_reads_files_when_the_directory_exists(repo: Path):
    context = _assemble(repo_dir=str(repo))

    section = context["repo_head"]
    assert section["available"] is True
    assert set(section["files"]) == {"main.tf", "modules/s3.tf", "playbook_site.yml"}
    assert section["files"]["main.tf"].startswith('resource "aws_security_group"')
    assert ".terraform" not in "".join(section["files"]), "provider caches are not authored intent"


def test_repo_head_resolves_through_the_env_var(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(ca.REPO_DIR_ENV, str(repo))

    context = _assemble()

    assert context["repo_head"]["available"] is True
    assert context["repo_head"]["root"] == repo.as_posix()


def test_repo_head_falls_back_to_the_sandbox_layout(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(ca.WORKSPACE_ROOT_ENV, "/tmp/does-not-exist-anywhere")

    context = _assemble()

    section = context["repo_head"]
    assert section["available"] is False
    assert "/tmp/does-not-exist-anywhere/" in section["reason"]
    assert PROJECT in section["reason"]


def test_repo_head_reports_a_missing_checkout_without_guessing(tmp_path: Path):
    context = _assemble(repo_dir=str(tmp_path / "nope"))

    section = context["repo_head"]
    assert section["available"] is False
    assert "No repository directory" in section["reason"]


def test_repo_head_reads_git_history_when_available(repo: Path):
    if not _have_git():
        pytest.skip("git CLI unavailable in this environment")
    shutil.rmtree(repo / ".git")
    _run_git(repo, "init", "-q")
    _run_git(repo, "add", "-A")
    _run_git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "baseline")

    section = _assemble(repo_dir=str(repo))["repo_head"]

    assert section["available"] is True
    assert section["head_sha"], "rev-parse HEAD must yield a sha in a real repository"
    assert len(section["log"]) == 1
    assert "baseline" in section["log"][0]


def test_repo_file_read_is_bounded(tmp_path: Path):
    root = tmp_path / "many"
    root.mkdir()
    for index in range(ca.MAX_IAC_FILES + 5):
        (root / f"part_{index:03d}.tf").write_text("# filler\n", encoding="utf-8")

    section = _assemble(repo_dir=str(root))["repo_head"]

    assert section["available"] is True
    assert section["file_count"] == ca.MAX_IAC_FILES
    assert "truncation" in section




# ---------------------------------------------------------------------------
# T16 (kanban t_d5116232): workspace-keyed sandbox resolution
# ---------------------------------------------------------------------------


def _sandbox_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Build BOTH ``<root>/<workspace>/main.tf`` and ``<root>/<PROJECT>/main.tf``
    with distinct marker content, so a winner is unambiguous."""
    root = tmp_path / "sandboxes"
    dirs = {"workspace": root / "ws-1", "project": root / PROJECT}
    for label, directory in dirs.items():
        directory.mkdir(parents=True)
        (directory / "main.tf").write_text(
            f'resource "null_resource" "{label}" {{}}\n', encoding="utf-8"
        )
    monkeypatch.setenv(ca.WORKSPACE_ROOT_ENV, str(root))
    return dirs["workspace"], dirs["project"]


def test_repo_head_prefers_the_workspace_sandbox_over_the_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """IaC sandboxes are keyed by WORKSPACE id; that rung wins even when a
    project-id directory also exists (strict precedence, per mission spec)."""
    workspace_dir, _ = _sandbox_pair(tmp_path, monkeypatch)

    context = _assemble(workspace_id="ws-1")

    section = context["repo_head"]
    assert section["available"] is True
    assert section["root"] == workspace_dir.as_posix()
    assert section["files"]["main.tf"].startswith('resource "null_resource" "workspace"')


def test_explicit_repo_dir_beats_workspace_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _sandbox_pair(tmp_path, monkeypatch)
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    (explicit / "main.tf").write_text('# explicit wins\n', encoding="utf-8")

    context = _assemble(repo_dir=str(explicit), workspace_id="ws-1")

    assert context["repo_head"]["available"] is True
    assert context["repo_head"]["root"] == explicit.as_posix()


def test_repo_dir_env_beats_workspace_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, project_dir = _sandbox_pair(tmp_path, monkeypatch)
    monkeypatch.setenv(ca.REPO_DIR_ENV, str(project_dir))

    context = _assemble(workspace_id="ws-1")

    assert context["repo_head"]["available"] is True
    assert context["repo_head"]["root"] == project_dir.as_posix()


@pytest.mark.parametrize("workspace_id", [None, ""])
def test_missing_workspace_id_falls_back_to_the_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace_id: Optional[str]
):
    """No workspace => today's behaviour: guess ``<root>/<project_id>``."""
    root = tmp_path / "sandboxes"
    monkeypatch.setenv(ca.WORKSPACE_ROOT_ENV, str(root))

    context = _assemble(workspace_id=workspace_id)

    section = context["repo_head"]
    assert section["available"] is False
    assert (root / PROJECT).as_posix() in section["reason"]


def test_gap_label_when_no_candidate_directory_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A supplied-but-absent workspace dir is an honest gap naming THAT path."""
    monkeypatch.setenv(ca.WORKSPACE_ROOT_ENV, str(tmp_path / "sandboxes"))

    context = _assemble(workspace_id="ws-gone")

    section = context["repo_head"]
    assert section["available"] is False
    assert "ws-gone" in section["reason"]
    assert PROJECT not in section["reason"]

# ---------------------------------------------------------------------------
# change_history / past_resolutions
# ---------------------------------------------------------------------------


def test_change_history_merges_audit_rows_with_commits(repo: Path):
    adapter = FakeAssemblerAdapter(
        audit_rows=[
            {
                "id": "a1",
                "user_id": "u1",
                "action": "update",
                "resource_type": "security_group",
                "resource_id": PROJECT,
                "created_at": FIXED_NOW,
            }
        ]
    )

    context = _assemble(adapter=adapter, repo_dir=str(repo))

    section = context["change_history"]
    assert section["available"] is True
    assert section["entries"][0]["action"] == "update"
    assert section["entries"][0]["created_at"].startswith("2026-03-01")
    assert section["counts"]["audit_entries"] == 1


def test_change_history_reports_a_database_fault_as_a_gap():
    adapter = FakeAssemblerAdapter(explode_on="audit_logs")

    context = _assemble(adapter=adapter)

    section = context["change_history"]
    assert section["available"] is False
    assert "RuntimeError" in section["reason"]


def test_change_history_keeps_git_commits_when_the_database_complains(repo: Path):
    """Commits alone are still evidence - and the missing half is disclosed."""
    if not _have_git():
        pytest.skip("git CLI unavailable in this environment")
    shutil.rmtree(repo / ".git")
    _run_git(repo, "init", "-q")
    _run_git(repo, "add", "-A")
    _run_git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "baseline")
    adapter = FakeAssemblerAdapter(explode_on="audit_logs")

    section = _assemble(adapter=adapter, repo_dir=str(repo))["change_history"]

    assert section["available"] is True, "commits alone are still evidence"
    assert section["entries"] == []
    assert section["commits"], "the git half survived the database fault"


def test_change_history_without_anything_is_a_gap():
    context = _assemble(adapter=FakeAssemblerAdapter())

    section = context["change_history"]
    assert section["available"] is True  # the QUERY worked; there is simply no history
    assert section["counts"] == {"audit_entries": 0, "commits": 0}


def test_past_resolutions_degrade_when_the_table_does_not_exist():
    adapter = FakeAssemblerAdapter(missing_prior_table=True)

    context = _assemble(adapter=adapter)

    section = context["past_resolutions"]
    assert section["available"] is False
    assert "remediation_proposals" in section["reason"] + (section.get("note") or "")


def test_past_resolutions_return_prior_verdicts():
    adapter = FakeAssemblerAdapter(
        prior_rows=[
            {
                "id": "p1",
                "status": "rejected",
                "title": "Rejected: too broad",
                "expected_outcome": "no change",
                "created_at": FIXED_NOW,
            },
            {
                "id": "p2",
                "status": "drafted",  # unsettled verdict: not recall-worthy
                "title": "In flight",
                "expected_outcome": None,
                "created_at": FIXED_NOW,
            },
        ]
    )

    context = _assemble(adapter=adapter)

    proposals = context["past_resolutions"]["proposals"]
    assert [row["id"] for row in proposals] == ["p1"]


def test_assembly_never_raises_even_when_the_adapter_is_hostile():
    adapter = FakeAssemblerAdapter(explode_on="SELECT")

    context = _assemble(adapter=adapter)

    for name in ca.SECTION_ORDER:
        assert isinstance(context[name], dict)
    assert context["manifest"]["change_history"]["available"] is False


# ---------------------------------------------------------------------------
# live_attributes / policy_pack / well_architected
# ---------------------------------------------------------------------------


def test_live_attributes_are_declared_absent_until_a_provider_is_injected():
    context = _assemble()

    assert context["live_attributes"] == {
        "available": False,
        "reason": "live cloud refresh lands with F2.x/F5 seams",
    }


def test_live_attributes_use_an_injected_provider():
    context = _assemble(live_attrs_provider=lambda pid: {"ingress": ["0.0.0.0/0"]})

    assert context["live_attributes"]["available"] is True
    assert context["live_attributes"]["attributes"] == {"ingress": ["0.0.0.0/0"]}


def test_a_broken_provider_degrades_instead_of_crashing():
    def hostile(_pid: str) -> Dict[str, Any]:
        raise PermissionError("no credentials for this project")

    context = _assemble(live_attrs_provider=hostile)

    assert context["live_attributes"]["available"] is False
    assert "PermissionError" in context["live_attributes"]["reason"]


def test_policy_pack_names_the_missing_bootstrap(tmp_path: Path):
    context = _assemble()

    assert context["policy_pack"]["available"] is False
    assert "F7.12" in context["policy_pack"]["reason"]


def test_policy_pack_lists_rules_and_versions_a_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    policies = tmp_path / "iacgenie-policies"
    policies.mkdir()
    (policies / "baseline.rego").write_text("package iacgenie\n", encoding="utf-8")
    (policies / "network.rules").write_text("deny by extension\n", encoding="utf-8")
    (policies / "VERSION").write_text("2026.02.1\n", encoding="utf-8")
    monkeypatch.setenv(ca.POLICIES_DIR_ENV, str(policies))

    section = _assemble()["policy_pack"]

    assert section["available"] is True
    assert section["version"] == "2026.02.1"
    assert section["rule_files"] == ["baseline.rego", "network.rules"]
    assert section["writable_by_agents"] is False, "the drafter must never edit its own rules"


def test_well_architected_selection_is_bounded_and_topic_aware():
    context = _assemble(drift_event={"topics": ["encryption", "s3"]})

    section = context["well_architected"]
    assert section["available"] is True
    assert len(section["excerpts"]) <= ca.WA_EXCERPT_LIMIT
    assert section["excerpts"], "the bundled corpus always grounds something"
    assert "not a live AWS fetch" in section["corpus_note"]


def test_well_architected_prefers_overlap_over_pillar_spread_alone():
    excerpts = well_architected.select_excerpts(["security-group", "ingress", "public"], limit=1)

    assert len(excerpts) == 1
    assert excerpts[0]["topics"] and "security-group" in excerpts[0]["topics"]


# ---------------------------------------------------------------------------
# Corpus loading (the WA extension point)
# ---------------------------------------------------------------------------


def test_bundled_corpus_is_labelled_as_curated_not_fetched():
    excerpts = well_architected.load_excerpts()

    assert excerpts, "the bundle must ship with the package"
    assert all(row["source"] == well_architected.SEED_SOURCE for row in excerpts)
    assert "bundled seed excerpt" in well_architected.SEED_SOURCE
    assert {row["pillar"] for row in excerpts} >= {
        "security",
        "reliability",
        "operational-excellence",
        "performance",
        "cost-optimization",
        "sustainability",
    }, "all six pillars must be represented"


def test_extra_corpora_merge_under_their_own_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bundled_only = len(well_architected.load_excerpts())

    extra = tmp_path / "corpora"
    extra.mkdir()
    (extra / "site_standard.json").write_text(
        '[{"id": "site-1", "pillar": "security", "topics": ["vault"],'
        ' "title": "Use Vault for secrets", "guidance": "Never bake secrets into HCL."}]',
        encoding="utf-8",
    )
    monkeypatch.setenv(well_architected.EXTRA_DIRS_ENV, str(extra))

    excerpts = well_architected.load_excerpts()

    assert len(excerpts) == bundled_only + 1, "the extension point ADDS, it never replaces"
    site = [row for row in excerpts if row["id"] == "site-1"]
    assert site, "the operator corpus must be picked up"
    assert "site_standard.json" in site[0]["source"], "provenance names the file of origin"
    assert site[0]["source"].startswith(well_architected.EXTERNAL_SOURCE_PREFIX)


def test_a_malformed_corpus_file_is_skipped_not_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    extra = tmp_path / "broken"
    extra.mkdir()
    (extra / "oops.json").write_text("{not json at all", encoding="utf-8")
    monkeypatch.setenv(well_architected.EXTRA_DIRS_ENV, str(extra))

    excerpts = well_architected.load_excerpts()

    assert excerpts, "the bundled corpus must survive a broken neighbour"
    assert all(row["source"] == well_architected.SEED_SOURCE for row in excerpts)


def test_selection_is_capped_and_deduplicated():
    chosen = well_architected.select_excerpts(["security", "iam"], limit=3)

    assert len(chosen) == 3
    assert len({row["id"] for row in chosen}) == 3
    assert all("weight" not in row for row in chosen), "scorer internals stay internal"


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------


def test_rendering_keeps_every_availability_marker():
    context = _assemble(adapter=None)

    rendered = ca.render_context_for_prompt(context)

    for name in ca.SECTION_ORDER:
        heading = f"== {name.replace('_', ' ').upper()} =="
        assert heading in rendered, f"{heading} missing"
    assert rendered.count("[AVAILABLE]") == sum(
        1 for entry in context["manifest"].values() if entry["available"]
    )
    assert rendered.count("[UNAVAILABLE:") == sum(
        1 for entry in context["manifest"].values() if not entry["available"]
    )


def test_rendering_marks_unavailable_sections_with_their_reason():
    rendered = ca.render_context_for_prompt(_assemble(adapter=None))

    assert "[UNAVAILABLE: live cloud refresh lands with F2.x/F5 seams]" in rendered


def test_rendering_truncates_the_longest_section_and_says_so(repo: Path):
    (repo / "big.tf").write_text("x" * 40_000, encoding="utf-8")
    context = _assemble(repo_dir=str(repo))

    roomy = ca.render_context_for_prompt(context, max_chars=200_000)
    squeezed = ca.render_context_for_prompt(context, max_chars=6_000)

    assert len(squeezed) < len(roomy)
    assert ca.TRUNCATION_MARKER.strip() in squeezed
    assert squeezed.count("[UNAVAILABLE:") == roomy.count("[UNAVAILABLE:"), "markers survive trimming"
    for name in ca.SECTION_ORDER:
        assert f"== {name.replace('_', ' ').upper()} ==" in squeezed


def test_rendering_is_deterministic():
    context = _assemble(adapter=FakeAssemblerAdapter())

    assert ca.render_context_for_prompt(context) == ca.render_context_for_prompt(context)


def test_rendering_survives_nonsense_input():
    assert ca.render_context_for_prompt(None) == ""  # type: ignore[arg-type]
    assert ca.render_context_for_prompt({}) != ""


def test_row_as_dict_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): RowMapping is not a dict; context reads stay live."""
    from _row_shape_fakes import _Row
    from services.remediation import context_assembler as ca

    record = ca._row_as_dict(_Row({"key": "value", "other": 2}), ("key", "other"))
    assert record == {"key": "value", "other": 2}

# SPDX-License-Identifier: MPL-2.0
"""Locate, validate and version the SEPARATE ``iacgenie-policies`` bundle.

Governance (EVOLUTION-PLAN F7 design §2/§4-G2, action item F7.12): the policy
bundle lives in its OWN repository with its own owners. An agent optimising
for green pipelines will happily edit co-located policies, so:

* the platform only ever READS the bundle (this module exposes no writers,
  and :mod:`services.gates` mounts it ``:ro`` into every container);
* the bundle version + git HEAD are recorded on every gate result, so a
  verdict is reproducible and auditable;
* rule changes are human acts (edit rego → bump VERSION → changelog → tag).

Resolution order for the bundle directory:

1. ``$IACGENIE_POLICIES_DIR`` (explicit deployment override — in production
   this points at a clone of the separate repo, mounted read-only);
2. the bootstrap seed committed at ``<repo_root>/iacgenie-policies`` (the
   F7.12 baseline; byte-identical to what is pushed to the policies remote).

Bundle selection (F7.4 "stricter bundles for security-severity drift"):

* explicit request wins (``bundle="strict"``);
* ``category == "security"`` OR ``severity in {high, critical}`` → ``strict``;
* otherwise ``baseline`` — the floor applies to EVERY proposal, human or
  machine, with no exemption flag.
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Bundles shipped by the seed; order is presentation-only.
BUNDLES = ("baseline", "strict")

#: Severities that escalate to the strict bundle automatically.
STRICT_SEVERITIES = frozenset({"high", "critical"})

#: Drift categories that escalate to the strict bundle automatically.
STRICT_CATEGORIES = frozenset({"security"})

#: Repo-root relative location of the bootstrap seed.
SEED_RELPATH = Path("iacgenie-policies")


class PoliciesRepoError(RuntimeError):
    """The configured policies directory is missing or structurally invalid."""


def repo_root() -> Path:
    """``<repo_root>`` derived from this file's location.

    services/gates/policies_repo.py → parents: [0]=gates [1]=services
    [2]=backend [3]=platform [4]=repo root.
    """
    return Path(__file__).resolve().parents[4]


def policies_dir() -> Path:
    """Absolute path of the bundle directory (override or seed)."""
    override = os.getenv("IACGENIE_POLICIES_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (repo_root() / SEED_RELPATH).resolve()


@dataclass
class PoliciesStatus:
    """Everything the API/UI needs to know about the bundle in use."""

    path: str
    version: str
    bundles: Dict[str, str] = field(default_factory=dict)  # name → abs dir
    git_head: Optional[str] = None
    writable_by_service: bool = False
    warnings: List[str] = field(default_factory=list)
    source: str = "seed"  # "seed" | "override"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "version": self.version,
            "bundles": dict(self.bundles),
            "git_head": self.git_head,
            "writable_by_service": self.writable_by_service,
            "warnings": list(self.warnings),
            "source": self.source,
        }


def _git_head(directory: Path) -> Optional[str]:
    """Best-effort ``git rev-parse HEAD`` — but ONLY when ``directory`` is
    itself the repository root. The bootstrap seed lives INSIDE the platform
    clone; reporting the platform's HEAD there would misattribute the bundle
    version, so a seed copy honestly reports ``None`` (no git metadata)."""
    try:
        toplevel = subprocess.run(  # noqa: S603,S607 - fixed argv, read-only query
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if toplevel.returncode != 0:
            return None
        root = Path(toplevel.stdout.strip()).resolve()
        if root != directory.resolve():
            return None  # nested inside another repo (the seed copy) — not OUR git
        head = subprocess.run(  # noqa: S603,S607
            ["git", "-C", str(directory), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if head.returncode != 0:
        return None
    return head.stdout.strip() or None


def validate_policies_directory(directory: Path) -> Dict[str, str]:
    """Structural validation; returns ``{bundle_name: abs_dir}``.

    Raises :class:`PoliciesRepoError` when the directory or any bundle is
    missing/empty — a gate must NEVER silently judge against nothing.
    """
    if not directory.is_dir():
        raise PoliciesRepoError(
            f"policies directory {directory} does not exist — set IACGENIE_POLICIES_DIR "
            f"or ensure the bootstrap seed '{SEED_RELPATH}' is present at the repo root"
        )
    found: Dict[str, str] = {}
    problems: List[str] = []
    for bundle in BUNDLES:
        bundle_dir = directory / "policy" / bundle
        rego_files = sorted(bundle_dir.glob("*.rego")) if bundle_dir.is_dir() else []
        if not rego_files:
            problems.append(f"bundle '{bundle}' has no .rego files at {bundle_dir}")
            continue
        found[bundle] = str(bundle_dir)
    if problems:
        raise PoliciesRepoError("; ".join(problems))
    return found


def read_version(directory: Path) -> str:
    version_file = directory / "VERSION"
    if version_file.is_file():
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    return "0.0.0-unversioned"


def policies_status() -> PoliciesStatus:
    """Validate + describe the bundle the platform would judge against.

    Never writes anything. Reports ``writable_by_service`` honestly: if the
    directory IS writable by the platform process, governance relies on the
    deployment's mount permissions/repository ACLs — surfaced so operators can
    see and fix a lax mount rather than trusting silence.
    """
    directory = policies_dir()
    bundles = validate_policies_directory(directory)
    override = bool(os.getenv("IACGENIE_POLICIES_DIR", "").strip())
    status = PoliciesStatus(
        path=str(directory),
        version=read_version(directory),
        bundles=bundles,
        git_head=_git_head(directory),
        writable_by_service=os.access(directory, os.W_OK),
        source="override" if override else "seed",
    )
    if status.writable_by_service:
        status.warnings.append(
            "policies directory is WRITABLE by the service process — governance "
            "depends on deployment ACLs; mount it read-only in production"
        )
    if status.git_head is None:
        status.warnings.append(
            "no git metadata at the policies path — treating this as the bootstrap "
            "seed copy; production should point IACGENIE_POLICIES_DIR at a clone of "
            "the separate iacgenie-policies repository"
        )
    return status


def select_bundle(
    *,
    severity: Optional[str] = None,
    category: Optional[str] = None,
    explicit: Optional[str] = None,
) -> str:
    """Choose ``baseline`` or ``strict`` (F7.4 stricter-bundles rule)."""
    env_default = os.getenv("IACGENIE_POLICY_BUNDLE", "").strip().lower()
    if explicit:
        chosen = explicit.strip().lower()
        if chosen not in BUNDLES:
            raise ValueError(f"unknown bundle '{explicit}' (expected one of {BUNDLES})")
        return chosen
    if env_default in BUNDLES:
        return env_default
    sev = (severity or "").strip().lower()
    cat = (category or "").strip().lower()
    if sev in STRICT_SEVERITIES or cat in STRICT_CATEGORIES:
        return "strict"
    return "baseline"
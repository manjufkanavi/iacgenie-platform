# SPDX-License-Identifier: MPL-2.0
"""Tool launching for gate checks: container-first, honest local fallback.

A gate check describes WHAT to run (tool name, pinned image, argv template)
and this launcher decides HOW:

1. **Container** (production path): ``docker run`` against the pinned runner
   image with the workspace bind-mounted at ``/workspace``. Images that are
   not present locally are never pulled implicitly — a missing image degrades
   to the local fallback or an honest SKIP, exactly like
   :mod:`services.cm_runner` refuses to fake a run.
2. **Local binary** (development convenience): when docker is unavailable and
   the tool exists on PATH, spawn it directly against the real workspace.

argv templates use path tokens so ONE vector works on both backends:

======================================  ==========================  =====================
token                                   container                    local
======================================  ==========================  =====================
``{WS}``                                  ``/workspace``              workspace dir
``{POLICIES}``                            ``/policies`` (ro mount)    policies dir
``{TARGETS}``                             ``/targets`` (extra mount)  temp dir
======================================  ==========================  =====================

:class:`ToolMissing` carries the human explanation a SKIP verdict needs
(which image is missing, how to build it) — never a bare traceback.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

from .executors import CommandOutcome, ContainerRunner, LocalRunner, Mount

logger = logging.getLogger(__name__)

#: How runner images are named/built (mirrors services.cm_runner + compose file).
BUILD_HINT = "build with scripts/build-runner-images.sh (pins: infra/runner-images/versions.env)"


class ToolMissing(RuntimeError):
    """Neither the pinned image nor a local binary could run this tool."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _image_exists(image: str) -> bool:
    """``docker image inspect`` probe (argv-only), cached per process."""
    cache: Dict[str, bool] = getattr(_image_exists, "_cache", None)  # type: ignore[attr-defined]
    if cache is None:
        cache = {}
        _image_exists._cache = cache  # type: ignore[attr-defined]
    if image in cache:
        return cache[image]
    binary = ContainerRunner.docker_binary()
    if binary is None:
        cache[image] = False
        return False
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, read-only probe
            [binary, "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=20,
        )
        exists = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        exists = False
    cache[image] = exists
    return exists


def reset_image_cache() -> None:
    _image_exists._cache.clear()  # type: ignore[attr-defined]


class ToolLauncher:
    """Spawns gate tools per the container-first / local-fallback policy."""

    def __init__(
        self,
        workspace: Path,
        *,
        allow_local: bool = True,
        policies: Optional[Path] = None,
    ) -> None:
        self.workspace = Path(workspace)
        self.allow_local = allow_local
        self.policies = Path(policies) if policies else None

    # -- token substitution ---------------------------------------------------

    def _substitute(self, token_map: Mapping[str, str], argv: Sequence[str]) -> List[str]:
        out: List[str] = []
        for slot in argv:
            text = str(slot)
            for token, replacement in token_map.items():
                text = text.replace(token, replacement)
            out.append(text)
        return out

    # -- main entry point -----------------------------------------------------

    def launch(
        self,
        *,
        tool: str,
        image: Optional[str],
        argv: Sequence[str],
        timeout_s: float,
        workspace_rw: bool = False,
        extra_mounts: Sequence[Mount] = (),
        env: Optional[Mapping[str, str]] = None,
        targets_dir: Optional[Path] = None,
    ) -> CommandOutcome:
        """Run ``tool`` (argv TEMPLATE with path tokens) and return the outcome.

        Raises :class:`ToolMissing` when neither backend can honour the call —
        callers translate that into a SKIP verdict with ``exc.reason``.
        """
        needs_policies = any("{POLICIES}" in str(slot) for slot in argv)
        needs_targets = any("{TARGETS}" in str(slot) for slot in argv)

        container_usable = False
        if image and ContainerRunner.available() and _image_exists(image):
            container_usable = True

        if container_usable:
            assert image is not None
            token_map = {
                "{WS}": "/workspace",
                "{POLICIES}": "/policies",
                "{TARGETS}": "/targets",
            }
            mounts: List[Mount] = [Mount(self.workspace, "/workspace", read_only=not workspace_rw)]
            if needs_policies:
                if self.policies is None:
                    raise ToolMissing("policies bundle path is not configured for this gate run")
                mounts.append(Mount(self.policies, "/policies", read_only=True))
            if needs_targets:
                if targets_dir is None:
                    raise ToolMissing("synthesised-target directory not provided for this gate run")
                mounts.append(Mount(Path(targets_dir), "/targets", read_only=True))
            mounts.extend(extra_mounts)
            runner = ContainerRunner(image, mounts=mounts, extra_env=env)
            return runner.run(self._substitute(token_map, argv), timeout_s=timeout_s)

        # Local fallback (development machines only).
        if self.allow_local and shutil.which(tool):
            token_map = {
                "{WS}": str(self.workspace),
                "{POLICIES}": str(self.policies) if self.policies else "",
                "{TARGETS}": str(targets_dir) if targets_dir else "",
            }
            runner = LocalRunner(env=env)
            return runner.run(self._substitute(token_map, argv), timeout_s=timeout_s, cwd=self.workspace)

        # Honest explanation for the SKIP verdict.
        bits: List[str] = []
        if image:
            if not ContainerRunner.available():
                bits.append(f"docker unavailable and/or image '{image}' not present ({BUILD_HINT})")
            else:
                bits.append(f"runner image '{image}' not found locally ({BUILD_HINT})")
        else:
            bits.append(f"no container image configured for '{tool}'")
        if not (self.allow_local and shutil.which(tool)):
            bits.append(f"binary '{tool}' not on the controller PATH either")
        raise ToolMissing("; ".join(bits))
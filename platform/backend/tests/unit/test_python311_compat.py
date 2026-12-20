# SPDX-License-Identifier: MPL-2.0
"""Python 3.11 compatibility fence for the backend gates package.

Regression context (P5a E2E, card t_fbb6dd1a): ``Path.walk()`` is Python >= 3.12
only, but the production image pins ``python:3.11-slim``
(platform/backend/Dockerfile). A ``Path.walk()`` call in gates code crashes with
AttributeError inside the real container while host venvs (>= 3.12) run unit tests
green — the defect is invisible to the suite unless fenced at the source level.

This test scans production gates sources for ``Path(...).walk()`` / ``root.walk()``
patterns and fails loudly if any reappear. Traversal must use ``os.walk``.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
GATES_DIR = BACKEND_ROOT / "services" / "gates"

# Matches `X.walk()` where X is a Path-ish receiver (Path(...), root, workspace, etc.)
_PATH_WALK_RE = re.compile(r"(?<!os\.)(?:Path\([^)]*\)|\b(?:root|workspace|target_dir|targets_dir)\b)\.walk\(\)")


def test_no_path_walk_in_gates_production_sources() -> None:
    """No gates production module may call Path.walk() (3.12+ only; prod is 3.11)."""
    offenders = []
    for py in sorted(GATES_DIR.glob("*.py")):
        text = py.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue  # comments documenting the hazard are fine
            if _PATH_WALK_RE.search(line):
                offenders.append(f"{py.name}:{lineno}: {stripped}")
    assert not offenders, (
        "Path.walk() is Python >= 3.12 but the backend image pins python:3.11-slim "
        "(platform/backend/Dockerfile). Use os.walk(str(root)) instead. Offenders:\n"
        + "\n".join(offenders)
    )


def test_gates_sources_compile_under_311_grammar() -> None:
    """Every gates module must parse under feature_version=(3, 11) grammar."""
    import ast

    for py in sorted(GATES_DIR.glob("*.py")):
        try:
            ast.parse(py.read_text(encoding="utf-8"), filename=str(py),
                      feature_version=(3, 11))
        except SyntaxError as exc:  # pragma: no cover - defensive
            raise AssertionError(f"{py.name} does not parse under 3.11 grammar: {exc}") from exc


if __name__ == "__main__":  # pragma: no cover
    sys.exit(0)
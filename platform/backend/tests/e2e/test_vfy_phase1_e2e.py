# SPDX-License-Identifier: MPL-2.0
"""Opt-in pytest wrapper for the VFY-1.6 Phase-1 live-stack E2E.

Skipped unless IAGENIE_E2E=1 (the suite needs the running dev stack and
touches dev data). Runs vfy_phase1.py as a subprocess and fails the test when
the script exits non-zero (any FAILED section).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent / "vfy_phase1.py"

pytestmark = pytest.mark.skipif(
    os.environ.get("IAGENIE_E2E") != "1",
    reason="live-stack E2E; set IAGENIE_E2E=1 to run (see tests/e2e/README.md)",
)


def test_vfy_phase1_e2e():
    env = dict(os.environ)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        timeout=3600,
    )
    print(proc.stdout[-8000:])
    assert proc.returncode == 0, f"vfy_phase1.py exited {proc.returncode}\n{proc.stderr[-2000:]}"
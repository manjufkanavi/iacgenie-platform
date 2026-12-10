#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""VFY-3.2 — MANUAL live acceptance script for simulated apply against Floci.

NOT collected by pytest (no ``test_`` prefix). This is the acceptance-evidence
generator: it drives a REAL ``tofu`` binary against a REAL Floci/LocalStack emulator
and prints everything verbatim so the transcript can be cited.

Designed to run INSIDE the ``iacgenie_backend`` container (where ``tofu``, the
workspace volume and the Floci DNS name exist)::

    docker cp platform/backend/tests/e2e/vfy32_live_apply.py iacgenie_backend:/tmp/
    docker cp platform/backend/tests/fixtures iacgenie_backend:/tmp/fixtures
    docker exec -e PYTHONPATH=/app iacgenie_backend \\
        python3 /tmp/vfy32_live_apply.py

...or anywhere else with those prerequisites. Environment knobs:

    VFY32_SESSION_SUFFIX  session-id suffix          (default: unix timestamp)
    VFY32_WS_ROOT         workspace root             (default: fresh mkdtemp)
    FLOCI_ENDPOINT        emulator base URL          (default: http://iacgenie-floci:4566)
    VFY32_KEEP            1/true = skip PART A destroy (inspect Floci first, then
                          tear down manually with `tofu destroy -auto-approve` in
                          <VFY32_WS_ROOT>/<session>)

Sections:
    PART A  fixture_a (S3 + DynamoDB + SQS): init -> transform -> validate (honesty
            gate) -> plan -> apply -> state dump -> destroy. Full honest loop.
    PART B  fixture_b (IAM + EKS): init -> validate (full fidelity, NO apply —
            planning the ORIGINAL stack would need real-cloud egress, which this
            platform refuses), then prove the transformer degrades it to
            ``plan-only``, that ``apply_guard`` refuses the apply with a
            human-readable reason, and that the plan of the TRANSFORMED workspace
            is honestly EMPTY (everything skipped, nothing faked).

Environment knobs (continued):
    VFY32_PARTS           "AB" (default) | "A" | "B" — which parts to run

Exit code 0 only when BOTH parts printed their OK marker; 2 = PART A init failed,
3 = PART A post-transform validate failed, 1 = anything else went wrong.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Dict, Optional

HERE = Path(__file__).resolve().parent
BACKEND_ROOT = HERE.parents[1]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from services import sim_profiles as sp  # noqa: E402
from services.tofu_runner import StageResult, TofuRunner  # noqa: E402

FIXTURES_DIR = HERE.parent / "fixtures" / "sim"

WS_ROOT = os.environ.get("VFY32_WS_ROOT") or tempfile.mkdtemp(prefix="vfy32-ws-")
SESSION_SUFFIX = os.environ.get("VFY32_SESSION_SUFFIX") or str(int(time.time()))
FLOCI_ENDPOINT = (os.environ.get("FLOCI_ENDPOINT") or sp.DEFAULT_FLOCI_ENDPOINT).rstrip("/")

SESSION_A = f"vfy32a-{SESSION_SUFFIX}"
SESSION_B = f"vfy32b-{SESSION_SUFFIX}"

EXIT_GENERIC = 1
EXIT_INIT = 2
EXIT_VALIDATE = 3


class PartFailure(Exception):
    """Carries the documented per-section exit code up to :func:`amain`."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

#: Name-prefix variable declared by both fixtures (used to quote real object names).
_PREFIX_RE = re.compile(
    r'variable\s+"name_prefix"\s*\{[^}]*default\s*=\s*"([^"]+)"', re.DOTALL
)


# ---------------------------------------------------------------------------
# pretty printing helpers
# ---------------------------------------------------------------------------


def banner(title: str) -> None:
    """Section separator so transcripts stay quotable."""
    print(f"\n== {title} ==")


def kv(key: str, value: Any) -> None:
    print(f"   {key}: {value}")


def describe(step: str, res: Optional[StageResult]) -> None:
    """One factual line per stage execution."""
    if res is None:
        print(f"   {step}: <no result>")
        return
    print(
        f"   {step}: ok={res.ok} exit_code={res.exit_code} "
        f"duration_ms={res.duration_ms} diagnostics={len(res.diagnostics)}"
    )
    tail = (res.stdout_tail or "").strip()
    if tail:
        print("   --- stdout tail ---")
        for line in tail.splitlines()[-25:]:
            print(f"   | {line}")
    err = (res.stderr_tail or "").strip()
    if err:
        print("   --- stderr tail ---")
        for line in err.splitlines()[-25:]:
            print(f"   | {line}")


def require(ok: bool, message: str) -> None:
    """Hard assertion helper: abort loudly instead of reporting a fake success."""
    if not ok:
        raise AssertionError(message)


def seed_workspace(session_id: str, fixture_name: str) -> Path:
    """Create a PRISTINE ``<WS_ROOT>/<session_id>`` holding the fixture's main.tf.

    Any leftovers from a previous run of this session (e.g. a stale
    ``provider_overrides.tf`` next to a restored original ``main.tf`` — which tofu
    rightly rejects as a duplicate provider configuration) are wiped first, so
    every run starts from the same honest slate.
    """
    ws = Path(WS_ROOT) / session_id
    require(ws.parent == Path(WS_ROOT), "session workspace must live directly under WS_ROOT")
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True, exist_ok=True)
    src = FIXTURES_DIR / fixture_name / "main.tf"
    require(src.is_file(), f"fixture missing: {src}")
    shutil.copyfile(src, ws / "main.tf")
    return ws


def declared_names(ws: Path) -> Dict[str, str]:
    """Derive the concrete object names the fixture will create (prefix substitution)."""
    text = (ws / "main.tf").read_text(encoding="utf-8")
    match = _PREFIX_RE.search(text)
    prefix = match.group(1) if match else "iacgenie-demo"
    return {
        "bucket": f"{prefix}-assets",
        "table": f"{prefix}-locks",
        "queue": f"{prefix}-events",
        "prefix": prefix,
    }


async def state_dump(runner: TofuRunner, session_id: str) -> Dict[str, Any]:
    """Pull the session state (argv-only, no shell) and summarise identities."""
    cwd = Path(runner.workspace_root) / session_id
    argv = [runner.tofu_bin, "state", "pull", "-no-color"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
    except (OSError, asyncio.TimeoutError) as exc:
        print(f"   state pull unavailable: {exc}")
        return {}
    if proc.returncode != 0:
        print(f"   state pull exited {proc.returncode}: {(stderr or b'').decode(errors='replace')[-400:]}")
        return {}
    try:
        return json.loads((stdout or b"").decode("utf-8"))
    except ValueError as exc:
        print(f"   state pull output is not JSON: {exc}")
        return {}


def print_state_resources(state: Dict[str, Any]) -> None:
    """Print every resource instance address plus its arn/id when present."""
    resources = (state or {}).get("resources") or []
    if not resources:
        print("   (state contains no resources)")
        return
    for res in resources:
        addr = res.get("address") or res.get("module")
        if not addr:
            rtype, rname = res.get("type") or "", res.get("name") or ""
            addr = f"{rtype}.{rname}" if rtype else "?"
        for inst in res.get("instances") or []:
            attrs = inst.get("attributes") or {}
            ident = {k: attrs[k] for k in ("id", "arn") if k in attrs}
            print(f"   {addr} -> {json.dumps(ident, sort_keys=True) if ident else '(no id/arn)'}")


# ---------------------------------------------------------------------------
# PART A — supported-services stack: the full honest loop
# ---------------------------------------------------------------------------


async def part_a(runner: TofuRunner) -> bool:
    banner(f"PART A / SETUP — session {SESSION_A} (fixture_a: S3 + DynamoDB + SQS)")
    ws = seed_workspace(SESSION_A, "fixture_a")
    kv("workspace", str(ws))
    kv("floci_endpoint", FLOCI_ENDPOINT)
    kv("workspace_root", runner.workspace_root)
    names = declared_names(ws)
    kv("declared_names", names)

    banner("PART A / INIT")
    init_res = await runner.run(SESSION_A, "init", attempt=1)
    describe("init", init_res)
    if not init_res.ok:
        raise PartFailure(
            EXIT_INIT, "PART A init FAILED — refusing to continue (see stderr above)"
        )

    banner("PART A / ANALYZE + DECIDE + GUARD")
    analysis = sp.analyze_stack(str(ws))
    kv("kept", [(r.type, r.name) for r in analysis.kept])
    kv("skipped", [(r.type, r.name) for r in analysis.skipped])
    kv("provider_blocks", analysis.provider_blocks)
    kv("regions_seen", analysis.regions_seen)
    policy = sp.SimPolicy(
        sim_target="floci",
        sim_enabled=True,
        floci_endpoint=FLOCI_ENDPOINT,
    )
    profile = sp.decide_profile(policy, analysis)
    kv("policy", policy)
    kv("profile", profile.id)
    require(not analysis.skipped, "fixture_a unexpectedly contains unsupported resources")
    require(profile.transform, "fixture_a must select the transform profile")
    refusal = sp.apply_guard(policy, profile)
    kv("apply_guard", refusal if refusal else "ALLOWED")
    require(refusal is None, f"apply must be allowed for fixture_a, got: {refusal}")

    banner("PART A / TRANSFORM (deterministic provider overrides)")
    report = sp.transform_stack(str(ws), FLOCI_ENDPOINT)
    kv("report.endpoint", report["endpoint"])
    kv("report.resources_total", report["resources_total"])
    kv("report.resources_kept", [r["type"] for r in report["resources_kept"]])
    kv("report.resources_skipped", [r["type"] for r in report["resources_skipped"]])
    kv("report.provider_blocks_rewritten", report["provider_blocks_rewritten"])
    overrides = ws / sp.PROVIDER_OVERRIDES_FILENAME
    require(overrides.is_file(), "provider_overrides.tf was not written")
    print(f"   --- {sp.PROVIDER_OVERRIDES_FILENAME} ---")
    for line in overrides.read_text(encoding="utf-8").splitlines():
        print(f"   | {line}")

    banner("PART A / VALIDATE (honesty gate: transformed config must validate)")
    validate_res = await runner.run(SESSION_A, "validate", attempt=1)
    describe("validate", validate_res)
    if not validate_res.ok:
        raise PartFailure(
            EXIT_VALIDATE,
            "PART A post-transform validate FAILED — apply would have been refused",
        )

    banner("PART A / PLAN")
    plan_res = await runner.run(SESSION_A, "plan", attempt=1)
    describe("plan", plan_res)
    require(plan_res.ok, "plan failed for fixture_a")

    banner("PART A / APPLY (simulated, against Floci)")
    apply_res = await runner.run(SESSION_A, "apply", attempt=1)
    describe("apply", apply_res)
    require(apply_res.ok, "apply failed for fixture_a")

    banner("PART A / STATE IDENTITIES")
    state = await state_dump(runner, SESSION_A)
    print_state_resources(state)

    keep = os.environ.get("VFY32_KEEP", "").strip().lower() in {"1", "true", "yes", "on"}
    if keep:
        banner("PART A / DESTROY SKIPPED (VFY32_KEEP set — resources left in Floci for inspection)")
        kv("teardown_hint", f"tofu destroy -auto-approve in {ws}")
    else:
        banner("PART A / DESTROY (keep the emulator clean)")
        destroy_res = await runner.run(SESSION_A, "destroy", attempt=1)
        describe("destroy", destroy_res)
        require(destroy_res.ok, "destroy failed — emulator left dirty")

    banner("PART A RESULT")
    kv("session_id", SESSION_A)
    kv("bucket", names["bucket"])
    kv("table", names["table"])
    kv("queue", names["queue"])
    print("PART_A_OK")
    return True


# ---------------------------------------------------------------------------
# PART B — unsupported-resources stack: honest degradation
# ---------------------------------------------------------------------------


async def part_b(runner: TofuRunner) -> bool:
    banner(f"PART B / SETUP — session {SESSION_B} (fixture_b: IAM + EKS)")
    ws = seed_workspace(SESSION_B, "fixture_b")
    kv("workspace", str(ws))

    banner("PART B / FULL-FIDELITY LOOP (init + validate; NO apply, NO original-stack plan")
    kv("why_no_original_plan", "planning the untouched EKS stack would require real-cloud "
                               "egress/credentials — refused by platform policy (§7)")
    for stage in ("init", "validate"):
        res = await runner.run(SESSION_B, stage, attempt=1)
        describe(stage, res)
        require(res.ok, f"PART B {stage} failed")

    banner("PART B / ANALYZE (expect zero supported resources)")
    analysis = sp.analyze_stack(str(ws))
    kv("kept", [(r.type, r.name) for r in analysis.kept])
    kv("skipped", [(r.type, r.name) for r in analysis.skipped])
    kv("regions_seen", analysis.regions_seen)
    require(not analysis.kept, "fixture_b unexpectedly has supported resources")

    banner("PART B / TRANSFORM REPORT (what was honestly skipped)")
    report = sp.transform_stack(str(ws), FLOCI_ENDPOINT)
    print(json.dumps(report, indent=2, sort_keys=False))
    skipped_types = {r["type"] for r in report["resources_skipped"]}
    require(
        {"aws_eks_cluster", "aws_iam_role"} <= skipped_types,
        f"skip list incomplete: {sorted(skipped_types)}",
    )
    require(sp.load_sim_report(str(ws)) == report, "sim_report.json round-trip mismatch")

    banner("PART B / PROFILE DECISION + APPLY REFUSAL")
    policy = sp.SimPolicy(sim_target="floci", sim_enabled=True, floci_endpoint=FLOCI_ENDPOINT)
    profile = sp.decide_profile(policy, analysis)
    kv("profile", profile.id)
    require(profile.id == "plan-only", f"expected plan-only, got {profile.id}")
    refusal = sp.apply_guard(policy, profile)
    kv("apply_guard", refusal)
    require(bool(refusal), "plan-only profile must refuse the apply")

    banner("PART B / PLAN OF THE TRANSFORMED WORKSPACE (honestly EMPTY)")
    plan_res = await runner.run(SESSION_B, "plan", attempt=1)
    describe("plan", plan_res)
    require(plan_res.ok, "post-transform plan failed for fixture_b")
    plan_tail = (plan_res.stdout_tail or "") + (plan_res.stderr_tail or "")
    require(
        ("0 to add" in plan_tail) or ("No changes" in plan_tail),
        "post-transform plan must be honestly EMPTY (zero additions — everything "
        "was skipped, nothing faked): expected '0 to add' or 'No changes', got: "
        + plan_tail[-300:],
    )

    banner("PART B RESULT")
    kv("session_id", SESSION_B)
    kv("skipped_types", sorted(skipped_types))
    kv("refusal", refusal)
    print("PART_B_OK")
    return True


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


async def amain() -> int:
    banner("VFY-3.2 LIVE ACCEPTANCE")
    kv("script", str(Path(__file__).resolve()))
    kv("backend_root", str(BACKEND_ROOT))
    kv("fixtures", str(FIXTURES_DIR))
    kv("session_suffix", SESSION_SUFFIX)
    kv("workspace_root", WS_ROOT)
    kv("floci_endpoint", FLOCI_ENDPOINT)
    kv("sim_enabled_flag_value", os.environ.get(sp.SIM_ENABLED_ENV, "<unset>"))
    kv("note", "policy is built explicitly here; IACGENIE_SIM_ENABLED governs the API path")

    parts = (os.environ.get("VFY32_PARTS") or "AB").strip().upper() or "AB"
    kv("parts", parts)
    runner = TofuRunner(workspace_root=WS_ROOT, mode="inline")
    kv("runner.mode", runner.mode)
    kv("runner.tofu_bin", runner.tofu_bin)

    part_a_ok = False
    part_b_ok = False
    ran_a = "A" in parts
    ran_b = "B" in parts
    exit_code = EXIT_GENERIC
    if ran_a:
        try:
            part_a_ok = await part_a(runner)
        except PartFailure as failure:
            exit_code = failure.code
            print(failure.message)
        except AssertionError as exc:
            print(f"PART A ASSERTION FAILED: {exc}")
        except Exception:
            traceback.print_exc()
            print("PART A crashed")

    if ran_b:
        try:
            part_b_ok = await part_b(runner)
        except PartFailure as failure:
            exit_code = failure.code
            print(failure.message)
        except AssertionError as exc:
            print(f"PART B ASSERTION FAILED: {exc}")
        except Exception:
            traceback.print_exc()
            print("PART B crashed")

    banner("SUMMARY")
    kv("part_a_ok", part_a_ok if ran_a else "<not run>")
    kv("part_b_ok", part_b_ok if ran_b else "<not run>")
    kv("workspace_root", WS_ROOT)
    all_ok = (not ran_a or part_a_ok) and (not ran_b or part_b_ok)
    kv("exit_code", 0 if all_ok else exit_code)
    if all_ok:
        print("VFY-3.2 LIVE ACCEPTANCE PASSED")
        return 0
    print("VFY-3.2 LIVE ACCEPTANCE FAILED — no fabricated success")
    return exit_code


def main() -> int:
    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        print("interrupted")
        return EXIT_GENERIC


if __name__ == "__main__":
    sys.exit(main())

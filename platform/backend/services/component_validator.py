# SPDX-License-Identifier: MPL-2.0
"""Per-component static validation for CM components (card P1.2).

Sync-pure module (like ``cm_runner``/``gates``: no FastAPI/SQLAlchemy),
argv-only, invoked by the orchestrator via ``asyncio.to_thread``. Every check
is scoped to ONE component's workspace namespace (``cm/<safe_id>``) and runs
the tool that owns that component's lane:

* **ansible** — ``ansible-lint --offline -v <playbooks>``, degrading loudly
  to ``ansible-playbook --syntax-check`` when the lint binary is absent
  (precedent: ``services.gates.syntax_g1.check_ansible``).
* **chef**   — ``cookstyle <files>`` (offline rubocop-based lint), degrading
  to per-file ``ruby -c`` (SYNTAX-ONLY judgement, disclosed in ``mode``).
  ``chef-client --local-mode --why-run`` is deliberately NOT used: real
  convergence hits the runtime licence wall and needs node config.
* **puppet** — ``puppet parser validate <manifests>``; absence → honest SKIP
  (precedent: ``syntax_g1.check_puppet``).

Execution substrate reuse (read-only): :mod:`services.gates.launcher`
(container-first ``docker run`` against pinned images, honest local-binary
fallback), :class:`services.gates.executors.CommandOutcome`, the
``syntax_g1`` parsers/helpers, plus ``gate_runner.runner_images()`` and
``cm_runner.resolve_image("chef")`` for pinned tags (chef is resolved HERE so
the gates module stays untouched).

Verdict semantics (fail-closed honesty, repo doctrine):

* ``pass``  — the tool ran and agreed (a zero-exit advisory WARN also maps
  here; advisory lines stay in ``output_tail``).
* ``fail``  — the tool ran and disagreed: a code defect. Diagnostics carry
  WORKSPACE-RELATIVE, namespace-prefixed ``file`` values (``cm/<id>/<rel>``)
  so the existing repair machinery (``_read_implicated_files``, FILE-block
  namespacing) works unchanged.
* ``skip``  — tool/image/binary absent or nothing to check under the
  namespace: skip-WITH-WARNING, never a hard failure. The disclosure rides
  in ``warning`` + persisted ``validation_results``.
* ``error`` — spawn failure / timeout: INCONCLUSIVE. The orchestrator
  escalates to human_review; an infra fault is never routed to LLM repair.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Discovery caps mirror services.gates.syntax_g1 (10 playbooks / 20 files).
MAX_PLAYBOOKS = 10
MAX_SOURCE_FILES = 20

#: Cap on diagnostics retained per check (mirrors syntax_g1.MAX_REASONS).
MAX_DIAGNOSTICS = 25

#: Container mount point of ToolLauncher (path normalization anchor).
_CONTAINER_WS_PREFIX = "/workspace/"

#: Default wall-clock timeouts per tool (env-overridable, seconds).
_DEFAULT_TIMEOUTS = {"ansible": 300.0, "chef": 120.0, "puppet": 180.0}
_TIMEOUT_ENV = {
    "ansible": "CM_VALIDATE_TIMEOUT_ANSIBLE_S",
    "chef": "CM_VALIDATE_TIMEOUT_CHEF_S",
    "puppet": "CM_VALIDATE_TIMEOUT_PUPPET_S",
}

#: File tokens recognized while extracting diagnostic file attribution.
_FILE_TOKEN_RE = re.compile(
    r"/?(?:[\w.\-]+[/\\])*[\w.\-]+\.(?:ya?ml|rb|pp)(?::(\d+))?", re.IGNORECASE
)

#: Directories never walked during discovery (mirror syntax_g1.SKIP_DIRS).
_SKIP_DIRS = {".git", ".terraform", ".tox", "node_modules", "__pycache__", ".venv", "vendor"}


@dataclass
class ComponentCheckResult:
    """Structured outcome of one component's static validation."""

    component_id: str
    tool: str            # "ansible" | "chef" | "puppet"
    namespace: str       # "cm/<safe_id>"
    verdict: str         # "pass" | "fail" | "skip" | "error"
    mode: str            # command that actually ran (e.g. "ansible-lint")
    exit_code: Optional[int]
    output_tail: str
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    warning: Optional[str] = None
    duration_ms: int = 0


def _timeout_for(tool: str) -> float:
    """Env-overridable timeout (mirrors gate_runner._timeout convention)."""
    raw = os.getenv(_TIMEOUT_ENV.get(tool, ""), "").strip()
    if not raw:
        return _DEFAULT_TIMEOUTS.get(tool, 180.0)
    try:
        value = float(raw)
        return value if value > 0 else _DEFAULT_TIMEOUTS.get(tool, 180.0)
    except ValueError:
        return _DEFAULT_TIMEOUTS.get(tool, 180.0)


def _resolve_images(images: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Pinned runner image tags (ansible/puppet via gates, chef via cm_runner).

    Chef is added HERE without touching the gates package; any resolution
    failure degrades to an empty map (ToolLauncher then honestly reports the
    missing tool or falls back to a local binary).
    """
    if images is not None:
        return dict(images)
    resolved: Dict[str, str] = {}
    try:
        from services.gates.gate_runner import runner_images

        resolved.update(runner_images())
    except Exception:  # noqa: BLE001 - degrade loudly-but-usably
        logger.warning("component_validator: runner image resolution failed", exc_info=True)
    try:
        from services.cm_runner import resolve_image

        resolved["chef"] = resolve_image("chef")
    except Exception:  # noqa: BLE001
        logger.warning("component_validator: chef image resolution failed", exc_info=True)
    return resolved


# ---------------------------------------------------------------------------
# Discovery (scoped to the component's namespace directory)
# ---------------------------------------------------------------------------


def _walk_ns(workspace: Path, ns_dir: Path):
    """Yield (workspace-relative posix path, abs path) for files under ns_dir.

    ``rel`` values are relative to the WORKSPACE ROOT (namespace-prefixed,
    e.g. ``cm/webcfg/site.yml``) so argv targets and diagnostics share one
    attribution contract.
    """
    for dirpath, dirnames, filenames in os.walk(str(ns_dir)):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            abs_p = Path(dirpath) / name
            rel = abs_p.relative_to(Path(workspace)).as_posix()
            yield rel, abs_p


def _discover_playbooks(workspace: Path, ns_dir: Path) -> List[str]:
    """Playbooks under the namespace (hosts:-signature filtered, cap 10)."""
    from services.gates.syntax_g1 import _looks_like_playbook

    found: List[str] = []
    for rel, abs_p in _walk_ns(workspace, ns_dir):
        lowered = rel.lower()
        if lowered.endswith((".yml", ".yaml")) and _looks_like_playbook(abs_p):
            found.append(rel)
    return sorted(found)[:MAX_PLAYBOOKS]


def _discover_source_files(workspace: Path, ns_dir: Path, suffix: str) -> List[str]:
    found = [rel for rel, _abs in _walk_ns(workspace, ns_dir) if rel.lower().endswith(suffix)]
    return sorted(found)[:MAX_SOURCE_FILES]


# ---------------------------------------------------------------------------
# Path normalization + diagnostic extraction
# ---------------------------------------------------------------------------


def _namespaced_rel(raw: Any, workspace: Path, namespace: str) -> Optional[str]:
    """Normalize a tool-referenced path to ``<namespace>/<rel>`` (or None).

    Handles the three shapes tool output produces: container paths
    (``/workspace/cm/webcfg/site.yml``), host absolute paths (dev fallback),
    and bare relative tokens (``site.yml``). Returns ``None`` when the token
    cannot be attributed inside the session workspace.
    """
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return None
    ws_root = Path(workspace).resolve()
    rel: Optional[str] = None
    if text.startswith(_CONTAINER_WS_PREFIX):
        rel = text[len(_CONTAINER_WS_PREFIX):]
    elif text.startswith("/") and text != "/":
        try:
            rel = str(Path(text).resolve().relative_to(ws_root))
        except (ValueError, OSError):
            rel = None
    else:
        cleaned = text.lstrip("./").lstrip("/")
        if not cleaned:
            return None
        candidate = f"{namespace}/{cleaned}"
        if (ws_root / candidate).exists():
            rel = candidate
        elif (ws_root / cleaned).exists():
            rel = cleaned
        else:
            rel = None
    if rel is None:
        return None
    rel = rel.strip("/")
    ns = namespace.strip("/")
    if rel == ns or rel.startswith(ns + "/"):
        return rel
    return f"{ns}/{rel}"


def _diagnostics_from_output(
    text: str,
    workspace: Path,
    namespace: str,
    *,
    tool: str,
    component_id: str,
    fallback_message: str,
) -> List[Dict[str, Any]]:
    """Map tool output lines onto diagnostics with namespaced file attribution.

    Messages name the component id + tool (attribution requirement); ``file``
    values are always ``<namespace>/<rel>`` so the repair prompt's implicated-
    file reader resolves them against the session workspace unchanged.
    """
    diags: List[Dict[str, Any]] = []
    seen = set()
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _FILE_TOKEN_RE.search(line)
        # group(0) may carry a ":<line>" suffix — normalize the PATH part only.
        raw_path = match.group(0).rsplit(":", 1)[0] if match else ""
        norm = _namespaced_rel(raw_path, workspace, namespace) if match else None
        key = (norm, stripped[:200])
        if key in seen:
            continue
        seen.add(key)
        line_no: Optional[int] = None
        if match and match.group(1):
            try:
                line_no = int(match.group(1))
            except (TypeError, ValueError):
                line_no = None
        diags.append(
            {
                "severity": "error",
                "message": f"[{tool}:{component_id}] {stripped[:500]}",
                "file": norm,
                "line": line_no,
                "column": None,
                "snippet": None,
            }
        )
        if len(diags) >= MAX_DIAGNOSTICS:
            break
    if not diags:
        diags.append(
            {
                "severity": "error",
                "message": f"[{tool}:{component_id}] {fallback_message}",
                "file": None,
                "line": None,
                "column": None,
                "snippet": None,
            }
        )
    return diags[:MAX_DIAGNOSTICS]


# ---------------------------------------------------------------------------
# Result constructors
# ---------------------------------------------------------------------------


def _result(
    comp_id: str,
    tool: str,
    namespace: str,
    started: float,
    *,
    verdict: str,
    mode: str,
    exit_code: Optional[int],
    output_tail: str = "",
    diagnostics: Optional[List[Dict[str, Any]]] = None,
    warning: Optional[str] = None,
) -> ComponentCheckResult:
    return ComponentCheckResult(
        component_id=comp_id,
        tool=tool,
        namespace=namespace,
        verdict=verdict,
        mode=mode,
        exit_code=exit_code,
        output_tail=output_tail,
        diagnostics=diagnostics or [],
        warning=warning,
        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
    )


def _skip(comp_id: str, tool: str, namespace: str, started: float, reason: str) -> ComponentCheckResult:
    logger.warning("component %s [%s]: static validation SKIPPED — %s", comp_id, tool, reason)
    return _result(comp_id, tool, namespace, started, verdict="skip", mode="none",
                   exit_code=None, warning=reason)


def _error(comp_id: str, tool: str, namespace: str, started: float,
           detail: str, *, exit_code: Optional[int] = None, tail: str = "") -> ComponentCheckResult:
    return _result(comp_id, tool, namespace, started, verdict="error", mode="error",
                   exit_code=exit_code, output_tail=tail,
                   warning=f"validation inconclusive: {detail[:500]}")


# ---------------------------------------------------------------------------
# Per-tool checks
# ---------------------------------------------------------------------------


def _check_ansible(launcher, workspace: Path, namespace: str, comp_id: str,
                   images: Dict[str, str], timeout_s: float, started: float) -> ComponentCheckResult:
    from services.gates.launcher import ToolMissing
    from services.gates.syntax_g1 import _is_missing_binary, parse_plain_tool_output

    playbooks = _discover_playbooks(workspace, workspace / namespace)
    if not playbooks:
        return _skip(comp_id, "ansible", namespace, started,
                     f"no Ansible playbooks (*.yml/*.yaml with hosts:) found under '{namespace}'")
    targets = [f"{{WS}}/{pb}" for pb in playbooks]
    image = images.get("ansible")

    lint_missing = False
    try:
        outcome = launcher.launch(tool="ansible-lint", image=image,
                                  argv=["ansible-lint", "--offline", "-v", *targets],
                                  timeout_s=timeout_s)
    except ToolMissing:
        # Lint lane unavailable (image/binary absent) — degrade to the
        # syntax check ansible-core DOES carry, and say so honestly.
        lint_missing = True
        outcome = None

    mode = "ansible-lint"
    if lint_missing or (outcome is not None and _is_missing_binary(outcome)):
        mode = "syntax-check-fallback"
        try:
            outcome = launcher.launch(tool="ansible-playbook", image=image,
                                      argv=["ansible-playbook", "--syntax-check", *targets],
                                      timeout_s=timeout_s)
        except ToolMissing as exc:
            return _skip(comp_id, "ansible", namespace, started,
                         f"ansible-lint AND ansible-playbook unavailable: {exc.reason}")
        if outcome.error and outcome.exit_code is None:
            return _error(comp_id, "ansible", namespace, started, outcome.error or "spawn failed",
                          exit_code=outcome.exit_code, tail=outcome.merged_tail())
    elif outcome is not None and outcome.error and outcome.exit_code is None:
        # Spawn failure / timeout: inconclusive (never a fabricated verdict).
        return _error(comp_id, "ansible", namespace, started, outcome.error or "spawn failed",
                      exit_code=outcome.exit_code, tail=outcome.merged_tail())

    blob = outcome.merged_tail()
    verdict, _reasons = parse_plain_tool_output(
        outcome.exit_code, outcome.stdout, outcome.stderr,
        fail_code="ansible_syntax_error",
        fail_message="ansible static validation failed (see output tail)",
        warn_markers=["[warning]", "warning:"],
    )
    if verdict.value == "fail":
        diags = _diagnostics_from_output(
            blob, workspace, namespace, tool="ansible", component_id=comp_id,
            fallback_message="ansible static validation failed (see output tail)",
        )
        return _result(comp_id, "ansible", namespace, started, verdict="fail", mode=mode,
                       exit_code=outcome.exit_code, output_tail=blob, diagnostics=diags)
    # PASS (or advisory WARN — zero exit, findings stayed advisory).
    return _result(comp_id, "ansible", namespace, started, verdict="pass", mode=mode,
                   exit_code=outcome.exit_code, output_tail=blob)


def _chef_ruby_fallback(launcher, workspace: Path, namespace: str, comp_id: str,
                        rb_files: List[str], image: Optional[str], timeout_s: float,
                        started: float) -> ComponentCheckResult:
    """Degrade chef validation to per-file ``ruby -c`` (SYNTAX-ONLY, disclosed)."""
    from services.gates.launcher import ToolMissing

    tails: List[str] = []
    failures: List[str] = []
    for rel in rb_files[:MAX_SOURCE_FILES]:
        target = f"{{WS}}/{rel}"
        try:
            outcome = launcher.launch(tool="ruby", image=image,
                                      argv=["ruby", "-c", target], timeout_s=timeout_s)
        except ToolMissing as exc:
            return _skip(comp_id, "chef", namespace, started,
                         f"cookstyle AND ruby unavailable: {exc.reason}")
        if outcome.error and outcome.exit_code is None:
            return _error(comp_id, "chef", namespace, started, outcome.error or "spawn failed",
                          exit_code=outcome.exit_code, tail=outcome.merged_tail())
        tails.append(f"--- {rel}\n{outcome.merged_tail()}")
        if outcome.exit_code != 0:
            failures.append(rel)

    blob = "\n".join(tails)
    if failures:
        diags = _diagnostics_from_output(
            blob, workspace, namespace, tool="chef", component_id=comp_id,
            fallback_message="ruby -c syntax check failed (see output tail)",
        )
        return _result(comp_id, "chef", namespace, started, verdict="fail",
                       mode="ruby-c-syntax-only", exit_code=1, output_tail=blob,
                       diagnostics=diags,
                       warning="Ruby syntax check only (cookstyle unavailable) — style/lint NOT judged")
    return _result(comp_id, "chef", namespace, started, verdict="pass",
                   mode="ruby-c-syntax-only", exit_code=0, output_tail=blob,
                   warning="Ruby syntax check only (cookstyle unavailable) — style/lint NOT judged")


def _check_chef(launcher, workspace: Path, namespace: str, comp_id: str,
                images: Dict[str, str], timeout_s: float, started: float) -> ComponentCheckResult:
    from services.gates.launcher import ToolMissing
    from services.gates.syntax_g1 import _is_missing_binary, parse_plain_tool_output

    rb_files = _discover_source_files(workspace, workspace / namespace, ".rb")
    if not rb_files:
        return _skip(comp_id, "chef", namespace, started,
                     f"no Chef Ruby files (*.rb) found under '{namespace}'")
    image = images.get("chef")
    targets = [f"{{WS}}/{rel}" for rel in rb_files]

    try:
        outcome = launcher.launch(tool="cookstyle", image=image,
                                  argv=["cookstyle", *targets], timeout_s=timeout_s)
    except ToolMissing:
        return _chef_ruby_fallback(launcher, workspace, namespace, comp_id,
                                   rb_files, image, timeout_s, started)
    if outcome.error and outcome.exit_code is None:
        return _error(comp_id, "chef", namespace, started, outcome.error or "spawn failed",
                      exit_code=outcome.exit_code, tail=outcome.merged_tail())
    if _is_missing_binary(outcome):
        return _chef_ruby_fallback(launcher, workspace, namespace, comp_id,
                                   rb_files, image, timeout_s, started)

    blob = outcome.merged_tail()
    verdict, _reasons = parse_plain_tool_output(
        outcome.exit_code, outcome.stdout, outcome.stderr,
        fail_code="chef_cookstyle_finding",
        fail_message="cookstyle reported findings (see output tail)",
    )
    if verdict.value == "fail":
        diags = _diagnostics_from_output(
            blob, workspace, namespace, tool="chef", component_id=comp_id,
            fallback_message="cookstyle reported findings (see output tail)",
        )
        return _result(comp_id, "chef", namespace, started, verdict="fail", mode="cookstyle",
                       exit_code=outcome.exit_code, output_tail=blob, diagnostics=diags)
    return _result(comp_id, "chef", namespace, started, verdict="pass", mode="cookstyle",
                   exit_code=outcome.exit_code, output_tail=blob)


def _check_puppet(launcher, workspace: Path, namespace: str, comp_id: str,
                  images: Dict[str, str], timeout_s: float, started: float) -> ComponentCheckResult:
    from services.gates.launcher import ToolMissing
    from services.gates.syntax_g1 import _is_missing_binary, parse_plain_tool_output

    pp_files = _discover_source_files(workspace, workspace / namespace, ".pp")
    if not pp_files:
        return _skip(comp_id, "puppet", namespace, started,
                     f"no Puppet manifests (*.pp) found under '{namespace}'")
    targets = [f"{{WS}}/{rel}" for rel in pp_files]
    image = images.get("puppet")

    try:
        outcome = launcher.launch(tool="puppet", image=image,
                                  argv=["puppet", "parser", "validate", *targets],
                                  timeout_s=timeout_s)
    except ToolMissing as exc:
        return _skip(comp_id, "puppet", namespace, started, f"puppet unavailable: {exc.reason}")
    if outcome.error and outcome.exit_code is None:
        return _error(comp_id, "puppet", namespace, started, outcome.error or "spawn failed",
                      exit_code=outcome.exit_code, tail=outcome.merged_tail())
    if _is_missing_binary(outcome):
        return _skip(comp_id, "puppet", namespace, started,
                     "puppet binary not available in the cm-puppet runner image — "
                     "syntax check could not run (provisioning gap)")

    blob = outcome.merged_tail()
    verdict, _reasons = parse_plain_tool_output(
        outcome.exit_code, outcome.stdout, outcome.stderr,
        fail_code="puppet_syntax_error",
        fail_message="puppet parser validate reported syntax errors (see output tail)",
    )
    if verdict.value == "fail":
        diags = _diagnostics_from_output(
            blob, workspace, namespace, tool="puppet", component_id=comp_id,
            fallback_message="puppet parser validate reported syntax errors (see output tail)",
        )
        return _result(comp_id, "puppet", namespace, started, verdict="fail",
                       mode="puppet-parser-validate", exit_code=outcome.exit_code,
                       output_tail=blob, diagnostics=diags)
    return _result(comp_id, "puppet", namespace, started, verdict="pass",
                   mode="puppet-parser-validate", exit_code=outcome.exit_code,
                   output_tail=blob)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def validate_component(
    workspace: Path,
    component: dict,
    namespace: str,
    *,
    images: Optional[Dict[str, str]] = None,
    allow_local: Optional[bool] = None,
) -> ComponentCheckResult:
    """Statically validate ONE CM component under its workspace namespace.

    Never raises: environmental faults surface as ``error`` verdicts, absent
    tooling as ``skip`` (with disclosure). ``allow_local`` defaults to True
    (development machines may have the tools on PATH); pass False to force
    the container-only substrate.
    """
    started = time.monotonic()
    comp = component if isinstance(component, dict) else {}
    comp_id = str(comp.get("id") or "component")
    tool = str(comp.get("tool") or "")

    if tool not in ("ansible", "chef", "puppet"):
        return _skip(comp_id, tool or "?", namespace, started,
                     f"unsupported CM tool '{tool}' — component not statically validated")

    ws = Path(workspace)
    ns_dir = ws / namespace
    if not ns_dir.is_dir():
        return _skip(comp_id, tool, namespace, started,
                     f"namespace directory '{namespace}' not present in the session workspace")

    try:
        imgs = _resolve_images(images)
        # Function-local imports keep light processes free of the gates
        # package init unless a check actually launches (repo precedent:
        # celery_worker.gate_run lazy-imports services.gates in-worker).
        from services.gates.launcher import ToolLauncher

        launcher = ToolLauncher(
            ws, allow_local=True if allow_local is None else bool(allow_local)
        )
        timeout_s = _timeout_for(tool)
        if tool == "ansible":
            return _check_ansible(launcher, ws, namespace, comp_id, imgs, timeout_s, started)
        if tool == "chef":
            return _check_chef(launcher, ws, namespace, comp_id, imgs, timeout_s, started)
        return _check_puppet(launcher, ws, namespace, comp_id, imgs, timeout_s, started)
    except Exception as exc:  # noqa: BLE001 - validator must never raise into the graph
        logger.exception("component_validator raised for %s/%s", comp_id, tool)
        return _error(comp_id, tool, namespace, started, f"validator raised: {exc}")

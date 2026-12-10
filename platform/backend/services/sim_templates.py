# SPDX-License-Identifier: MPL-2.0
"""VFY-3.3: curated Floci-ready template pack loader + session-scoped materializer.

WHY this module exists
----------------------
VFY-3.2 decided WHETHER a simulated apply is honest (:mod:`services.sim_profiles`).
VFY-3.3 supplies WHAT to apply: a small, curated pack of starter stacks
(:data:`PACK_DIR`) whose every resource is Floci-emulatable AND whose every name derives
from a single session-scoped prefix. Attribution and eventual garbage collection both hinge
on that prefix, so the materializer — not the caller — pins it:

    <workspace>/<session>/main.tf           <- pack variant with ``{ep}`` -> Floci endpoint
    <workspace>/<session>/terraform.tfvars  <- name_prefix + iacgenie_session

Design rules honoured throughout (mirroring :mod:`services.sim_profiles`):

  * DETERMINISTIC — same ``(session_id, variant)`` in, byte-identical files out. No LLM,
    no randomness, no clock.
  * OFFLINE — pure filesystem + standard library. boto3 / APScheduler / the database are
    never imported here (the lifecycle module owns those lazy edges).
  * SAFE INPUTS — the session id is validated against the same allow-list the router uses
    and folded into a DNS-friendly prefix capped at :data:`PREFIX_MAX_LEN` so
    ``"<prefix>-assets"`` can never exceed the 63-character S3 bucket rule.
  * LOUD ABOUT UNKNOWN VARIANTS — an unknown variant raises ``ValueError`` listing the
    available ids rather than silently falling back to something else.

The legacy ``sim_profiles.TEMPLATES`` / ``materialize_template`` pair stays untouched:
existing tests pin it, and this pack supersedes it rather than replacing it.

Public surface (used by ``routers/tofu.py`` and the VFY-3.3 tests):
:data:`PACK_DIR`, :data:`PACK_MANIFEST_FILENAME`, :func:`load_pack`,
:func:`list_variants`, :func:`sanitize_prefix`, :func:`scoped_prefix`,
:func:`materialize_variant`.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Pack root: ``platform/backend/templates/sim_native`` (package-relative, no cwd games).
PACK_DIR = Path(__file__).resolve().parents[1] / "templates" / "sim_native"
#: Manifest enumerating the variants (schema version pinned inside).
PACK_MANIFEST_FILENAME = "pack.json"
#: Brand baked into every materialized prefix so Floci objects are attributable
#: (``iacgenie-<session>``) and the periodic garbage collector recognises them.
PREFIX_BRAND = "iacgenie"
#: Used when sanitizing reduces a session id to nothing usable.
PREFIX_FALLBACK = "iacgenie-sim"
#: Cap keeping ``"<prefix>-assets"`` within the 63-character S3 bucket limit.
PREFIX_MAX_LEN = 48
#: Everything outside this character class becomes a hyphen (DNS/host-label friendly).
_SESSION_SANITIZE_RE = re.compile(r"[^a-z0-9-]+")
#: Leading/trailing hyphens are never legal label characters.
_EDGE_DASH_RE = re.compile(r"^-+|-+$")
#: ``resource "TYPE" "NAME"`` block opener — counted, never parsed.
_RESOURCE_BLOCK_RE = re.compile(r'^\s*resource\s+"[^"]+"\s+"[^"]+"', re.MULTILINE)
#: Placeholder replaced by the Floci endpoint at materialization time.
_ENDPOINT_PLACEHOLDER = "{ep}"
#: Variables written into ``terraform.tfvars`` (order is stable on purpose).
TFVARS_FILENAME = "terraform.tfvars"
MAIN_FILENAME = "main.tf"
#: Allow-list mirroring ``routers/tofu.SESSION_ID_RE`` (kept local: no cross-import).
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


# ---------------------------------------------------------------------------
# Manifest / inventory
# ---------------------------------------------------------------------------


def _manifest_path() -> Path:
    """Absolute path of ``pack.json`` (single place knowing the layout)."""
    return PACK_DIR / PACK_MANIFEST_FILENAME


def load_pack() -> Dict[str, Any]:
    """Read + parse :data:`PACK_MANIFEST_FILENAME`; ``ValueError`` when unusable.

    A corrupt or missing manifest is a packaging bug, not a runtime condition to paper
    over: callers translate it into an HTTP 5xx, so we refuse to guess a variant list.
    """
    path = _manifest_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ValueError(f"sim template pack manifest missing: {path}") from exc
    except OSError as exc:
        raise ValueError(f"sim template pack manifest unreadable ({exc}): {path}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"sim template pack manifest is not valid JSON: {path}") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("variants"), dict):
        raise ValueError(f"sim template pack manifest lacks a 'variants' object: {path}")
    return parsed


def _variant_dirs() -> Dict[str, Path]:
    """Variant id -> directory holding its entrypoint (ids sorted for determinism)."""
    return {vid: PACK_DIR / vid for vid in sorted(load_pack()["variants"].keys())}


def _resource_count(main_tf: Path) -> int:
    """Number of ``resource "TYPE" "NAME"`` blocks in a variant file (regex, no HCL parser)."""
    try:
        text = main_tf.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("sim templates: unreadable entrypoint %s: %s", main_tf, exc)
        return 0
    return len(_RESOURCE_BLOCK_RE.findall(text))


def list_variants() -> List[Dict[str, Any]]:
    """Inventory of the pack, sorted by variant id.

    ``resource_count`` is deliberately a crude regex tally: it must agree with what a
    reviewer sees in the file, and it must never depend on an HCL parser being present.
    """
    pack = load_pack()
    variants = pack.get("variants") or {}
    out: List[Dict[str, Any]] = []
    for vid in sorted(variants.keys()):
        meta = variants[vid] if isinstance(variants[vid], dict) else {}
        entrypoint = str(meta.get("entrypoint") or MAIN_FILENAME)
        path = PACK_DIR / str(vid) / entrypoint
        out.append(
            {
                "id": str(vid),
                "description": str(meta.get("description") or ""),
                "resource_count": _resource_count(path),
                "entrypoint": entrypoint,
            }
        )
    logger.debug("sim templates: %d variant(s) in pack '%s'", len(out), pack.get("pack_id"))
    return out


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------


def sanitize_prefix(session_id: str) -> str:
    """Fold a session id into a DNS-safe, length-capped name prefix.

    Lowercased, illegal runs collapsed to ``-``, edge dashes trimmed, then truncated to
    :data:`PREFIX_MAX_LEN` (again trimming a trailing dash). An empty remainder falls back
    to :data:`PREFIX_FALLBACK` so the result is ALWAYS a usable label.
    """
    lowered = str(session_id or "").strip().lower()
    slug = _EDGE_DASH_RE.sub("", _SESSION_SANITIZE_RE.sub("-", lowered))
    if not slug:
        return PREFIX_FALLBACK
    slug = slug[:PREFIX_MAX_LEN]
    slug = _EDGE_DASH_RE.sub("", slug)
    return slug or PREFIX_FALLBACK


def scoped_prefix(session_id: str) -> str:
    """Brand-pinned, length-capped prefix for one session: ``iacgenie-<sanitized>``.

    ``sanitize_prefix`` stays a pure folding function; the BRANDING happens here so the
    composed value never exceeds :data:`PREFIX_MAX_LEN` (which is what keeps
    ``"<prefix>-assets"`` inside the 63-character S3 bucket rule).
    """
    scoped = f"{PREFIX_BRAND}-{sanitize_prefix(session_id)}"[:PREFIX_MAX_LEN].rstrip("-")
    return scoped or PREFIX_FALLBACK


def _tf_quote(value: str) -> str:
    """Quote a value for ``terraform.tfvars`` (embedded quotes/backslashes escaped)."""
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


# ---------------------------------------------------------------------------
# Materialization
# ---------------------------------------------------------------------------


def _render_main_tf(source: str, endpoint: str) -> str:
    """Substitute ONLY the endpoint placeholder; every other brace survives verbatim."""
    return source.replace(_ENDPOINT_PLACEHOLDER, str(endpoint).rstrip("/"))


def materialize_variant(
    session_id: str,
    variant: str,
    workspace_dir: str,
    endpoint: Optional[str] = None,
) -> Dict[str, Any]:
    """Render one pack variant into ``workspace_dir`` and describe what happened.

    Writes ``main.tf`` (endpoint-substituted) and ``terraform.tfvars`` (name prefix +
    session attribution). Unknown variants and malformed session ids raise
    ``ValueError``; unwritable destinations let ``OSError`` propagate so the CALLER
    decides how to surface it (the REST layer maps it to 500).
    """
    sid = str(session_id or "")
    if not SESSION_ID_RE.fullmatch(sid):
        raise ValueError(f"invalid session_id {session_id!r}")

    requested = str(variant or "")
    variants = load_pack()["variants"]
    if requested not in variants:
        available = ", ".join(sorted(variants.keys()))
        raise ValueError(
            f"unknown sim template variant '{requested}'; available: {available}"
        )

    meta = variants[requested] if isinstance(variants[requested], dict) else {}
    entrypoint = str((meta or {}).get("entrypoint") or MAIN_FILENAME)
    source_path = PACK_DIR / requested / entrypoint
    try:
        template = source_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"sim template variant '{requested}' has no readable {entrypoint}") from exc

    ep = str(endpoint or "").strip()
    if not ep:
        # Lazy import: keeps this module importable without the sim_profiles config chain.
        from services import sim_profiles

        ep = sim_profiles.default_endpoint()

    prefix = scoped_prefix(sid)
    root = Path(workspace_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / MAIN_FILENAME).write_text(_render_main_tf(template, ep), encoding="utf-8")
    tfvars = (
        f"name_prefix = {_tf_quote(prefix)}\n"
        f"iacgenie_session = {_tf_quote(sid)}\n"
    )
    (root / TFVARS_FILENAME).write_text(tfvars, encoding="utf-8")

    resource_count = _resource_count(root / MAIN_FILENAME)
    descriptor = {
        "variant": requested,
        "files": [MAIN_FILENAME, TFVARS_FILENAME],
        "name_prefix": prefix,
        "endpoint": ep.rstrip("/"),
        "resource_count": resource_count,
        "description": str((meta or {}).get("description") or ""),
    }
    logger.info(
        "sim templates: materialized variant '%s' for session %s -> %s (%d resources)",
        requested,
        sid,
        root,
        resource_count,
    )
    return descriptor

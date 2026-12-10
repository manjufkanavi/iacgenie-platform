#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Regenerate the embedded Lambda blob inside the customer CFN template (F7.2).

WHY THIS SCRIPT EXISTS
----------------------
``templates/cfn/lambda_forwarder.py`` is the SOURCE OF TRUTH for the code that
runs in the customer's account, but CloudFormation's ``ZipFile.Content`` wants a
single base64 blob. Keeping both copies in sync by hand is how templates drift
into lying about what they deploy, so the blob is DERIVED, never authored:

    .venv/bin/python scripts/gen_cfn_lambda_zip.py

REPRODUCIBLE BY CONSTRUCTION
----------------------------
The ZIP entry is written through an explicit ``zipfile.ZipInfo`` with a FIXED
timestamp and ``ZIP_DEFLATED``, because zipfile otherwise stamps "now" into every
member header - which would make every regeneration produce a different file and
turn routine maintenance into noisy, meaningless diffs (and defeat any checksum
comparison between deploys). Fixed seed in, byte-identical blob out.

WHAT IT EDITS
-------------
Exactly one place: the ``Content: |-`` literal-block scalar underneath
``RelayForwardFunction.Code.ZipFile`` in ``aws_config_relay.yaml``. The anchor is
located structurally (resource name, then the ``Content: |-`` line beneath it)
rather than by brittle line numbers, the blob is rewrapped at 100 columns inside
the block's own indentation, and a banner comment is maintained directly above
the scalar so a human opening the file immediately understands it is generated.
Running the script twice yields a byte-identical file - that idempotence is the
contract the unit test relies on.
"""

from __future__ import annotations

import base64
import io
import sys
import zipfile
from pathlib import Path

#: Backend root (``platform/backend``) - resolved from THIS FILE so the script
#: behaves identically from a checkout, a container and any working directory.
BACKEND_ROOT = Path(__file__).resolve().parents[1]

#: Source of truth for the forwarded code (ships inside the customer account).
HANDLER_SOURCE = BACKEND_ROOT / "templates" / "cfn" / "lambda_forwarder.py"

#: Target template whose embedded blob is rewritten.
TEMPLATE_PATH = BACKEND_ROOT / "templates" / "cfn" / "aws_config_relay.yaml"

#: Arcname inside the ZIP: CloudFormation unzips it and imports ``lambda_function``,
#: matching ``Handler: lambda_function.handler`` in the template.
ARCNAME = "lambda_function.py"

#: Frozen DOS timestamp => reproducible archives (see module docstring).
ZIP_DATE_TIME = (2026, 1, 1, 0, 0, 0)

#: Column width for the wrapped base64 payload inside the YAML block scalar.
BLOB_WIDTH = 100

#: Banner kept directly above ``Content: |-``. Regenerated every run, so hand
#: edits to the blob are visibly reverted rather than silently merged.
BANNER = (
    "# Generated blob - do not edit by hand; regenerate: "
    ".venv/bin/python scripts/gen_cfn_lambda_zip.py "
    "(source: templates/cfn/lambda_forwarder.py)"
)


def build_blob(source: str) -> str:
    """ZIP + base64 the handler source into the exact string the template embeds.

    Args:
        source: Text of ``templates/cfn/lambda_forwarder.py``.

    Returns:
        Reproducible base64 text (single logical string; wrapping happens later,
        at render time, so this function stays independent of YAML concerns).
    """
    buffer = io.BytesIO()
    # compresslevel default (-1) is fine: deflate output is stable for a given
    # zlib version, and the FIXED date_time removes the nondeterminism that
    # actually mattered.
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            zipfile.ZipInfo(ARCNAME, date_time=ZIP_DATE_TIME),
            source.encode("utf-8"),
        )
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def wrap_blob(blob: str, width: int = BLOB_WIDTH) -> list[str]:
    """Split the blob into fixed-width lines for the YAML literal block."""
    return [blob[index:index + width] for index in range(0, len(blob), width)]


def _indent_of(line: str) -> int:
    """Number of leading spaces (tabs never appear in this template)."""
    return len(line) - len(line.lstrip(" "))


def splice(template_lines: list[str], blob: str) -> list[str]:
    """Replace the generated ``Content: |-`` block with freshly wrapped blob lines.

    Anchoring strategy: find the ``RelayForwardFunction:`` resource, then the
    FIRST line below it whose stripped content is ``Content: |-``; every line
    after that which is MORE indented than the scalar's owning key belongs to the
    block and is discarded. Anything less indented ends the block untouched, so
    neighbouring properties survive verbatim.

    Raises:
        SystemExit: With an actionable message when either anchor is absent -
            silently rewriting nothing would leave a stale blob looking valid.
    """
    resource_index = next(
        (i for i, line in enumerate(template_lines) if line.strip() == "RelayForwardFunction:"),
        None,
    )
    if resource_index is None:
        raise SystemExit(
            "anchor missing: no 'RelayForwardFunction:' resource in "
            f"{TEMPLATE_PATH}; refusing to guess where the blob belongs."
        )

    content_index = next(
        (
            i
            for i in range(resource_index + 1, len(template_lines))
            if template_lines[i].strip() == "Content: |-"
        ),
        None,
    )
    if content_index is None:
        raise SystemExit(
            f"anchor missing: no 'Content: |-' under RelayForwardFunction in {TEMPLATE_PATH};"
            " the template must keep the ZipFile blob as a YAML literal block."
        )

    content_indent = _indent_of(template_lines[content_index])

    # Block membership = strictly deeper indentation than the 'Content:' key.
    end = content_index + 1
    while end < len(template_lines):
        line = template_lines[end]
        if line.strip() and _indent_of(line) <= content_indent:
            break
        end += 1

    # Existing blob lines dictate the indent; a pristine (empty) block falls back
    # to "scalar indent + 2", which is where CloudFormation users put it.
    block_indent = content_indent + 2
    existing_block = [
        line for line in template_lines[content_index + 1:end] if line.strip()
    ]
    if existing_block:
        block_indent = min(_indent_of(line) for line in existing_block)

    # Drop a PREVIOUSLY generated banner so repeated runs cannot accumulate them.
    head = template_lines[:content_index]
    if head and head[-1].strip() == BANNER:
        head.pop()

    # Banner sits at the SCALAR'S OWN indentation: legal YAML (comments ignore
    # column) and far easier on the eye than a flush-left remark buried inside a
    # deeply nested resource.
    banner_line = f"{' ' * content_indent}{BANNER}"
    rendered = [f"{' ' * block_indent}{chunk}" for chunk in wrap_blob(blob)]
    return [
        *head,
        banner_line,
        template_lines[content_index],
        *rendered,
        *template_lines[end:],
    ]


def main() -> int:
    """Rewrite the template's embedded blob; print what changed and where."""
    if not HANDLER_SOURCE.exists():
        raise SystemExit(f"handler source not found: {HANDLER_SOURCE}")
    if not TEMPLATE_PATH.exists():
        raise SystemExit(f"template not found: {TEMPLATE_PATH}")

    blob = build_blob(HANDLER_SOURCE.read_text(encoding="utf-8"))
    lines = TEMPLATE_PATH.read_text(encoding="utf-8").split("\n")
    updated = splice(lines, blob)

    TEMPLATE_PATH.write_text("\n".join(updated), encoding="utf-8")
    print(f"wrote {len(blob)} base64 characters ({len(wrap_blob(blob))} lines)")
    print(f"target: {TEMPLATE_PATH.relative_to(BACKEND_ROOT.parent.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""SPDX license-header sweep for the open-core split (card F9.5).

Adds a machine-readable licence identifier to every source file that lacks one:

    platform/backend/foo.py          ->  # SPDX-License-Identifier: MPL-2.0
    platform/frontend/src/bar.tsx    ->  // SPDX-License-Identifier: MPL-2.0

Placement rules (these matter -- getting them wrong breaks real tooling):

* The tag goes **after** a shebang line, so ``#!/usr/bin/env python3`` stays the
  first line and the script remains executable.
* The tag goes **after** a PEP 263 encoding cookie when one is present, because
  Python only honours ``coding:`` declarations on lines 1-2. Slipping the tag in
  ahead of the cookie would silently move it to line 3 and lose the declaration.
* Otherwise the tag goes at the very top, which keeps it **above** a module
  docstring (a comment is not a statement, so ``__doc__`` survives untouched) and
  above any ``"use client"`` / directive prologue in TS/JS.

Guarantees relied on by CI:

* **Idempotent.** A file that already carries an ``SPDX-License-Identifier`` tag
  anywhere in its first 20 lines is left completely alone -- value included. Re-
  running the sweep therefore produces an empty diff.
* **Byte-preserving.** Files are read and written as bytes, so line endings,
  encodings and a leading BOM survive the edit.
* **Non-destructive.** Undecodable (effectively binary) files and empty files are
  skipped with a note rather than mangled. ``--check`` analyses only -- it never
  opens a file for writing.

Usage::

    python3 scripts/licensing/add_headers.py                  # apply to the core tree
    python3 scripts/licensing/add_headers.py --check          # CI: exit 1 if any file is bare
    python3 scripts/licensing/add_headers.py --identifier BUSL-1.1 ee   # enterprise tree

Exit codes: ``0`` clean/applied, ``1`` ``--check`` found files needing a header,
``2`` unusable input (bad path, bad identifier).
"""

from __future__ import annotations

import argparse
import codecs
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Identifier stamped on the core tree; ``ee/`` uses BUSL-1.1 instead.
DEFAULT_IDENTIFIER = "MPL-2.0"

#: Roots swept when none are given on the command line.
DEFAULT_ROOTS = ("platform/backend", "platform/frontend")

PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
SCRIPT_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})

#: Directory names pruned during the walk. Vendored, generated and cached trees
#: are somebody else's code (or somebody else's build output) -- stamping them
#: would be wrong twice over: misleading provenance and a useless diff.
EXCLUDED_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "coverage",
        "dist",
        "generated",
        "htmlcov",
        "node_modules",
        "playwright-report",
        "site-packages",
        "storybook-static",
        "target",
        "test-results",
        "venv",
        "vendor",
        "virtualenv",
    }
)

#: Lines inspected at the top of a file when deciding whether it is already tagged.
EXISTING_HEADER_WINDOW = 20

_BOM_UTF8 = codecs.BOM_UTF8

_EXISTING_TAG_RE = re.compile(r"(?:^|\s)(?:#|//)\s*SPDX-License-Identifier\s*:")

#: PEP 263 encoding cookie. Deliberately as loose as CPython's own tokenizer
#: detection (``^[ \t]*#.*coding[:=][ \t]*<name>``): if the interpreter would
#: honour the declaration, we must not shuffle it off lines 1-2. False positives
#: here only shift the tag down one line, which is harmless.
_CODING_COOKIE_RE = re.compile(rb"^#[ \t]*.*coding[:=][ \t]*[A-Za-z0-9_.+-]")

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9.+-]+$")


class SweepError(Exception):
    """Fatal, operator-fixable problem (bad path, bad identifier)."""


@dataclass
class Outcome:
    """Per-file verdict; kept coarse on purpose -- the summary is what humans read."""

    path: Path
    changed: bool
    reason: str = ""


def comment_marker(suffix: str) -> str | None:
    """Return the line-comment marker for ``suffix``, or None if unsupported."""
    if suffix in PYTHON_SUFFIXES:
        return "#"
    if suffix in SCRIPT_SUFFIXES:
        return "//"
    return None


def build_header(marker: str, identifier: str) -> str:
    """Render the tag line, e.g. ``# SPDX-License-Identifier: MPL-2.0``."""
    return f"{marker} SPDX-License-Identifier: {identifier}"


def _prune_dir_names(dir_names: list[str], excluded: set[str]) -> None:
    """Filter ``dir_names`` in place -- ``os.walk`` consults the list each step."""
    dir_names[:] = [name for name in dir_names if name not in excluded]


def iter_source_files(root: Path, extra_excludes: Iterable[str]) -> Iterator[Path]:
    """Yield every swappable source file under ``root`` (symlinks never followed)."""
    excluded = set(EXCLUDED_DIR_NAMES) | set(extra_excludes)
    for dir_path, dir_names, file_names in os.walk(root, followlinks=False):
        _prune_dir_names(dir_names, excluded)
        directory = Path(dir_path)
        for file_name in sorted(file_names):
            path = directory / file_name
            if comment_marker(path.suffix) is None:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            yield path


def preamble_length(lines: list[bytes]) -> int:
    """Index at which the SPDX tag must be inserted.

    Consumes a leading shebang and/or encoding cookie only; everything else stops
    the scan so the tag lands directly above the module docstring / first import.
    """
    index = 0
    for position, line in enumerate(lines[:2]):
        stripped = line.strip()
        if position == 0 and stripped.startswith(b"#!"):
            index = 1
            continue
        if _CODING_COOKIE_RE.match(stripped):
            index = position + 1
            continue
        break
    return index


def already_tagged(text: str) -> bool:
    head = "".join(text.splitlines(keepends=True)[:EXISTING_HEADER_WINDOW])
    return _EXISTING_TAG_RE.search(head) is not None


def process_file(path: Path, identifier: str, *, write: bool = True) -> Outcome:
    """Stamp ``path`` in place and return the verdict.

    ``write=False`` performs the whole analysis and reports what *would* happen
    without touching the file -- that is what ``--check`` rides on. Raises OSError
    on I/O trouble.
    """
    raw = path.read_bytes()
    if not raw.strip():
        return Outcome(path, changed=False, reason="empty")

    prefix = b""
    body = raw
    if raw.startswith(_BOM_UTF8):
        prefix, body = _BOM_UTF8, raw[len(_BOM_UTF8) :]

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return Outcome(path, changed=False, reason="not utf-8 (left untouched)")

    if already_tagged(text):
        return Outcome(path, changed=False, reason="already tagged")

    marker = comment_marker(path.suffix)
    assert marker is not None  # guaranteed by the caller's suffix filter
    lines = body.splitlines(keepends=True)
    lines.insert(preamble_length(lines), build_header(marker, identifier).encode("utf-8") + b"\n")
    if write:
        path.write_bytes(prefix + b"".join(lines))
    return Outcome(path, changed=True)


def collect_targets(roots: list[Path]) -> tuple[list[Path], list[Path]]:
    """Split the requested roots into (usable directories, rejected paths)."""
    existing = [root for root in roots if root.is_dir()]
    missing = [root for root in roots if not root.is_dir()]
    return existing, missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="add_headers.py",
        description=(
            "Add SPDX license identifiers to source files that lack them. "
            "Re-running is a no-op: files that already carry a tag are untouched."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  %(prog)s                       stamp the core tree with MPL-2.0\n"
            "  %(prog)s --check               verify without writing (exit 1 if bare)\n"
            "  %(prog)s --identifier BUSL-1.1 ee\n"
            "  %(prog)s platform/backend/routers platform/frontend/pages\n"
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help=f"files or directories to sweep (default: {' '.join(DEFAULT_ROOTS)} from the repo root)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="do not write anything; report files lacking a header and exit 1 if any are found",
    )
    parser.add_argument(
        "--identifier",
        default=DEFAULT_IDENTIFIER,
        help=f"SPDX identifier to stamp (default: {DEFAULT_IDENTIFIER})",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="DIR",
        help="extra directory name to skip (repeatable; additive to the built-in list)",
    )
    parser.add_argument("--quiet", "-q", action="store_true", help="print the summary only")
    args = parser.parse_args(argv)

    if not _IDENTIFIER_RE.match(args.identifier):
        raise SweepError(f"'{args.identifier}' is not a usable SPDX identifier")

    roots_raw = args.paths or list(DEFAULT_ROOTS)
    roots = [(REPO_ROOT / item) if not Path(item).is_absolute() else Path(item) for item in roots_raw]
    existing, missing = collect_targets(roots)
    if missing:
        for path in missing:
            print(f"error: no such path: {path}", file=sys.stderr)
        return 2
    if not existing:
        print("error: nothing to sweep", file=sys.stderr)
        return 2

    changed: list[Path] = []
    already: list[Outcome] = []
    skipped: list[Outcome] = []
    for root in existing:
        for path in iter_source_files(root, args.exclude):
            outcome = process_file(path, args.identifier, write=not args.check)
            if outcome.changed:
                changed.append(path)
                if not args.quiet:
                    verb = "would add" if args.check else "added"
                    print(f"{verb}: {relative(path)}")
            elif outcome.reason == "already tagged":
                already.append(outcome)
            else:
                skipped.append(outcome)
                if not args.quiet:
                    print(f"skipped ({outcome.reason}): {relative(path)}")

    scanned = len(changed) + len(already) + len(skipped)
    if args.check:
        print(
            f"Scanned {scanned} file(s): {len(changed)} missing '{args.identifier}', "
            f"{len(already)} already tagged, {len(skipped)} skipped."
        )
    else:
        print(
            f"Stamped {len(changed)} file(s) with '{args.identifier}'; "
            f"{len(already)} already tagged, {len(skipped)} skipped ({scanned} scanned)."
        )
    if args.check and changed:
        print("\nThe following files still need a header:")
        for path in changed:
            print(f"  {relative(path)}")
        print("\nFix with: python3 scripts/licensing/add_headers.py")
        return 1
    return 0


def relative(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SweepError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        print("interrupted", file=sys.stderr)
        raise SystemExit(130)

# SPDX-License-Identifier: MPL-2.0
"""F6.7 static-analysis lint for the ADOPTION lane (EVOLUTION-PLAN F6, step 5).

PURE MODULE: no filesystem, no database, no network, no clock. Every function
here is a deterministic ``str -> str`` (or ``str -> structured``) transform,
because the adoption flow leans on it at the worst possible moment -- after
infrastructure has already been imported into project state -- and a lint that
needs a mocked world is a lint nobody exercises.

WHAT IT DOES (and why each piece exists)
---------------------------------------
1. :func:`find_top_level_blocks` -- a brace-aware HCL-LITE scanner. Generated
   Terraform/OpenTofu nests deeply and lies in strings (IAM policy documents
   are walls of ``{`` and ``}``), so counting braces naively mis-reads almost
   every real file. Comments (``#``, ``//``, ``/* */``), double-quoted strings
   and heredocs (``<<EOF`` / ``<<-EOF``) are therefore MASKED to spaces before
   any structural question is asked; masks preserve offsets and newlines, so
   slices taken from the ORIGINAL text stay byte-exact.

2. :func:`inject_guards` -- the adoption safeguard from the research canon
   (observe -> guard -> manage): every top-level ``resource`` that does not
   already declare a ``lifecycle`` block gets ``prevent_destroy = true`` plus
   ``ignore_changes = all`` inserted before its closing brace. During adoption
   the blast radius of a mistaken plan is enormous -- applying config that does
   not match reality destroys what it cannot describe -- so the guards are
   DEFAULT ON and locked in v1 (no opt-out knob): relaxing them is a deliberate
   follow-up commit made by a human who has watched the baseline converge.

3. :func:`strip_import_blocks` -- declarative ``import`` blocks are a ONE-SHOT
   device. Once the resources are in state the blocks have served their purpose
   and leaving them behind makes every later plan noisy (and re-running an
   adoption pointless). Removal is brace-aware, collects the ``to =`` addresses
   for the ledger, and tidies the blank lines it leaves behind.

4. :func:`check_guards` -- the verification half: one verdict per top-level
   resource saying whether the two guards are actually in force. The adopt
   response carries it so an operator can SEE what was protected, and the F6.7
   gate can refuse a config that claims guards it does not have.

WHAT IT DELIBERATELY IS NOT: a parser. It understands blocks, labels and
simple ``name = value`` assignments -- enough for config THIS platform emits --
and it errs toward leaving text untouched rather than rewriting something it
cannot reason about. Anything exotic (dynamic blocks, complex expressions
spanning constructs) is passed through verbatim.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

#: Locked adoption-guard policy (v1: default ON, no opt-out). Snapshotted into
#: ``import_adoptions.guards_json`` so a later policy change can never rewrite
#: history about what an adoption ACTUALLY applied.
GUARDS_POLICY: Dict[str, Any] = {"prevent_destroy": True, "ignore_changes": "all"}

#: Comment emitted above every injected lifecycle block. Guards appearing
#: without an explanation invite someone to "clean them up"; the comment is the
#: cheapest possible documentation of intent.
ADOPTION_GUARD_COMMENT = (
    "# IaCGenie F6.4 — adoption guards default ON; relax progressively after "
    "the baseline converges (F6.7)."
)

#: Characters that TERMINATE a block header while scanning backwards from an
#: opening brace. Deliberately excludes quotes, dots, dashes and underscores:
#: labels, indexed addresses and hyphenated types are all legitimate header
#: material.
_HEADER_STOP_CHARS = frozenset("{}[]();:=<>+-*/%!&|^~?\n\r")

_WORD_RE = re.compile(r"[A-Za-z0-9_-]")

_ASSIGN_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(.*)$")


# ---------------------------------------------------------------------------
# Scanner internals (the HCL-LITE substrate)
# ---------------------------------------------------------------------------


def _heredoc_marker(text: str, index: int) -> Optional[str]:
    """Marker of the heredoc starting at ``text[index:index+2] == '<<'``.

    Returns ``None`` when the ``<<`` is not a heredoc introduction (an empty or
    malformed marker), so callers can keep treating it as ordinary punctuation.
    """
    cursor = index + 2
    limit = len(text)
    if cursor < limit and text[cursor] == "-":
        cursor += 1
    if cursor < limit and text[cursor] == '"':
        cursor += 1
        closing = text.find('"', cursor)
        if closing < 0:
            return None
        marker = text[cursor:closing]
    else:
        start = cursor
        while cursor < limit and (text[cursor].isalnum() or text[cursor] == "_"):
            cursor += 1
        marker = text[start:cursor]
    return marker or None


def _heredoc_span(text: str, index: int, marker: str) -> int:
    """Index just past a heredoc introduced at ``index`` (EOF when unterminated).

    The INDENTED form (``<<-EOF``) exists precisely so authors can nest heredocs
    inside indented blocks; both spellings therefore accept an indented
    terminator line. Being lax here costs nothing: a falsely-ended heredoc would
    resurface as misplaced braces, whereas swallowing the rest of the file hides
    far less than a mis-parse would.
    """
    limit = len(text)
    newline = text.find("\n", index)
    if newline < 0:
        return limit
    cursor = newline + 1
    while cursor < limit:
        line_end = text.find("\n", cursor)
        stop = limit if line_end < 0 else line_end
        if text[cursor:stop].strip() == marker:
            return limit if line_end < 0 else line_end + 1
        if line_end < 0:
            return limit
        cursor = line_end + 1
    return limit


def mask_hcl(text: str) -> str:
    """Same-length copy of ``text`` with comments/strings/heredocs BLANKED OUT.

    Offsets and newlines survive (blanks are spaces, never deletions), so a
    caller may locate a construct in the mask and slice the ORIGINAL text with
    the same indices. Defensive choices worth knowing:

    * a double-quoted string that hits a newline without closing is terminated
      there rather than swallowed to EOF -- unbalanced quotes are a typo, and a
      typo must not blind the scanner for the rest of the file;
    * an unterminated heredoc DOES run to EOF, because heredocs are the one
      construct that legitimately spans lines.
    """
    source = str(text or "")
    limit = len(source)
    out = list(source)

    def blank(start: int, end: int) -> None:
        for position in range(start, min(end, limit)):
            if out[position] != "\n":
                out[position] = " "

    index = 0
    while index < limit:
        char = source[index]
        following = source[index + 1] if index + 1 < limit else ""

        # Line comments: '#' (HCL/Terraform) and '//' (the generator's habit).
        if char == "#" or (char == "/" and following == "/"):
            stop = source.find("\n", index)
            end = limit if stop < 0 else stop
            blank(index, end)
            index = end
            continue

        # Block comments.
        if char == "/" and following == "*":
            stop = source.find("*/", index + 2)
            end = limit if stop < 0 else stop + 2
            blank(index, end)
            index = end
            continue

        # Double-quoted strings (escapes honoured; '${...}' rides along inside).
        if char == '"':
            cursor = index + 1
            while cursor < limit:
                current = source[cursor]
                if current == "\\":
                    cursor += 2
                    continue
                if current == '"' or current == "\n":
                    break
                cursor += 1
            end = cursor if cursor < limit else limit
            if cursor < limit and source[cursor] == '"':
                end = cursor + 1
            blank(index, end)
            index = end
            continue

        # Heredocs: '<<EOF' / '<<-EOF' (optionally quoted marker).
        if char == "<" and following == "<":
            marker = _heredoc_marker(source, index)
            if marker:
                end = _heredoc_span(source, index, marker)
                blank(index, end)
                index = end
                continue

        index += 1

    return "".join(out)


def _top_level_brace_pairs(masked: str) -> List[Tuple[int, int]]:
    """Matched ``(opening, closing)`` brace pairs whose OPENER sits at depth 0.

    Depth-0 openers are exactly the TOP-LEVEL blocks: a ``lifecycle`` block
    inside a ``resource`` never qualifies, which is what keeps
    :func:`find_top_level_blocks` from reporting nested furniture as structure.
    """
    pairs: List[Tuple[int, int]] = []
    stack: List[int] = []
    for position, char in enumerate(masked):
        if char == "{":
            stack.append(position)
        elif char == "}":
            if stack:
                opener = stack.pop()
                if not stack:
                    pairs.append((opener, position))
    return pairs


def _header_before(masked: str, opener: int) -> str:
    """Text of the block header immediately preceding an opening brace.

    Scans BACKWARDS over header-safe characters (letters, digits, quotes,
    dots, dashes, whitespace) and stops at anything structural, so a header
    never bleeds into the previous block or a preceding assignment.
    """
    cursor = opener - 1
    while cursor >= 0 and masked[cursor] not in _HEADER_STOP_CHARS:
        cursor -= 1
    return masked[cursor + 1 : opener]


def _labels_of(header: str, keyword: str) -> Tuple[str, List[str]]:
    """Split a header into ``(keyword_part, labels)``; ``''`` when it is not one.

    Labels are the QUOTED contents (``resource "aws_s3_bucket" "b"`` ->
    ``["aws_s3_bucket", "b"]``) plus any bare token, which covers the labelled
    and plain spellings alike (``import "a" "b"``, ``variable "x"``, ``import``).
    """
    stripped = header.strip()
    if not stripped.startswith(keyword):
        return "", []
    rest = stripped[len(keyword) :]
    if rest[:1] != "" and _WORD_RE.match(rest[0]):
        # 'resources {' is not a 'resource' block: word boundary demanded.
        return "", []
    labels: List[str] = []
    cursor = 0
    limit = len(rest)
    while cursor < limit:
        char = rest[cursor]
        if char.isspace():
            cursor += 1
            continue
        if char == '"':
            cursor += 1
            buffer = ""
            while cursor < limit:
                current = rest[cursor]
                if current == "\\" and cursor + 1 < limit:
                    buffer += rest[cursor + 1]
                    cursor += 2
                    continue
                if current == '"':
                    cursor += 1
                    break
                buffer += current
                cursor += 1
            labels.append(buffer)
            continue
        start = cursor
        while cursor < limit and not rest[cursor].isspace() and rest[cursor] != '"':
            cursor += 1
        token = rest[start:cursor]
        if token:
            labels.append(token)
    return stripped, labels


def find_top_level_blocks(text: str, keyword: str) -> List[Dict[str, Any]]:
    """Top-level blocks of ``keyword`` (ascending), with byte offsets.

    Args:
        text: HCL(-lite) source.
        keyword: Block keyword to look for (``resource``, ``import``, ...).

    Returns:
        One dict per block: ``keyword``, ``labels`` (list[str]), ``start`` /
        ``end`` (offsets of the opening-brace HEADER through the closing brace,
        inclusive), ``body_start`` / ``body_end`` (offsets INSIDE the braces)
        and ``header`` (the header line text, trimmed). Blocks whose opener is
        nested inside another block are excluded by construction.
    """
    source = str(text or "")
    needle = str(keyword or "").strip()
    if not source or not needle:
        return []
    masked = mask_hcl(source)
    found: List[Dict[str, Any]] = []
    for opener, closer in _top_level_brace_pairs(masked):
        # The STRUCTURAL scan runs on the mask (comments/strings cannot hide a
        # keyword), but the mask blanks quoted LABELS to spaces -- so the header
        # is re-read from the SOURCE at the very same offsets (masking preserves
        # length, which is what makes that substitution exact).
        raw_header = _header_before(masked, opener)
        keyword_part, _ = _labels_of(raw_header, needle)
        if not keyword_part:
            continue  # some other block type shares this brace
        start = opener - len(raw_header)
        header = source[start:opener].strip()
        _, labels = _labels_of(header, needle)
        found.append(
            {
                "keyword": needle,
                "labels": labels,
                "start": start,
                "end": closer + 1,
                "body_start": opener + 1,
                "body_end": closer,
                "header": header,
            }
        )
    found.sort(key=lambda block: int(block["start"]))
    return found


def _unquote(value: str) -> str:
    """Strip one layer of matching quotes (double or single) from a scalar."""
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        inner = text[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\").strip()
    return text.strip()


def _cut_comment(value: str) -> str:
    """Drop a trailing ``#``/``//`` comment, honouring quoted material.

    Quoted material matters here because a guard comment or a policy string can
    legally contain ``#`` (ARN fragments, shell snippets) -- cutting blindly
    would truncate the value and invert a verdict.
    """
    text = str(value or "")
    in_quotes = ""
    position = 0
    while position < len(text):
        char = text[position]
        if in_quotes:
            if char == "\\":
                position += 2
                continue
            if char == in_quotes:
                in_quotes = ""
            position += 1
            continue
        if char in ('"', "'"):
            in_quotes = char
            position += 1
            continue
        if char == "#" or (char == "/" and position + 1 < len(text) and text[position + 1] == "/"):
            return text[:position]
        position += 1
    return text


def _bracket_depth(value: str) -> int:
    """Net count of unclosed ``[``, ``(`` and ``{`` (negative when over-closed)."""
    depth = 0
    for char in str(value or ""):
        if char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
    return depth


def assignments(body: str) -> Dict[str, str]:
    """Simple ``name = value`` assignments of one block body (last wins).

    Values are comment-trimmed and may span lines when a bracket is left open
    (``ignore_changes = [$${local.x}]`` style continuations). Keys are matched
    loosely so ``tags_all`` and ``prevent-destroy`` both land.
    """
    found: Dict[str, str] = {}
    lines = str(body or "").splitlines()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        index += 1
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue
        match = _ASSIGN_LINE_RE.match(stripped)
        if not match:
            continue
        name = match.group(1)
        value = match.group(2).strip()
        while _bracket_depth(value) > 0 and index < len(lines):
            value = f"{value} {lines[index].strip()}".strip()
            index += 1
        found[name] = _cut_comment(value).strip()
    return found


# ---------------------------------------------------------------------------
# Public transforms
# ---------------------------------------------------------------------------


def strip_import_blocks(text: str) -> Tuple[str, int, List[str]]:
    """Remove every top-level declarative ``import`` block.

    Declarative import blocks are a ONE-SHOT device: after the apply-import the
    resources live in state and the blocks are dead weight (plus a permanent
    source of plan noise). Removal is brace-aware, so a ``{`` inside an IAM
    policy string or a heredoc cannot truncate the file halfway.

    Returns ``(cleaned_text, removed_count, addresses)`` where ``addresses`` are
    the trimmed, de-quoted ``to = ...`` values in encounter order. Blank lines
    the removal leaves are collapsed to at most one so the committed file stays
    readable; everything outside the removed spans is byte-identical.
    """
    source = str(text or "")
    blocks = find_top_level_blocks(source, "import")
    if not blocks:
        return source, 0, []

    addresses: List[str] = []
    for block in blocks:
        body = source[int(block["body_start"]) : int(block["body_end"])]
        target = assignments(body).get("to")
        if target:
            addresses.append(_unquote(target))
            continue
        # Legacy LABELLED spelling (``import "aws_s3_bucket" "site" {``) carries
        # no ``to`` at all -- the address IS the label pair. Deriving it keeps
        # the adoption ledger complete instead of silently recording nothing for
        # the older syntax the provider still accepts.
        derived = ".".join(str(label) for label in (block["labels"] or [])[:2] if str(label))
        if derived:
            addresses.append(derived)

    # Expand each span to whole lines: a half-line leftover would leave orphan
    # fragments (and a dangling '}' would make the file unparsable).
    spans: List[Tuple[int, int]] = []
    for block in blocks:
        start = int(block["start"])
        end = int(block["end"])
        line_start = source.rfind("\n", 0, start)
        line_start = 0 if line_start < 0 else line_start + 1
        if not source[line_start:start].strip():
            start = line_start
        newline = source.find("\n", end)
        end = len(source) if newline < 0 else newline + 1
        spans.append((start, end))

    cleaned = ""
    cursor = 0
    for start, end in spans:
        cleaned = _glue(cleaned, source[cursor:start])
        cursor = end
    cleaned = _glue(cleaned, source[cursor:])
    return cleaned, len(blocks), addresses


def _glue(previous: str, following: str) -> str:
    """Concatenate two chunks, collapsing the blank lines BETWEEN them.

    Called at every removal seam, so the tidy-up is LOCAL to the edits: text far
    from a stripped block keeps its original whitespace byte-for-byte.
    """
    if not previous:
        return following.lstrip("\n") if following.startswith("\n") else following
    if not following:
        return previous.rstrip("\n") + ("\n" if previous.strip() else "")
    trailing = len(previous) - len(previous.rstrip("\n"))
    leading = len(following) - len(following.lstrip("\n"))
    separator = "\n\n" if trailing >= 1 and leading >= 1 else "\n"
    return previous.rstrip("\n") + separator + following.lstrip("\n")


def _body_indent(body: str) -> str:
    """Indentation of the first non-blank line inside a block body ('' if empty)."""
    for line in str(body or "").splitlines():
        if line.strip():
            return line[: len(line) - len(line.lstrip())]
    return ""


def _declares_block(body: str, keyword: str) -> bool:
    """Does one block BODY already declare a ``keyword`` block of its own?

    Reuses :func:`find_top_level_blocks` against the BODY slice: depths restart
    at zero there, so a block nested one level inside the resource reads as
    top-level in that frame -- exactly the notion of "declared inside me".
    """
    return bool(find_top_level_blocks(body, keyword))


def inject_guards(text: str) -> Tuple[str, int]:
    """Add the adoption guard lifecycle block to every unprotected resource.

    Resources that ALREADY declare a ``lifecycle`` block are left completely
    alone (an author who wrote one meant it; stomping on it would be both rude
    and lossy), so they are skipped rather than counted.

    Returns ``(new_text, injected_count)``. Idempotent by construction: running
    it twice injects once, because the second pass sees the lifecycle block.
    """
    source = str(text or "")
    blocks = find_top_level_blocks(source, "resource")
    injected = 0
    # Descending order keeps every earlier offset valid while editing.
    for block in reversed(blocks):
        body_start = int(block["body_start"])
        body_end = int(block["body_end"])
        if _declares_block(source[body_start:body_end], "lifecycle"):
            continue
        indent = _body_indent(source[body_start:body_end])
        inner = indent + "  "
        guard = (
            f"{indent}{ADOPTION_GUARD_COMMENT}\n"
            f"{indent}lifecycle {{\n"
            f"{inner}prevent_destroy = true\n"
            f"{inner}ignore_changes  = all\n"
            f"{indent}}}\n"
        )
        closer = int(block["end"]) - 1  # index of the closing brace
        insert_at = closer
        line_start = source.rfind("\n", 0, closer)
        line_start = 0 if line_start < 0 else line_start + 1
        if not source[line_start:closer].strip():
            insert_at = line_start
        head = source[:insert_at]
        if head and not head.endswith("\n"):
            head = f"{head}\n{indent}"
        source = f"{head}{guard}{source[insert_at:]}"
        injected += 1
    return source, injected


def _truthy_bool(value: str) -> bool:
    return str(value or "").strip().lower() == "true"


def _ignores_everything(value: str) -> bool:
    """Is ``ignore_changes`` set to ``all`` or a NON-EMPTY collection?"""
    text = str(value or "").strip()
    if not text:
        return False
    if text.lower() == "all":
        return True
    if text.startswith("["):
        inner = text.strip("[] ").strip()
        return bool(inner)
    return False


def check_guards(text: str) -> List[Dict[str, Any]]:
    """Per-top-level-resource guard verdicts (the F6.7 verification half).

    Returns one dict per resource block: ``{"address", "prevent_destroy",
    "ignore_changes"}``. ``prevent_destroy`` is True only when a lifecycle block
    assigns it the literal ``true``; ``ignore_changes`` counts ``all`` and any
    non-empty list (``[]`` protects nothing, so it is a violation).
    """
    source = str(text or "")
    verdicts: List[Dict[str, Any]] = []
    for block in find_top_level_blocks(source, "resource"):
        labels = list(block["labels"] or [])
        address = ".".join(labels[:2]) if labels else ""
        prevent_destroy = False
        ignore_changes = False
        body_start = int(block["body_start"])
        body_end = int(block["body_end"])
        body = source[body_start:body_end]
        for lifecycle in find_top_level_blocks(body, "lifecycle"):
            settings = assignments(body[int(lifecycle["body_start"]) : int(lifecycle["body_end"])])
            if _truthy_bool(settings.get("prevent_destroy", "")):
                prevent_destroy = True
            if _ignores_everything(settings.get("ignore_changes", "")):
                ignore_changes = True
        verdicts.append(
            {
                "address": address,
                "prevent_destroy": prevent_destroy,
                "ignore_changes": ignore_changes,
            }
        )
    return verdicts


__all__ = [
    "ADOPTION_GUARD_COMMENT",
    "GUARDS_POLICY",
    "assignments",
    "check_guards",
    "find_top_level_blocks",
    "inject_guards",
    "mask_hcl",
    "strip_import_blocks",
]

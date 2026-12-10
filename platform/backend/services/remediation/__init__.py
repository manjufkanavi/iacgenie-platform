# SPDX-License-Identifier: MPL-2.0
"""Guarded remediation: context assembly and grounding corpora (EVOLUTION-PLAN F7.3).

Package layout, and why each piece exists:

=====================================  =====================================================
:mod:`context_assembler`               Eight-section RAG context + prompt rendering.
:mod:`well_architected`                Curated excerpt corpus + keyword/pillar selection.
``data/well_architected_seed.json``    The bundled digest (LABELLED as a curated bundle).
=====================================  =====================================================

Doctrine baked into the package:

* EVERY SECTION DECLARES ITS AVAILABILITY. Unsourcable evidence comes back as
  ``{"available": false, "reason": ...}``, never as an empty stand-in, and the
  manifest rides along into the prompt so the drafter cannot improvise over a hole.
* AGENTS NEVER WRITE. Assembly is read-only, and the policy bundle in particular
  is read-only forever - a drafter that could edit its own rules would edit them.
* NO SHELL INTERPOLATION, EVER. Git runs as an argv list with a timeout.
* PROVENANCE IS LABELLED. The Well-Architected corpus is a curated digest shipped
  with the platform, not a live AWS fetch, and says so on every row.

The drafting agent itself lives in :mod:`agents.remediation_agent`; this package
stops at "here is everything you may cite".
"""

from services.remediation.context_assembler import (
    MAX_IAC_FILES,
    MAX_REPO_BYTES,
    POLICIES_DIR_ENV,
    REPO_DIR_ENV,
    SECTION_ORDER,
    assemble_context,
    render_context_for_prompt,
)
from services.remediation.well_architected import (
    DEFAULT_LIMIT as DEFAULT_WA_LIMIT,
)
from services.remediation.well_architected import (
    SEED_SOURCE as WELL_ARCHITECTED_SEED_SOURCE,
)
from services.remediation.well_architected import (
    corpus_stats,
    load_excerpts,
    select_excerpts,
)

__all__ = [
    "DEFAULT_WA_LIMIT",
    "MAX_IAC_FILES",
    "MAX_REPO_BYTES",
    "POLICIES_DIR_ENV",
    "REPO_DIR_ENV",
    "SECTION_ORDER",
    "WELL_ARCHITECTED_SEED_SOURCE",
    "assemble_context",
    "corpus_stats",
    "load_excerpts",
    "render_context_for_prompt",
    "select_excerpts",
]

# SPDX-License-Identifier: MPL-2.0
"""Shared trigger for architecture-diagram generation.

BUG(t_e554d388): ``generate_diagram_task.delay()`` used to have exactly ONE
call site — ``_node_clarify`` in the workflow orchestrator, reachable only
via the human-review send-back loop. Users clarifying through the primary
chat UI (``POST /api/clarify/answer`` in ``main.py``) saved the refined
spec and broadcast ``clarify_complete``/``human_review`` but never enqueued
the diagram task, so DesignReviewPanel sat on "Generating architecture
diagram…" forever.

This module centralises the enqueue so BOTH clarify-completion paths ride
the same implementation:

* lazy ``celery_worker`` import avoids the import cycle (celery_worker
  imports WorkflowOrchestrator inside its tasks);
* enqueue failure must NEVER break the clarify gate — all exceptions are
  swallowed and logged, mirroring the T3 precedent.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def maybe_enqueue_diagram(session_id: str, refined_spec: Any = None) -> bool:
    """Publish ``generate_diagram_task`` to the broker once a spec exists.

    Returns ``True`` when the task was published, ``False`` when there was
    no spec or the publish failed. Never raises: a dead broker must degrade
    to "no diagram", not to a broken clarify flow.
    """
    if not refined_spec:
        return False
    try:
        from celery_worker import generate_diagram_task

        generate_diagram_task.delay(session_id=session_id, refined_spec=refined_spec)
        return True
    except Exception as e:
        logger.warning(
            "Failed to enqueue diagram task for session %s: %s", session_id, e
        )
        return False

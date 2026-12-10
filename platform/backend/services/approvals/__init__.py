# SPDX-License-Identifier: MPL-2.0
"""Approval-flow services for the guarded remediation loop (EVOLUTION-PLAN F7.8).

Submodules:
* :mod:`services.approvals.windows` — pure change-window evaluation (interval
  + cron schedules, timezone-aware, fail-closed on faulty rows) and the
  frontend display-rule synthesis. Deliberately free of database, framework
  and clock dependencies so the predicate is provable in unit tests.

The HTTP half (approve / reject / escalate / change-window administration,
audit writes, gate-verdict checks) lives in :mod:`routers.approvals`, which is
mounted underneath ``routers.remediation`` so the public API stays a single
``/api/remediation`` surface.
"""
# SPDX-License-Identifier: MPL-2.0
"""Pure-python policy evaluation (EVOLUTION-PLAN F3.6).

This package hosts the platform's OPA-SHAPED POLICY RULES implemented as ordinary
python predicates: declarative inputs in, a structured verdict out, no external
binary, no network, no plugin runtime. Keeping policies here - rather than inline
in routers - buys three things that matter for an infrastructure gate:

* **One evaluator, many callers.** The apply path (``routers.tofu``), the budget
  REST surface (``routers.budget``) and any future admission hook ask the SAME
  question and get the SAME answer, so a UI preview can never disagree with the
  thing that ultimately refuses the apply.
* **Unit-testable without a cluster.** A policy is a function of numbers; tests
  assert arithmetic, not subprocess behaviour.
* **Auditable outcomes.** Verdicts are dataclasses that serialise to JSON and to
  database rows, so "why was this blocked?" is a query, not archaeology.

Currently exported: :mod:`services.policy.budget_gate` - the monthly-cost ceiling
gate (``projects.max_monthly_cost``) with its ``budget_decisions`` audit trail.

Doctrinal reminder (see migration 016 for the long version): pricing is FAIL
CLOSED (unknown prices stay unknown) while gating is FAIL OPEN (only a CONFIDENT
over-budget estimate may refuse work). Unknown input never blocks; it is logged.
"""

from services.policy.budget_gate import (
    DECISION_ALLOWED,
    DECISION_BLOCKED,
    DECISION_OVERRIDE,
    BudgetVerdict,
    check_project_budget,
    evaluate_budget,
    fetch_project_limit,
    latest_project_estimate,
    recent_budget_decisions,
    verdict_to_card,
)

__all__ = [
    "DECISION_ALLOWED",
    "DECISION_BLOCKED",
    "DECISION_OVERRIDE",
    "BudgetVerdict",
    "check_project_budget",
    "evaluate_budget",
    "fetch_project_limit",
    "latest_project_estimate",
    "recent_budget_decisions",
    "verdict_to_card",
]

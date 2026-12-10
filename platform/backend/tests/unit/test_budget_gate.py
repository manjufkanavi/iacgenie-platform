# SPDX-License-Identifier: MPL-2.0
"""F3.6 budget policy gate — pure-rule, router and apply-wiring tests.

NO DATABASE, NO NETWORK, NO OPA BINARY. Three layers are covered:

1. :mod:`services.policy.budget_gate` — the arithmetic and its edge cases
   (missing limit, missing estimate, exact-boundary, anonymous override).
2. :mod:`routers.budget` — the HTTP skin, driven through ``TestClient`` with the
   auth dependency and the DB-adapter dependency overridden (strategy cloned from
   ``tests/unit/test_cost_api.py``).
3. The APPLY WIRING in :mod:`routers.tofu`. That module transitively imports
   ``redis``, ``cryptography`` and ``sqlalchemy[asyncio]`` — none of which exist
   in the unit-test venv — so instead of importing it we lift the extracted
   ``_enforce_budget_gate`` helper SOURCE OUT of the file with :mod:`ast`, exec it
   against a handful of doubles, and exercise the real function body. Source
   inspection then asserts the handler really calls it (and where).

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_budget_gate.py -q
"""

import ast
import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.budget as budget_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.policy import budget_gate as bg  # noqa: E402

TOFU_PATH = BACKEND_ROOT / "routers" / "tofu.py"
MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"

USER = {"uid": "uid-alice", "email": "alice@example.com", "role": "admin"}
OUTSIDER = {"uid": "uid-mallory", "email": "mallory@example.com", "role": "viewer"}

UNSET = object()  # distinguishes "no ceiling configured" from "ceiling is 0"


def _run(coro):
    """Drive a coroutine to completion without dragging in pytest-asyncio."""
    return asyncio.new_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeAdapter:
    """Pattern-matching stand-in for the SQL the budget gate emits."""

    def __init__(
        self,
        limit: Any = UNSET,
        cost_estimate: Any = None,
        option_estimate: Any = None,
        option_prices: Optional[Dict[str, Any]] = None,
        decisions: Optional[List[tuple]] = None,
        owner_ids: Optional[List[str]] = None,
        team_roles: Optional[Dict[str, str]] = None,
        fail_select: bool = False,
        fail_insert: bool = False,
        drop_updates: bool = False,
    ) -> None:
        self.limit = limit
        self.cost_estimate = cost_estimate
        self.option_estimate = option_estimate
        self.option_prices = dict(option_prices or {})
        self.decisions = list(decisions or [])
        self.owner_ids = list(owner_ids if owner_ids is not None else ["uid-alice"])
        self.team_roles = dict(team_roles or {})
        self.fail_select = fail_select
        self.fail_insert = fail_insert
        #: Simulates a write that vanishes (wrong id, trigger, revoked grant).
        self.drop_updates = drop_updates
        self.statements: List[str] = []
        self.params: List[Dict[str, Any]] = []

    # -- SQL ---------------------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.params.append(dict(params or {}))
        params = params or {}

        if statement.startswith("SELECT max_monthly_cost FROM projects"):
            if self.fail_select:
                raise RuntimeError("boom: relation projects is unreachable")
            if self.limit is UNSET:
                return []
            return [(self.limit,)]

        if statement.startswith("INSERT INTO budget_decisions"):
            if self.fail_insert:
                raise RuntimeError("boom: cannot write audit row")
            self.decisions.append(("generated",) + tuple(
                params[key]
                for key in (
                    "project_id",
                    "session_id",
                    "option_id",
                    "estimated_monthly_usd",
                    "limit_monthly_usd",
                    "decision",
                    "decided_by",
                    "reason",
                    "created_at",
                )
            ))
            return None

        if statement.startswith("SELECT id, project_id"):
            return list(self.decisions[: int(params.get("limit") or 10)])

        if statement.startswith("SELECT total_monthly_usd FROM cost_estimates"):
            return [] if self.cost_estimate is None else [(self.cost_estimate,)]

        if statement.startswith("SELECT opt.est_monthly_usd"):
            return [] if self.option_estimate is None else [(self.option_estimate,)]

        if statement.startswith("SELECT est_monthly_usd FROM architect_options"):
            price = self.option_prices.get(str(params.get("option_id")))
            return [] if price is None else [(price,)]

        if statement.startswith("SELECT id, max_monthly_cost FROM projects"):
            # Read-back probe used to CONFIRM a write instead of trusting it.
            if self.limit is UNSET:
                return []
            return [(params.get("project_id"), self.limit)]

        if statement.startswith("UPDATE projects SET max_monthly_cost"):
            if not self.drop_updates:
                self.limit = params.get("max_monthly_cost")
            return None

        raise AssertionError(f"unexpected statement: {statement[:80]}")

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return await self.execute_query(sql, params)

    # -- RBAC (mirrors routers.crud.check_admin_or_owner expectations) -----
    async def get_project(self, user_id: str, project_id: str):
        return {"id": project_id, "user_id": user_id} if user_id in self.owner_ids else None

    async def list_team_members(self, user_id: str, project_id: str):
        role = self.team_roles.get(user_id)
        return [{"user_id": user_id, "role": role}] if role else []

    async def get_generation_job(self, job_id: str):
        return {"id": job_id, "project_id": "proj-1"}


class ExplodingAdapter:
    """Every verb raises: proof that machinery faults fail OPEN."""

    async def execute_query(self, sql, params=None):
        raise RuntimeError("database on fire")

    async def execute_command(self, sql, params=None):
        raise RuntimeError("database on fire")


# ---------------------------------------------------------------------------
# 1. evaluate_budget — the rule matrix
# ---------------------------------------------------------------------------


def test_no_limit_means_allowed_and_says_so():
    verdict = bg.evaluate_budget(412.5, None)
    assert verdict.allowed is True
    assert verdict.decision == "allowed"
    assert verdict.reasons[0] == "no budget limit set"
    assert verdict.limit_monthly is None
    assert verdict.exceeded_by is None
    assert verdict.estimated_monthly == 412.5


def test_missing_estimate_fails_open_with_doctrine_reason():
    verdict = bg.evaluate_budget(None, 300.0)
    assert verdict.allowed is True
    assert verdict.decision == "allowed"
    joined = " ".join(verdict.reasons)
    assert "fail-open" in joined
    assert "unpriced resources never block" in joined
    assert verdict.note and "300.00" in verdict.note
    assert verdict.exceeded_by is None


def test_within_limit_reports_headroom():
    verdict = bg.evaluate_budget(120.0, 300.0)
    assert verdict.allowed is True
    assert verdict.exceeded_by is None
    joined = " ".join(verdict.reasons)
    assert "headroom" in joined
    assert "$180.00" in joined  # 300 - 120


def test_estimate_equal_to_limit_is_allowed():
    verdict = bg.evaluate_budget(300.0, 300.0)
    assert verdict.allowed is True
    assert verdict.decision == "allowed"
    assert verdict.exceeded_by is None


def test_over_limit_blocks_with_exact_excess():
    verdict = bg.evaluate_budget(412.5, 300.0)
    assert verdict.allowed is False
    assert verdict.decision == "blocked"
    assert verdict.exceeded_by == pytest.approx(112.5, abs=1e-9)
    assert verdict.reasons[0] == (
        "Estimated $412.50/mo exceeds project budget $300.00/mo by $112.50"
    )


def test_excess_is_rounded_to_four_decimal_places():
    verdict = bg.evaluate_budget(300.123456, 300.0)
    assert verdict.exceeded_by == pytest.approx(round(0.123456, 4), abs=1e-12)
    assert verdict.decision == "blocked"


@pytest.mark.parametrize("blank", [None, "", "   ", "\t"])
def test_override_without_principal_still_blocks(blank):
    verdict = bg.evaluate_budget(412.5, 300.0, override=True, override_by=blank)
    assert verdict.allowed is False
    assert verdict.decision == "blocked"
    assert verdict.exceeded_by == pytest.approx(112.5, abs=1e-9)
    assert any("identifying principal" in reason for reason in verdict.reasons)


def test_named_override_is_allowed_and_attributes_the_waiver():
    verdict = bg.evaluate_budget(412.5, 300.0, override=True, override_by=" bob-smith ")
    assert verdict.allowed is True
    assert verdict.decision == "override"
    assert verdict.override_by == "bob-smith"
    assert verdict.exceeded_by == pytest.approx(112.5, abs=1e-9)
    assert any("bob-smith" in reason for reason in verdict.reasons)


def test_junk_numbers_never_become_zero():
    # A malformed estimate is UNKNOWN, not free: fail-open, not "fits the budget".
    assert bg.evaluate_budget("not-money", 300.0).allowed is True
    assert bg.evaluate_budget("not-money", 300.0).estimated_monthly is None
    assert "fail-open" in " ".join(bg.evaluate_budget("not-money", 300.0).reasons)
    # Booleans are not amounts either.
    assert bg.evaluate_budget(True, 300.0).estimated_monthly is None
    # A NaN ceiling is not a ceiling.
    nan_verdict = bg.evaluate_budget(10.0, float("nan"))
    assert nan_verdict.decision == "allowed"
    assert nan_verdict.reasons[0] == "no budget limit set"


def test_decimal_strings_from_drivers_are_accepted():
    verdict = bg.evaluate_budget("412.50", "300.00")
    assert verdict.decision == "blocked"
    assert verdict.exceeded_by == pytest.approx(112.5, abs=1e-9)


def test_verdict_serialises_to_json_safe_dict():
    payload = bg.evaluate_budget(412.5, 300.0).to_dict()
    assert payload["decision"] == "blocked"
    assert payload["allowed"] is False
    assert payload["exceeded_by"] == pytest.approx(112.5, abs=1e-9)
    assert isinstance(payload["reasons"], list)
    assert payload["evaluated_at"]


# ---------------------------------------------------------------------------
# 2. verdict_to_card — the UI contract
# ---------------------------------------------------------------------------


def test_blocked_card_carries_every_dollar_figure():
    card = bg.verdict_to_card(bg.evaluate_budget(412.5, 300.0))
    assert card["severity"] == "blocked"
    assert "$412.50" in card["message"]
    assert "$300.00" in card["message"]
    assert "$112.50" in card["message"]
    assert card["lines"]
    assert set(card) >= {"title", "severity", "message", "lines"}


def test_within_limit_card_is_green():
    card = bg.verdict_to_card(bg.evaluate_budget(120.0, 300.0))
    assert card["severity"] == "ok"
    assert "$120.00" in card["message"]


def test_no_limit_card_is_green_and_admits_it():
    card = bg.verdict_to_card(bg.evaluate_budget(120.0, None))
    assert card["severity"] == "ok"
    assert "no project budget limit set" in card["message"].lower()


def test_fail_open_card_is_green_but_verbose():
    card = bg.verdict_to_card(bg.evaluate_budget(None, 300.0))
    assert card["severity"] == "ok"
    assert "fail-open" in card["message"]


def test_override_card_warns_instead_of_blocking():
    card = bg.verdict_to_card(bg.evaluate_budget(412.5, 300.0, override=True, override_by="alice"))
    assert card["severity"] == "warning"
    assert "alice" in " ".join(card["lines"])


# ---------------------------------------------------------------------------
# 3. check_project_budget — composition, persistence, honesty
# ---------------------------------------------------------------------------


def test_no_database_is_reported_rather_than_glossed_over():
    verdict = _run(bg.check_project_budget(None, "proj-1", 412.5))
    assert verdict.allowed is True
    assert verdict.decision == "allowed"
    assert any("no-db" in reason for reason in verdict.reasons)
    assert verdict.note and "UNCHECKED" in verdict.note


def test_unbound_project_is_unchecked_too():
    verdict = _run(bg.check_project_budget(FakeAdapter(limit=300.0), "", 412.5))
    assert verdict.allowed is True
    assert any("no-project-id" in reason for reason in verdict.reasons)


def test_over_budget_block_is_persisted_as_an_audit_row():
    adapter = FakeAdapter(limit=300.0)
    verdict = _run(
        bg.check_project_budget(adapter, "proj-1", 412.5, session_id="sess-9")
    )
    assert verdict.decision == "blocked"
    inserts = [sql for sql in adapter.statements if sql.startswith("INSERT INTO budget_decisions")]
    assert len(inserts) == 1
    recorded = adapter.params[-1]
    assert recorded["decision"] == "blocked"
    assert recorded["project_id"] == "proj-1"
    assert recorded["session_id"] == "sess-9"
    assert recorded["estimated_monthly_usd"] == pytest.approx(412.5)
    assert recorded["limit_monthly_usd"] == pytest.approx(300.0)


def test_read_only_evaluation_writes_nothing():
    adapter = FakeAdapter(limit=300.0)
    verdict = _run(bg.check_project_budget(adapter, "proj-1", 412.5, persist=False))
    assert verdict.decision == "blocked"
    assert not [sql for sql in adapter.statements if sql.startswith("INSERT INTO")]


def test_audit_write_failure_does_not_change_the_verdict():
    adapter = FakeAdapter(limit=300.0, fail_insert=True)
    verdict = _run(bg.check_project_budget(adapter, "proj-1", 412.5))
    assert verdict.decision == "blocked"  # the gate still refuses
    assert any("not persisted" in reason for reason in verdict.reasons)


def test_unreachable_database_fails_open():
    verdict = _run(bg.check_project_budget(ExplodingAdapter(), "proj-1", 412.5))
    assert verdict.allowed is True
    assert verdict.decision == "allowed"


def test_override_through_the_composed_gate_is_attributed():
    adapter = FakeAdapter(limit=300.0)
    verdict = _run(
        bg.check_project_budget(
            adapter, "proj-1", 412.5, override=True, override_by="alice"
        )
    )
    assert verdict.decision == "override"
    assert verdict.allowed is True
    assert adapter.params[-1]["decided_by"] == "alice"
    assert adapter.params[-1]["decision"] == "override"


def test_within_budget_passes_and_is_recorded():
    adapter = FakeAdapter(limit=1000.0)
    verdict = _run(bg.check_project_budget(adapter, "proj-1", 120.0))
    assert verdict.allowed is True
    assert verdict.decision == "allowed"
    assert adapter.params[-1]["decision"] == "allowed"


def test_estimate_resolution_prefers_priced_estimates_then_options():
    adapter = FakeAdapter(cost_estimate=250.0, option_estimate=999.0)
    assert _run(bg.latest_project_estimate(adapter, "proj-1")) == pytest.approx(250.0)

    option_first = FakeAdapter(cost_estimate=None, option_estimate=999.0)
    assert _run(bg.latest_project_estimate(option_first, "proj-1")) == pytest.approx(999.0)

    nothing = FakeAdapter()
    assert _run(bg.latest_project_estimate(nothing, "proj-1")) is None
    assert _run(bg.latest_project_estimate(None, "proj-1")) is None


def test_named_option_estimate_lookup():
    adapter = FakeAdapter(option_prices={"opt-7": 412.5})
    assert _run(bg.option_estimate(adapter, "opt-7")) == pytest.approx(412.5)
    assert _run(bg.option_estimate(adapter, "opt-nope")) is None
    assert _run(bg.option_estimate(None, "opt-7")) is None


def test_recent_decisions_are_returned_as_dicts():
    row = (
        "dec-1",
        "proj-1",
        "sess-9",
        None,
        412.5,
        300.0,
        "blocked",
        None,
        "over budget",
        "2026-12-09T10:00:00+00:00",
    )
    adapter = FakeAdapter(limit=300.0, decisions=[row])
    history = _run(bg.recent_budget_decisions(adapter, "proj-1", limit=10))
    assert len(history) == 1
    assert history[0]["decision"] == "blocked"
    assert history[0]["project_id"] == "proj-1"
    assert _run(bg.recent_budget_decisions(None, "proj-1")) == []


def test_negative_ceiling_is_treated_as_unset():
    # The DB CHECK forbids it; if one somehow exists, it must not block everyone.
    adapter = FakeAdapter(limit=-50.0)
    assert _run(bg.fetch_project_limit(adapter, "proj-1")) is None


# ---------------------------------------------------------------------------
# 4. Migration sanity (text-level; no database involved)
# ---------------------------------------------------------------------------


def test_migration_declares_column_table_and_constraints():
    path = MIGRATIONS_DIR / "016_budget_gate.py"
    assert path.is_file(), "migration 016_budget_gate.py must exist"
    text = path.read_text(encoding="utf-8")
    assert "max_monthly_cost" in text
    assert "budget_decisions" in text
    assert "projects_maxMonthlyCostNonNegative" in text
    assert "NUMERIC(12, 4)" in text
    assert "ADD COLUMN IF NOT EXISTS" in text
    assert "CREATE TABLE IF NOT EXISTS budget_decisions" in text
    assert "(project_id, created_at)" in text
    # Doctrine is documented, not implied.
    assert "FAIL OPEN" in text.upper()


def test_migration_chains_onto_the_previous_head():
    revisions: Dict[str, str] = {}
    revises: Dict[str, Optional[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rev = down = None
        for node in tree.body:
            target = None
            value = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                value = node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target = node.target  # e.g. ``revision: str = "001_create_oauth_tables"``
                value = node.value
            if not isinstance(target, ast.Name) or target.id not in {"revision", "down_revision"}:
                continue
            literal = value.value if isinstance(value, ast.Constant) else None
            if target.id == "revision":
                rev = literal
            else:
                down = literal
        if not rev:
            continue  # legacy file without a scalar revision literal: nothing to chain
        revisions[rev] = path.name
        revises[rev] = down

    assert "016" in revisions, "budget gate migration must be numbered 016"
    assert revises["016"] == "015"
    # Exactly ONE head, but NOT frozen at 016: every later feature (017 cm
    # bindings/runs, 018 drift scans, ...) advances the tip by design. Freezing
    # the number here would make this test fail on every migration added after
    # F3.6 and tempt somebody into "fixing" it by renumbering history.
    heads = {rev for rev in revisions if rev not in set(revises.values())}
    assert len(heads) == 1, f"expected exactly one migration head, got {sorted(heads)}"


# ---------------------------------------------------------------------------
# 5. Router surface (TestClient, auth + adapter overridden)
# ---------------------------------------------------------------------------


def _make_client(adapter: Any, user: Any = USER) -> TestClient:
    app = FastAPI()
    app.include_router(budget_router_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: user
    app.dependency_overrides[budget_router_mod.get_budget_adapter] = lambda: adapter
    return TestClient(app, raise_server_exceptions=False)


def test_put_budget_valid_returns_updated_fragment():
    adapter = FakeAdapter(limit=None)
    client = _make_client(adapter)
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": 250.0})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["project_id"] == "proj-1"
    assert body["max_monthly_cost"] == 250.0
    assert body["persisted"] is True
    assert any(sql.startswith("UPDATE projects SET max_monthly_cost") for sql in adapter.statements)


def test_put_budget_that_storage_silently_dropped_reports_false():
    adapter = FakeAdapter(limit=999.0, drop_updates=True)
    client = _make_client(adapter)
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": 250.0})
    assert response.status_code == 200
    body = response.json()
    assert body["persisted"] is False, "never claim a write that did not happen"
    assert body["max_monthly_cost"] == 250.0
    assert adapter.limit == 999.0, "the ceiling must be unchanged"


def test_put_budget_null_lifts_the_ceiling():
    adapter = FakeAdapter(limit=250.0)
    client = _make_client(adapter)
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": None})
    assert response.status_code == 200
    assert response.json()["max_monthly_cost"] is None
    assert adapter.limit is None


def test_put_budget_without_the_field_is_a_validation_error():
    """Omission is not deletion: the caller must say null explicitly."""
    client = _make_client(FakeAdapter(limit=300.0))
    response = client.put("/api/projects/proj-1/budget", json={})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "BUDGET_FIELD_REQUIRED"


def test_put_budget_negative_is_rejected_with_422():
    client = _make_client(FakeAdapter(limit=None))
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": -1.0})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "NEGATIVE_BUDGET"


def test_put_budget_non_numeric_and_infinite_values_are_rejected():
    # A non-numeric string never reaches the handler: FastAPI/pydantic 422s it.
    client = _make_client(FakeAdapter(limit=None))
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": "lots"})
    assert response.status_code == 422

    # Infinities slip past JSON but must die in the validator, not in Postgres.
    for bad in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(HTTPException) as excinfo:
            budget_router_mod._normalise_ceiling(bad)
        assert excinfo.value.status_code == 422
        assert excinfo.value.detail["code"] == "INVALID_BUDGET_VALUE"
    # Booleans are not money either.
    with pytest.raises(HTTPException):
        budget_router_mod._normalise_ceiling(True)


def test_put_budget_requires_owner_or_admin():
    adapter = FakeAdapter(limit=None, owner_ids=[], team_roles={})
    client = _make_client(adapter, user=OUTSIDER)
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": 10.0})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "BUDGET_MANAGER_REQUIRED"


def test_put_budget_allows_a_team_admin():
    adapter = FakeAdapter(limit=None, owner_ids=[], team_roles={"uid-mallory": "admin"})
    mallory = {"uid": "uid-mallory", "email": "m@example.com", "role": "viewer"}
    client = _make_client(adapter, user=mallory)
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": 10.0})
    assert response.status_code == 200
    assert response.json()["persisted"] is True


def test_put_budget_without_a_database_never_claims_success():
    client = _make_client(None)
    response = client.put("/api/projects/proj-1/budget", json={"max_monthly_cost": 10.0})
    assert response.status_code == 200
    body = response.json()
    assert body["persisted"] is False
    assert body["max_monthly_cost"] == 10.0


def test_get_budget_shape_and_history():
    row = (
        "dec-1",
        "proj-1",
        "sess-9",
        None,
        412.5,
        300.0,
        "blocked",
        None,
        "over budget",
        "2026-12-09T10:00:00+00:00",
    )
    client = _make_client(FakeAdapter(limit=300.0, decisions=[row]))
    response = client.get("/api/projects/proj-1/budget")
    assert response.status_code == 200
    body = response.json()
    assert body["max_monthly_cost"] == 300.0
    assert body["unlimited"] is False
    assert isinstance(body["recent_decisions"], list)
    assert body["recent_decisions"][0]["decision"] == "blocked"
    assert body["db_connected"] is True


def test_get_budget_without_database_is_honest():
    client = _make_client(None)
    response = client.get("/api/projects/proj-1/budget")
    assert response.status_code == 200
    body = response.json()
    assert body["max_monthly_cost"] is None
    assert body["recent_decisions"] == []
    assert body["db_connected"] is False


def test_budget_status_previews_a_blocked_apply():
    adapter = FakeAdapter(limit=300.0, cost_estimate=412.5)
    client = _make_client(adapter)
    response = client.get("/api/cost/budget-status", params={"project_id": "proj-1"})
    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 300.0
    assert body["latest_estimate"] == pytest.approx(412.5)
    assert body["allowed"] is False
    assert body["card"]["severity"] == "blocked"
    assert body["persisted"] is False
    # Previewing must not write ledger rows.
    assert not [sql for sql in adapter.statements if sql.startswith("INSERT INTO")]


def test_budget_status_without_a_ceiling_has_no_card():
    client = _make_client(FakeAdapter(limit=None, cost_estimate=412.5))
    response = client.get("/api/cost/budget-status", params={"project_id": "proj-1"})
    assert response.status_code == 200
    body = response.json()
    assert body["limit"] is None
    assert body["allowed"] is True
    assert body["card"] is None


def test_budget_status_without_an_estimate_fails_open():
    client = _make_client(FakeAdapter(limit=300.0))
    response = client.get("/api/cost/budget-status", params={"project_id": "proj-1"})
    assert response.status_code == 200
    body = response.json()
    assert body["latest_estimate"] is None
    assert body["allowed"] is True
    assert body["card"]["severity"] == "ok"


def test_budget_status_requires_a_project_id():
    client = _make_client(FakeAdapter(limit=300.0))
    response = client.get("/api/cost/budget-status")
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# 6. Apply-path wiring (helper lifted from routers/tofu.py source)
# ---------------------------------------------------------------------------

HELPER_NAMES = {
    "TRUTHY_FLAGS",
    "PRINCIPAL_CLAIM_KEYS",
    "BUDGET_OVERRIDE_ROLES",
    "_flag_is_true",
    "_principal_label",
    "_session_meta",
    "_session_project_id",
    "_budget_override_principal",
    "_resolve_budget_estimate",
    "_enforce_budget_gate",
}


def _tofu_tree() -> ast.Module:
    return ast.parse(TOFU_PATH.read_text(encoding="utf-8"))


def _load_helper_namespace(canonical: Dict[str, Any]) -> Dict[str, Any]:
    """Exec the extracted budget helpers against doubles.

    ``routers.tofu`` cannot be imported in this venv (redis / cryptography /
    sqlalchemy-asyncio are absent), so the REAL function bodies are compiled from
    source and executed here with the handful of names they reference supplied
    explicitly. Behaviour under test is byte-for-byte the shipped code.
    """
    tree = _tofu_tree()
    picked: List[ast.stmt] = []
    for node in tree.body:
        name = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            name = target.id if isinstance(target, ast.Name) else None
        if name in HELPER_NAMES:
            picked.append(node)

    missing = HELPER_NAMES - {
        node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else node.targets[0].id
        for node in picked
    }
    assert not missing, f"helpers missing from routers/tofu.py: {sorted(missing)}"

    module = ast.fix_missing_locations(ast.Module(body=picked, type_ignores=[]))
    namespace: Dict[str, Any] = {
        "__name__": "tofu_budget_helpers_under_test",
        "logger": __import__("logging").getLogger("test.budget_gate"),
        "HTTPException": HTTPException,
        "json": __import__("json"),
        "Path": Path,
        "Any": Any,
        "Dict": Dict,
        "List": List,
        "Optional": Optional,
        "Tuple": tuple,
        "META_FILENAME": canonical.get("META_FILENAME", ".iacgenie-tofu.json"),
        "get_runner": canonical.get("get_runner"),
        "db_provider": canonical.get("db_provider"),
        "check_edit_permissions": canonical.get("check_edit_permissions"),
    }
    exec(compile(module, str(TOFU_PATH), "exec"), namespace)  # noqa: S102 - test harness
    return namespace


def _canonical_ns(adapter: Any = None, edit_permitted: bool = False) -> Dict[str, Any]:
    async def _noop_edit(_project_id: str, _user: Dict[str, Any]) -> bool:
        return edit_permitted

    return {
        "META_FILENAME": ".iacgenie-tofu.json",
        "get_runner": lambda: SimpleNamespace(workspace_root="/tmp/nonexistent-workspace"),
        "db_provider": SimpleNamespace(adapter=adapter),
        "check_edit_permissions": _noop_edit,
    }


def test_handler_references_the_extracted_gate():
    source = TOFU_PATH.read_text(encoding="utf-8")
    tree = _tofu_tree()
    handler = next(
        node
        for node in tree.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and node.name == "run_tofu_stage"
    )
    handler_src = ast.get_source_segment(source, handler) or ""
    assert "_enforce_budget_gate(" in handler_src, "apply handler must call the budget gate"
    # Ordered AFTER the plan-approval digest check, BEFORE any side effect.
    assert handler_src.index("check_apply_gate") < handler_src.index("_enforce_budget_gate(")
    assert handler_src.index("_enforce_budget_gate(") < handler_src.index("_capture_snapshot")
    # Only the apply stage is gated.
    gate_call = handler_src[handler_src.index("_enforce_budget_gate(") :]
    assert 'stage == "apply"' in handler_src


def test_stage_request_accepts_budget_inputs():
    source = TOFU_PATH.read_text(encoding="utf-8")
    tree = _tofu_tree()
    model = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TofuStageRequest"
    )
    fields = {
        stmt.target.id
        for stmt in model.body
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
    }
    assert {"option_id", "budget_override"} <= fields


def test_blocked_verdict_raises_structured_409():
    ns = _load_helper_namespace(_canonical_ns(adapter=FakeAdapter()))
    blocked = bg.BudgetVerdict(
        allowed=False,
        decision="blocked",
        estimated_monthly=412.5,
        limit_monthly=300.0,
        exceeded_by=112.5,
        reasons=["Estimated $412.50/mo exceeds project budget $300.00/mo by $112.50"],
    )
    with _stub_gate(blocked):
        with pytest.raises(HTTPException) as excinfo:
            _run(ns["_enforce_budget_gate"]("sess-1", USER))

    assert excinfo.value.status_code == 409
    detail = excinfo.value.detail
    assert isinstance(detail, dict), "the refusal must be structured, never a bare string"
    assert detail["gate"] == "budget"
    assert detail["card"]["severity"] == "blocked"
    assert detail["verdict"]["decision"] == "blocked"
    assert "$112.50" in detail["card"]["message"]


def _stub_gate(verdict=None, *, raises: Optional[BaseException] = None, capture=None):
    """Patch the policy seam with an async double (the shape the router awaits).

    ``capture`` receives every keyword the apply path forwarded, which is how the
    wiring tests prove ``override`` / ``override_by`` / ``option_id`` survive the
    trip from HTTP request to policy call.
    """

    async def _spy(db, project_id, estimated_monthly, **kwargs):
        if capture is not None:
            capture.clear()
            capture.update(kwargs)
            capture["project_id"] = project_id
            capture["estimate"] = estimated_monthly
        if raises is not None:
            raise raises
        return verdict

    return patch.object(bg, "check_project_budget", _spy)


def test_sloppy_verdict_objects_still_produce_a_renderable_409():
    """The refusal shape is contractual: no AttributeError may leak out."""
    from types import SimpleNamespace as NS

    ns = _load_helper_namespace(_canonical_ns(adapter=FakeAdapter()))
    sloppy = NS(decision="blocked", allowed=False, exceeded_by=1.0, reasons=["over budget"])
    with _stub_gate(sloppy):
        with pytest.raises(HTTPException) as excinfo:
            _run(ns["_enforce_budget_gate"]("sess-1", USER))
    detail = excinfo.value.detail
    assert detail["gate"] == "budget"
    assert detail["card"]["severity"] == "blocked"
    assert detail["verdict"]["decision"] == "blocked"


def test_allowed_verdict_proceeds_quietly():
    ns = _load_helper_namespace(_canonical_ns(adapter=FakeAdapter()))
    allowed = bg.BudgetVerdict(allowed=True, decision="allowed", reasons=["no budget limit set"])
    with _stub_gate(allowed):
        assert _run(ns["_enforce_budget_gate"]("sess-1", USER)) is None


def test_gate_faults_fail_open():
    ns = _load_helper_namespace(_canonical_ns(adapter=FakeAdapter()))

    with _stub_gate(raises=RuntimeError("policy engine exploded")):
        assert _run(ns["_enforce_budget_gate"]("sess-1", USER)) is None


def test_override_flag_and_principal_reach_the_rule():
    adapter = FakeAdapter(limit=300.0)
    ns = _load_helper_namespace(_canonical_ns(adapter=adapter))
    captured: Dict[str, Any] = {}

    async def _spy(db, project_id, estimate, **kwargs):
        captured.update(kwargs)
        captured["project_id"] = project_id
        return bg.BudgetVerdict(allowed=True, decision="override", reasons=["waived"])

    with patch.object(bg, "check_project_budget", _spy):
        result = _run(
            ns["_enforce_budget_gate"](
                "sess-1",
                USER,
                payload=SimpleNamespace(option_id="opt-7", budget_override=True),
                query_params={},
            )
        )
    assert result is None
    assert captured["override"] is True
    assert captured["override_by"] == "uid-alice"
    assert captured["option_id"] == "opt-7"
    assert captured["project_id"] == "proj-1"


def test_override_from_query_string_is_honoured_for_privileged_users():
    ns = _load_helper_namespace(_canonical_ns(adapter=FakeAdapter()))
    captured: Dict[str, Any] = {}

    async def _spy(db, project_id, estimate, **kwargs):
        captured.update(kwargs)
        return bg.BudgetVerdict(allowed=True, decision="allowed", reasons=["ok"])

    with patch.object(bg, "check_project_budget", _spy):
        _run(
            ns["_enforce_budget_gate"](
                "sess-1",
                USER,
                payload=None,
                query_params={"budget_override": "TRUE", "option_id": "opt-9"},
            )
        )
    assert captured["override"] is True
    assert captured["override_by"] == "uid-alice"
    assert captured["option_id"] == "opt-9"


def test_unprivileged_principals_cannot_waive_the_ceiling():
    ns = _load_helper_namespace(_canonical_ns(adapter=FakeAdapter(), edit_permitted=False))
    captured: Dict[str, Any] = {}

    async def _spy(db, project_id, estimate, **kwargs):
        captured.update(kwargs)
        return bg.BudgetVerdict(allowed=False, decision="blocked", reasons=["over"])

    with patch.object(bg, "check_project_budget", _spy):
        with pytest.raises(HTTPException):
            _run(
                ns["_enforce_budget_gate"](
                    "sess-1",
                    OUTSIDER,
                    payload=SimpleNamespace(option_id=None, budget_override=True),
                    query_params={},
                )
            )
    assert captured["override"] is True
    assert captured["override_by"] is None, "an unauthorised waiver must not be attributed"


def test_editor_with_edit_rights_may_override_via_rbac_helper():
    ns = _load_helper_namespace(_canonical_ns(adapter=FakeAdapter(), edit_permitted=True))
    captured: Dict[str, Any] = {}

    async def _spy(db, project_id, estimate, **kwargs):
        captured.update(kwargs)
        return bg.BudgetVerdict(allowed=True, decision="override", reasons=["waived"])

    with patch.object(bg, "check_project_budget", _spy):
        _run(
            ns["_enforce_budget_gate"](
                "sess-1",
                {"uid": "uid-editor", "role": "editor"},
                payload=SimpleNamespace(option_id=None, budget_override=True),
                query_params={},
            )
        )
    assert captured["override_by"] == "uid-editor"


def test_estimate_flows_from_the_named_architect_option():
    adapter = FakeAdapter(option_prices={"opt-7": 412.5}, limit=300.0)
    ns = _load_helper_namespace(_canonical_ns(adapter=adapter))
    captured: Dict[str, Any] = {}

    async def _spy(db, project_id, estimate, **kwargs):
        captured["estimate"] = estimate
        return bg.BudgetVerdict(allowed=False, decision="blocked", reasons=["over"])

    with patch.object(bg, "check_project_budget", _spy):
        with pytest.raises(HTTPException):
            _run(
                ns["_enforce_budget_gate"](
                    "sess-1", USER, payload=SimpleNamespace(option_id="opt-7"), query_params={}
                )
            )
    assert captured["estimate"] == pytest.approx(412.5)


def test_unpriced_session_falls_back_to_the_project_estimate():
    adapter = FakeAdapter(limit=300.0, cost_estimate=90.0)
    ns = _load_helper_namespace(_canonical_ns(adapter=adapter))
    captured: Dict[str, Any] = {}

    async def _spy(db, project_id, estimate, **kwargs):
        captured["estimate"] = estimate
        return bg.BudgetVerdict(allowed=True, decision="allowed", reasons=["within"])

    with patch.object(bg, "check_project_budget", _spy):
        _run(ns["_enforce_budget_gate"]("sess-1", USER, payload=None, query_params={}))
    assert captured["estimate"] == pytest.approx(90.0)


def test_end_to_end_helper_against_the_real_gate():
    """No mocking of the policy: the real evaluator drives the real helper."""
    adapter = FakeAdapter(limit=300.0, cost_estimate=412.5)
    ns = _load_helper_namespace(_canonical_ns(adapter=adapter))
    with pytest.raises(HTTPException) as excinfo:
        _run(ns["_enforce_budget_gate"]("sess-1", USER, payload=None, query_params={}))
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["gate"] == "budget"

    # ... and the same call with an authorised override sails through.
    adapter2 = FakeAdapter(limit=300.0, cost_estimate=412.5)
    ns2 = _load_helper_namespace(_canonical_ns(adapter=adapter2))
    assert (
        _run(
            ns2["_enforce_budget_gate"](
                "sess-1", USER, payload=SimpleNamespace(budget_override=True), query_params={}
            )
        )
        is None
    )
    recorded = [p for p in adapter2.params if "decision" in p]
    assert recorded and recorded[-1]["decision"] == "override"
    assert recorded[-1]["decided_by"] == "uid-alice"


def test_helper_document_its_own_contract():
    """The docstring IS the specification: keep it truthful."""
    fn = next(
        node
        for node in _tofu_tree().body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_enforce_budget_gate"
    )
    doc = ast.get_docstring(fn) or ""
    body = ast.get_source_segment(TOFU_PATH.read_text(encoding="utf-8"), fn) or ""
    assert "check_project_budget" in body
    assert "verdict_to_card" in body
    assert "409" in doc
    assert "blocked" in doc.lower()
    # The doctrine lives in the banner comment above the helpers.
    assert "FAIL OPEN on machinery" in TOFU_PATH.read_text(encoding="utf-8")


def test_no_network_or_subprocess_smoke():
    """Sanity: importing the policy package pulls in nothing exotic."""
    source = (BACKEND_ROOT / "services" / "policy" / "budget_gate.py").read_text(encoding="utf-8")
    assert "requests" not in source
    assert "socket" not in source
    assert "subprocess" not in source
    assert re.search(r"^import (math|uuid|logging)$", source, re.MULTILINE)

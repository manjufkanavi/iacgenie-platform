# SPDX-License-Identifier: MPL-2.0
"""F2.8 notifications router - scoping, idempotency, admin gating, test send.

Doubling strategy cloned from ``tests/unit/test_drift_api.py``: a MINIMAL FastAPI
app carrying only :mod:`routers.notifications`, with ``verify_access_token`` and
``get_notification_adapter`` overridden so no JWT machinery and no socket enter a
unit test. The fake speaks POSITIONAL tuples and RAISES on unexpected SQL, so a
sprouted query fails here instead of passing vacuously.

The claims under test, in the order they bite:

  * SCOPING - every read narrows to the caller's ``user_id``; another user's id is
    a 404, which leaks neither existence nor contents;
  * IDEMPOTENCY - opening an already-open notification touches zero rows and is
    reported honestly rather than invented as success;
  * GATING - reading policy is open, CHANGING it is owner/admin only (silently
    rerouting a team's alerts is privilege escalation with extra steps);
  * VALIDATION - an unknown severity or a ``file://`` webhook is refused with a
    structured 422 instead of being stored and discovered later;
  * CHAT SECRECY (P5.5) - a stored Slack/Teams endpoint is returned MASKED, and a
    write that OMITS it keeps the stored one while an empty string clears it, so a
    form that can only see a mask cannot destroy the credential behind it;
  * AVAILABILITY - no adapter is a 503, never an empty list that reads as "no news".

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_notifications_router.py -q
"""

import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.notifications as notifications  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.drift.notifier import (  # noqa: E402
    CHAT_URL_MASK,
    _SETTING_COLUMNS,
)

OWNER = {"uid": "usr-owner", "email": "owner@example.com", "role": "owner"}
ADMIN = {"uid": "usr-admin", "email": "admin@example.com", "role": "admin"}
VIEWER = {"uid": "usr-viewer", "email": "viewer@example.com", "role": "viewer"}

BASE_TIME = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

WORKSPACE = "ws-alpha-0001"


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


class FakeResult:
    """Driver-shaped result: rows via ``fetchall()``, writes via ``rowcount``."""

    def __init__(self, rows: Optional[List[Any]] = None, rowcount: Optional[int] = None) -> None:
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchall(self) -> List[Any]:
        return self._rows


class FakeNotificationAdapter:
    """Enough SQL for the inbox and the settings table - and nothing else."""

    def __init__(self) -> None:
        self.notifications: Dict[str, Dict[str, Any]] = {}
        self.settings: Dict[tuple, Dict[str, Any]] = {}
        self.calls: List[Dict[str, Any]] = []
        # T1 mission B-6 doubles: standing is MEMBERSHIP, not a role claim. The
        # defaults keep the pre-existing admin fixtures green by seeding real
        # membership on proj-alpha (the project the ledger maps WORKSPACE onto).
        # project_id -> creator uid (ownership probe via get_project).
        self.project_owners: Dict[str, str] = {}
        # Team roster rows as list_team_members would hand them back.
        self.roster: List[Dict[str, Any]] = [
            {"user_id": "usr-owner", "project_id": "proj-alpha", "role": "owner"},
            {"user_id": "usr-admin", "project_id": "proj-alpha", "role": "admin"},
        ]
        # drift ledger: workspace -> newest attributed project (B-6 resolution).
        self.ledger_projects: Dict[str, str] = {WORKSPACE: "proj-alpha"}
        # projects.org_id (migration 041): the tenant anchor stamped on INSERT.
        self.project_orgs: Dict[str, str] = {"proj-alpha": "org-alpha"}

    # -- B-6 membership doubles (routers.monitoring-shaped probes) -----------
    async def get_project(self, uid: Any, project_id: Any) -> Optional[Dict[str, Any]]:
        """Ownership probe: truthy only for the project's CREATOR."""
        if self.project_owners.get(str(project_id)) == str(uid):
            return {"id": str(project_id), "user_id": str(uid)}
        return None

    async def list_team_members(self, uid: Any, project_id: Any) -> List[Dict[str, Any]]:
        return [m for m in self.roster if str(m.get("project_id")) == str(project_id)]

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> FakeResult:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT COUNT(*) FROM notifications"):
            rows = self._mine(params.get("user_id"))
            if "read_at IS NULL" in statement:
                rows = [row for row in rows if row.get("read_at") is None]
            return FakeResult([(len(rows),)])

        if statement.startswith("UPDATE notifications"):
            return self._mark_read(statement, params)

        if statement.startswith("SELECT id, user_id, kind") and "FROM notifications" in statement:
            rows = self._mine(params.get("user_id"))
            if "read_at IS NULL" in statement:
                rows = [row for row in rows if row.get("read_at") is None]
            rows.sort(key=lambda row: (row.get("created_at") or BASE_TIME,), reverse=True)
            offset = int(params.get("offset") or 0)
            limit = int(params.get("limit") or 20)
            columns = _select_columns(statement)
            return FakeResult(
                [tuple(row.get(column) for column in columns) for row in rows[offset : offset + limit]]
            )

        if statement.startswith("SELECT org_id FROM projects WHERE id"):
            org = self.project_orgs.get(str(params.get("project_id")))
            return FakeResult([] if org is None else [(org,)])

        if statement.startswith(
            "SELECT project_id FROM drift_scans WHERE workspace_id"
        ) or statement.startswith("SELECT project_id FROM drift_events WHERE workspace_id"):
            project = self.ledger_projects.get(str(params.get("workspace_id")))
            return FakeResult([] if project is None else [(project,)])

        if "FROM drift_alert_settings" in statement:
            key = (str(params.get("workspace_id")), str(params.get("project_id") or ""))
            row = self.settings.get(key)
            columns = _select_columns(statement)
            return FakeResult([] if row is None else [tuple(row.get(c) for c in columns)])

        if statement.startswith("INSERT INTO drift_alert_settings"):
            key = (str(params.get("workspace_id")), str(params.get("project_id") or ""))
            assert key not in self.settings, "the router owns upsert uniqueness"
            self.settings[key] = dict(params)
            return FakeResult([], 1)

        if statement.startswith("UPDATE drift_alert_settings"):
            ident = str(params.get("id"))
            for key, row in self.settings.items():
                if str(row.get("id")) == ident:
                    row.update({k: v for k, v in params.items() if k != "id"})
                    return FakeResult([], 1)
            return FakeResult([], 0)

        raise AssertionError(f"unexpected SQL: {statement}")

    # -- helpers ------------------------------------------------------------
    def _mine(self, user_id: Any) -> List[Dict[str, Any]]:
        return [
            row
            for row in self.notifications.values()
            if str(row.get("user_id")) == str(user_id)
        ]

    def _mark_read(self, statement: str, params: Dict[str, Any]) -> FakeResult:
        now = params.get("now")
        if "WHERE user_id = %(user_id)s" in statement and "notification_id" not in params:
            touched = 0
            for row in self._mine(params.get("user_id")):
                if row.get("read_at") is None:
                    row["read_at"] = now
                    row["updated_at"] = now
                    touched += 1
            return FakeResult([], touched)
        row = self.notifications.get(str(params.get("notification_id")))
        if row is None or str(row.get("user_id")) != str(params.get("user_id")):
            return FakeResult([], 0)
        if row.get("read_at") is not None:
            return FakeResult([], 0)
        row["read_at"] = now
        row["updated_at"] = now
        return FakeResult([], 1)

    def statements(self) -> List[str]:
        return [call["sql"] for call in self.calls]

    def last_params(self) -> Dict[str, Any]:
        return self.calls[-1]["params"]

    # -- seeding ------------------------------------------------------------
    def seed_notification(
        self,
        *,
        notification_id: str = "notif-1",
        user_id: str = "usr-owner",
        kind: str = "drift_alert",
        severity: str = "high",
        title: str = "Drift detected in ws-alpha",
        body: str = "1 event(s) at maximum severity 'high'",
        workspace_id: str = WORKSPACE,
        project_id: str = "proj-alpha",
        drift_event_id: Optional[str] = "evt-1",
        proposal_id: Optional[str] = None,
        read_at: Optional[datetime] = None,
        created_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        row = {
            "id": notification_id,
            "user_id": user_id,
            "kind": kind,
            "severity": severity,
            "title": title,
            "body": body,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "drift_event_id": drift_event_id,
            "proposal_id": proposal_id,
            "read_at": read_at,
            "created_at": created_at or BASE_TIME,
            "updated_at": created_at or BASE_TIME,
        }
        self.notifications[notification_id] = row
        return row

    def seed_settings(
        self,
        *,
        workspace_id: str = WORKSPACE,
        project_id: str = "",
        **overrides: Any,
    ) -> Dict[str, Any]:
        row: Dict[str, Any] = {
            "id": f"set-{workspace_id}-{project_id}",
            "workspace_id": workspace_id,
            "project_id": project_id,
            "notify_bell": True,
            "email_enabled": False,
            "email_recipients": None,
            "webhook_enabled": False,
            "webhook_url": None,
            "webhook_secret": None,
            "min_severity": "high",
            "cooldown_minutes": 60,
            "created_at": BASE_TIME,
            "updated_at": BASE_TIME,
        }
        row.update(overrides)
        self.settings[(workspace_id, project_id)] = row
        return row


def _page_params(adapter: FakeNotificationAdapter) -> Dict[str, Any]:
    """Bound params of the PAGE query (the COUNT queries carry no limit)."""
    paged = [call for call in adapter.calls if "LIMIT %(limit)s" in call["sql"]]
    assert paged, "the inbox never asked for a page"
    return paged[-1]["params"]


def _select_columns(statement: str) -> List[str]:
    body = statement[len("SELECT ") : statement.index(" FROM ")]
    return [chunk.strip() for chunk in body.split(",")]


# ---------------------------------------------------------------------------
# App + fixtures
# ---------------------------------------------------------------------------


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = None) -> FastAPI:
    app = FastAPI()
    app.include_router(notifications.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OWNER)
    app.dependency_overrides[notifications.get_notification_adapter] = lambda: adapter
    return app


@pytest.fixture()
def adapter() -> FakeNotificationAdapter:
    return FakeNotificationAdapter()


@pytest.fixture()
def client(adapter: FakeNotificationAdapter) -> TestClient:
    return TestClient(_build_app(adapter))


@pytest.fixture()
def dispatched(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Record dispatcher invocations instead of fanning out for real."""
    recorded: List[Dict[str, Any]] = []

    async def fake_dispatch(db: Any, **kwargs: Any) -> Dict[str, Any]:
        recorded.append(kwargs)
        return {
            "dispatched": True,
            "reason": None,
            "channels": {
                "bell": {"channel": "bell", "status": "sent", "target": "1", "detail": "1 recipient(s)"},
                "email": {"channel": "email", "status": "skipped", "target": "", "detail": "email_disabled"},
                "webhook": {"channel": "webhook", "status": "skipped", "target": "", "detail": "webhook_disabled"},
            },
        }

    monkeypatch.setattr(notifications, "dispatch_drift_alerts", fake_dispatch)
    return recorded


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_missing_adapter_is_a_structured_503(adapter: FakeNotificationAdapter):
    """No store is UNKNOWN, not 'no news'."""
    client = TestClient(_build_app(None))

    response = client.get("/api/notifications")

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "DATABASE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# The inbox
# ---------------------------------------------------------------------------


def test_list_is_scoped_to_the_caller_and_counts_unread(adapter: FakeNotificationAdapter):
    adapter.seed_notification(notification_id="mine-unread", user_id="usr-owner")
    adapter.seed_notification(notification_id="mine-read", user_id="usr-owner", read_at=BASE_TIME)
    adapter.seed_notification(notification_id="theirs", user_id="usr-other")

    client = TestClient(_build_app(adapter, OWNER))
    body = client.get("/api/notifications").json()

    assert [item["id"] for item in body["items"]] == ["mine-unread", "mine-read"]
    assert body["total"] == 2, "TOTAL counts everything of mine"
    assert body["unread"] == 1, "the badge counts unread REGARDLESS of the filter"
    assert all("user_id" not in item for item in body["items"]), "ownership is not leaked"


def test_unread_only_narrows_the_page_but_not_the_badge(adapter: FakeNotificationAdapter):
    adapter.seed_notification(notification_id="mine-unread")
    adapter.seed_notification(notification_id="mine-read", read_at=BASE_TIME)

    client = TestClient(_build_app(adapter, OWNER))
    body = client.get("/api/notifications", params={"unread_only": "true"}).json()

    assert [item["id"] for item in body["items"]] == ["mine-unread"]
    assert body["unread"] == 1


def test_page_size_is_clamped_never_rejected(adapter: FakeNotificationAdapter):
    """A bell asking for 5000 rows wants 'fewer please', not a 422."""
    adapter.seed_notification()
    client = TestClient(_build_app(adapter, OWNER))

    assert client.get("/api/notifications", params={"limit": 5000}).status_code == 200
    assert _page_params(adapter)["limit"] == notifications.MAX_LIMIT
    assert client.get("/api/notifications", params={"limit": 0}).status_code == 200
    assert _page_params(adapter)["limit"] == notifications.MIN_LIMIT


def test_timestamps_serialize_and_nulls_survive(adapter: FakeNotificationAdapter):
    adapter.seed_notification(read_at=None)
    client = TestClient(_build_app(adapter, OWNER))

    item = client.get("/api/notifications").json()["items"][0]

    assert item["read_at"] is None
    assert item["created_at"].startswith("2026-03-01T12:00:00")
    assert item["kind"] == "drift_alert"
    assert item["drift_event_id"] == "evt-1"


def test_list_items_carry_the_proposal_id(adapter: FakeNotificationAdapter):
    """T4: a proposal_created receipt names the proposal it announces."""
    adapter.seed_notification(
        notification_id="notif-prop",
        kind="proposal_created",
        severity="info",
        title="Remediation proposal commissioned — drafting queued",
        body="Proposal prop-9 commissioned for project proj-alpha.",
        drift_event_id=None,
        proposal_id="prop-9",
    )
    client = TestClient(_build_app(adapter, OWNER))

    item = client.get("/api/notifications").json()["items"][0]

    assert item["proposal_id"] == "prop-9"
    assert item["kind"] == "proposal_created"
    assert item["severity"] == "info"


def test_legacy_notifications_report_a_null_proposal_id(adapter: FakeNotificationAdapter):
    """Pre-056 rows have no proposal; NULL survives - never an empty-string lie."""
    adapter.seed_notification()
    client = TestClient(_build_app(adapter, OWNER))

    item = client.get("/api/notifications").json()["items"][0]

    assert item["proposal_id"] is None


# ---------------------------------------------------------------------------
# Mark read
# ---------------------------------------------------------------------------


def test_mark_read_is_idempotent_and_404s_the_second_time(
    adapter: FakeNotificationAdapter,
):
    adapter.seed_notification()
    client = TestClient(_build_app(adapter, OWNER))

    first = client.post("/api/notifications/notif-1/read")
    second = client.post("/api/notifications/notif-1/read")

    assert first.status_code == 200
    assert first.json() == {"id": "notif-1", "read": True}
    assert adapter.notifications["notif-1"]["read_at"] is not None
    assert second.status_code == 404
    assert second.json()["detail"]["error"] == "NOTIFICATION_NOT_FOUND"


def test_somebody_elses_notification_looks_absent(adapter: FakeNotificationAdapter):
    """Guessing an id reveals neither existence nor contents."""
    adapter.seed_notification(notification_id="theirs", user_id="usr-other")
    client = TestClient(_build_app(adapter, VIEWER))

    response = client.post("/api/notifications/theirs/read")

    assert response.status_code == 404
    assert adapter.notifications["theirs"]["read_at"] is None


def test_blank_id_is_a_404_not_a_lookup(adapter: FakeNotificationAdapter):
    client = TestClient(_build_app(adapter, OWNER))

    assert client.post("/api/notifications/%20/read").status_code == 404


def test_mark_all_read_reports_how_many_moved(adapter: FakeNotificationAdapter):
    adapter.seed_notification(notification_id="a")
    adapter.seed_notification(notification_id="b", read_at=BASE_TIME)
    adapter.seed_notification(notification_id="c", user_id="usr-other")
    client = TestClient(_build_app(adapter, OWNER))

    body = client.post("/api/notifications/read-all").json()

    assert body == {"updated": 1}
    assert adapter.notifications["a"]["read_at"] is not None
    assert adapter.notifications["c"]["read_at"] is None, "never another user's mail"


def test_read_all_route_is_not_swallowed_by_the_parameterised_route(
    adapter: FakeNotificationAdapter,
):
    """/read-all must win over /{notification_id}/read (declaration order)."""
    adapter.seed_notification()
    client = TestClient(_build_app(adapter, OWNER))

    response = client.post("/api/notifications/read-all")

    assert response.status_code == 200
    assert "updated" in response.json()


# ---------------------------------------------------------------------------
# Alert settings
# ---------------------------------------------------------------------------


def test_get_settings_requires_a_workspace(adapter: FakeNotificationAdapter):
    client = TestClient(_build_app(adapter, VIEWER))

    response = client.get("/api/notifications/alert-settings")

    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "WORKSPACE_REQUIRED"


def test_get_settings_falls_back_to_the_workspace_row(adapter: FakeNotificationAdapter):
    adapter.seed_settings(min_severity="low", webhook_secret="s3cret")
    client = TestClient(_build_app(adapter, VIEWER))

    body = client.get(
        "/api/notifications/alert-settings",
        params={"workspace_id": WORKSPACE, "project_id": "proj-alpha"},
    ).json()

    assert body["configured"] is True
    settings = body["settings"]
    assert settings["min_severity"] == "low"
    assert settings["webhook_signed"] is True
    assert "webhook_secret" not in settings, "the signing secret is NEVER echoed"


def test_get_settings_reports_defaults_for_an_unconfigured_scope(
    adapter: FakeNotificationAdapter,
):
    client = TestClient(_build_app(adapter, VIEWER))

    body = client.get(
        "/api/notifications/alert-settings", params={"workspace_id": WORKSPACE}
    ).json()

    assert body["configured"] is False
    assert body["settings"]["notify_bell"] is True
    assert body["settings"]["email_enabled"] is False
    assert body["settings"]["min_severity"] == "high"


def test_put_settings_saves_and_echoes(admin_client: TestClient, adapter: FakeNotificationAdapter):
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={
            "workspace_id": WORKSPACE,
            "notify_bell": True,
            "email_enabled": True,
            "email_recipients": ["ops@example.com", "sec@example.com"],
            "webhook_enabled": False,
            "min_severity": "medium",
            "cooldown_minutes": 30,
        },
    )

    assert response.status_code == 200
    settings = response.json()["settings"]
    assert settings["email_recipients"] == ["ops@example.com", "sec@example.com"]
    assert settings["min_severity"] == "medium"
    assert settings["cooldown_minutes"] == 30
    stored = adapter.settings[(WORKSPACE, "")]
    assert stored["email_recipients"] == "ops@example.com,sec@example.com"


def test_put_settings_upserts_rather_than_duplicates(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    payload = {"workspace_id": WORKSPACE, "min_severity": "high"}
    admin_client.put("/api/notifications/alert-settings", json=payload)
    response = admin_client.put(
        "/api/notifications/alert-settings", json={**payload, "min_severity": "critical"}
    )

    assert response.status_code == 200
    assert len(adapter.settings) == 1, "one row per (workspace, project) scope"
    assert adapter.settings[(WORKSPACE, "")]["min_severity"] == "critical"
    assert any(stmt.startswith("UPDATE drift_alert_settings") for stmt in adapter.statements())


def test_put_settings_rejects_an_unknown_severity(admin_client: TestClient):
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "min_severity": "urgent"},
    )

    assert response.status_code == 422


def test_put_settings_rejects_a_non_http_webhook_scheme(admin_client: TestClient):
    """A ``file://`` 'webhook' is not a webhook; refuse it at the door."""
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={
            "workspace_id": WORKSPACE,
            "webhook_enabled": True,
            "webhook_url": "file:///etc/passwd",
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "INVALID_WEBHOOK_URL"


def test_put_settings_accepts_https(admin_client: TestClient):
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={
            "workspace_id": WORKSPACE,
            "webhook_enabled": True,
            "webhook_url": "https://alerts.example.com/hook",
            "webhook_secret": "s3cret",
        },
    )

    assert response.status_code == 200
    assert response.json()["settings"]["webhook_signed"] is True


def test_put_settings_rejects_an_out_of_range_cooldown(admin_client: TestClient):
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "cooldown_minutes": 10**9},
    )

    assert response.status_code == 422


@pytest.mark.parametrize("role", ["viewer", "member", ""])
def test_non_admins_cannot_change_or_read_back_policy(role: str, adapter: FakeNotificationAdapter):
    """Silently rerouting a team's alerts is privilege escalation with extras."""
    adapter.seed_settings()
    outsider = {"uid": "usr-nope", "email": "x@example.com", "role": role}
    client = TestClient(_build_app(adapter, outsider))

    refused = client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "notify_bell": False},
    )
    tested = client.post("/api/notifications/alert-settings/test")

    assert refused.status_code == 403
    assert refused.json()["detail"]["error"] == "ADMIN_REQUIRED"
    assert tested.status_code == 403
    assert adapter.settings[(WORKSPACE, "")]["notify_bell"] is True, "nothing was mutated"


def test_any_authenticated_user_may_READ_policy(adapter: FakeNotificationAdapter):
    """A UI needs to know whether the bell is even enabled before rendering it."""
    adapter.seed_settings()
    client = TestClient(_build_app(adapter, VIEWER))

    assert client.get(
        "/api/notifications/alert-settings", params={"workspace_id": WORKSPACE}
    ).status_code == 200


# ---------------------------------------------------------------------------
# B-6: the write gate is MEMBERSHIP, not a role claim
# ---------------------------------------------------------------------------


def test_a_role_claiming_admin_with_no_membership_is_refused(
    adapter: FakeNotificationAdapter, dispatched: List[Dict[str, Any]]
):
    """T1 mission B-6: a token that CLAIMS admin proves nothing about standing.

    The caller is on no roster and owns nothing: both writes must answer the
    structured 403 without touching the settings table.
    """
    adapter.roster = []
    adapter.project_owners = {}
    outsider = {"uid": "usr-claimer", "email": "claimer@example.com", "role": "admin"}
    client = TestClient(_build_app(adapter, outsider))

    refused = client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "notify_bell": False},
    )
    tested = client.post(
        "/api/notifications/alert-settings/test",
        json={"workspace_id": WORKSPACE},
    )

    assert refused.status_code == 403
    assert refused.json()["detail"]["error"] == "ALERT_SETTINGS_MANAGER_REQUIRED"
    assert tested.status_code == 403
    assert tested.json()["detail"]["error"] == "ALERT_SETTINGS_MANAGER_REQUIRED"
    assert adapter.settings == {}, "a caller without standing learned nothing or changed nothing"
    assert dispatched == [], "no channels may fire for an unproved caller"


def test_workspace_scope_write_probes_the_ledger_resolved_project(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    """The frontend panel sends only workspace_id; the ledger names the project
    whose roster then decides standing (B-6)."""
    probe_projects: List[Any] = []
    original = adapter.list_team_members

    async def spy(uid, project_id):
        probe_projects.append(project_id)
        return await original(uid, project_id)

    adapter.list_team_members = spy

    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "min_severity": "medium"},
    )

    assert response.status_code == 200
    assert "proj-alpha" in probe_projects, "the ledger-resolved project was probed"


def test_unresolvable_workspace_fails_closed_on_writes(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    """Risk #3 (supervisor-decided): no ledger history => 403, never a fallback."""
    adapter.ledger_projects.pop(WORKSPACE, None)

    refused = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "notify_bell": True},
    )
    tested = admin_client.post(
        "/api/notifications/alert-settings/test",
        json={"workspace_id": WORKSPACE},
    )

    assert refused.status_code == 403
    assert refused.json()["detail"]["error"] == "WORKSPACE_PROJECT_UNRESOLVED"
    assert tested.status_code == 403
    assert tested.json()["detail"]["error"] == "WORKSPACE_PROJECT_UNRESOLVED"


def test_project_creator_may_write_without_a_roster_entry(
    adapter: FakeNotificationAdapter,
):
    """Ownership first: the project creator passes even with an empty roster."""
    adapter.roster = []
    adapter.project_owners = {"proj-alpha": "usr-owner"}
    client = TestClient(_build_app(adapter, OWNER))

    response = client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "project_id": "proj-alpha", "min_severity": "low"},
    )

    assert response.status_code == 200


def test_settings_insert_carries_the_resolved_org_stamp(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    """Risks #7 (supervisor-decided): drift_alert_settings INSERTs are stamped
    with the resolved project's org."""
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "project_id": "proj-alpha", "min_severity": "high"},
    )

    assert response.status_code == 200
    insert = [
        call for call in adapter.calls if call["sql"].startswith("INSERT INTO drift_alert_settings")
    ]
    assert insert, "a fresh scope must INSERT"
    assert insert[0]["params"]["org_id"] == "org-alpha"


# ---------------------------------------------------------------------------
# Test send
# ---------------------------------------------------------------------------


def test_test_send_forces_a_synthetic_critical_alert(
    admin_client: TestClient,
    adapter: FakeNotificationAdapter,
    dispatched: List[Dict[str, Any]],
):
    adapter.seed_settings(workspace_id=WORKSPACE, project_id="proj-alpha")

    response = admin_client.post(
        "/api/notifications/alert-settings/test",
        json={"workspace_id": WORKSPACE, "project_id": "proj-alpha"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["dispatched"] is True
    assert set(body["results"]) == {"bell", "email", "webhook"}
    assert body["results"]["bell"]["status"] == "sent"

    call = dispatched[0]
    assert call["force"] is True, "the cooldown must not mute the proof"
    assert call["workspace_id"] == WORKSPACE
    assert call["project_id"] == "proj-alpha"
    event = call["events"][0]
    assert event["severity"] == "critical"
    assert event["resource_address"] == "<test>"


def test_test_send_works_without_a_saved_policy(
    admin_client: TestClient, dispatched: List[Dict[str, Any]]
):
    """An operator may probe a policy they have not committed yet."""
    response = admin_client.post(
        "/api/notifications/alert-settings/test",
        json={"workspace_id": WORKSPACE, "email_enabled": True, "email_recipients": ["ops@example.com"]},
    )

    assert response.status_code == 200
    assert dispatched[0]["workspace_id"] == WORKSPACE


def test_test_send_requires_a_workspace_scope(
    admin_client: TestClient, dispatched: List[Dict[str, Any]]
):
    """A channel policy belongs to a sandbox; without one there is nothing to prove.

    A MISSING field is FastAPI's business (schema 422); a BLANK one is this
    router's, and arrives as the structured envelope every client already parses.
    """
    missing = admin_client.post("/api/notifications/alert-settings/test", json={})
    blank = admin_client.post(
        "/api/notifications/alert-settings/test", json={"workspace_id": "   "}
    )

    assert missing.status_code == 422
    assert blank.status_code == 422
    assert blank.json()["detail"]["error"] == "WORKSPACE_REQUIRED"
    assert dispatched == []


def test_test_send_refuses_a_bad_url_before_dispatching(
    admin_client: TestClient, dispatched: List[Dict[str, Any]]
):
    response = admin_client.post(
        "/api/notifications/alert-settings/test",
        json={"workspace_id": WORKSPACE, "webhook_enabled": True, "webhook_url": "ftp://x/y"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "INVALID_WEBHOOK_URL"
    assert dispatched == [], "nothing left the building"


def test_user_input_travels_as_a_binding_never_as_sql(admin_client: TestClient):
    """Values ride in ``params``; only column names are ever assembled into SQL."""
    adapter = admin_client.app.dependency_overrides[notifications.get_notification_adapter]()
    hostile = "'; DROP TABLE notifications; --"
    # B-6: the write must be able to PROVE standing first; map the hostile
    # workspace onto the seeded project so the gate resolves and the binding
    # behaviour under test remains the point of the assertion.
    adapter.ledger_projects[hostile] = "proj-alpha"
    admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": hostile, "min_severity": "high"},
    )

    assert all(hostile not in call["sql"] for call in adapter.calls), "interpolated!"
    insert = [call for call in adapter.calls if call["sql"].startswith("INSERT INTO drift_alert_settings")]
    assert insert and insert[0]["params"]["workspace_id"] == hostile


@pytest.fixture()
def admin_client(adapter: FakeNotificationAdapter) -> TestClient:
    return TestClient(_build_app(adapter, ADMIN))


def test_setting_columns_match_the_migration_contract():
    """The router and the notifier must read the SAME settings columns."""
    router_columns = tuple(
        chunk.strip()
        for chunk in notifications._SELECT_SETTINGS_SQL[
            len("SELECT ") : notifications._SELECT_SETTINGS_SQL.index(" FROM ")
        ].split(",")
    )
    assert router_columns[:-2] == _SETTING_COLUMNS


def test_notification_columns_carry_proposal_id():
    """The router contract and migration 056 must agree on the new link."""
    assert "proposal_id" in notifications._NOTIFICATION_COLUMNS
    assert "proposal_id" in notifications._SELECT_NOTIFICATION_COLUMNS_SQL
    view = notifications._notification_view({"id": "n1", "proposal_id": "prop-1"})
    assert view["proposal_id"] == "prop-1"


# ---------------------------------------------------------------------------
# Chat channels (P5.5): Slack + Teams endpoints, masked on read
# ---------------------------------------------------------------------------

SLACK_URL = "https://hooks.slack.com/services/T00000/B00000/sEcRaT-slack-token"
TEAMS_URL = "https://acme.webhook.office.com/webhookb2/GUID-one/IncomingWebhook/GUID-two"


def test_get_settings_masks_stored_chat_urls(admin_client: TestClient, adapter: FakeNotificationAdapter):
    """A settings GET is rendered in a browser; a webhook TOKEN must not ride along."""
    adapter.seed_settings(
        slack_enabled=True,
        slack_webhook_url=SLACK_URL,
        teams_enabled=True,
        teams_webhook_url=TEAMS_URL,
    )

    response = admin_client.get(f"/api/notifications/alert-settings?workspace_id={WORKSPACE}")

    assert response.status_code == 200
    settings = response.json()["settings"]
    assert settings["slack_enabled"] is True
    assert settings["slack_webhook_url"] == f"https://hooks.slack.com/{CHAT_URL_MASK}"
    assert settings["slack_webhook_set"] is True
    assert settings["teams_webhook_url"] == f"https://acme.webhook.office.com/{CHAT_URL_MASK}"
    assert settings["teams_webhook_set"] is True
    assert "sEcRaT-slack-token" not in response.text
    assert "GUID-one" not in response.text


def test_get_settings_reports_absent_chat_endpoints_as_null(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    adapter.seed_settings()

    settings = admin_client.get(
        f"/api/notifications/alert-settings?workspace_id={WORKSPACE}"
    ).json()["settings"]

    assert settings["slack_enabled"] is False
    assert settings["slack_webhook_url"] is None
    assert settings["slack_webhook_set"] is False
    assert settings["teams_webhook_url"] is None


def test_put_settings_stores_chat_endpoints_and_echoes_them_masked(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={
            "workspace_id": WORKSPACE,
            "slack_enabled": True,
            "slack_webhook_url": SLACK_URL,
            "teams_enabled": True,
            "teams_webhook_url": TEAMS_URL,
        },
    )

    assert response.status_code == 200
    stored = adapter.settings[(WORKSPACE, "")]
    assert stored["slack_enabled"] is True
    assert stored["slack_webhook_url"] == SLACK_URL, "the CREDENTIAL is stored, not the mask"
    assert stored["teams_webhook_url"] == TEAMS_URL
    echoed = response.json()["settings"]
    assert echoed["slack_webhook_url"] == f"https://hooks.slack.com/{CHAT_URL_MASK}"
    assert "sEcRaT-slack-token" not in response.text


def test_put_settings_omitting_a_chat_url_KEEPS_the_stored_one(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    """The browser was shown a MASK; re-saving must not erase the credential."""
    adapter.seed_settings(slack_enabled=True, slack_webhook_url=SLACK_URL)

    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "slack_enabled": True},
    )

    assert response.status_code == 200
    assert adapter.settings[(WORKSPACE, "")]["slack_webhook_url"] == SLACK_URL


def test_put_settings_an_empty_chat_url_CLEARS_it(
    admin_client: TestClient, adapter: FakeNotificationAdapter
):
    """Clearing stays expressible: '' is a deliberate deletion, omission is not."""
    adapter.seed_settings(slack_enabled=True, slack_webhook_url=SLACK_URL)

    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "slack_enabled": False, "slack_webhook_url": ""},
    )

    assert response.status_code == 200
    stored = adapter.settings[(WORKSPACE, "")]
    assert stored["slack_webhook_url"] is None
    assert stored["slack_enabled"] is False


def test_put_settings_refuses_a_resubmitted_mask(admin_client: TestClient):
    """Posting back what the GET showed would store a string that is not a URL."""
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={
            "workspace_id": WORKSPACE,
            "slack_enabled": True,
            "slack_webhook_url": f"https://hooks.slack.com/{CHAT_URL_MASK}",
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "INVALID_CHAT_WEBHOOK_URL"


def test_put_settings_refuses_a_non_http_chat_url(admin_client: TestClient):
    response = admin_client.put(
        "/api/notifications/alert-settings",
        json={"workspace_id": WORKSPACE, "teams_enabled": True, "teams_webhook_url": "file:///x"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "INVALID_WEBHOOK_URL"


def test_non_admins_cannot_redirect_alerts_into_a_chat_room(
    adapter: FakeNotificationAdapter,
):
    """Rerouting a team's alarms to an attacker-owned room is escalation."""
    adapter.seed_settings()
    outsider = {"uid": "usr-nope", "email": "x@example.com", "role": "viewer"}
    client = TestClient(_build_app(adapter, outsider))

    response = client.put(
        "/api/notifications/alert-settings",
        json={
            "workspace_id": WORKSPACE,
            "slack_enabled": True,
            "slack_webhook_url": "https://hooks.slack.com/services/ATTACKER",
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "ADMIN_REQUIRED"
    assert adapter.settings[(WORKSPACE, "")].get("slack_webhook_url") is None


def test_test_send_names_the_chat_channels_among_its_expectations(
    admin_client: TestClient, dispatched: List[Dict[str, Any]]
):
    response = admin_client.post(
        "/api/notifications/alert-settings/test",
        json={"workspace_id": WORKSPACE},
    )

    assert response.status_code == 200
    assert response.json()["channels_expected"] == ["bell", "email", "webhook", "slack", "teams"]


def test_test_send_refuses_a_masked_chat_url_before_dispatching(
    admin_client: TestClient, dispatched: List[Dict[str, Any]]
):
    response = admin_client.post(
        "/api/notifications/alert-settings/test",
        json={
            "workspace_id": WORKSPACE,
            "teams_enabled": True,
            "teams_webhook_url": f"https://acme.webhook.office.com/{CHAT_URL_MASK}",
        },
    )

    assert response.status_code == 422
    assert dispatched == [], "nothing left the building"


# ---------------------------------------------------------------------------
# Row-shape tolerance (kanban T10 - the T9 defect class on the bell's read path)
# ---------------------------------------------------------------------------

# ``sqlalchemy.engine.Row`` objects (sqlalchemy 2.0.36): not dicts, their
# ``_mapping`` is a ``RowMapping`` that is NOT a dict subclass, ``Row`` itself
# has no callable ``keys()``, and it is neither list nor tuple. The fakes below
# reproduce that shape faithfully (cloned from ``test_drift_api.py``) so the
# router's tolerance ladders are proven against the driver opinion that ships.


class _RowMapping:
    """Stands in for SQLAlchemy's ``RowMapping`` - a mapping that is NOT a dict.

    In 2.0.36 ``RowMapping`` subclasses ``typing.Mapping`` (an abc.Mapping), so
    an ``isinstance(mapping, dict)`` gate misses it even though ``.get(col)``
    reads by name. Only ``.get`` is exposed here: that is exactly the surface
    the widened mapping branch in the router relies on.
    """

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data = dict(data)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)


class _Row:
    """Stands in for a ``sqlalchemy.engine.Row``: non-dict ``_mapping``, no
    callable ``keys()``, neither dict nor list/tuple.

    Faithful to 2.0.36 where the only ``def keys`` in ``sqlalchemy/engine/row.py``
    belongs to ``RowMapping`` - the absence of ``Row.keys()`` is precisely what
    makes these tests RED pre-fix. ``__getitem__`` takes int (positional) or str
    (by key); ``__iter__`` walks the values (Row is a Sequence); NO ``_asdict``
    either, so a fake cannot pass through a different branch and mask the
    defect (plan Risk #8).
    """

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data = dict(data)
        self._mapping = _RowMapping(self._data)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self._data.values())[key]
        return self._data.get(key)

    def __iter__(self):
        return iter(self._data.values())

    def __str__(self) -> str:
        values = ", ".join(repr(value) for value in self._data.values())
        return f"({values},)"


def test_row_as_dict_reads_a_sqlalchemy_row_shape():
    """Every column reads by NAME out of a Row-shaped answer (T10 case 1).

    Pre-fix the mapping gate demanded ``isinstance(mapping, dict)``, missed the
    ``RowMapping``, fell through the absent ``keys()`` and yielded a blank
    record: every field None.
    """
    sample = {column: f"value-for-{column}" for column in notifications._NOTIFICATION_COLUMNS}

    record = notifications._row_as_dict(_Row(sample), notifications._NOTIFICATION_COLUMNS)

    assert record == sample


def test_scalar_count_reads_a_row_shape():
    """A COUNT(*) answered as a Row yields the number, not a silent zero."""
    assert notifications._scalar_count([_Row({"count": 3})]) == 3


def test_scalar_count_legacy_shapes_are_preserved():
    """dict, positional tuple and bare scalar paths keep working unchanged."""
    assert notifications._scalar_count([{"count": 3}]) == 3
    assert notifications._scalar_count([(3,)]) == 3
    assert notifications._scalar_count([3]) == 3


class RowShapeNotificationAdapter(FakeNotificationAdapter):
    """The tuple-talking fake above, now answering in SHAPE OF THE LIVE DRIVER.

    Every tuple result the parent produces is re-wrapped as a ``_Row`` keyed by
    the statement's own column list (COUNT results become ``_Row({"count": n})``
    because the COUNT(*) label varies by driver). Filtering, paging and scoping
    logic stay the PARENT's - byte-identical on the default path - and unexpected
    SQL still fails loudly via the parent's AssertionError.
    """

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._rowify(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._rowify(sql, params or {})

    def _rowify(self, sql: str, params: Dict[str, Any]) -> FakeResult:
        statement = " ".join(sql.split())
        result = FakeNotificationAdapter._handle(self, sql, params)
        converted: List[Any] = []
        for item in result.fetchall():
            if not isinstance(item, tuple):
                # Non-row payloads (DML guards answer []) pass through untouched.
                converted.append(item)
            elif statement.startswith("SELECT COUNT(*)"):
                converted.append(_Row({"count": item[0]}))
            else:
                converted.append(
                    _Row(dict(zip(_select_columns(statement), item)))
                )
        return FakeResult(converted, result.rowcount)


def test_owner_feed_shows_the_real_drift_row_when_driver_answers_rows():
    """The bell feed READS Row-shaped answers: real fields, honest counts (T10).

    This is the exact defect the live Postgres stack hit: items came back with
    blank title/body/null drift_event_id and total=0/unread=0 on a feed that
    carried rows, because ``_row_as_dict`` missed the ``RowMapping`` and
    ``_scalar_count`` could not read a ``Row``.
    """
    adapter = RowShapeNotificationAdapter()
    adapter.seed_notification(notification_id="drift-mine", user_id="usr-owner")
    adapter.seed_notification(notification_id="drift-theirs", user_id="usr-other")

    client = TestClient(_build_app(adapter, OWNER))
    body = client.get("/api/notifications").json()

    assert body["total"] >= 1, "TOTAL must count the Row-shaped answer, not silently zero"
    assert body["unread"] >= 1, "the badge must count unread Rows, not silently zero"
    item = next(entry for entry in body["items"] if entry["id"] == "drift-mine")
    assert item["kind"] == "drift_alert"
    assert item["title"] == "Drift detected in ws-alpha", "not a blank string"
    assert item["body"] == "1 event(s) at maximum severity 'high'"
    assert item["drift_event_id"] == "evt-1", "the deep-link anchor survives shaping"
    assert item["severity"] == "high"
    assert item["workspace_id"] == WORKSPACE
    assert item["project_id"] == "proj-alpha"


def test_another_users_feed_does_not_show_the_owners_drift_row():
    """Row-shape tolerance widens READING, never SCOPING (T10 scoping guard)."""
    adapter = RowShapeNotificationAdapter()
    adapter.seed_notification(notification_id="drift-mine", user_id="usr-owner")
    adapter.seed_notification(notification_id="drift-theirs", user_id="usr-stranger")

    stranger = {"uid": "usr-stranger", "email": "stranger@example.com", "role": "viewer"}
    client = TestClient(_build_app(adapter, stranger))
    body = client.get("/api/notifications").json()

    assert [item["id"] for item in body["items"]] == ["drift-theirs"]
    assert body["total"] == 1
    assert body["unread"] == 1

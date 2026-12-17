# SPDX-License-Identifier: MPL-2.0
"""F2.8 drift alert dispatcher - thresholds, cooldown, channels, containment.

Doubling strategy cloned from ``tests/unit/test_drift_api.py``: one fake adapter
speaking POSITIONAL tuples (the harder of the two driver opinions) that RAISES on
unexpected SQL, so a dispatcher that sprouts another query fails here instead of
passing vacuously. External world - SMTP2GO and httpx - is swapped by monkeypatch;
nothing in this file touches a socket, a broker or a database.

What is being defended, in order of how badly it hurts when broken:

  * the dispatcher NEVER RAISES. It runs inside a worker that has already spent six
    minutes contacting the fleet; an exploding alarm must not fail the probe.
  * the THRESHOLD is respected, and below-threshold batches write NOTHING (skip rows
    for every quiet scan would bury the receipt book).
  * the COOLDOWN suppresses repeats, and ``force=True`` defeats it - the settings
    panel's test send depends on that.
  * the SETTINGS FALLBACK chain prefers the project row over the workspace row and
    ends at conservative defaults.
  * webhook SIGNATURES are verifiable by a receiver that shares the secret;
  * the P5.5 CHAT channels (Slack Block Kit, Teams MessageCard) obey the SAME floor
    and cooldown, write the SAME ledger rows, and never echo their credential -
    an incoming-webhook URL is a token, and a log line is not the place for one.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_notifier.py -q
"""

import hashlib
import hmac
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift import notifier  # noqa: E402
from services.drift.notifier import (  # noqa: E402
    CHANNEL_BELL,
    CHANNEL_EMAIL,
    CHANNEL_SLACK,
    CHANNEL_TEAMS,
    CHANNEL_WEBHOOK,
    DELIVERY_FAILED,
    DELIVERY_SENT,
    DELIVERY_SKIPPED,
    _EVENT_ALERT_COLUMNS,
    dispatch_drift_alerts,
    fetch_events_for_scan,
)

BASE_TIME = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

WORKSPACE = "ws-alpha-0001"


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class ExplodingAdapter:
    """Every verb blows up - the 'database is on fire' scenario."""

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError('relation "drift_alert_settings" does not exist')

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError("connection reset by peer")


class FakeNotifierAdapter:
    """Just enough SQL for the notifier and nothing else."""

    def __init__(
        self,
        *,
        settings: Optional[List[Dict[str, Any]]] = None,
        members: Optional[List[tuple]] = None,
        creators: Optional[Dict[str, str]] = None,
        project_orgs: Optional[Dict[str, str]] = None,
        inactive: Optional[List[str]] = None,
        last_sent: Optional[datetime] = None,
        events: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> None:
        self.settings: List[Dict[str, Any]] = list(settings or [])
        # T1 mission B-4: the audience emulation moved from a flat user triple to
        # real MEMBERSHIP shapes - team_members(user_id, project_id, role) plus
        # the projects creator - because "who is an owner/admin OF THIS PROJECT"
        # is the thing under test. A fake that answered every caller with the
        # whole platform roster would prove nothing (and leak).
        # (user_id, project_id, role) tuples; columns chosen to exist in BOTH
        # the migration-0001 schema and the adapter's table definition.
        self.members: List[tuple] = list(
            members
            if members is not None
            else [
                ("usr-owner", "proj-alpha", "owner"),
                ("usr-admin", "proj-alpha", "admin"),
                ("usr-dev", "proj-alpha", "viewer"),
            ]
        )
        # projects.user_id per project: the creator counts as owner (B-4 SQL).
        self.creators: Dict[str, str] = dict(creators or {})
        # projects.org_id per project (migration 041): the tenant anchor the
        # dispatcher resolves once per dispatch (B-5).
        self.project_orgs: Dict[str, str] = dict(
            project_orgs if project_orgs is not None else {"proj-alpha": "org-alpha"}
        )
        # users.is_active = FALSE for these ids (B-4 SQL filters them out).
        self.inactive: set = set(inactive or [])
        self.last_sent = last_sent
        self.events: Dict[str, List[Dict[str, Any]]] = dict(events or {})
        self.notifications: List[Dict[str, Any]] = []
        self.deliveries: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT id, workspace_id, project_id, notify_bell") and (
            "FROM drift_alert_settings" in statement
        ):
            wanted_workspace = str(params.get("workspace_id"))
            wanted_project = str(params.get("project_id"))
            return [
                tuple(row.get(column) for column in _setting_columns(statement))
                for row in self.settings
                if str(row.get("workspace_id")) == wanted_workspace
                and str(row.get("project_id") or "") == wanted_project
            ]

        if statement.startswith("SELECT MAX(created_at)"):
            return [(self.last_sent,)]

        if statement.startswith("SELECT DISTINCT m.user_id AS id FROM team_members"):
            # B-4 membership query emulated: owners/admins OF THE BOUND PROJECT
            # plus its creator, minus deactivated accounts. The PROJECT BINDING
            # IS EMULATED - answering platform-wide here would recreate the leak.
            wanted = str(params.get("project_id"))
            found: List[str] = []
            for user_id, project_id, role in self.members:
                if str(project_id) != wanted:
                    continue
                if str(role).lower() not in {"owner", "admin"}:
                    continue
                if str(user_id) in self.inactive:
                    continue
                if str(user_id) not in found:
                    found.append(str(user_id))
            creator = self.creators.get(wanted)
            if creator and str(creator) not in self.inactive and str(creator) not in found:
                found.append(str(creator))
            return [(user_id,) for user_id in found]

        if statement.startswith("SELECT org_id FROM projects WHERE id"):
            org = self.project_orgs.get(str(params.get("project_id")))
            return [] if org is None else [(org,)]

        if statement.startswith("INSERT INTO notifications"):
            self.notifications.append(dict(params))
            return []

        if statement.startswith("INSERT INTO drift_alert_deliveries"):
            self.deliveries.append(dict(params))
            return []

        if "FROM drift_events" in statement and "scan_id = %(scan_id)s" in statement:
            rows = self.events.get(str(params.get("scan_id"))) or []
            columns = _select_columns(statement)
            return [tuple(row.get(column) for column in columns) for row in rows]

        raise AssertionError(f"unexpected SQL: {statement}")

    # -- seeding + inspection ----------------------------------------------
    def statements(self) -> List[str]:
        return [call["sql"] for call in self.calls]

    def deliveries_for(self, channel: str) -> List[Dict[str, Any]]:
        return [row for row in self.deliveries if row.get("channel") == channel]


def _select_columns(statement: str) -> List[str]:
    """Column list of a ``SELECT a, b, c FROM ...`` statement."""
    body = statement[len("SELECT ") : statement.index(" FROM ")]
    return [chunk.strip() for chunk in body.split(",")]


def _setting_columns(statement: str) -> List[str]:
    return _select_columns(statement)


def make_event(**overrides: Any) -> Dict[str, Any]:
    """One drift event shaped exactly like ``fetch_events_for_scan`` output."""
    event: Dict[str, Any] = {
        "id": "evt-1",
        "workspace_id": WORKSPACE,
        "project_id": "proj-alpha",
        "source": "tofu",
        "resource_address": "aws_instance.web",
        "action": "update",
        "severity": "critical",
        "status": "open",
        "detected_at": BASE_TIME,
    }
    event.update(overrides)
    return event


def stub_mail(configured: bool, *, success: bool = True):
    """Stand-in for :func:`services.smtp2go_email_service.get_smtp2go_email_service`."""
    sent: List[Dict[str, Any]] = []

    class FakeMail:
        def is_configured(self) -> bool:
            return configured

        async def send_email(self, to_email: str, subject: str, html_content: str):
            sent.append(
                {"to": to_email, "subject": subject, "html": html_content}
            )
            return SimpleNamespace(success=success, error_message=None)

    async def factory() -> FakeMail:
        return FakeMail()

    factory.sent = sent  # type: ignore[attr-defined]
    return factory


class FakeHttpClient:
    """Records POSTs and replies with a scripted sequence of status codes."""

    instances: List["FakeHttpClient"] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.posts: List[Dict[str, Any]] = []
        FakeHttpClient.instances.append(self)

    async def __aenter__(self) -> "FakeHttpClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def post(self, url: str, content: Any = None, headers: Any = None):
        self.posts.append({"url": url, "content": content, "headers": dict(headers or {})})
        code = RESPONSE_CODES.pop(0) if RESPONSE_CODES else 200
        return SimpleNamespace(status_code=code)


RESPONSE_CODES: List[int] = []


@pytest.fixture(autouse=True)
def _reset_http_double() -> None:
    """Keep the recorded POSTs from leaking between tests."""
    FakeHttpClient.instances.clear()
    RESPONSE_CODES.clear()


@pytest.fixture()
def monkeypatch_http(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Swap httpx for the recorder (the notifier imports it lazily, per call)."""
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", FakeHttpClient)
    return monkeypatch


@pytest.fixture()
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero out the webhook retry backoff so a retry test does not sleep."""
    monkeypatch.setattr(notifier, "WEBHOOK_RETRY_BACKOFF_SECONDS", 0.0)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_unknown_severity_ranks_below_low():
    """An unrecognized label must never outrank 'critical' by accident."""
    assert notifier._rank("critical") > notifier._rank("high")
    assert notifier._rank("HIGH") == notifier._rank("high")
    assert notifier._rank(None) < notifier._rank("low")
    assert notifier._rank("banana") < notifier._rank("low")


def test_max_severity_is_the_loudest_present():
    events = [make_event(severity="low"), make_event(severity="critical"), make_event(severity="high")]
    assert notifier._max_severity(events) == "critical"
    assert notifier._max_severity([]) == "medium", "an empty batch is the honest middle"


def test_sample_addresses_cap_and_label_aggregates():
    events = [make_event(resource_address=None, id=f"e{i}") for i in range(8)]
    samples = notifier._sample_addresses(events)
    assert samples == ["(aggregate)"], "distinct labels collapse, duplicates vanish"


# ---------------------------------------------------------------------------
# Threshold
# ---------------------------------------------------------------------------


async def test_below_threshold_batch_is_dropped_without_a_receipt_row():
    """Routine drift must not page anybody - and must not litter the ledger."""
    adapter = FakeNotifierAdapter()

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(severity="low")],
    )

    assert outcome["dispatched"] is False
    assert outcome["reason"] == "below_threshold"
    assert outcome["channels"] == {}
    assert adapter.notifications == []
    assert adapter.deliveries == [], "quiet is intended behaviour, not a malfunction"


async def test_default_policy_rings_the_bell_for_high_and_above():
    """No settings row => conservative defaults: bell ON, min_severity HIGH."""
    adapter = FakeNotifierAdapter()

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(severity="high")],
    )

    assert outcome["reason"] is None
    assert outcome["dispatched"] is True
    assert outcome["channels"][CHANNEL_BELL]["status"] == DELIVERY_SENT
    assert outcome["channels"][CHANNEL_EMAIL]["status"] == DELIVERY_SKIPPED
    assert outcome["channels"][CHANNEL_WEBHOOK]["status"] == DELIVERY_SKIPPED


async def test_medium_events_pass_when_lowered_threshold_demands_it():
    adapter = FakeNotifierAdapter(
        settings=[
            {
                "id": "set-1",
                "workspace_id": WORKSPACE,
                "project_id": "",
                "notify_bell": True,
                "email_enabled": False,
                "email_recipients": None,
                "webhook_enabled": False,
                "webhook_url": None,
                "webhook_secret": None,
                "min_severity": "medium",
                "cooldown_minutes": 60,
            }
        ]
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(severity="medium")],
    )

    assert outcome["reason"] is None
    assert outcome["dispatched"] is True


async def test_mixed_batch_filters_individually_then_alerts_on_survivors():
    adapter = FakeNotifierAdapter()

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(id="evt-low", severity="low"), make_event(id="evt-high", severity="high")],
    )

    assert outcome["dispatched"] is True
    bell = adapter.deliveries_for(CHANNEL_BELL)[0]
    assert json.loads(bell["event_ids"]) == ["evt-high"], "only survivors are cited"


async def test_blank_workspace_or_empty_batch_short_circuits():
    adapter = FakeNotifierAdapter()

    no_space = await dispatch_drift_alerts(
        adapter, workspace_id="  ", project_id=None, events=[make_event()]
    )
    no_events = await dispatch_drift_alerts(
        adapter, workspace_id=WORKSPACE, project_id=None, events=[]
    )

    assert no_space["reason"] == "no_workspace"
    assert no_events["reason"] == "no_events"
    assert adapter.calls == [], "nothing was even asked of the database"


# ---------------------------------------------------------------------------
# Settings fallback chain
# ---------------------------------------------------------------------------


def _settings_row(row_id: str, project_id: str, **overrides: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "id": row_id,
        "workspace_id": WORKSPACE,
        "project_id": project_id,
        "notify_bell": True,
        "email_enabled": False,
        "email_recipients": None,
        "webhook_enabled": False,
        "webhook_url": None,
        "webhook_secret": None,
        "min_severity": "high",
        "cooldown_minutes": 60,
    }
    row.update(overrides)
    return row


async def test_project_row_beats_the_workspace_row():
    """Precedence is the whole point of the two lookups."""
    adapter = FakeNotifierAdapter(
        settings=[
            _settings_row("set-ws", "", min_severity="low"),
            _settings_row("set-prj", "proj-alpha", min_severity="critical"),
        ]
    )

    loaded = await notifier._load_settings(adapter, WORKSPACE, "proj-alpha")

    assert loaded["min_severity"] == "critical"
    assert loaded["id"] == "set-prj"


async def test_workspace_row_is_the_fallback_when_the_project_has_none():
    adapter = FakeNotifierAdapter(settings=[_settings_row("set-ws", "", min_severity="low")])

    loaded = await notifier._load_settings(adapter, WORKSPACE, "proj-alpha")

    assert loaded["min_severity"] == "low"
    assert loaded["id"] == "set-ws"


async def test_absent_rows_yield_conservative_defaults():
    adapter = FakeNotifierAdapter()

    loaded = await notifier._load_settings(adapter, WORKSPACE, "proj-alpha")

    assert loaded["notify_bell"] is True
    assert loaded["email_enabled"] is False
    assert loaded["webhook_enabled"] is False
    assert loaded["min_severity"] == notifier.DEFAULT_MIN_SEVERITY == "high"
    assert loaded["cooldown_minutes"] == notifier.DEFAULT_COOLDOWN_MINUTES == 60


# ---------------------------------------------------------------------------
# Cooldown
# ---------------------------------------------------------------------------


async def test_recent_success_suppresses_the_next_alert():
    adapter = FakeNotifierAdapter(
        last_sent=datetime.now(timezone.utc) - timedelta(minutes=5)
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["reason"] == "cooldown"
    assert outcome["dispatched"] is False
    assert adapter.notifications == []


async def test_force_defeats_the_cooldown():
    """The settings panel's test send must not be muted by its own throttle."""
    adapter = FakeNotifierAdapter(
        last_sent=datetime.now(timezone.utc) - timedelta(minutes=1)
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
        force=True,
    )

    assert outcome["reason"] is None
    assert outcome["dispatched"] is True


async def test_expired_cooldown_allows_the_alert_again():
    adapter = FakeNotifierAdapter(
        last_sent=datetime.now(timezone.utc) - timedelta(minutes=120),
        settings=[_settings_row("set-ws", "", cooldown_minutes=60)],
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["reason"] is None
    assert outcome["dispatched"] is True


async def test_zero_cooldown_never_suppresses():
    adapter = FakeNotifierAdapter(
        last_sent=datetime.now(timezone.utc),
        settings=[_settings_row("set-ws", "", cooldown_minutes=0)],
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["dispatched"] is True


# ---------------------------------------------------------------------------
# Channel: bell
# ---------------------------------------------------------------------------


async def test_bell_inserts_one_row_per_owner_and_admin():
    """Owners and admins hear; viewers and inactive accounts do not."""
    adapter = FakeNotifierAdapter()

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(id="evt-first", resource_address="aws_s3_bucket.logs")],
    )

    assert outcome["channels"][CHANNEL_BELL]["status"] == DELIVERY_SENT
    recipients = sorted(note["user_id"] for note in adapter.notifications)
    assert recipients == ["usr-admin", "usr-owner"], "the NOTIFY_ROLES audience only"
    for note in adapter.notifications:
        assert note["kind"] == "drift_alert"
        assert note["severity"] == "critical"
        assert note["drift_event_id"] == "evt-first"
        assert note["workspace_id"] == WORKSPACE
        assert note["title"] == "Drift detected in ws-alpha…"
        assert "aws_s3_bucket.logs" in note["body"]
    assert adapter.deliveries_for(CHANNEL_BELL)[0]["status"] == DELIVERY_SENT


async def test_bell_writes_nothing_when_switched_off():
    adapter = FakeNotifierAdapter(settings=[_settings_row("set-ws", "", notify_bell=False)])

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_BELL]["status"] == DELIVERY_SKIPPED
    assert outcome["channels"][CHANNEL_BELL]["detail"] == "bell_disabled"
    assert adapter.notifications == []
    assert adapter.deliveries_for(CHANNEL_BELL) == [], "opt-outs earn no receipt rows"


async def test_bell_without_managers_records_an_honest_skip():
    adapter = FakeNotifierAdapter(members=[("usr-dev", "proj-alpha", "viewer")])

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    bell = outcome["channels"][CHANNEL_BELL]
    assert bell["status"] == DELIVERY_SKIPPED
    assert bell["detail"] == "no_active_managers"
    assert adapter.deliveries_for(CHANNEL_BELL)[0]["detail"] == "no_active_managers"


async def test_bell_never_reaches_a_manager_outside_the_project():
    """T1 mission B-4: an owner/admin of ANOTHER project gets no bell.

    The pre-fix fan-out notified every active owner/admin on the platform; this
    is the regression fence for that cross-tenant leak.
    """
    adapter = FakeNotifierAdapter(
        members=[
            ("usr-owner", "proj-alpha", "owner"),
            ("usr-outsider", "proj-beta", "admin"),
        ],
        creators={"proj-beta": "usr-founder"},
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_BELL]["status"] == DELIVERY_SENT
    recipients = sorted(note["user_id"] for note in adapter.notifications)
    assert recipients == ["usr-owner"], "only THIS project's managers hear"


async def test_bell_includes_the_project_creator_and_skips_inactive_accounts():
    """The creator counts as owner; deactivated accounts are never rung."""
    adapter = FakeNotifierAdapter(
        members=[("usr-admin", "proj-alpha", "admin")],
        creators={"proj-alpha": "usr-creator"},
        inactive=["usr-admin"],
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    recipients = sorted(note["user_id"] for note in adapter.notifications)
    assert recipients == ["usr-creator"]


async def test_bell_rows_carry_the_resolved_org_id():
    """T1 mission B-5: notification AND delivery rows are stamped with the
    project's org (``projects.org_id``, resolved once per dispatch)."""
    adapter = FakeNotifierAdapter(project_orgs={"proj-alpha": "org-alpha"})

    await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert adapter.notifications, "sanity: at least one bell row"
    for note in adapter.notifications:
        assert note["org_id"] == "org-alpha"
    for row in adapter.deliveries:
        assert row["org_id"] == "org-alpha"


async def test_unresolvable_project_org_still_writes_but_warns(caplog):
    """B-5: NULL org is written (visibility equals today's) - not silently omitted."""
    adapter = FakeNotifierAdapter(project_orgs={})

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_BELL]["status"] == DELIVERY_SENT
    assert all(note["org_id"] is None for note in adapter.notifications)
    assert "unattributed" in caplog.text


async def test_bell_without_a_project_is_an_honest_skip_never_a_platform_fallback():
    """T1 mission B-4: project_id None => zero rows, ``no_project`` receipt detail."""
    adapter = FakeNotifierAdapter()

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id=None,
        events=[make_event(project_id=None)],
    )

    bell = outcome["channels"][CHANNEL_BELL]
    assert bell["status"] == DELIVERY_SKIPPED
    assert bell["detail"] == "no_project"
    assert adapter.notifications == [], "no recipients without a provable audience"
    assert adapter.deliveries_for(CHANNEL_BELL) == [], "opt-out class writes no receipt"


# ---------------------------------------------------------------------------
# Channel: email
# ---------------------------------------------------------------------------


async def test_email_is_skipped_when_smtp2go_is_not_configured(monkeypatch: pytest.MonkeyPatch):
    """Misconfiguration is a RECORDED skip, not silence."""
    monkeypatch.setattr(
        "services.smtp2go_email_service.get_smtp2go_email_service", stub_mail(False)
    )
    adapter = FakeNotifierAdapter(
        settings=[
            _settings_row(
                "set-ws",
                "",
                email_enabled=True,
                email_recipients="ops@example.com",
            )
        ]
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    email = outcome["channels"][CHANNEL_EMAIL]
    assert email["status"] == DELIVERY_SKIPPED
    assert email["detail"] == "smtp2go_not_configured"
    row = adapter.deliveries_for(CHANNEL_EMAIL)[0]
    assert row["status"] == DELIVERY_SKIPPED
    assert row["detail"] == "smtp2go_not_configured"


async def test_email_fans_out_to_every_recipient(monkeypatch: pytest.MonkeyPatch):
    factory = stub_mail(True)
    monkeypatch.setattr("services.smtp2go_email_service.get_smtp2go_email_service", factory)
    adapter = FakeNotifierAdapter(
        settings=[
            _settings_row(
                "set-ws",
                "",
                email_enabled=True,
                email_recipients="ops@example.com, sec@example.com",
            )
        ]
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(resource_address="aws_instance.web")],
    )

    assert outcome["channels"][CHANNEL_EMAIL]["status"] == DELIVERY_SENT
    delivered = sorted(call["to"] for call in factory.sent)  # type: ignore[attr-defined]
    assert delivered == ["ops@example.com", "sec@example.com"]
    subject = factory.sent[0]["subject"]  # type: ignore[attr-defined]
    assert subject.startswith("[IaC Genie] Drift alert — 1 event(s)")
    assert "aws_instance.web" in factory.sent[0]["html"]  # type: ignore[attr-defined]


async def test_email_with_no_recipients_does_not_touch_the_provider(monkeypatch: pytest.MonkeyPatch):
    factory = stub_mail(True)
    monkeypatch.setattr("services.smtp2go_email_service.get_smtp2go_email_service", factory)
    adapter = FakeNotifierAdapter(
        settings=[_settings_row("set-ws", "", email_enabled=True, email_recipients=" , ")]
    )

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_EMAIL]["detail"] == "email_recipients_empty"
    assert factory.sent == []  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Channel: webhook
# ---------------------------------------------------------------------------


def _enable_webhook(adapter: FakeNotifierAdapter, **overrides: Any) -> None:
    adapter.settings[:] = [
        _settings_row(
            "set-ws",
            "",
            webhook_enabled=True,
            webhook_url="https://alerts.example.com/hook",
            **overrides,
        )
    ]


async def test_webhook_posts_a_signed_payload_a_receiver_can_verify(
    monkeypatch_http: pytest.MonkeyPatch,
):
    adapter = FakeNotifierAdapter()
    _enable_webhook(adapter, webhook_secret="s3cret")

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(resource_address="aws_instance.web")],
    )

    assert outcome["channels"][CHANNEL_WEBHOOK]["status"] == DELIVERY_SENT
    client = FakeHttpClient.instances[-1]
    posted = client.posts[0]
    body = posted["content"]
    timestamp = posted["headers"]["X-IACGenie-Timestamp"]
    expected = "sha256=" + hmac.new(
        b"s3cret", f"{timestamp}.{body}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    assert posted["headers"]["X-IACGenie-Signature"] == expected

    payload = json.loads(body)
    assert payload["event"] == "drift.detected"
    assert payload["workspace_id"] == WORKSPACE
    assert payload["max_severity"] == "critical"
    assert payload["event_count"] == 1
    assert payload["events"][0]["resource_address"] == "aws_instance.web"


async def test_unsigned_configuration_sends_no_signature_headers(
    monkeypatch_http: pytest.MonkeyPatch,
):
    adapter = FakeNotifierAdapter()
    _enable_webhook(adapter, webhook_secret=None)

    await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    headers = FakeHttpClient.instances[-1].posts[0]["headers"]
    assert "X-IACGenie-Signature" not in headers
    assert "X-IACGenie-Timestamp" not in headers


async def test_webhook_retries_once_on_five_xx(no_wait: None, monkeypatch_http: pytest.MonkeyPatch):
    adapter = FakeNotifierAdapter()
    _enable_webhook(adapter)
    RESPONSE_CODES.extend([503, 204])

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_WEBHOOK]["status"] == DELIVERY_SENT
    # Each attempt opens its OWN client, so the tally spans every instance.
    assert sum(len(client.posts) for client in FakeHttpClient.instances) == 2


async def test_webhook_does_not_retry_a_four_xx(no_wait: None, monkeypatch_http: pytest.MonkeyPatch):
    """A 4xx is a permanent statement about OUR payload; repeating it is rude."""
    adapter = FakeNotifierAdapter()
    _enable_webhook(adapter)
    RESPONSE_CODES.extend([400])

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_WEBHOOK]["status"] == DELIVERY_FAILED
    assert sum(len(client.posts) for client in FakeHttpClient.instances) == 1
    assert adapter.deliveries_for(CHANNEL_WEBHOOK)[0]["status"] == DELIVERY_FAILED


# ---------------------------------------------------------------------------
# Channels: Slack + Teams chat webhooks (P5.5, migration 047)
# ---------------------------------------------------------------------------

SLACK_URL = "https://hooks.slack.com/services/T00000/B00000/sEcRaT-slack-token"
TEAMS_URL = "https://acme.webhook.office.com/webhookb2/GUID-one/IncomingWebhook/GUID-two"


def _enable_chat(adapter: FakeNotifierAdapter, **overrides: Any) -> None:
    """Both chat channels LIVE: enabled, with credential-bearing endpoints.

    Overrides are applied to the POLICY DICT rather than splatted alongside the
    defaults, so a test can switch one channel off without colliding with the
    keyword it is trying to override.
    """
    policy: Dict[str, Any] = {
        "notify_bell": True,
        "email_enabled": False,
        "email_recipients": None,
        "webhook_enabled": False,
        "webhook_url": None,
        "webhook_secret": None,
        "slack_enabled": True,
        "slack_webhook_url": SLACK_URL,
        "teams_enabled": True,
        "teams_webhook_url": TEAMS_URL,
        "min_severity": "high",
        "cooldown_minutes": 60,
    }
    policy.update(overrides)
    adapter.settings[:] = [_settings_row("set-chat", "", **policy)]


def _all_posts() -> List[Dict[str, Any]]:
    """Every POST the HTTP double saw, across every client instance."""
    return [post for client in FakeHttpClient.instances for post in client.posts]


def _single_post() -> Dict[str, Any]:
    posts = _all_posts()
    assert len(posts) == 1, f"expected exactly one POST, saw {len(posts)}"
    return posts[0]


async def test_slack_payload_is_block_kit_with_a_plain_text_fallback(
    monkeypatch_http: pytest.MonkeyPatch,
):
    """Slack reads BLOCKS; legacy clients and forwards read ``text``. Ship both."""
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter, teams_enabled=False)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(resource_address="aws_instance.web", severity="critical")],
    )

    assert outcome["channels"][CHANNEL_SLACK]["status"] == DELIVERY_SENT
    payload = json.loads(_single_post()["content"])

    kinds = [block["type"] for block in payload["blocks"]]
    assert kinds[0] == "header" and kinds[-1] == "context"
    assert "Drift detected in ws-alpha" in payload["blocks"][0]["text"]["text"]

    fields = payload["blocks"][1]["fields"]
    flat = " | ".join(field["text"] for field in fields)
    assert WORKSPACE in flat and "proj-alpha" in flat and "critical" in flat

    assert "aws_instance.web" in payload["blocks"][3]["text"]["text"], "the sample is in the card"
    assert "aws_instance.web" in payload["text"], "the fallback carries the same finding"


async def test_teams_payload_is_a_message_card_with_facts(
    monkeypatch_http: pytest.MonkeyPatch,
):
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter, slack_enabled=False)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(resource_address="aws_instance.web", severity="high")],
    )

    assert outcome["channels"][CHANNEL_TEAMS]["status"] == DELIVERY_SENT
    payload = json.loads(_single_post()["content"])

    assert payload["@type"] == "MessageCard"
    assert payload["@context"] == "https://schema.org/extensions"
    assert payload["themeColor"] == notifier.TEAM_THEME_COLORS["high"]
    assert "ws-alpha" in payload["summary"]

    facts = {fact["name"]: fact["value"] for fact in payload["sections"][0]["facts"]}
    assert facts["Workspace"] == WORKSPACE
    assert facts["Maximum severity"] == "high"
    assert "aws_instance.web" in facts["Affected"]


async def test_chat_endpoints_are_masked_in_the_result_and_the_ledger(
    monkeypatch_http: pytest.MonkeyPatch,
):
    """The token IS the credential: nowhere may it be echoed back."""
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    expected_targets = {
        CHANNEL_SLACK: f"https://hooks.slack.com/{notifier.CHAT_URL_MASK}",
        CHANNEL_TEAMS: f"https://acme.webhook.office.com/{notifier.CHAT_URL_MASK}",
    }
    echoed = json.dumps(outcome)
    assert "sEcRaT-slack-token" not in echoed, "the Slack token leaked into the response"
    assert "GUID-one" not in echoed, "the Teams webhook guid leaked into the response"

    for channel, target in expected_targets.items():
        result = outcome["channels"][channel]
        row = adapter.deliveries_for(channel)[0]
        assert result["status"] == DELIVERY_SENT
        assert result["target"] == target, "host kept, credential masked"
        assert row["target"] == target, "the ledger agrees with the API's mask"


async def test_chat_channel_off_writes_no_row_and_posts_nothing(
    monkeypatch_http: pytest.MonkeyPatch,
):
    """Opting out is a DECISION, not a malfunction - so it earns no receipt row."""
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter, slack_enabled=False, teams_enabled=False)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_SLACK] == {
        "channel": CHANNEL_SLACK,
        "status": DELIVERY_SKIPPED,
        "target": "",
        "detail": "slack_disabled",
    }
    assert outcome["channels"][CHANNEL_TEAMS]["detail"] == "teams_disabled"
    assert _all_posts() == []
    assert adapter.deliveries_for(CHANNEL_SLACK) == []
    assert adapter.deliveries_for(CHANNEL_TEAMS) == []


async def test_chat_channel_on_without_a_url_is_skipped_not_failed(
    monkeypatch_http: pytest.MonkeyPatch,
):
    """Misconfiguration is REPORTED, and it is not the provider's fault."""
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter, slack_webhook_url=None)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_SLACK]["status"] == DELIVERY_SKIPPED
    assert outcome["channels"][CHANNEL_SLACK]["detail"] == "slack_webhook_url_unset"
    assert outcome["channels"][CHANNEL_TEAMS]["status"] == DELIVERY_SENT
    assert len(_all_posts()) == 1, "only the configured Teams channel reached the network"


async def test_chat_channels_obey_the_severity_floor(
    monkeypatch_http: pytest.MonkeyPatch,
):
    """Threshold first, fan-out second: a quiet batch reaches NOBODY, chat included."""
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event(severity="low")],
    )

    assert outcome["reason"] == "below_threshold"
    assert outcome["channels"] == {}
    assert _all_posts() == []
    assert adapter.deliveries == [], "quiet is intended behaviour, not a malfunction"


async def test_chat_channels_obey_the_workspace_cooldown(
    monkeypatch_http: pytest.MonkeyPatch,
):
    """Identical throttling: an alert that already went out silences EVERY channel."""
    adapter = FakeNotifierAdapter(
        settings=[],
        last_sent=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    _enable_chat(adapter)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["reason"] == "cooldown"
    assert _all_posts() == []
    assert adapter.deliveries_for(CHANNEL_SLACK) == []


async def test_force_reaches_both_chat_channels_through_the_cooldown(
    monkeypatch_http: pytest.MonkeyPatch, no_wait: None
):
    """The settings panel's test send probes a channel it JUST configured."""
    adapter = FakeNotifierAdapter(last_sent=datetime.now(timezone.utc))
    _enable_chat(adapter)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
        force=True,
    )

    assert outcome["reason"] is None
    assert outcome["channels"][CHANNEL_SLACK]["status"] == DELIVERY_SENT
    assert outcome["channels"][CHANNEL_TEAMS]["status"] == DELIVERY_SENT


async def test_chat_rejection_is_a_failed_row_that_leaks_no_token(
    monkeypatch_http: pytest.MonkeyPatch,
):
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter, teams_enabled=False)
    RESPONSE_CODES.extend([400])

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_SLACK]["status"] == DELIVERY_FAILED
    row = adapter.deliveries_for(CHANNEL_SLACK)[0]
    assert row["status"] == DELIVERY_FAILED
    assert row["detail"] == "HTTP 400"
    assert "sEcRaT-slack-token" not in row["target"]
    assert len(_all_posts()) == 1, "a 4xx is permanent; do not burn the receiver's patience"


async def test_chat_retries_once_on_five_xx_like_the_generic_webhook(
    no_wait: None, monkeypatch_http: pytest.MonkeyPatch
):
    """One shared retry policy - that is what 'identically' has to mean."""
    adapter = FakeNotifierAdapter()
    _enable_chat(adapter, teams_enabled=False)
    RESPONSE_CODES.extend([503, 200])

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_SLACK]["status"] == DELIVERY_SENT
    assert len(_all_posts()) == 2


def test_slack_escape_neutralises_mrkdwn_control_characters():
    """Resource addresses come from cloud APIs; they must not smuggle links."""
    escaped = notifier._slack_escape("aws_<https://evil.example|x>&y")
    # Every control character is backslashed, so Slack renders it as text instead
    # of resolving it into a link or a mention of somebody who did not speak.
    assert escaped == "aws_\\<https://evil.example|x\\>\\&y"


def test_mask_chat_url_keeps_the_host_and_drops_everything_after_it():
    assert notifier.mask_chat_url(SLACK_URL) == f"https://hooks.slack.com/{notifier.CHAT_URL_MASK}"
    assert notifier.mask_chat_url(TEAMS_URL) == (
        f"https://acme.webhook.office.com/{notifier.CHAT_URL_MASK}"
    )
    assert notifier.mask_chat_url("") == "", "nothing stored means nothing to mask"
    assert notifier.mask_chat_url("not-a-url") == notifier.CHAT_URL_MASK


# ---------------------------------------------------------------------------
# Containment
# ---------------------------------------------------------------------------


async def test_dispatcher_never_raises_when_the_database_is_on_fire():
    """The lane outranks its own alarm - always."""
    outcome = await dispatch_drift_alerts(
        ExplodingAdapter(),
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["dispatched"] is False
    assert outcome["reason"] == "settings_unavailable"
    assert outcome["channels"] == {}


async def test_a_hostile_normalizer_cannot_abort_the_other_channels(
    monkeypatch: pytest.MonkeyPatch, no_wait: None, monkeypatch_http: pytest.MonkeyPatch
):
    """Each channel is independently contained."""

    async def explode(*_args: Any, **_kwargs: Any):
        raise RuntimeError("boom")

    monkeypatch.setattr(notifier, "_deliver_bell", explode)
    adapter = FakeNotifierAdapter()
    _enable_webhook(adapter)

    outcome = await dispatch_drift_alerts(
        adapter,
        workspace_id=WORKSPACE,
        project_id="proj-alpha",
        events=[make_event()],
    )

    assert outcome["channels"][CHANNEL_BELL]["status"] == DELIVERY_FAILED
    assert outcome["channels"][CHANNEL_WEBHOOK]["status"] == DELIVERY_SENT
    assert outcome["dispatched"] is True


async def test_no_adapter_at_all_is_reported_not_raised():
    outcome = await dispatch_drift_alerts(
        object(), workspace_id=WORKSPACE, project_id=None, events=[make_event()]
    )

    assert outcome["dispatched"] is False
    assert outcome["reason"] == "settings_unavailable"


# ---------------------------------------------------------------------------
# Scan -> events
# ---------------------------------------------------------------------------


async def test_fetch_events_for_scan_reads_positional_rows_in_order():
    adapter = FakeNotifierAdapter(
        events={"scan-1": [make_event(id="evt-a"), make_event(id="evt-b", severity="high")]}
    )

    rows = await fetch_events_for_scan(adapter, "scan-1")

    assert [row["id"] for row in rows] == ["evt-a", "evt-b"]
    assert rows[0]["resource_address"] == "aws_instance.web"
    assert set(rows[0]) == set(_EVENT_ALERT_COLUMNS)


async def test_fetch_events_for_scan_degrades_quietly():
    adapter = FakeNotifierAdapter()

    assert await fetch_events_for_scan(adapter, "") == []
    assert await fetch_events_for_scan(adapter, "scan-missing") == []
    assert await fetch_events_for_scan(ExplodingAdapter(), "scan-1") == []


# ---------------------------------------------------------------------------
# Proposal-created bell receipt (kanban T4)
# ---------------------------------------------------------------------------


async def test_emit_proposal_notification_rings_the_project_managers():
    """Happy path: one info row per owner/admin, naming proposal AND event."""
    adapter = FakeNotifierAdapter()

    written = await notifier.emit_proposal_notification(
        adapter,
        project_id="proj-alpha",
        proposal_id="prop-1",
        drift_event_id="evt-1",
        workspace_id=WORKSPACE,
        org_id="org-alpha",
    )

    assert written == 2, "owner + admin hear; the viewer does not"
    recipients = sorted(note["user_id"] for note in adapter.notifications)
    assert recipients == ["usr-admin", "usr-owner"]
    for note in adapter.notifications:
        assert note["kind"] == "proposal_created"
        assert note["severity"] == "info"
        assert note["proposal_id"] == "prop-1"
        assert note["drift_event_id"] == "evt-1"
        assert note["workspace_id"] == WORKSPACE
        assert note["org_id"] == "org-alpha"
        assert note["title"] == "Remediation proposal commissioned \u2014 drafting queued"
        assert "prop-1" in note["body"] and "evt-1" in note["body"]
    assert adapter.deliveries == [], "a receipt is not an alert: no ledger row"


async def test_emit_proposal_notification_stays_inside_the_project():
    """B-4 doctrine on the receipt lane too: outsiders get nothing."""
    adapter = FakeNotifierAdapter(
        members=[
            ("usr-owner", "proj-alpha", "owner"),
            ("usr-outsider", "proj-beta", "admin"),
        ],
        creators={"proj-beta": "usr-founder"},
    )

    await notifier.emit_proposal_notification(
        adapter,
        project_id="proj-alpha",
        proposal_id="prop-2",
        drift_event_id=None,
        workspace_id=WORKSPACE,
        org_id="org-alpha",
    )

    assert [note["user_id"] for note in adapter.notifications] == ["usr-owner"]
    assert adapter.notifications[0]["drift_event_id"] is None, "unknown event stays NULL"


async def test_emit_proposal_notification_without_a_project_writes_nothing():
    adapter = FakeNotifierAdapter()

    written = await notifier.emit_proposal_notification(
        adapter,
        project_id="",
        proposal_id="prop-3",
        drift_event_id=None,
        workspace_id=WORKSPACE,
        org_id="org-alpha",
    )

    assert written == 0
    assert adapter.notifications == []
    assert not [s for s in adapter.statements() if s.startswith("INSERT INTO notifications")]


async def test_emit_proposal_notification_never_raises_on_a_dead_database():
    """Dispatcher doctrine: the receipt lane absorbs everything."""
    written = await notifier.emit_proposal_notification(
        ExplodingAdapter(),
        project_id="proj-alpha",
        proposal_id="prop-4",
        drift_event_id="evt-1",
        workspace_id=WORKSPACE,
        org_id="org-alpha",
    )

    assert written == 0


async def test_emit_proposal_notification_tolerates_unattributed_rows():
    """B-5 doctrine: NULL org/workspace are WRITTEN, logged, never omitted."""
    adapter = FakeNotifierAdapter()

    written = await notifier.emit_proposal_notification(
        adapter,
        project_id="proj-alpha",
        proposal_id="prop-5",
        drift_event_id=None,
        workspace_id=None,
        org_id=None,
    )

    assert written == 2
    for note in adapter.notifications:
        assert note["org_id"] is None
        assert note["workspace_id"] is None

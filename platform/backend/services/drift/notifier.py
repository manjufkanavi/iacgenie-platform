# SPDX-License-Identifier: MPL-2.0
"""Turning drift EVENTS into drift ALERTS (EVOLUTION-PLAN F2.8).

=========================================================================  ==========================================================
:func:`dispatch_drift_alerts`                                              Fan one batch of events out to the configured channels.
:func:`fetch_events_for_scan`                                              The events one scan produced (shared by both hook points).
=========================================================================  ==========================================================

WHY THIS MODULE IS BETWEEN THE LEDGER AND THE PERSON
----------------------------------------------------
:mod:`services.drift.events` guarantees a verdict never evaporates; it does NOT
guarantee anybody notices. This module closes that gap: when events land, decide
whether they are WORTH interrupting anyone for, and if so deliver them over the
channels that workspace chose - the in-app bell (a ``notifications`` row per
owner/admin), email (SMTP2GO), an outbound HMAC-signed webhook and, since P5.5,
the two rooms operations actually sits in: a Slack channel (Block Kit) and a
Microsoft Teams channel (MessageCard).

Five channels, ONE gate. Severity flooring and the cooldown are decided ONCE,
above the fan-out, so every channel obeys them identically; what differs per
channel is only the dialect its receiver understands. Chat webhook URLs are
credentials (the token is the path) and are therefore MASKED in every log line and
ledger row, unlike the operator-supplied generic webhook URL.

THE THRESHOLD IS THE PRODUCT
----------------------------
Detection is cheap and attention is not. A default ``min_severity`` of ``high``
means a ``low``-severity ``create`` does not page anybody at 3am, while a
``critical`` replace always does. Ranking lives in :data:`SEVERITY_RANK` and is
the same ladder :func:`services.drift.events.severity_for_action` produces, so
"one notch hotter" keeps its meaning here. Below-threshold batches return EARLY
with ``reason='below_threshold'`` and write NOTHING - a skip row per quiet scan
would bury the ledger in rows nobody reads.

COOLDOWN PROTECTS THE CHANNEL, NOT THE DATA
-------------------------------------------
Events are always recorded; only ALARMING is throttled. One chatty sandbox
re-planning every fifteen minutes must not become hundreds of emails, so the
newest SUCCESSFUL delivery for the workspace is compared against
``cooldown_minutes``. ``force=True`` bypasses it, which is what the settings
panel's "Send test alert" needs: an operator probing a freshly configured channel
cannot be silenced by the very throttle they are trying to configure.

THE RECEIPT BOOK IS WRITTEN EVEN WHEN IT SAYS NO
------------------------------------------------
Every channel attempt that was ENABLED but could not complete lands in
``drift_alert_deliveries`` as ``sent``, ``skipped`` or ``failed`` with a detail.
"Email is switched off" and "email bounced" are indistinguishable from outside
and completely different from inside; the ledger is what tells them apart.
Disabled toggles deliberately write NOTHING (a workspace that never opted in
should not accrue rows per scan).

NOTHING HERE MAY RAISE
----------------------
Same doctrine as :func:`services.drift.events.record_events_for_scan`: the probe
already spent six minutes contacting every remote object it manages and the
events are already written. Losing an ALERT must never retroactively fail the
lane that produced it, so every fault - dead adapter, unreachable webhook,
exploding email service - is logged and returned as a channel outcome. Callers
still wrap the call defensively; belt and braces, because this runs INSIDE a
worker.

HOUSE RULES honoured: raw-SQL duck-typed adapter (``execute_query`` /
``execute_command``), no ORM; UUID-string ids; no foreign keys (migration 039);
structured, greppable reason/detail strings instead of prose.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)
from urllib.parse import urlparse

from services.drift.scheduler import _as_utc, _row_mapper, _rows

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by migration 039 and routers/notifications.py)
# ---------------------------------------------------------------------------

#: Channel labels, exactly as spelled in ``drift_alert_deliveries.channel``.
#: ``slack``/``teams`` joined the vocabulary in P5.5 (migration 047): both are
#: incoming-webhook POSTs like :data:`CHANNEL_WEBHOOK`, differing only in the
#: PAYLOAD DIALECT their receiver understands (Block Kit vs MessageCard).
CHANNEL_BELL = "bell"
CHANNEL_EMAIL = "email"
CHANNEL_WEBHOOK = "webhook"
CHANNEL_SLACK = "slack"
CHANNEL_TEAMS = "teams"

#: Closed delivery vocabulary. ``skipped`` is a FACT ("not configured"), not an
#: apology, and is recorded alongside success and failure on purpose.
DELIVERY_SENT = "sent"
DELIVERY_SKIPPED = "skipped"
DELIVERY_FAILED = "failed"

#: Attention ladder, lowest first - the same ranking
#: :func:`services.drift.events.severity_for_action` hands out. Unknown labels
#: rank BELOW the lowest known one: an unrecognized severity must not accidentally
#: outrank ``critical`` and wake somebody up.
SEVERITY_RANK: Mapping[str, int] = {"low": 0, "medium": 1, "high": 2, "critical": 3}

#: Conservative defaults, matching the DDL defaults in migration 039. The bell
#: rings by default; nothing LEAVES the building unless somebody opts in.
DEFAULT_MIN_SEVERITY = "high"
DEFAULT_COOLDOWN_MINUTES = 60

#: Who gets a bell row. Owners and admins are accountable for the fleet; filing
#: the same alert for every read-only member would train everyone to ignore it.
NOTIFY_ROLES: Sequence[str] = ("owner", "admin")

#: Resource addresses quoted in the bell body. Five is enough to recognise the
#: incident without turning a notification into a spreadsheet.
BELL_SAMPLE_LIMIT = 5

#: Sandbox prefix shown in the alert title. Eight characters identifies almost
#: every workspace while staying legible inside a badge-sized headline.
TITLE_WORKSPACE_CHARS = 8

#: Webhook wire identity. Event name is stable API: receivers branch on it.
WEBHOOK_EVENT_NAME = "drift.detected"
WEBHOOK_TIMESTAMP_HEADER = "X-IACGenie-Timestamp"
WEBHOOK_SIGNATURE_HEADER = "X-IACGenie-Signature"
WEBHOOK_USER_AGENT = "IaCGenie-Drift-Notifier/1.0"

#: Delivery timeout, seconds. SHORT on purpose: this runs inside a worker whose
#: next scheduled sweep does not care about a receiver that has stopped listening.
WEBHOOK_TIMEOUT_SECONDS = 10.0

#: Attempts for the webhook POST. ONE retry, because a transient blip during a
#: deploy is common and a permanently dead receiver must not stall the lane.
WEBHOOK_ATTEMPTS = 2
WEBHOOK_RETRY_BACKOFF_SECONDS = 1.0

#: Chat-channel wire constants (P5.5). Slack and Teams share the transport and
#: differ in dialect: Slack speaks BLOCK KIT, Teams speaks MESSAGECARD.
SLACK_USER_AGENT = "IaCGenie-Drift-Notifier/1.0 (+slack)"
TEAMS_USER_AGENT = "IaCGenie-Drift-Notifier/1.0 (+teams)"

#: Slack caps a ``plain_text`` header at 150 characters and a section at ~3000;
#: clipping HERE keeps a hostile resource address from making the whole POST
#: invalid (Slack rejects the message outright, taking the alert with it).
SLACK_TITLE_LIMIT = 150
SLACK_SECTION_LIMIT = 2500

#: Accent colours for the Teams MessageCard, hottest first. Six hex digits, no
#: '#' - the connector rejects a prefixed value.
TEAM_THEME_COLORS: Mapping[str, str] = {
    "critical": "B22222",
    "high": "D2691E",
    "medium": "DAA520",
    "low": "5F6AE0",
}
TEAM_DEFAULT_THEME_COLOR = "808080"

#: Prefix emoji per severity, so the headline is readable at thumbnail size.
SEVERITY_EMOJI: Mapping[str, str] = {
    "critical": ":rotating_light:",
    "high": ":fire:",
    "medium": ":warning:",
    "low": ":eyes:",
}

#: Substituted for every character AFTER the host when a chat URL is echoed into
#: a log line or the delivery ledger. Incoming-webhook URLs ARE credentials - the
#: token is the path - so copying one verbatim into a table operators browse (or
#: into stdout, which is usually shipped somewhere wider) would be handing out a
#: pen to anyone who can post as the platform.
CHAT_URL_MASK = "***"

#: Sentinel for the workspace-level settings row (migration 039).
WORKSPACE_SCOPE_SENTINEL = ""


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

_SETTING_COLUMNS = (
    "id",
    "workspace_id",
    "project_id",
    "notify_bell",
    "email_enabled",
    "email_recipients",
    "webhook_enabled",
    "webhook_url",
    "webhook_secret",
    "slack_enabled",
    "slack_webhook_url",
    "teams_enabled",
    "teams_webhook_url",
    "min_severity",
    "cooldown_minutes",
)

_SELECT_SETTINGS_SQL = (
    "SELECT " + ", ".join(_SETTING_COLUMNS) + " FROM drift_alert_settings "
    "WHERE workspace_id = %(workspace_id)s AND project_id = %(project_id)s"
)

_LAST_DELIVERY_SQL = (
    "SELECT MAX(created_at) AS last_sent FROM drift_alert_deliveries "
    "WHERE workspace_id = %(workspace_id)s AND status = 'sent'"
)

#: ``org_id`` (T1 mission B-5, migration 042 classifies ``notifications`` as a
#: HYBRID table: COALESCE(project-org, user-org)) is resolved once per dispatch
#: from the event's project and stamped here. A row that cannot name its org is
#: still written (visibility equals today's behaviour) rather than silently
#: omitted - the dispatcher logs the unattributed case instead.
_INSERT_NOTIFICATION_SQL = (
    "INSERT INTO notifications (id, user_id, kind, severity, title, body, "
    "workspace_id, project_id, drift_event_id, read_at, created_at, updated_at, org_id) "
    "VALUES (%(id)s, %(user_id)s, %(kind)s, %(severity)s, %(title)s, %(body)s, "
    "%(workspace_id)s, %(project_id)s, %(drift_event_id)s, NULL, %(created_at)s, "
    "%(created_at)s, %(org_id)s)"
)

#: T4: the bell receipt for a COMMISSIONED proposal - the same columns as
#: :data:`_INSERT_NOTIFICATION_SQL` in the same order, plus ``proposal_id``
#: (migration 056) linking the row to the ``remediation_proposals`` row it
#: announces. ``kind='proposal_created'`` rides the vocabulary 039 reserved
#: for producers beyond drift detection.
_INSERT_PROPOSAL_NOTIFICATION_SQL = (
    "INSERT INTO notifications (id, user_id, kind, severity, title, body, "
    "workspace_id, project_id, drift_event_id, read_at, created_at, updated_at, "
    "org_id, proposal_id) "
    "VALUES (%(id)s, %(user_id)s, %(kind)s, %(severity)s, %(title)s, %(body)s, "
    "%(workspace_id)s, %(project_id)s, %(drift_event_id)s, NULL, %(created_at)s, "
    "%(created_at)s, %(org_id)s, %(proposal_id)s)"
)

#: Adjacent write hygiene (T1 mission Risks #7): ``drift_alert_deliveries`` is a
#: 042-scoped table like the notifications insert above, so the same stamping
#: applies. Deliberately NOT extended to cm_bindings/cm_runs (out of scope).
_INSERT_DELIVERY_SQL = (
    "INSERT INTO drift_alert_deliveries (id, workspace_id, project_id, channel, "
    "target, event_ids, status, detail, created_at, org_id) VALUES (%(id)s, "
    "%(workspace_id)s, %(project_id)s, %(channel)s, %(target)s, %(event_ids)s, "
    "%(status)s, %(detail)s, %(created_at)s, %(org_id)s)"
)

#: T1 mission B-4: bell recipients are MEMBERS OF THE EVENT'S PROJECT holding
#: owner/admin, plus the project creator (counted as owner). The previous shape
#: notified EVERY active owner/admin on the platform - a cross-tenant leak that
#: rang other orgs' bells for this org's drift. Columns chosen to exist in BOTH
#: the migration-0001 schema and the adapter's table definition (Correction #5:
#: ``team_members.status`` vs ``is_active`` is disputed, so neither is used).
_NOTIFY_USERS_SQL = (
    "SELECT DISTINCT m.user_id AS id "
    "FROM team_members m JOIN users u ON u.id = m.user_id "
    "WHERE m.project_id = %(project_id)s "
    "AND LOWER(m.role) IN ('owner', 'admin') AND u.is_active "
    "UNION "
    "SELECT p.user_id AS id "
    "FROM projects p JOIN users u ON u.id = p.user_id "
    "WHERE p.id = %(project_id)s AND u.is_active"
)

#: Columns fetched for one scan's events - the SUBSET an alert needs. Deliberately
#: narrower than ``routers/drift._EVENT_COLUMNS``: an alarm quotes what moved and
#: when, it does not ship the whole ledger row down the pipe.
_EVENT_ALERT_COLUMNS = (
    "id",
    "workspace_id",
    "project_id",
    "source",
    "resource_address",
    "action",
    "severity",
    "status",
    "detected_at",
)

_FETCH_EVENTS_FOR_SCAN_SQL = (
    "SELECT " + ", ".join(_EVENT_ALERT_COLUMNS) + " FROM drift_events "
    "WHERE scan_id = %(scan_id)s ORDER BY detected_at DESC, id"
)


# ---------------------------------------------------------------------------
# Small pure helpers (unit-testable without a database)
# ---------------------------------------------------------------------------


def _rank(severity: Any) -> int:
    """Numeric rank of a severity label; unknown labels rank BELOW ``low``."""
    return int(SEVERITY_RANK.get(str(severity or "").strip().lower(), -1))


def _max_severity(events: Iterable[Mapping[str, Any]]) -> str:
    """Loudest severity present in a batch (``medium`` when nothing recognisable).

    Mirrors :data:`services.drift.events.DEFAULT_SEVERITY`: an empty or wholly
    unlabeled batch is the honest middle, never silence dressed up as 'low'.
    """
    loudest = ""
    loudest_rank = -1
    for event in events or ():
        label = str(event.get("severity") or "").strip().lower()
        rank = _rank(label)
        if rank > loudest_rank:
            loudest, loudest_rank = label, rank
    return loudest or "medium"


def _text(value: Any, limit: Optional[int] = None) -> str:
    """Stringify a driver cell (bytes included) and optionally clip it."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    text = str(value).strip()
    if limit is not None and len(text) > limit:
        return f"{text[:limit].rstrip()}…"
    return text


def _sample_addresses(events: Sequence[Mapping[str, Any]], limit: int = BELL_SAMPLE_LIMIT) -> List[str]:
    """Up to ``limit`` resource addresses, aggregate rows labelled honestly."""
    samples: List[str] = []
    for event in events:
        label = _text(event.get("resource_address")) or "(aggregate)"
        if label not in samples:
            samples.append(label)
        if len(samples) >= limit:
            break
    return samples


def _render_alert_html(events: Sequence[Mapping[str, Any]]) -> str:
    """Inline HTML table for the email body - no new Jinja template files.

    Values are escaped: a resource address is attacker-influenced text (names
    come from cloud APIs) and embedding it raw in HTML would be an XSS hole in
    the operator's own mailbox.
    """
    from html import escape

    rows = "".join(
        "<tr>"
        f"<td>{escape(_text(event.get('resource_address')) or '(aggregate)')}</td>"
        f"<td>{escape(_text(event.get('action')))}</td>"
        f"<td>{escape(_text(event.get('severity')))}</td>"
        f"<td>{escape(_text(_iso(event.get('detected_at'))))}</td>"
        "</tr>"
        for event in events
    )
    return (
        "<html><body>"
        f"<p>IaC Genie detected {len(events)} drift event(s).</p>"
        "<table border=\"1\" cellpadding=\"6\" cellspacing=\"0\">"
        "<thead><tr><th>Resource</th><th>Action</th><th>Severity</th>"
        "<th>Detected at</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
        "<p>Triage them in the Drift Inbox.</p>"
        "</body></html>"
    )


def _iso(moment: Any) -> str:
    """ISO-8601 for a driver timestamp, or '' when it is not one."""
    parsed = _as_utc(moment)
    return parsed.isoformat() if parsed is not None else ""


# ---------------------------------------------------------------------------
# Adapter plumbing (duck-typed, tolerant of sync and async verbs)
# ---------------------------------------------------------------------------


async def _read(db: Any, sql: str, params: Dict[str, Any]) -> List[Any]:
    """Run a READ through whichever verb the adapter exposes (may raise)."""
    runner = getattr(db, "execute_query", None) or getattr(db, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return _rows(result)


async def _write(db: Any, sql: str, params: Dict[str, Any]) -> None:
    """Run a WRITE through whichever verb the adapter exposes (may raise)."""
    runner = getattr(db, "execute_command", None) or getattr(db, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_command nor execute_query")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        await result


# ---------------------------------------------------------------------------
# Outcome shaping
# ---------------------------------------------------------------------------


def _outcome(dispatched: bool, channels: Dict[str, Any], reason: Optional[str]) -> Dict[str, Any]:
    """The dispatcher's return shape - always the same three keys."""
    return {"dispatched": bool(dispatched), "channels": channels, "reason": reason}


def _channel_result(channel: str, status: str, *, target: str = "", detail: str = "") -> Dict[str, Any]:
    """Per-channel outcome echoed to callers and mirrored in the ledger."""
    return {"channel": channel, "status": status, "target": target, "detail": detail}


# ---------------------------------------------------------------------------
# Settings + cooldown
# ---------------------------------------------------------------------------


def _defaults() -> Dict[str, Any]:
    """Conservative posture when no row exists (DDL defaults, migration 039)."""
    return {
        "id": None,
        "workspace_id": None,
        "project_id": WORKSPACE_SCOPE_SENTINEL,
        "notify_bell": True,
        "email_enabled": False,
        "email_recipients": None,
        "webhook_enabled": False,
        "webhook_url": None,
        "webhook_secret": None,
        # P5.5 chat channels: OFF and EMPTY like every other outbound channel.
        "slack_enabled": False,
        "slack_webhook_url": None,
        "teams_enabled": False,
        "teams_webhook_url": None,
        "min_severity": DEFAULT_MIN_SEVERITY,
        "cooldown_minutes": DEFAULT_COOLDOWN_MINUTES,
    }


async def _load_settings(db: Any, workspace_id: str, project_id: Optional[str]) -> Dict[str, Any]:
    """Effective alert policy: PROJECT row ?? WORKSPACE row ?? defaults.

    Two lookups rather than one ``IN`` clause, because precedence is the whole
    point: a project that configured its own thresholds must win over the
    workspace default inherited by every other project.
    """
    read = _row_mapper(_SETTING_COLUMNS)
    scoped = str(project_id or "").strip()

    rows = _rows(await _read(db, _SELECT_SETTINGS_SQL, {
        "workspace_id": workspace_id,
        "project_id": scoped,
    }))
    if not rows and scoped and scoped != WORKSPACE_SCOPE_SENTINEL:
        rows = _rows(await _read(db, _SELECT_SETTINGS_SQL, {
            "workspace_id": workspace_id,
            "project_id": WORKSPACE_SCOPE_SENTINEL,
        }))

    settings = _defaults()
    if rows:
        stored = read(rows[0])
        for key, value in stored.items():
            if value is not None:
                settings[key] = value
    return settings


def _recipients(email_recipients: Any) -> List[str]:
    """Split a comma-separated recipient cell into trimmed, non-empty tokens."""
    raw = _text(email_recipients)
    if not raw:
        return []
    return [chunk.strip() for chunk in raw.split(",") if chunk.strip()]


async def _last_successful_delivery(db: Any, workspace_id: str) -> Optional[datetime]:
    """Newest ``sent`` delivery for this workspace, or ``None``."""
    rows = await _read(
        db,
        _LAST_DELIVERY_SQL,
        {"workspace_id": workspace_id},
    )
    if not rows:
        return None
    return _as_utc(_row_mapper(("last_sent",))(rows[0]).get("last_sent"))


def _in_cooldown(last_sent: Optional[datetime], cooldown_minutes: Any) -> bool:
    """True when the newest successful alert is younger than the cooldown."""
    if last_sent is None:
        return False
    try:
        window = float(cooldown_minutes)
    except (TypeError, ValueError):
        window = float(DEFAULT_COOLDOWN_MINUTES)
    if window <= 0:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=window)
    return last_sent >= cutoff


# ---------------------------------------------------------------------------
# Receipt book
# ---------------------------------------------------------------------------


async def _log_delivery(
    db: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    channel: str,
    target: str,
    event_ids: Sequence[str],
    status: str,
    detail: str,
    created_at: datetime,
    org_id: Optional[str] = None,
) -> None:
    """Append one delivery row. Best effort: a broken ledger is logged, not fatal."""
    try:
        await _write(
            db,
            _INSERT_DELIVERY_SQL,
            {
                "id": uuid.uuid4().hex,
                "workspace_id": workspace_id,
                "project_id": project_id or None,
                "channel": channel,
                "target": target or None,
                "event_ids": json.dumps([str(ident) for ident in event_ids]),
                "status": status,
                "detail": detail or None,
                "created_at": created_at,
                "org_id": org_id or None,
            },
        )
    except Exception as exc:  # noqa: BLE001 - the receipt book must not kill the alert
        logger.warning("drift alert delivery log failed (%s/%s): %s", channel, status, exc)


# ---------------------------------------------------------------------------
# Channel: bell (in-app notifications)
# ---------------------------------------------------------------------------


def _alert_title(workspace_id: str) -> str:
    """Short headline naming the sandbox, clipped rather than overflowing."""
    return f"Drift detected in {_text(workspace_id, TITLE_WORKSPACE_CHARS)}"


def _alert_body(events: Sequence[Mapping[str, Any]], workspace_id: str) -> str:
    """Plain-text summary: count, loudest severity, sample addresses, moment."""
    moments = [stamp for stamp in (_as_utc(event.get("detected_at")) for event in events) if stamp]
    detected = max(moments).isoformat() if moments else ""
    samples = "; ".join(_sample_addresses(events)) or "(aggregate)"
    return (
        f"{len(events)} event(s) at maximum severity '{_max_severity(events)}' "
        f"in {workspace_id}. Affected: {samples}. Detected at {detected or 'unknown'}."
    )


async def _deliver_bell(
    db: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    created_at: datetime,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Insert one ``notifications`` row per PROJECT owner/admin (T1 mission B-4).

    The audience is the event's project managers - members with owner/admin role
    plus the project creator - NEVER every active owner/admin on the platform:
    a platform-wide fan-out rings other tenants' bells for this org's drift.
    An event with no project has no provable audience, so it is an HONEST SKIP
    (``detail="no_project"``), never a fallback to the platform roster. Never
    raises.
    """
    if not bool(settings.get("notify_bell")):
        # Opted out: nothing to record. Writing a skip row per scan for a
        # workspace that never enabled the bell would drown the ledger.
        return _channel_result(CHANNEL_BELL, DELIVERY_SKIPPED, detail="bell_disabled")

    scoped_project = _text(project_id)
    if not scoped_project:
        # No project => no membership to consult => nobody may be notified.
        # Recorded as a skip so the ledger says WHY the bell stayed quiet.
        return _channel_result(CHANNEL_BELL, DELIVERY_SKIPPED, detail="no_project")

    title = _alert_title(workspace_id)
    body = _alert_body(events, workspace_id)
    severity = _max_severity(events)
    first_event = str(events[0].get("id") or "") if events else ""

    delivered = 0
    failures = 0
    try:
        rows = await _read(db, _NOTIFY_USERS_SQL, {"project_id": scoped_project})
        mapper = _row_mapper(("id",))
        for row in rows:
            user_id = _text(mapper(row).get("id"))
            if not user_id:
                continue
            try:
                await _write(
                    db,
                    _INSERT_NOTIFICATION_SQL,
                    {
                        "id": uuid.uuid4().hex,
                        "user_id": user_id,
                        "kind": "drift_alert",
                        "severity": severity,
                        "title": title,
                        "body": body,
                        "workspace_id": workspace_id,
                        "project_id": project_id or None,
                        "drift_event_id": first_event or None,
                        "created_at": created_at,
                        "org_id": org_id or None,
                    },
                )
                delivered += 1
            except Exception as exc:  # noqa: BLE001 - one bad recipient is not a outage
                failures += 1
                logger.warning("drift bell notification failed for %s: %s", user_id, exc)
    except Exception as exc:  # noqa: BLE001 - the lane outranks its own alarm
        logger.warning("drift bell fan-out failed for %s: %s", workspace_id, exc)
        await _log_delivery(
            db,
            workspace_id=workspace_id,
            project_id=project_id,
            channel=CHANNEL_BELL,
            target="",
            event_ids=_event_ids(events),
            status=DELIVERY_FAILED,
            detail=str(exc)[:500],
            created_at=created_at,
            org_id=org_id,
        )
        return _channel_result(
            CHANNEL_BELL, DELIVERY_FAILED, detail=str(exc)[:200] or "bell_lookup_failed"
        )

    status = DELIVERY_SENT if delivered else DELIVERY_SKIPPED
    detail = (
        f"{delivered} recipient(s)"
        if delivered
        else ("no_active_managers" if not failures else "bell_insert_failed")
    )
    await _log_delivery(
        db,
        workspace_id=workspace_id,
        project_id=project_id,
        channel=CHANNEL_BELL,
        target=str(delivered),
        event_ids=_event_ids(events),
        status=status,
        detail=detail,
        created_at=created_at,
        org_id=org_id,
    )
    return _channel_result(CHANNEL_BELL, status, target=str(delivered), detail=detail)


def _event_ids(events: Sequence[Mapping[str, Any]]) -> List[str]:
    """Event ids for the receipt book, blanks dropped."""
    return [str(event.get("id")) for event in events if str(event.get("id") or "").strip()]


# ---------------------------------------------------------------------------
# Bell receipt: commissioned proposals (kanban T4)
# ---------------------------------------------------------------------------

#: The honest headline a proposal receipt wears: the row exists and the draft
#: is QUEUED - not "proposed", not "ready": drafting has not happened yet.
PROPOSAL_NOTIFICATION_TITLE = "Remediation proposal commissioned — drafting queued"


async def emit_proposal_notification(
    db: Any,
    *,
    project_id: Optional[str],
    proposal_id: str,
    drift_event_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    org_id: Optional[str] = None,
) -> int:
    """Ring the project's bell once per owner/admin: a draft was commissioned.

    Bell-channel ONLY, and deliberately NOT the alert pipeline: a proposal
    receipt is a workflow courtesy, not an alarm - no severity floor, no
    cooldown, no email/webhook/chat fan-out, no ``drift_alert_deliveries``
    row. The audience is the SAME membership proof as :func:`_deliver_bell`
    (:data:`_NOTIFY_USERS_SQL`: project owner/admins plus the creator) - never
    the platform roster. NEVER raises (dispatcher doctrine): the persisted row
    and the queued draft are the facts; the bell is a courtesy on top, and a
    dead store must not retroactively fail the commission. Returns the number
    of notification rows written (0 when nothing could be proven or written).
    """
    scoped_project = _text(project_id)
    if not scoped_project:
        # No project => no membership to consult => nobody may be notified.
        return 0

    if not org_id:
        # B-5 doctrine: an unattributed row is still WRITTEN (visibility equals
        # today's behaviour); the case is logged, never silently omitted.
        logger.warning(
            "proposal_created notification for project '%s' could not resolve "
            "an org; rows will be unattributed",
            scoped_project,
        )

    event_id = _text(drift_event_id)
    body = f"Proposal {_text(proposal_id)} commissioned for project {scoped_project}."
    if event_id:
        body += f" Addresses drift event {event_id}."
    created_at = datetime.now(timezone.utc)

    delivered = 0
    try:
        rows = await _read(db, _NOTIFY_USERS_SQL, {"project_id": scoped_project})
        mapper = _row_mapper(("id",))
        for row in rows:
            user_id = _text(mapper(row).get("id"))
            if not user_id:
                continue
            try:
                await _write(
                    db,
                    _INSERT_PROPOSAL_NOTIFICATION_SQL,
                    {
                        "id": uuid.uuid4().hex,
                        "user_id": user_id,
                        "kind": "proposal_created",
                        "severity": "info",
                        "title": PROPOSAL_NOTIFICATION_TITLE,
                        "body": body,
                        "workspace_id": workspace_id or None,
                        "project_id": scoped_project,
                        "drift_event_id": event_id or None,
                        "created_at": created_at,
                        "org_id": org_id or None,
                        "proposal_id": _text(proposal_id) or None,
                    },
                )
                delivered += 1
            except Exception as exc:  # noqa: BLE001 - one bad recipient is not an outage
                logger.warning("proposal_created notification failed for %s: %s", user_id, exc)
    except Exception as exc:  # noqa: BLE001 - the lane outranks its own receipt
        logger.warning("proposal_created bell fan-out failed for %s: %s", scoped_project, exc)
    return delivered


# ---------------------------------------------------------------------------
# Channel: email (SMTP2GO)
# ---------------------------------------------------------------------------


async def _deliver_email(
    db: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    created_at: datetime,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Mail every configured recipient. Never raises."""
    if not bool(settings.get("email_enabled")):
        return _channel_result(CHANNEL_EMAIL, DELIVERY_SKIPPED, detail="email_disabled")

    recipients = _recipients(settings.get("email_recipients"))
    if not recipients:
        return _channel_result(
            CHANNEL_EMAIL, DELIVERY_SKIPPED, detail="email_recipients_empty"
        )

    severity = _max_severity(events)
    subject = f"[IaC Genie] Drift alert — {len(events)} event(s), max severity {severity}"
    html = _render_alert_html(events)

    try:
        # Imported LAZILY: the module instantiates a service (and reads env) at
        # import time, and the drift lane must not pay for email it never sends.
        from services.smtp2go_email_service import get_smtp2go_email_service

        service = await get_smtp2go_email_service()
        if not service.is_configured():
            await _log_delivery(
                db,
                workspace_id=workspace_id,
                project_id=project_id,
                channel=CHANNEL_EMAIL,
                target=",".join(recipients),
                event_ids=_event_ids(events),
                status=DELIVERY_SKIPPED,
                detail="smtp2go_not_configured",
                created_at=created_at,
                org_id=org_id,
            )
            return _channel_result(
                CHANNEL_EMAIL,
                DELIVERY_SKIPPED,
                target=",".join(recipients),
                detail="smtp2go_not_configured",
            )

        results = await asyncio.gather(
            *[service.send_email(to, subject, html) for to in recipients],
            return_exceptions=True,
        )
    except Exception as exc:  # noqa: BLE001 - a dead mail provider is not a fault
        logger.warning("drift alert email failed for %s: %s", workspace_id, exc)
        await _log_delivery(
            db,
            workspace_id=workspace_id,
            project_id=project_id,
            channel=CHANNEL_EMAIL,
            target=",".join(recipients),
            event_ids=_event_ids(events),
            status=DELIVERY_FAILED,
            detail=str(exc)[:500],
            created_at=created_at,
            org_id=org_id,
        )
        return _channel_result(
            CHANNEL_EMAIL, DELIVERY_FAILED, target=",".join(recipients), detail=str(exc)[:200]
        )

    sent = sum(1 for result in results if _email_ok(result))
    failed = len(results) - sent
    status = DELIVERY_SENT if sent else DELIVERY_FAILED
    detail = f"{sent}/{len(recipients)} delivered"
    if failed:
        detail = f"{detail} ({failed} failed)"
    await _log_delivery(
        db,
        workspace_id=workspace_id,
        project_id=project_id,
        channel=CHANNEL_EMAIL,
        target=",".join(recipients),
        event_ids=_event_ids(events),
        status=status,
        detail=detail,
        created_at=created_at,
        org_id=org_id,
    )
    return _channel_result(
        CHANNEL_EMAIL, status, target=",".join(recipients), detail=detail
    )


def _email_ok(result: Any) -> bool:
    """Did one send succeed? Exceptions and ``success=False`` both mean no."""
    if isinstance(result, BaseException):
        return False
    return bool(getattr(result, "success", False))


# ---------------------------------------------------------------------------
# Channel: outbound webhook (HMAC-signed)
# ---------------------------------------------------------------------------


def _sign_webhook(secret: str, timestamp: str, raw_body: str) -> str:
    """``sha256=<hex>`` over ``{timestamp}.{body}`` (cf. webhook_service)."""
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{raw_body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def _webhook_payload(
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """The documented ``drift.detected`` body (stable contract for receivers)."""
    return {
        "event": WEBHOOK_EVENT_NAME,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "max_severity": _max_severity(events),
        "event_count": len(events),
        "events": [
            {
                "id": _text(event.get("id")),
                "resource_address": event.get("resource_address"),
                "action": event.get("action"),
                "severity": _text(event.get("severity")),
                "detected_at": _iso(event.get("detected_at")),
            }
            for event in events
        ],
    }


def _webhook_headers(secret: str, raw_body: str) -> Dict[str, str]:
    """Delivery headers for ONE attempt; the signature is rebuilt every time.

    The timestamp is INSIDE the signed material, so re-using a stale header would
    certify a moment that has already passed - a receiver enforcing freshness
    would rightly reject it.
    """
    headers = {"Content-Type": "application/json", "User-Agent": WEBHOOK_USER_AGENT}
    if secret:
        timestamp = str(int(datetime.now(timezone.utc).timestamp()))
        headers[WEBHOOK_TIMESTAMP_HEADER] = timestamp
        headers[WEBHOOK_SIGNATURE_HEADER] = _sign_webhook(secret, timestamp, raw_body)
    return headers


async def _post_json_with_retry(
    url: str,
    raw_body: str,
    headers_for_attempt: Callable[[int], Dict[str, str]],
) -> Tuple[int, str]:
    """POST ``raw_body`` to ``url``, retrying ONCE; returns ``(status_code, detail)``.

    ONE retry, because a transient blip during a deploy is common and a
    permanently dead receiver must not stall the lane. Only 5xx and transport
    faults repeat: a 4xx is a permanent statement about OUR payload and burning a
    receiver's patience with it buys nothing.

    Shared by the generic webhook AND both chat channels so the retry policy has
    exactly one home - three copies of a loop is how "identical to the existing
    channels" quietly stops being true.
    """
    import httpx  # local import: the drift lane must not import HTTP at module load

    status_code = 0
    detail = ""
    for attempt in range(WEBHOOK_ATTEMPTS):
        try:
            async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    url, content=raw_body, headers=headers_for_attempt(attempt)
                )
            status_code = int(getattr(response, "status_code", 0) or 0)
            detail = f"HTTP {status_code}"
            if 200 <= status_code < 300:
                return status_code, detail
            if status_code < 500 or attempt + 1 >= WEBHOOK_ATTEMPTS:
                return status_code, detail
        except Exception as exc:  # noqa: BLE001 - an unreachable receiver is data
            detail = str(exc)[:200] or "transport_error"
            if attempt + 1 >= WEBHOOK_ATTEMPTS:
                return status_code, detail
        await asyncio.sleep(WEBHOOK_RETRY_BACKOFF_SECONDS)
    return status_code, detail


async def _deliver_webhook(
    db: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    created_at: datetime,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    """POST the signed payload, retrying ONCE. Scheme validation lives upstream."""
    if not bool(settings.get("webhook_enabled")):
        return _channel_result(CHANNEL_WEBHOOK, DELIVERY_SKIPPED, detail="webhook_disabled")

    url = _text(settings.get("webhook_url"))
    if not url:
        return _channel_result(CHANNEL_WEBHOOK, DELIVERY_SKIPPED, detail="webhook_url_unset")

    raw_body = json.dumps(
        _webhook_payload(
            workspace_id=workspace_id,
            project_id=project_id,
            events=events,
        ),
        separators=(",", ":"),
        sort_keys=True,
    )
    secret = _text(settings.get("webhook_secret"))

    status_code, detail = await _post_json_with_retry(
        url, raw_body, lambda _attempt: _webhook_headers(secret, raw_body)
    )
    if 200 <= status_code < 300:
        await _log_delivery(
            db,
            workspace_id=workspace_id,
            project_id=project_id,
            channel=CHANNEL_WEBHOOK,
            target=url,
            event_ids=_event_ids(events),
            status=DELIVERY_SENT,
            detail=detail,
            created_at=created_at,
            org_id=org_id,
        )
        return _channel_result(CHANNEL_WEBHOOK, DELIVERY_SENT, target=url, detail=detail)

    logger.warning("drift alert webhook to %s failed: %s", url, detail)
    await _log_delivery(
        db,
        workspace_id=workspace_id,
        project_id=project_id,
        channel=CHANNEL_WEBHOOK,
        target=url,
        event_ids=_event_ids(events),
        status=DELIVERY_FAILED,
        detail=detail[:500],
        created_at=created_at,
        org_id=org_id,
    )
    return _channel_result(CHANNEL_WEBHOOK, DELIVERY_FAILED, target=url, detail=detail[:200])


# ---------------------------------------------------------------------------
# Channels: Slack + Teams chat webhooks (P5.5, migration 047)
# ---------------------------------------------------------------------------


def _clip(value: Any, limit: int) -> str:
    """Clip to ``limit`` characters, MARKING the cut rather than hiding it.

    Providers reject oversized blocks/cards outright, so truncation is not polish
    here - it is the difference between a shortened alert and no alert at all.
    """
    text_value = str(value or "").strip()
    if len(text_value) <= limit:
        return text_value
    return f"{text_value[: max(0, limit - 1)].rstrip()}\u2026"


def mask_chat_url(url: Any) -> str:
    """Reduce a chat webhook URL to scheme + host, masking everything after it.

    Slack and Teams incoming-webhook URLs are CREDENTIALS: the token that authorises
    posting as the platform lives in the path. Echoing one verbatim into a log line
    (usually shipped somewhere wider) or into ``drift_alert_deliveries.target``
    (browsable by every admin) would publish that pen. Host is kept because "did it
    reach hooks.slack.com?" is the question the ledger exists to answer.

    PUBLIC on purpose: :mod:`routers.notifications` renders the SAME mask when it
    echoes a stored URL back to a browser, and two spellings of one mask would be
    two things to maintain (and a chance for the API to disagree with the ledger).
    """
    candidate = _text(url)
    if not candidate:
        return ""
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return CHAT_URL_MASK
    if not parsed.netloc:
        return CHAT_URL_MASK
    return f"{parsed.scheme}://{parsed.netloc}/{CHAT_URL_MASK}"


def _slack_escape(value: Any) -> str:
    """Neutralise mrkdwn control characters in attacker-influenced text.

    Resource addresses arrive from cloud APIs, not from us; unescaped ``<...>``
    would let a crafted address smuggle a link (or a mention) into somebody's
    Slack client.
    """
    return str(value or "").replace("&", "\\&").replace("<", "\\<").replace(">", "\\>")


def _slack_payload(
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Block Kit message for one drift batch (plus a plain-text ``text`` fallback).

    ``text`` is not decoration: legacy clients, accessibility layers and forwarded
    copies read ONLY that field, so an alert that exists purely as blocks is an
    alert half its readers never see.
    """
    severity = _max_severity(events)
    emoji = SEVERITY_EMOJI.get(severity, "")
    heading = _clip(f"{emoji} {_alert_title(workspace_id)}".strip(), SLACK_TITLE_LIMIT)
    moments = [stamp for stamp in (_as_utc(event.get("detected_at")) for event in events) if stamp]
    detected = max(moments).isoformat() if moments else ""

    samples = [
        "- "
        + _slack_escape(_text(event.get("resource_address")) or "(aggregate)")
        + f" \u00b7 {_slack_escape(_text(event.get('action')))}"
        + f" \u00b7 {_slack_escape(_text(event.get('severity'))) or 'unlabelled'}"
        for event in list(events)[:BELL_SAMPLE_LIMIT]
    ]
    remaining = len(events) - len(samples)
    if remaining > 0:
        samples.append(f"_\u2026 and {remaining} more \u2014 see the Drift Inbox_")
    body = "\n".join(samples) or "_no sampled resources_"

    return {
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": heading, "emoji": True}},
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Workspace*\n{_slack_escape(workspace_id)}"},
                    {
                        "type": "mrkdwn",
                        "text": f"*Project*\n{_slack_escape(project_id) or '(workspace)'}",
                    },
                    {"type": "mrkdwn", "text": f"*Max severity*\n{severity}"},
                    {"type": "mrkdwn", "text": f"*Events*\n{len(events)}"},
                ],
            },
            {"type": "divider"},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": _clip(body, SLACK_SECTION_LIMIT)},
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": _clip(
                            f"IaC Genie \u00b7 drift.detected \u00b7 detected at {detected or 'unknown'}",
                            SLACK_SECTION_LIMIT,
                        ),
                    }
                ],
            },
        ],
        "text": _alert_body(events, workspace_id),
    }


def _teams_payload(
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """MessageCard for one drift batch - the dialect Teams webhooks still accept.

    Markdown rendering is deliberately LEFT OFF (no ``"markdown": true``): the
    connector expands markup in ``text`` and facts, and a resource address is
    attacker-influenced text. Plain text reads just as well inside a card and
    cannot smuggle formatting or a link into somebody's chat.
    """
    severity = _max_severity(events)
    samples = _sample_addresses(events)
    moments = [stamp for stamp in (_as_utc(event.get("detected_at")) for event in events) if stamp]
    detected = max(moments).isoformat() if moments else ""
    body = _alert_body(events, workspace_id)

    return {
        "@type": "MessageCard",
        "@context": "https://schema.org/extensions",
        "themeColor": TEAM_THEME_COLORS.get(severity, TEAM_DEFAULT_THEME_COLOR),
        "summary": _clip(f"[IaC Genie] {body}", 1000),
        "title": _alert_title(workspace_id),
        "text": body,
        "sections": [
            {
                "activityTitle": _alert_title(workspace_id),
                "activitySubtitle": f"{len(events)} event(s) at maximum severity '{severity}'",
                "facts": [
                    {"name": "Workspace", "value": _clip(workspace_id, 200)},
                    {"name": "Project", "value": _clip(project_id or "(workspace)", 200)},
                    {"name": "Maximum severity", "value": severity},
                    {"name": "Affected", "value": _clip("; ".join(samples) or "(aggregate)", 500)},
                    {"name": "Detected at", "value": detected or "unknown"},
                ],
            }
        ],
    }


async def _deliver_chat(
    db: Any,
    *,
    channel: str,
    enabled: Any,
    disabled_detail: str,
    url: str,
    url_unset_detail: str,
    payload: Mapping[str, Any],
    user_agent: str,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
    created_at: datetime,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Deliver ONE chat-provider alert; the gate and the receipt match the webhook's.

    Enabled-flag first, URL second, NETWORK third - so "switched off", "switched on
    but unconfigured" and "the provider said no" remain three distinguishable rows
    in ``drift_alert_deliveries`` instead of collapsing into one shrug. Severity
    flooring and cooldown are NOT re-implemented here: they happen once, upstream,
    in :func:`dispatch_drift_alerts`, which is exactly why every channel obeys them
    identically.
    """
    if not bool(enabled):
        return _channel_result(channel, DELIVERY_SKIPPED, detail=disabled_detail)
    if not url:
        return _channel_result(channel, DELIVERY_SKIPPED, detail=url_unset_detail)

    raw_body = json.dumps(dict(payload), separators=(",", ":"), sort_keys=True)
    target = mask_chat_url(url)

    status_code, detail = await _post_json_with_retry(
        url,
        raw_body,
        lambda _attempt: {"Content-Type": "application/json", "User-Agent": user_agent},
    )
    if 200 <= status_code < 300:
        await _log_delivery(
            db,
            workspace_id=workspace_id,
            project_id=project_id,
            channel=channel,
            target=target,
            event_ids=_event_ids(events),
            status=DELIVERY_SENT,
            detail=detail,
            created_at=created_at,
            org_id=org_id,
        )
        return _channel_result(channel, DELIVERY_SENT, target=target, detail=detail)

    logger.warning("drift alert %s delivery to %s failed: %s", channel, target, detail)
    await _log_delivery(
        db,
        workspace_id=workspace_id,
        project_id=project_id,
        channel=channel,
        target=target,
        event_ids=_event_ids(events),
        status=DELIVERY_FAILED,
        detail=detail[:500],
        created_at=created_at,
        org_id=org_id,
    )
    return _channel_result(channel, DELIVERY_FAILED, target=target, detail=detail[:200])


async def _deliver_slack(
    db: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    created_at: datetime,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Post a Block Kit alert to a Slack incoming webhook. Never raises."""
    return await _deliver_chat(
        db,
        channel=CHANNEL_SLACK,
        enabled=settings.get("slack_enabled"),
        disabled_detail="slack_disabled",
        url=_text(settings.get("slack_webhook_url")),
        url_unset_detail="slack_webhook_url_unset",
        payload=_slack_payload(
            workspace_id=workspace_id,
            project_id=project_id,
            events=events,
        ),
        user_agent=SLACK_USER_AGENT,
        workspace_id=workspace_id,
        project_id=project_id,
        events=events,
        created_at=created_at,
        org_id=org_id,
    )


async def _deliver_teams(
    db: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    created_at: datetime,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Post a MessageCard alert to a Microsoft Teams incoming webhook. Never raises."""
    return await _deliver_chat(
        db,
        channel=CHANNEL_TEAMS,
        enabled=settings.get("teams_enabled"),
        disabled_detail="teams_disabled",
        url=_text(settings.get("teams_webhook_url")),
        url_unset_detail="teams_webhook_url_unset",
        payload=_teams_payload(
            workspace_id=workspace_id,
            project_id=project_id,
            events=events,
        ),
        user_agent=TEAMS_USER_AGENT,
        workspace_id=workspace_id,
        project_id=project_id,
        events=events,
        created_at=created_at,
        org_id=org_id,
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def dispatch_drift_alerts(
    db: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    events: Sequence[Mapping[str, Any]],
    force: bool = False,
) -> Dict[str, Any]:
    """Decide, fan out, and record - for ONE batch of drift events.

    Returns ``{"dispatched": bool, "channels": {...}, "reason": str | None}`` and
    NEVER raises: the caller is a worker that has already done the expensive part
    (contacting the fleet and persisting the events), and an alarm is a courtesy,
    not a precondition of having noticed anything.

    ``force=True`` bypasses the cooldown - used by the settings panel's test send,
    where the operator is deliberately probing a channel they just configured.
    """
    widened = _text(workspace_id)
    scoped_project = _text(project_id) or None
    candidates = [dict(event) for event in (events or ()) if isinstance(event, Mapping)]

    if not widened:
        return _outcome(False, {}, "no_workspace")
    if not candidates:
        return _outcome(False, {}, "no_events")

    try:
        settings = await _load_settings(db, widened, scoped_project)
    except Exception as exc:  # noqa: BLE001 - no policy is not a crash
        logger.warning("drift alert settings unreadable for %s: %s", widened, exc)
        return _outcome(False, {}, "settings_unavailable")

    threshold = _rank(settings.get("min_severity"))
    qualifying = [event for event in candidates if _rank(event.get("severity")) >= threshold]
    if not qualifying:
        # Below threshold: EARLY RETURN, no receipt row. Quiet is the intended
        # behaviour of a threshold, not a malfunction worth recording.
        return _outcome(False, {}, "below_threshold")

    if not force:
        try:
            last_sent = await _last_successful_delivery(db, widened)
        except Exception as exc:  # noqa: BLE001 - unknowable recency => alert anyway
            logger.debug("drift cooldown probe failed for %s: %s", widened, exc)
            last_sent = None
        if _in_cooldown(last_sent, settings.get("cooldown_minutes")):
            logger.info(
                "drift alert suppressed for %s: cooldown (%s minute(s))",
                widened,
                settings.get("cooldown_minutes"),
            )
            return _outcome(False, {}, "cooldown")

    created_at = datetime.now(timezone.utc)
    # T1 mission B-5: ONE tenant resolution per dispatch (``projects.org_id`` of
    # the event's project) stamped onto every notification and delivery row.
    # Unresolvable => NULL + one warning: the row is still written, visibility
    # equals today's behaviour, strictly better than a silent omission.
    from db.tenant_scope import lookup_org_for_project

    org_id = await lookup_org_for_project(db, scoped_project) if scoped_project else None
    if scoped_project and not org_id:
        logger.warning(
            "drift alert for %s could not resolve an org for project '%s'; rows will be unattributed",
            widened,
            scoped_project,
        )
    kwargs = {
        "workspace_id": widened,
        "project_id": scoped_project,
        "events": qualifying,
        "settings": settings,
        "created_at": created_at,
        "org_id": org_id,
    }

    channels: Dict[str, Any] = {}
    # Each channel is independently contained: a webhook timing out ten seconds
    # must not stop the bell ringing, and vice versa.
    channels[CHANNEL_BELL] = await _safe_channel(
        CHANNEL_BELL, _deliver_bell, db=db, **kwargs
    )
    channels[CHANNEL_EMAIL] = await _safe_channel(
        CHANNEL_EMAIL, _deliver_email, db=db, **kwargs
    )
    channels[CHANNEL_WEBHOOK] = await _safe_channel(
        CHANNEL_WEBHOOK, _deliver_webhook, db=db, **kwargs
    )
    # P5.5 chat channels ride the SAME gate (threshold above, cooldown above) and
    # the SAME receipt book, so they cannot drift into behaving differently.
    channels[CHANNEL_SLACK] = await _safe_channel(
        CHANNEL_SLACK, _deliver_slack, db=db, **kwargs
    )
    channels[CHANNEL_TEAMS] = await _safe_channel(
        CHANNEL_TEAMS, _deliver_teams, db=db, **kwargs
    )

    dispatched = any(
        result.get("status") == DELIVERY_SENT for result in channels.values()
    )
    return _outcome(dispatched, channels, None)


async def _safe_channel(
    channel: str,
    deliver: Any,
    *,
    db: Any,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Contain a channel's surprises so one cannot abort the others."""
    try:
        return await deliver(db=db, **kwargs)
    except Exception as exc:  # noqa: BLE001 - defence in depth behind each channel
        logger.warning("drift alert channel %s threw: %s", channel, exc)
        return _channel_result(channel, DELIVERY_FAILED, detail=str(exc)[:200] or "channel_error")


# ---------------------------------------------------------------------------
# Scan -> events (shared by both hook points)
# ---------------------------------------------------------------------------


async def fetch_events_for_scan(db: Any, scan_id: Optional[str]) -> List[Dict[str, Any]]:
    """The alert-worthy events one scan produced, newest first.

    Returns ``[]`` for a blank scan id (there is nothing to correlate) and swallows
    every fault: an unreadable ledger means no alert this round, never a broken
    worker.
    """
    identifier = _text(scan_id)
    if not identifier:
        return []
    try:
        rows = await _read(
            db,
            _FETCH_EVENTS_FOR_SCAN_SQL,
            {"scan_id": identifier},
        )
    except Exception as exc:  # noqa: BLE001 - detection already succeeded
        logger.warning("could not read drift events for scan %s: %s", identifier, exc)
        return []
    mapper = _row_mapper(_EVENT_ALERT_COLUMNS)
    return [mapper(row) for row in rows]

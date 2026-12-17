# SPDX-License-Identifier: MPL-2.0
"""Notification inbox + drift alert channels (EVOLUTION-PLAN F2.8).

=========================================================================  ==============================================================================
``GET  /api/notifications``                                                MY inbox (pager + unread count).
``POST /api/notifications/{id}/read``                                      Mark one read (idempotent).
``POST /api/notifications/read-all``                                       Mark every unread mine, read.
``GET  /api/notifications/alert-settings``                                 Effective channel policy.
``PUT  /api/notifications/alert-settings``                                 Configure channels (owner/admin).
``POST /api/notifications/alert-settings/test``                            Fire one synthetic alert (owner/admin).
=========================================================================  ==============================================================================

WHAT THIS ROUTER OWNS
---------------------
Two halves of the same idea. First, the BELL: migration 039's ``notifications``
table is written by :func:`services.drift.notifier.dispatch_drift_alerts` and read
here, scoped to the caller. Second, the CHANNELS that decide who hears about drift
at all - bell, email, a signed outbound webhook and, since P5.5, the Slack and
Teams chat rooms operations actually monitors - configured through
``drift_alert_settings`` and provable with a test send.

CHAT URLS ARE ECHOED MASKED, NEVER WHOLE
----------------------------------------
A Slack/Teams incoming-webhook URL embeds the token that authorises posting as the
platform, so ``GET /alert-settings`` returns
:data:`services.drift.notifier.mask_chat_url` output (scheme + host + mask) plus a
presence flag - the same rendering the delivery ledger uses. Consequently a WRITE
treats an ABSENT chat URL as "keep the stored one" and an EMPTY STRING as "clear
it": a form that re-posts what it was shown must not wipe the credential it was
never given.

SCOPING IS THE AUTHORIZATION MODEL
----------------------------------
Every read narrows ``WHERE user_id = <caller>`` taken from the token, so listing
notifications cannot leak another user's mail regardless of what the pager asks
for. There is no "list everyone's notifications" verb on purpose: an operator inbox
is personal, and an endpoint that could read it wholesale would be a surveillance
tool wearing a badge.

WRITING POLICY IS MEMBERSHIP-GATED, NOT ROLE-CLAIM-GATED
--------------------------------------------------------
Reading settings is open to any authenticated caller (a UI needs to know whether
the bell is even enabled before deciding to render controls). CHANGING them is
restricted to ``owner``/``admin`` TWICE OVER (T1 mission B-6): the token role
floor (403 ``ADMIN_REQUIRED``) AND real standing on the project - ownership or
the team roster, mirroring :func:`routers.monitoring._require_monitoring_manager`
(403 ``ALERT_SETTINGS_MANAGER_REQUIRED``). A role CLAIM is not membership;
silently rerouting a team's alerts to an attacker-controlled webhook is
privilege escalation with extra steps. Workspace-scope writes (the frontend
panel sends only ``workspace_id``) resolve the project from the drift ledger;
an unresolvable workspace fails closed (403 ``WORKSPACE_PROJECT_UNRESOLVED``)
rather than probing nobody.

THE TEST SEND BYPASSES THE COOLDOWN - DELIBERATELY
--------------------------------------------------
An operator configuring a brand-new channel must be able to prove it works, and
the cooldown that protects the channel from noise would otherwise suppress the
proof of that very configuration. ``force=True`` is passed to the dispatcher so
only this verb skips the throttle; the delivery row it writes is marked as such,
making a test send distinguishable from a real alert in the ledger.

HOUSE RULES honoured: raw-SQL duck-typed adapter with lazy resolution (copied from
:mod:`routers.drift`), no ORM; structured ``{"error": CODE, "message", ...}``
errors; UUID-string ids; no foreign keys (migration 039).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from db.tenant_scope import lookup_org_for_project
from middleware.auth_middleware import verify_access_token
from middleware.org_context import current_org_id
from services.drift.notifier import (
    CHANNEL_BELL,
    CHANNEL_EMAIL,
    CHANNEL_SLACK,
    CHANNEL_TEAMS,
    CHANNEL_WEBHOOK,
    DEFAULT_COOLDOWN_MINUTES,
    DEFAULT_MIN_SEVERITY,
    SEVERITY_RANK,
    dispatch_drift_alerts,
    mask_chat_url,
)
from services.notification_service import feed_scope

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


#: Pager bounds. Clamped rather than rejected: a bell polling aggressively wants
#: "fewer please", not a 422.
DEFAULT_LIMIT = 20
MIN_LIMIT = 1
MAX_LIMIT = 100

#: Roles allowed to CHANGE alert policy. Mirrors the notifier's fan-out audience:
#: the people notified about drift are the people entitled to steer it.
ADMIN_ROLES = ("owner", "admin")

#: Severities accepted in settings. Keys of the notifier's ranking ladder, so a
#: threshold can never name a rung the dispatcher does not know.
ALLOWED_SEVERITIES = tuple(sorted(SEVERITY_RANK, key=lambda level: SEVERITY_RANK[level]))

#: Cooldown bounds in minutes. Zero disables throttling (legitimate for a tiny
#: workspace); seven days is longer than any maintenance window anybody plans.
MIN_COOLDOWN_MINUTES = 0
MAX_COOLDOWN_MINUTES = 7 * 24 * 60

#: Only reachable schemes may be configured. A ``file://`` or ``javascript:``
#: "webhook" is not a webhook, and rejecting it HERE means the dispatcher never
#: has to wonder what it was handed.
ALLOWED_URL_SCHEMES = ("http", "https")

#: Character the notifier's mask uses (``notifier.CHAT_URL_MASK``). Recognised on
#: INPUT solely to catch a form echoing back what it was shown - see
#: :func:`_validate_chat_webhook_url`.
CHAT_URL_MASK_MARKER = "*"

#: Synthetic-alert marker. Distinct from a real event id so a test send is
#: recognizable in the bell and in the delivery ledger.
TEST_EVENT_ID = "<test>"
TEST_TRIGGER = "drift:test"


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.drift)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("notifications: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_notification_adapter() -> Optional[Any]:
    """Injectable DB seam (overridden in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Errors + actors
# ---------------------------------------------------------------------------


def _http(
    status_code: int,
    code: str,
    message: str,
    extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    """Structured refusal - the shape every consumer of this API already parses."""
    detail: Dict[str, Any] = {"error": code, "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
    """Structured 422 - a bad request, described rather than shrugged at."""
    return _http(422, code, message, extra)


def _requires_database() -> HTTPException:
    """Rule 1: without a store there is nothing to display - and nothing to trust."""
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; notifications cannot be listed.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    """Who is acting, taken from the token the same way routers/drift.py reads it."""
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _actor_role(user: Optional[Dict[str, Any]]) -> str:
    """Lowercased role claim; empty when the token carries none."""
    return str((user or {}).get("role") or "").strip().lower()


def _require_admin(user: Optional[Dict[str, Any]]) -> str:
    """Owner/admin only, or a structured 403. Checked BEFORE any mutation."""
    uid = _user_id(user)
    if not uid:
        raise _http(401, "AUTHENTICATION_REQUIRED", "A notification actor is required.")
    if _actor_role(user) not in ADMIN_ROLES:
        logger.warning("alert-settings write refused for %s (role=%r)", uid, _actor_role(user))
        raise _http(
            403,
            "ADMIN_REQUIRED",
            "Only project owners and admins can change drift alert channels.",
        )
    return uid


#: Roster roles that count as alert-settings managers (mirrors
#: routers.monitoring.MANAGER_ROLES / routers.cm.MANAGER_ROLES).
MANAGER_ROLES = ("owner", "admin")


async def _resolve_ledger_project(adapter: Any, workspace_id: str) -> Optional[str]:
    """Newest project the drift lane ever attributed to this workspace, or ``None``.

    The frontend settings panel sends only ``workspace_id``; standing for such a
    write must be proven on SOME project, and the drift ledger is the only place
    that maps workspace -> project without a new registry (D-2 owns that). Scans
    first, events as fallback: both carry the same attribution the worker stamped.
    """
    for sql in (_LATEST_LEDGER_PROJECT_FROM_SCANS_SQL, _LATEST_LEDGER_PROJECT_FROM_EVENTS_SQL):
        try:
            rows = _rows(await _query(adapter, sql, {"workspace_id": workspace_id}))
        except Exception as exc:  # noqa: BLE001 - an unreadable ledger means unresolvable
            logger.debug("ledger project probe failed for %s: %s", workspace_id, exc)
            continue
        for row in rows:
            record = _row_as_dict(row, ("project_id",))
            candidate = str(record.get("project_id") or "").strip()
            if candidate:
                return candidate
    return None


async def _require_settings_manager(
    user: Optional[Dict[str, Any]],
    adapter: Any,
    workspace_id: str,
    project_id: str,
) -> None:
    """403 unless the caller owns the project or holds owner/admin on it (B-6).

    Same two probes as :func:`routers.monitoring._require_monitoring_manager`
    rebuilt against the INJECTED adapter: ownership first, then the team roster
    matched on uid/email. The role claim checked by ``_require_admin`` is a
    FLOOR, not standing: a token that merely CLAIMS admin proves nothing about
    membership in THIS project, which is what silently rerouting its alerts
    would need. Failures are structured 403s, never prose.
    """
    uid = _user_id(user)
    if project_id:
        try:
            getter = getattr(adapter, "get_project", None)
            if getter is not None:
                project = await getter(uid, project_id)
                if project:
                    return
        except Exception as exc:  # noqa: BLE001 - fall through to the roster check
            logger.debug("alert-settings ownership probe failed for %s: %s", project_id, exc)
        try:
            lister = getattr(adapter, "list_team_members", None)
            if lister is not None:
                members: List[Dict[str, Any]] = list(await lister(uid, project_id)) or []
                email = str((user or {}).get("email") or "").lower()
                for member in members:
                    if not isinstance(member, dict):
                        continue
                    if str(member.get("role") or "").lower() not in MANAGER_ROLES:
                        continue
                    if str(member.get("user_id") or member.get("userId") or "") == uid:
                        return
                    if email and str(member.get("email") or "").lower() == email:
                        return
        except Exception as exc:  # noqa: BLE001
            logger.debug("alert-settings roster probe failed for %s: %s", project_id, exc)

    logger.warning(
        "alert-settings write refused for %s: no standing on project '%s' (workspace=%s)",
        uid,
        project_id or "-",
        workspace_id,
    )
    raise _http(
        403,
        "ALERT_SETTINGS_MANAGER_REQUIRED",
        "Only project owners and admins can change drift alert channels.",
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

#: Every column of ``notifications`` the API exposes (migrations 039 + 056),
#: in DDL order. Selected explicitly - never ``*`` - so widening the table does
#: not silently widen the API contract and a positional driver row maps
#: honestly. ``proposal_id`` (056) links a ``proposal_created`` receipt to the
#: remediation proposal it announces; NULL on every older row.
_NOTIFICATION_COLUMNS: Tuple[str, ...] = (
    "id",
    "user_id",
    "kind",
    "severity",
    "title",
    "body",
    "workspace_id",
    "project_id",
    "drift_event_id",
    "read_at",
    "created_at",
    "updated_at",
    "proposal_id",
)

_SELECT_NOTIFICATION_COLUMNS_SQL = (
    "SELECT " + ", ".join(_NOTIFICATION_COLUMNS) + " FROM notifications"
)

_MARK_READ_SQL = (
    "UPDATE notifications SET read_at = %(now)s, updated_at = %(now)s "
    "WHERE id = %(notification_id)s AND user_id = %(user_id)s AND read_at IS NULL"
)

_MARK_ALL_READ_SQL = (
    "UPDATE notifications SET read_at = %(now)s, updated_at = %(now)s "
    "WHERE user_id = %(user_id)s AND read_at IS NULL"
)

_SETTING_COLUMNS: Tuple[str, ...] = (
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
    "created_at",
    "updated_at",
)

_SELECT_SETTINGS_SQL = (
    "SELECT " + ", ".join(_SETTING_COLUMNS) + " FROM drift_alert_settings "
    "WHERE workspace_id = %(workspace_id)s AND project_id = %(project_id)s"
)

#: B-6 project resolution for workspace-scope writes: the newest project the
#: drift ledger ever attributed to this sandbox (scans first, events fallback).
_LATEST_LEDGER_PROJECT_FROM_SCANS_SQL = (
    "SELECT project_id FROM drift_scans "
    "WHERE workspace_id = %(workspace_id)s AND project_id IS NOT NULL "
    "ORDER BY started_at DESC LIMIT 1"
)

_LATEST_LEDGER_PROJECT_FROM_EVENTS_SQL = (
    "SELECT project_id FROM drift_events "
    "WHERE workspace_id = %(workspace_id)s AND project_id IS NOT NULL "
    "ORDER BY detected_at DESC LIMIT 1"
)

#: ``org_id`` stamped on INSERT (T1 mission B-6 / Risks #7): the resolved
#: project's org when known, else the caller's verified org from the request.
#: UPDATEs deliberately do not re-stamp it - attribution is set once, at birth.
_INSERT_SETTINGS_SQL = (
    "INSERT INTO drift_alert_settings (id, workspace_id, project_id, notify_bell, "
    "email_enabled, email_recipients, webhook_enabled, webhook_url, webhook_secret, "
    "slack_enabled, slack_webhook_url, teams_enabled, teams_webhook_url, "
    "min_severity, cooldown_minutes, created_at, updated_at, org_id) VALUES (%(id)s, "
    "%(workspace_id)s, %(project_id)s, %(notify_bell)s, %(email_enabled)s, "
    "%(email_recipients)s, %(webhook_enabled)s, %(webhook_url)s, %(webhook_secret)s, "
    "%(slack_enabled)s, %(slack_webhook_url)s, %(teams_enabled)s, %(teams_webhook_url)s, "
    "%(min_severity)s, %(cooldown_minutes)s, %(created_at)s, %(updated_at)s, %(org_id)s)"
)

_UPDATE_SETTINGS_SQL = (
    "UPDATE drift_alert_settings SET notify_bell = %(notify_bell)s, "
    "email_enabled = %(email_enabled)s, email_recipients = %(email_recipients)s, "
    "webhook_enabled = %(webhook_enabled)s, webhook_url = %(webhook_url)s, "
    "webhook_secret = %(webhook_secret)s, slack_enabled = %(slack_enabled)s, "
    "slack_webhook_url = %(slack_webhook_url)s, teams_enabled = %(teams_enabled)s, "
    "teams_webhook_url = %(teams_webhook_url)s, min_severity = %(min_severity)s, "
    "cooldown_minutes = %(cooldown_minutes)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)


# ---------------------------------------------------------------------------
# Row shaping (tolerant of every row type this platform meets)
# ---------------------------------------------------------------------------


def _row_as_dict(row: Any, columns: Tuple[str, ...]) -> Dict[str, Any]:
    """Map one driver row onto ``columns``, whatever shape the driver returned.

    Same tolerance as :func:`routers.drift._row_as_dict`: mappings, SQLAlchemy
    ``Row`` (``_mapping``), sqlite3 ``Row`` (``keys()``) and positional tuples. A
    short row yields ``None`` cells rather than an IndexError.

    WHY the widened mapping gate: SQLAlchemy ``RowMapping`` is not a dict and
    ``Row`` has no ``keys()`` (kanban T9/T10); any mapping supporting ``.get``
    reads by name.
    """
    blank = {column: None for column in columns}
    if row is None:
        return blank
    if isinstance(row, dict):
        return {column: row.get(column) for column in columns}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in columns}
    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            as_dict = {str(key): row[key] for key in keys()}
            return {column: as_dict.get(column) for column in columns}
        except Exception:  # noqa: BLE001 - fall through to positional handling
            pass
    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(columns)
        }
    return blank


def _iso(moment: Any) -> Optional[str]:
    """ISO-8601 for a driver timestamp; ``None`` when absent or unparseable."""
    if moment is None:
        return None
    if isinstance(moment, datetime):
        return moment.isoformat()
    text = str(moment).strip()
    return text or None


def _notification_view(row: Any) -> Dict[str, Any]:
    """One notification as the API returns it (timestamps serialized)."""
    record = _row_as_dict(row, _NOTIFICATION_COLUMNS)
    return {
        "id": str(record.get("id") or ""),
        "kind": str(record.get("kind") or "drift_alert"),
        "severity": record.get("severity"),
        "title": str(record.get("title") or ""),
        "body": record.get("body"),
        "workspace_id": record.get("workspace_id"),
        "project_id": record.get("project_id"),
        "drift_event_id": record.get("drift_event_id"),
        "proposal_id": record.get("proposal_id"),
        "read_at": _iso(record.get("read_at")),
        "created_at": _iso(record.get("created_at")),
    }


def _settings_view(record: Dict[str, Any]) -> Dict[str, Any]:
    """Effective policy as the API returns it (booleans cast, secret MASKED).

    ``webhook_secret`` is NEVER echoed: a settings GET is rendered in a browser,
    and returning the signing secret would hand any authenticated reader the ability
    to forge alerts that the receiver would accept. The presence flag is enough for
    a UI to say "signed" versus "unsigned".
    """
    return {
        "workspace_id": str(record.get("workspace_id") or ""),
        "project_id": str(record.get("project_id") or ""),
        "notify_bell": bool(record.get("notify_bell")),
        "email_enabled": bool(record.get("email_enabled")),
        "email_recipients": [
            chunk.strip()
            for chunk in str(record.get("email_recipients") or "").split(",")
            if chunk.strip()
        ],
        "webhook_enabled": bool(record.get("webhook_enabled")),
        "webhook_url": record.get("webhook_url"),
        "webhook_signed": bool(record.get("webhook_secret")),
        # Chat URLs are CREDENTIALS (the token is the path), so what comes back is
        # the notifier's mask plus a presence flag - never the stored value. See
        # the module docstring for why a WRITE treats omission as "keep".
        "slack_enabled": bool(record.get("slack_enabled")),
        "slack_webhook_url": mask_chat_url(record.get("slack_webhook_url")) or None,
        "slack_webhook_set": bool(str(record.get("slack_webhook_url") or "").strip()),
        "teams_enabled": bool(record.get("teams_enabled")),
        "teams_webhook_url": mask_chat_url(record.get("teams_webhook_url")) or None,
        "teams_webhook_set": bool(str(record.get("teams_webhook_url") or "").strip()),
        "min_severity": str(record.get("min_severity") or DEFAULT_MIN_SEVERITY),
        "cooldown_minutes": _int_cell(record.get("cooldown_minutes"), DEFAULT_COOLDOWN_MINUTES),
    }


def _int_cell(value: Any, fallback: int) -> int:
    """Int coercion that treats junk as the documented default rather than raising."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _scalar_count(rows: List[Any]) -> int:
    """Read a ``COUNT(*)`` result out of whatever shape the driver returned.

    WHY the extra branches: the live adapter hands back SQLAlchemy ``Row``
    objects, which are neither dict nor list/tuple; ``int(Row)`` raises, so
    the old ladder silently reported total=0/unread=0 on a feed that carried
    rows (kanban T9 class; RUNBOOK folded this copy into T10). ``Row`` is a
    Sequence in 2.0.36: indexable and iterable over its values.
    """
    if not rows:
        return 0
    row = rows[0]
    if isinstance(row, dict):
        return _int_cell(next(iter(row.values()), 0), 0)
    if isinstance(row, (list, tuple)):
        return _int_cell(row[0] if row else 0, 0)
    try:
        return _int_cell(row[0], 0)
    except (TypeError, IndexError, KeyError):
        pass
    try:
        return _int_cell(next(iter(row)), 0)
    except (TypeError, StopIteration):
        pass
    return _int_cell(row, 0)


def _clamp_limit(value: Any) -> int:
    """Clamp a requested page size into ``MIN_LIMIT..MAX_LIMIT`` (never 422)."""
    try:
        requested = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(requested, MAX_LIMIT))


def _coerce_offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Data-access helpers
# ---------------------------------------------------------------------------


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if write:
        runner = getattr(adapter, "execute_command", None) or getattr(adapter, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _rows(result: Any) -> List[Any]:
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


def _affected(result: Any) -> int:
    """Rows touched by an UPDATE, across the shapes drivers report them in."""
    if result is None:
        return 0
    rowcount = getattr(result, "rowcount", None)
    if rowcount is not None:
        try:
            return max(0, int(rowcount))
        except (TypeError, ValueError):
            return 0
    if isinstance(result, (int, float)):
        return max(0, int(result))
    return _scalar_count(_rows(result))


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class AlertSettingsRequest(BaseModel):
    """Full desired alert policy for one ``(workspace_id, project_id)`` scope.

    Sent as a whole object rather than a PATCH fragment: partial semantics would
    force the server to distinguish "leave unchanged" from "switch off", and a
    checkbox unchecked because it WAS on must not be indistinguishable from one
    the client never mentioned.
    """

    workspace_id: str = Field(..., description="Sandbox whose alerts these are.")
    project_id: str = Field(
        default="",
        description="Scope override; '' stores the WORKSPACE-level row every project inherits.",
    )
    notify_bell: bool = Field(default=True, description="Write in-app notifications for owners/admins.")
    email_enabled: bool = Field(default=False, description="Mail the recipients below via SMTP2GO.")
    email_recipients: List[str] = Field(
        default_factory=list, description="Recipients; stored comma-separated."
    )
    webhook_enabled: bool = Field(default=False, description="POST signed drift.detected payloads.")
    webhook_url: Optional[str] = Field(default=None, description="http(s) endpoint to notify.")
    webhook_secret: Optional[str] = Field(
        default=None, description="Shared HMAC secret; omit to keep the stored one."
    )
    slack_enabled: bool = Field(
        default=False, description="Post drift alerts to a Slack channel (P5.5)."
    )
    slack_webhook_url: Optional[str] = Field(
        default=None,
        description=(
            "Slack incoming-webhook URL. OMIT to keep the stored one (a browser was "
            "shown a masked stand-in, never the credential); '' to clear it."
        ),
    )
    teams_enabled: bool = Field(
        default=False, description="Post drift alerts to a Microsoft Teams channel (P5.5)."
    )
    teams_webhook_url: Optional[str] = Field(
        default=None,
        description="Teams incoming-webhook URL; same omit-to-keep / ''-to-clear rule.",
    )
    min_severity: Literal["low", "medium", "high", "critical"] = Field(
        default="high", description="Quiet everything below this rank."
    )
    cooldown_minutes: int = Field(
        default=DEFAULT_COOLDOWN_MINUTES,
        ge=MIN_COOLDOWN_MINUTES,
        le=MAX_COOLDOWN_MINUTES,
        description="Minimum spacing between successful alerts (0 disables).",
    )


# ---------------------------------------------------------------------------
# Settings resolution (GET falls back the same way the dispatcher does)
# ---------------------------------------------------------------------------


async def _load_setting_record(
    adapter: Any, workspace_id: str, project_id: str
) -> Optional[Dict[str, Any]]:
    """Stored row for this exact scope, or ``None``."""
    rows = _rows(
        await _query(
            adapter,
            _SELECT_SETTINGS_SQL,
            {"workspace_id": workspace_id, "project_id": project_id},
        )
    )
    return _row_as_dict(rows[0], _SETTING_COLUMNS) if rows else None


def _blank_settings(workspace_id: str, project_id: str) -> Dict[str, Any]:
    """Defaults dict shaped like a row, for scopes nobody has configured yet."""
    return {
        "workspace_id": workspace_id,
        "project_id": project_id,
        "notify_bell": True,
        "email_enabled": False,
        "email_recipients": None,
        "webhook_enabled": False,
        "webhook_url": None,
        "webhook_secret": None,
        "slack_enabled": False,
        "slack_webhook_url": None,
        "teams_enabled": False,
        "teams_webhook_url": None,
        "min_severity": DEFAULT_MIN_SEVERITY,
        "cooldown_minutes": DEFAULT_COOLDOWN_MINUTES,
    }


def _validate_webhook_url(url: Optional[str], field: str = "webhook_url") -> None:
    """Scheme-guard a webhook URL (422 INVALID_WEBHOOK_URL on anything odd)."""
    candidate = str(url or "").strip()
    if not candidate:
        return
    scheme = urlparse(candidate).scheme.lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        raise _rejected(
            f"A webhook URL must start with http:// or https:// (got '{scheme or '?'}').",
            "INVALID_WEBHOOK_URL",
            {field: candidate},
        )


def _validate_chat_webhook_url(url: Optional[str], field: str) -> None:
    """Scheme-guard a chat URL AND refuse a re-submitted MASK.

    The GET renders stored Slack/Teams URLs masked, so a naive form that posts back
    exactly what it was shown would persist the mask as if it were an endpoint -
    alerts would then be "delivered" to a string that is not a URL at all. Refusing
    it here turns that mistake into a 422 instead of a silently dead channel.
    """
    candidate = str(url or "").strip()
    if not candidate:
        return
    if CHAT_URL_MASK_MARKER in candidate:
        raise _rejected(
            "Paste the full webhook URL, or omit the field to keep the stored one.",
            "INVALID_CHAT_WEBHOOK_URL",
            {field: candidate},
        )
    _validate_webhook_url(candidate, field)


def _resolved_chat_url(submitted: Optional[str], stored: Any) -> Optional[str]:
    """Resolve one chat URL cell: absent KEEPS, empty CLEARS, anything else SETS.

    Needed because the API never hands out the stored credential: without the
    "absent keeps" rule, a settings form that reloads and saves would erase every
    Slack/Teams endpoint it was never allowed to read.
    """
    if submitted is None:
        previous = str(stored or "").strip()
        return previous or None
    return str(submitted).strip() or None


# ---------------------------------------------------------------------------
# Endpoints - the bell
# ---------------------------------------------------------------------------


@router.get("")
async def list_notifications(
    request: Request,
    unread_only: bool = Query(default=False, description="Restrict to rows nobody has opened."),
    limit: int = Query(default=DEFAULT_LIMIT, description=f"Page size ({MIN_LIMIT}-{MAX_LIMIT})."),
    offset: int = Query(default=0, description="Rows to skip."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_notification_adapter),
) -> Dict[str, Any]:
    """My notifications, newest first, WITH the unread count.

    ``unread`` is computed independently of ``unread_only``: a bell showing "3
    unread" while displaying only the newest five must still say three, or the
    badge contradicts the list it decorates.
    """
    if adapter is None:
        raise _requires_database()
    uid = _user_id(user)
    if not uid:
        raise _http(401, "AUTHENTICATION_REQUIRED", "A notification actor is required.")

    page_size = _clamp_limit(limit)
    skip = _coerce_offset(offset)
    unread_filter = " AND read_at IS NULL" if unread_only else ""

    # U0.1 (closed by F8.2): the feed is scoped by OWNER **and** organisation.
    # The org comes from the verified request context only - never from a query
    # parameter - and ``feed_scope`` is the single composer shared by every feed.
    scope = feed_scope(uid, current_org_id(request))
    if not scope.scoped:
        logger.warning(
            "notification feed for %s has no verified org - owner-scoped only "
            "(RLS remains the engine-level backstop)",
            uid,
        )
    scope_params = dict(scope.params)

    try:
        items_raw = _rows(
            await _query(
                adapter,
                _SELECT_NOTIFICATION_COLUMNS_SQL
                + f" WHERE {scope.clause}{unread_filter}"
                " ORDER BY created_at DESC, id LIMIT %(limit)s OFFSET %(offset)s",
                {**scope_params, "limit": page_size, "offset": skip},
            )
        )
        total_raw = _rows(
            await _query(
                adapter,
                f"SELECT COUNT(*) FROM notifications WHERE {scope.clause}",
                scope_params,
            )
        )
        unread_raw = _rows(
            await _query(
                adapter,
                f"SELECT COUNT(*) FROM notifications WHERE {scope.clause} "
                "AND read_at IS NULL",
                scope_params,
            )
        )
    except Exception as exc:  # noqa: BLE001 - a dead store is a 500, not a traceback
        logger.error("failed to list notifications for %s: %s", uid, exc)
        raise _http(
            500, "NOTIFICATIONS_QUERY_FAILED", "Could not read notifications."
        ) from exc

    return {
        "items": [_notification_view(row) for row in items_raw],
        "total": _scalar_count(total_raw),
        "unread": _scalar_count(unread_raw),
    }


@router.post("/read-all")
async def mark_all_notifications_read(
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_notification_adapter),
) -> Dict[str, Any]:
    """Mark every unread notification of mine as read; reports how many moved."""
    if adapter is None:
        raise _requires_database()
    uid = _user_id(user)
    if not uid:
        raise _http(401, "AUTHENTICATION_REQUIRED", "A notification actor is required.")

    try:
        result = await _query(
            adapter,
            _MARK_ALL_READ_SQL,
            {"user_id": uid, "now": _utc_now()},
            write=True,
        )
    except Exception as exc:  # noqa: BLE001 - a dead store is a 500, not a traceback
        logger.error("failed to mark notifications read for %s: %s", uid, exc)
        raise _http(
            500, "NOTIFICATION_UPDATE_FAILED", "Could not mark notifications as read."
        ) from exc

    updated = _affected(result)
    logger.info("%s notification(s) marked read by %s", updated, uid)
    return {"updated": updated}


@router.post("/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_notification_adapter),
) -> Dict[str, Any]:
    """Mark ONE of my notifications read. Idempotent by construction.

    The UPDATE carries ``read_at IS NULL``, so opening an already-open item
    touches ZERO rows - which is reported as 404 rather than pretending the row
    vanished. Ownership is in the WHERE clause, so guessing somebody else's id
    yields the same 404: the API leaks neither existence nor contents.
    """
    if adapter is None:
        raise _requires_database()
    nid = str(notification_id or "").strip()
    uid = _user_id(user)
    if not nid:
        raise _http(404, "NOTIFICATION_NOT_FOUND", "A notification id is required.")
    if not uid:
        raise _http(401, "AUTHENTICATION_REQUIRED", "A notification actor is required.")

    try:
        result = await _query(
            adapter,
            _MARK_READ_SQL,
            {"notification_id": nid, "user_id": uid, "now": _utc_now()},
            write=True,
        )
    except Exception as exc:  # noqa: BLE001 - a dead store is a 500, not a traceback
        logger.error("failed to mark notification %s read: %s", nid, exc)
        raise _http(
            500, "NOTIFICATION_UPDATE_FAILED", "Could not mark the notification as read."
        ) from exc

    if _affected(result) <= 0:
        # Already read, never existed, or belongs to somebody else - all three
        # deserve the same answer, and only one of them is interesting.
        raise _http(
            404,
            "NOTIFICATION_NOT_FOUND",
            f"No unread notification with id '{nid}' belongs to you.",
            {"notification_id": nid},
        )
    return {"id": nid, "read": True}


# ---------------------------------------------------------------------------
# Endpoints - the channels
# ---------------------------------------------------------------------------


@router.get("/alert-settings")
async def get_alert_settings(
    project_id: str = Query(default="", description="Scope; '' reads the workspace-level row."),
    workspace_id: str = Query(default="", description="Sandbox to read policy for."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_notification_adapter),
) -> Dict[str, Any]:
    """Effective alert policy: project row ?? workspace row ?? defaults.

    Readable by ANY authenticated caller - a UI needs to know whether the bell is
    enabled before it decides to render controls - and the signing SECRET is never
    returned, only whether one is set.
    """
    if adapter is None:
        raise _requires_database()
    if not _user_id(user):
        raise _http(401, "AUTHENTICATION_REQUIRED", "A notification actor is required.")

    scope = str(workspace_id or "").strip()
    if not scope:
        raise _rejected("'workspace_id' is required.", "WORKSPACE_REQUIRED")

    try:
        record = await _load_setting_record(adapter, scope, str(project_id or "").strip())
        if record is None and str(project_id or "").strip():
            record = await _load_setting_record(adapter, scope, "")
    except Exception as exc:  # noqa: BLE001 - a dead store is a 500, not a traceback
        logger.error("failed to read alert settings for %s: %s", scope, exc)
        raise _http(
            500, "ALERT_SETTINGS_QUERY_FAILED", "Could not read alert settings."
        ) from exc

    effective = record if record else _blank_settings(scope, str(project_id or "").strip())
    return {"settings": _settings_view(effective), "configured": record is not None}


@router.put("/alert-settings")
async def save_alert_settings(
    request: Request,
    body: AlertSettingsRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_notification_adapter),
) -> Dict[str, Any]:
    """Upsert the policy for one scope (owner/admin only) and echo what landed.

    SELECT-then-UPDATE/INSERT rather than a unique constraint: migration 039
    documents why (out-of-order tenant rows), and the consequence is that the
    ROUTER owns uniqueness for ``(workspace_id, project_id)``. Authorization runs
    before any write, so a caller without standing learns nothing about the
    current policy.
    """
    if adapter is None:
        raise _requires_database()
    uid = _require_admin(user)

    scope = str(body.workspace_id or "").strip()
    if not scope:
        raise _rejected("'workspace_id' is required.", "WORKSPACE_REQUIRED")
    project_scope = str(body.project_id or "").strip()

    # T1 mission B-6: the role floor above is necessary but NOT sufficient -
    # standing on the PROJECT is what authorizes rerouting its alerts. A
    # workspace-scope write resolves the project from the drift ledger first;
    # an unresolvable workspace fails closed rather than probing nobody.
    gate_project = project_scope
    if not gate_project:
        gate_project = await _resolve_ledger_project(adapter, scope)
        if not gate_project:
            raise _http(
                403,
                "WORKSPACE_PROJECT_UNRESOLVED",
                "Cannot determine which project owns this workspace; "
                "pass 'project_id' explicitly.",
                {"workspace_id": scope},
            )
    await _require_settings_manager(user, adapter, scope, gate_project)

    # Org stamping (Risks #7): the resolved project's org when known, else the
    # caller's verified request org. NULL stays possible only when neither is
    # knowable, which the read side treats as unattributed (fail-closed).
    settings_org = await lookup_org_for_project(adapter, gate_project) or current_org_id(request)

    _validate_webhook_url(body.webhook_url)
    _validate_chat_webhook_url(body.slack_webhook_url, "slack_webhook_url")
    _validate_chat_webhook_url(body.teams_webhook_url, "teams_webhook_url")

    recipients = ",".join(
        chunk.strip() for chunk in (body.email_recipients or ()) if str(chunk).strip()
    )
    now = _utc_now()

    try:
        existing = await _load_setting_record(adapter, scope, project_scope)
        params: Dict[str, Any] = {
            "workspace_id": scope,
            "project_id": project_scope,
            "notify_bell": bool(body.notify_bell),
            "email_enabled": bool(body.email_enabled),
            "email_recipients": recipients or None,
            "webhook_enabled": bool(body.webhook_enabled),
            # Omitted secret KEEPS the stored one: a settings form that re-posts
            # the mask must not silently unsign every alert.
            "webhook_secret": (
                str(body.webhook_secret).strip()
                if body.webhook_secret is not None
                else (existing or {}).get("webhook_secret")
            ),
            # Chat endpoints follow the SAME omit-means-keep rule as the secret,
            # and for a stronger reason: the GET only ever showed a mask.
            "slack_enabled": bool(body.slack_enabled),
            "slack_webhook_url": _resolved_chat_url(
                body.slack_webhook_url, (existing or {}).get("slack_webhook_url")
            ),
            "teams_enabled": bool(body.teams_enabled),
            "teams_webhook_url": _resolved_chat_url(
                body.teams_webhook_url, (existing or {}).get("teams_webhook_url")
            ),
            "min_severity": str(body.min_severity or DEFAULT_MIN_SEVERITY),
            "cooldown_minutes": _int_cell(
                body.cooldown_minutes, DEFAULT_COOLDOWN_MINUTES
            ),
        }
        if existing and existing.get("id"):
            params["id"] = str(existing["id"])
            await _query(adapter, _UPDATE_SETTINGS_SQL, {**params, "updated_at": now}, write=True)
        else:
            await _query(
                adapter,
                _INSERT_SETTINGS_SQL,
                {
                    **params,
                    "id": uuid.uuid4().hex,
                    "created_at": now,
                    "updated_at": now,
                    "org_id": settings_org,
                },
                write=True,
            )
        saved = await _load_setting_record(adapter, scope, project_scope)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a dead store is a 500, not a traceback
        logger.error("failed to save alert settings for %s: %s", scope, exc)
        raise _http(
            500, "ALERT_SETTINGS_SAVE_FAILED", "Could not save alert settings."
        ) from exc

    effective = saved or {**_blank_settings(scope, project_scope), **params}
    logger.info("alert settings saved for %s/%s by %s", scope, project_scope or "-", uid)
    return {"settings": _settings_view(effective), "configured": True}


@router.post("/alert-settings/test")
async def test_alert_settings(
    request: Request,
    body: Optional[AlertSettingsRequest] = None,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_notification_adapter),
) -> Dict[str, Any]:
    """Fire ONE synthetic critical alert through the configured channels.

    The proof an operator needs after editing a channel: without it, "saved" and
    "working" are indistinguishable until real drift wakes somebody up. The
    dispatcher is called with ``force=True`` so the cooldown cannot suppress the
    demonstration, and with a synthetic event whose address is ``<test>`` so the
    resulting bell row is obviously not a finding.

    Passing a body lets an operator test a policy WITHOUT saving it; omitting it
    exercises the stored one. Either way the gate is owner/admin.
    """
    if adapter is None:
        raise _requires_database()
    uid = _require_admin(user)

    scope = str((body.workspace_id if body else "") or "").strip()
    project_scope = str((body.project_id if body else "") or "").strip()
    if not scope:
        # A channel policy is scoped to a sandbox; without one there is nothing to
        # test and nothing to prove. Say so rather than dispatching a phantom alert.
        raise _rejected("'workspace_id' is required.", "WORKSPACE_REQUIRED")

    # T1 mission B-6: a test send RINGS REAL BELLS and exercises real channels,
    # so it carries the same membership gate as the write it demonstrates.
    gate_project = project_scope
    if not gate_project:
        gate_project = await _resolve_ledger_project(adapter, scope)
        if not gate_project:
            raise _http(
                403,
                "WORKSPACE_PROJECT_UNRESOLVED",
                "Cannot determine which project owns this workspace; "
                "pass 'project_id' explicitly.",
                {"workspace_id": scope},
            )
    await _require_settings_manager(user, adapter, scope, gate_project)

    try:
        record = await _load_setting_record(adapter, scope, project_scope) if scope else None
        if record is None and scope and project_scope:
            record = await _load_setting_record(adapter, scope, "")
    except Exception as exc:  # noqa: BLE001 - a dead store is a 500, not a traceback
        logger.error("failed to read alert settings for test send: %s", exc)
        raise _http(
            500, "ALERT_SETTINGS_QUERY_FAILED", "Could not read alert settings."
        ) from exc

    if record is None:
        record = _blank_settings(scope, project_scope)
    if body is not None:
        _validate_webhook_url(body.webhook_url)
        _validate_chat_webhook_url(body.slack_webhook_url, "slack_webhook_url")
        _validate_chat_webhook_url(body.teams_webhook_url, "teams_webhook_url")
        record = {
            **record,
            "notify_bell": bool(body.notify_bell),
            "email_enabled": bool(body.email_enabled),
            "email_recipients": ",".join(
                chunk.strip() for chunk in (body.email_recipients or ()) if str(chunk).strip()
            ),
            "webhook_enabled": bool(body.webhook_enabled),
            "webhook_url": body.webhook_url if body.webhook_url is not None else record.get("webhook_url"),
            "webhook_secret": (
                body.webhook_secret
                if body.webhook_secret is not None
                else record.get("webhook_secret")
            ),
            "min_severity": str(body.min_severity or DEFAULT_MIN_SEVERITY),
            "cooldown_minutes": _int_cell(body.cooldown_minutes, DEFAULT_COOLDOWN_MINUTES),
        }

    synthetic: Dict[str, Any] = {
        "id": TEST_EVENT_ID,
        "workspace_id": scope,
        "project_id": project_scope or None,
        "source": "tofu",
        "resource_address": TEST_EVENT_ID,
        "action": "update",
        "severity": "critical",
        "status": "open",
        "detected_at": _utc_now(),
    }

    try:
        outcome = await dispatch_drift_alerts(
            adapter,
            workspace_id=scope,
            project_id=project_scope or None,
            events=[synthetic],
            force=True,
        )
    except Exception as exc:  # noqa: BLE001 - the dispatcher promises not to, but a
        # test send must never surface a traceback either.
        logger.error("drift alert test send failed for %s: %s", scope, exc)
        raise _http(
            500, "ALERT_TEST_SEND_FAILED", "The test alert could not be dispatched."
        ) from exc

    logger.info(
        "alert test send for %s/%s by %s: dispatched=%s",
        scope,
        project_scope or "-",
        uid,
        outcome.get("dispatched"),
    )
    return {
        "results": outcome.get("channels") or {},
        "dispatched": bool(outcome.get("dispatched")),
        "reason": outcome.get("reason"),
        "trigger": TEST_TRIGGER,
        "channels_expected": [
            CHANNEL_BELL,
            CHANNEL_EMAIL,
            CHANNEL_WEBHOOK,
            CHANNEL_SLACK,
            CHANNEL_TEAMS,
        ],
    }

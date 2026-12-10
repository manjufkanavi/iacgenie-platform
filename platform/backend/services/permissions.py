# SPDX-License-Identifier: MPL-2.0
"""CASL-style ability map - ONE table that says who may do what (EVOLUTION-PLAN §F8.4).

WHY THIS MODULE EXISTS
----------------------
Before F8.4 every router decided authorization its own way: some checked
``require_admin``, most checked nothing beyond "is there a token", and the ones
that cared spelled the rule in prose inside a docstring ("owner or admin only")
while the code admitted anybody. Privilege therefore lived in ~40 files and
drifted in every one of them.

This module replaces that with a single declarative table::

    Ability(subject, action, min_role, ...) -> "subject:action"

and three questions it answers for the whole platform:

1. :func:`resolve_effective_role` - WHICH role is this caller wearing RIGHT NOW?
2. :func:`can` - may that role perform ``subject:action`` (in this environment)?
3. :data:`DESTRUCTIVE_ACTIONS` - which actions deserve the admin-plus floor and
   an audit row (consumed by F8.8's audit sweep and F8.6's UI hiding)?

EFFECTIVE-ROLE PRECEDENCE (highest wins)
----------------------------------------
::

    project_role_overrides.role      <- per-project grant (F8.1 table)
    org_memberships.role             <- organisational membership (F8.1 table)
    JWT / session role               <- whatever the IdP asserted

The APP DATABASE is the authorization source of truth (§F8 design 1): a token
claim is a SUGGESTION, a membership or override is a DECISION. Every database
lookup here is BEST-EFFORT and fails soft to the token role - a missing
tenancy schema (fresh install, SQLite test run, RLS-less replica) must degrade
to "whatever the token said", never to a 500 on every mutating endpoint.

THE VOCABULARY BRIDGE (the subtle part)
---------------------------------------
Two vocabularies coexist and neither may be rewritten in place:

* BACKEND (``config/roles.py``): ``member`` / ``project-admin`` / ``platform-admin``
  plus the legacy quartet ``user`` / ``developer`` / ``reviewer`` / ``admin``.
* FRONTEND (``platform/frontend/constants/roles.ts``): the canonical
  ``owner`` / ``admin`` / ``member`` / ``viewer``.

:func:`to_canonical_role` translates BACKEND -> canonical and
:func:`to_backend_role` translates canonical -> BACKEND. The bridge is a ROUND
TRIP for the authoritative backend roles (``platform-admin -> owner ->
platform-admin``, ``project-admin -> admin -> project-admin``,
``member -> member -> member``) and for all four canonical roles
(``owner -> platform-admin -> owner``, ...). Unit tests pin BOTH directions,
because a one-way mapping silently promotes or demotes whoever crosses it.

Unknown spellings degrade to ``member`` - the same fallback
``constants/roles.ts:normalizeRole`` chose - so a foreign IdP role neither
crashes the request nor inherits surprise privileges.

PLATFORM-ADMIN DECISION (pinned by the isolation suite)
-------------------------------------------------------
``platform-admin`` RETAINS its cross-org/cross-project bypass. The isolation
suite asserts it deliberately (``check_project_access("", ...) is True`` and the
admin exemption ahead of the zero-match sentinel in
``middleware.multi_tenant.tenant_isolation_filter``); narrowing it here would
contradict a committed contract and orphan every operator tool. An operator is
therefore allowed everywhere by ROLE - accountability for that power moves to
the audit trail (F8.8), not to a weaker ability table.

WHAT THIS MODULE DOES NOT DO
----------------------------
It never talks to FastAPI (pure tuples, pure functions) so services, Celery
tasks and tests can share it; the HTTP glue - ``require_ability`` and
``GET /api/abilities/me`` - lives in :mod:`routers.abilities`.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Canonical vocabulary (mirrors platform/frontend/constants/roles.ts)
# ---------------------------------------------------------------------------

CANONICAL_OWNER = "owner"
CANONICAL_ADMIN = "admin"
CANONICAL_MEMBER = "member"
CANONICAL_VIEWER = "viewer"

#: Least-privileged first. Index == privilege rank; comparisons are integer
#: compares so a fifth role can be inserted without touching call sites.
CANONICAL_ROLE_LADDER: tuple[str, ...] = (
    CANONICAL_VIEWER,
    CANONICAL_MEMBER,
    CANONICAL_ADMIN,
    CANONICAL_OWNER,
)

ROLE_RANK: Mapping[str, int] = {role: idx for idx, role in enumerate(CANONICAL_ROLE_LADDER)}

#: Roles that count as "administrators" for floors and for ``is_admin_role``.
ADMINISTRATIVE_ROLES: frozenset[str] = frozenset({CANONICAL_ADMIN, CANONICAL_OWNER})

#: Degradation target for spellings neither vocabulary recognises. Mirrors
#: ``constants/roles.ts`` (``FALLBACK_ROLE = 'member'``) so the two halves of
#: the platform agree on what an unknown badge MEANS.
UNKNOWN_ROLE_FALLBACK = CANONICAL_MEMBER

#: BACKEND (config/roles.py, incl. its legacy quartet) -> canonical.
#: Derived from ``config.ROLE_MAP`` semantics: admin=>platform-admin,
#: developer=>project-admin, reviewer/user/viewer=>member.
BACKEND_TO_CANONICAL: Mapping[str, str] = {
    # multi-tenant hierarchy
    "platform-admin": CANONICAL_OWNER,
    "project-admin": CANONICAL_ADMIN,
    "member": CANONICAL_MEMBER,
    # legacy backend roles (config/roles.py ROLE_MAP)
    "admin": CANONICAL_OWNER,
    "developer": CANONICAL_ADMIN,
    "reviewer": CANONICAL_MEMBER,
    "user": CANONICAL_MEMBER,
    # backend also tolerates the literal canonical names
    "owner": CANONICAL_OWNER,
    "viewer": CANONICAL_VIEWER,
    # frontend spellings that reach the API through older clients
    "superadmin": CANONICAL_OWNER,
    "siteadmin": CANONICAL_OWNER,
    "super-admin": CANONICAL_OWNER,
    "administrator": CANONICAL_ADMIN,
    "sysadmin": CANONICAL_ADMIN,
    "superuser": CANONICAL_ADMIN,
    "editor": CANONICAL_MEMBER,
    "writer": CANONICAL_MEMBER,
    "contributor": CANONICAL_MEMBER,
    "standard": CANONICAL_MEMBER,
    "reader": CANONICAL_VIEWER,
    "readonly": CANONICAL_VIEWER,
    "guest": CANONICAL_VIEWER,
    "observer": CANONICAL_VIEWER,
}

#: canonical -> BACKEND. Exact inverse of the AUTHORITATIVE backend roles, so
#: crossing the bridge twice lands where it started. ``viewer`` keeps its own
#: backend spelling (``config.ROLE_MAP`` folds it to ``member`` for hierarchy
#: maths, but the legacy permission table knows the word) - collapsing it here
#: would make the round trip lossy and erase read-only intent.
CANONICAL_TO_BACKEND: Mapping[str, str] = {
    CANONICAL_OWNER: "platform-admin",
    CANONICAL_ADMIN: "project-admin",
    CANONICAL_MEMBER: "member",
    CANONICAL_VIEWER: "viewer",
}


def squash_role(raw: Any) -> str:
    """Case/separator-insensitive key for a role spelling (``Platform Admin`` -> ``platformadmin``)."""
    text = str(raw or "").strip().lower()
    for sep in ("_", "-", ".", " "):
        text = text.replace(sep, "")
    return text


_SQUASHED_BACKEND_ROLES: Mapping[str, str] = {squash_role(k): v for k, v in BACKEND_TO_CANONICAL.items()}


def to_canonical_role(raw: Any) -> str:
    """Translate ANY role spelling into a canonical role (never raises)."""
    if raw is None:
        return UNKNOWN_ROLE_FALLBACK
    key = squash_role(raw)
    if not key:
        return UNKNOWN_ROLE_FALLBACK
    return _SQUASHED_BACKEND_ROLES.get(key, UNKNOWN_ROLE_FALLBACK)


def to_backend_role(role: Any) -> str:
    """Translate a canonical role back into the backend vocabulary.

    AMBIGUITY, SETTLED DELIBERATELY: the word ``admin`` exists in BOTH
    vocabularies and means different things - the backend's legacy ``admin`` is
    a PLATFORM admin (``config.ROLE_MAP`` maps it to ``platform-admin``) while
    the canonical ``admin`` is an organisational one. Each translator honours
    ITS OWN destination vocabulary: ``to_canonical_role("admin")`` reads a token
    and answers ``owner``; ``to_backend_role("admin")`` writes a canonical value
    and answers ``project-admin``. Both round trips therefore survive:
    ``admin -> owner -> platform-admin`` and ``admin -> project-admin -> admin``.
    """
    key = squash_role(role)
    if key in CANONICAL_TO_BACKEND:
        return CANONICAL_TO_BACKEND[key]
    return CANONICAL_TO_BACKEND[to_canonical_role(role)]


def role_rank(role: Any) -> int:
    """Numeric privilege of a role in ANY vocabulary (higher == more power).

    A value that is ALREADY canonical keeps its canonical rank - otherwise the
    shared word ``admin`` would be read as the backend's platform admin and
    every project-admin would silently inherit operator powers.
    """
    key = squash_role(role)
    if key in ROLE_RANK:
        return ROLE_RANK[key]
    return ROLE_RANK[to_canonical_role(role)]


def is_admin_role(role: Any) -> bool:
    """True for administrative roles (canonical ``admin``/``owner``)."""
    return role_rank(role) >= ROLE_RANK[CANONICAL_ADMIN]


def meets_role(actual: Any, required: Any) -> bool:
    """True when ``actual`` sits at or above ``required`` on the ladder."""
    return role_rank(actual) >= role_rank(required)


# ---------------------------------------------------------------------------
# Environments
# ---------------------------------------------------------------------------

#: Deployment targets an ability may be constrained against.
ENVIRONMENTS: tuple[str, ...] = ("development", "staging", "production")

#: Environments where the bar rises (``Ability.sensitive_environments``).
SENSITIVE_ENVIRONMENTS: frozenset[str] = frozenset({"production"})


def normalize_environment(raw: Any) -> str | None:
    """Lower-cased environment name, or ``None`` when the caller did not declare one.

    ``None`` means UNKNOWN, not "safe": see :meth:`Ability.allows` for how an
    unknown environment is treated.
    """
    if raw is None:
        return None
    text = str(raw).strip().lower()
    return text or None


# ---------------------------------------------------------------------------
# Abilities
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Ability:
    """One declarative rule: who may perform ``subject:action``.

    Constraints, in evaluation order:

    * :attr:`environments` - allow-list. ``None`` means "everywhere"; a set
      restricts the action to those targets (shipped abilities leave it open -
      the knob exists for the per-target policies F8.6/F9 will introduce).
    * :attr:`sensitive_environments` + :attr:`elevated_min_role` - the bar RISES
      in the named environments (today: production). This is the environment
      axis doing real work: tearing a deployment down is a member errand in
      staging and an owner errand in production.
    * :attr:`destructive` - flags the action for the admin floor default and
      for the F8.8 audit sweep.
    """

    subject: str
    action: str
    min_role: str = CANONICAL_MEMBER
    environments: frozenset[str] | None = None
    sensitive_environments: frozenset[str] = frozenset()
    elevated_min_role: str | None = None
    destructive: bool = False
    description: str = ""
    #: Why a DESTRUCTIVE action sits BELOW the admin floor. Mandatory for every
    #: such action (see :data:`DESTRUCTIVE_BELOW_ADMIN_FLOOR`): a deviation with
    #: no written reason is just a hole with a comment-shaped excuse.
    floor_note: str | None = None

    @property
    def id(self) -> str:
        """The wire form used by decorators, the FE and the audit log."""
        return f"{self.subject}:{self.action}"

    def effective_min_role(self, environment: str | None = None) -> str:
        """Floor for ``environment`` - elevated when the target is sensitive.

        An UNDECLARED environment keeps the plain floor: the routers that know
        the target pass it explicitly (``routers.abilities.resolve_environment``),
        and punishing a caller for silence would strand every existing client.
        """
        env = normalize_environment(environment)
        if env and self.elevated_min_role and env in self.sensitive_environments:
            return self.elevated_min_role
        return self.min_role

    def allows(
        self,
        role: Any,
        environment: str | None = None,
        *,
        bypass: bool = False,
    ) -> bool:
        """Pure evaluation - no database, no HTTP, no surprises."""
        # Operators keep their cross-org bypass (see module docstring DECISION).
        if bypass:
            return True
        env = normalize_environment(environment)
        if self.environments is not None and env is not None and env not in self.environments:
            return False
        return meets_role(role, self.effective_min_role(env))


def _ability(
    subject: str,
    action: str,
    min_role: str = CANONICAL_MEMBER,
    *,
    destructive: bool = False,
    floor_note: str | None = None,
    sensitive: Sequence[str] = (),
    elevated: str | None = None,
    environments: Sequence[str] | None = None,
    description: str = "",
) -> Ability:
    """Small constructor so :data:`ABILITIES` stays readable."""
    return Ability(
        subject=subject,
        action=action,
        min_role=min_role,
        environments=frozenset(environments) if environments else None,
        sensitive_environments=frozenset(sensitive),
        elevated_min_role=elevated,
        destructive=destructive,
        description=description,
        floor_note=floor_note,
    )


_PROD_ELEVATION: dict[str, Any] = {"sensitive": SENSITIVE_ENVIRONMENTS, "elevated": CANONICAL_OWNER}

#: THE ability map. Endpoint -> action mapping and exemptions are enumerated in
#: :mod:`routers.abilities` (the enforcement surface); this table is the policy.
ABILITIES: tuple[Ability, ...] = (
    # --- Projects ------------------------------------------------------------
    _ability("project", "create", description="Create a project."),
    _ability("project", "update", description="Rename / re-describe a project."),
    _ability(
        "project",
        "delete",
        CANONICAL_ADMIN,
        destructive=True,
        description="Hard-delete a project and everything scoped to it.",
        **_PROD_ELEVATION,
    ),
    _ability(
        "project",
        "archive",
        CANONICAL_ADMIN,
        destructive=True,
        description="Archive a project (soft retire). Registry-only until the archive route lands.",
        **_PROD_ELEVATION,
    ),
    # --- Deployments ---------------------------------------------------------
    _ability("deployment", "create", description="Start a deployment for a project."),
    _ability("deployment", "update", description="Amend a deployment record."),
    _ability(
        "deployment",
        "teardown",
        CANONICAL_ADMIN,
        destructive=True,
        description="Destroy a deployment and its running workload.",
        **_PROD_ELEVATION,
    ),
    _ability("deployment", "cancel", description="Abort an in-flight deployment."),
    # --- OpenTofu ------------------------------------------------------------
    _ability("tofu", "stage", description="Run a planning/validation OpenTofu stage."),
    _ability(
        "tofu",
        "apply",
        CANONICAL_MEMBER,
        destructive=True,
        floor_note=(
            "Product contract: `member` means \u201ccreate and run infrastructure\u201d "
            "(constants/roles.ts). The route already refuses an apply without an "
            "approved plan digest (VFY-2.2), a passing budget policy and the "
            "simulation guard, and `_authorize_session` pins session ownership - "
            "an admin floor here would strand the platform's primary workflow "
            "without adding a decision anyone was missing."
        ),
        description="Apply infrastructure - mutates real remote state.",
        **_PROD_ELEVATION,
    ),
    _ability(
        "tofu",
        "destroy",
        CANONICAL_MEMBER,
        destructive=True,
        floor_note=(
            "Same reasoning as `tofu:apply`: the stage route owns session "
            "authorization and the plan/simulation gates; the ability floor's job "
            "is to keep read-only actors out."
        ),
        description="Destroy managed infrastructure.",
        **_PROD_ELEVATION,
    ),
    _ability("tofu", "plan-approve", description="Approve a generated plan digest."),
    _ability("tofu", "plan-revoke", description="Withdraw a plan approval."),
    _ability(
        "tofu",
        "rollback",
        CANONICAL_MEMBER,
        destructive=True,
        floor_note=(
            "Rollback is the RECOVERY path for a botched apply: locking it to "
            "admins means the person who broke the workspace waits for an "
            "operator to undo it. Session ownership plus the safety-backup "
            "rule in routers/tofu.py carry the weight."
        ),
        description="Restore a previous workspace/state snapshot.",
    ),
    _ability("tofu", "simulate", description="Drive the simulated-apply harness (no real infra)."),
    # --- Remote state --------------------------------------------------------
    _ability("state", "backend-provision", description="Provision a remote state backend."),
    _ability("state", "backend-update", description="Patch backend settings for a project."),
    _ability("state", "encryption-provision", description="Enable state encryption."),
    # Per-project encryption edits ride on the project's OWN edit rights
    # (`check_edit_permissions`); the FLEET-WIDE provision path keeps its
    # `_require_admin_principal` rule. A member floor here is the baseline, not
    # the whole story.
    _ability("state", "encryption-update", description="Rotate/alter encryption settings."),
    _ability("state", "encryption-rotate", description="Rotate the state encryption key."),
    _ability("state", "snapshot", description="Take a state snapshot/version."),
    _ability("state", "checkpoint", description="Record an intermediate checkpoint."),
    _ability(
        "state",
        "restore",
        CANONICAL_MEMBER,
        destructive=True,
        floor_note=(
            "Guarded by a BYTE-IDENTICAL typed project-name confirmation, a "
            "held-lock refusal and a pre-restore backup (services/state_versions) "
            "\u2014 the ceremony IS the authorization; a role floor would only "
            "delay recovery."
        ),
        description="Rewind state to an earlier version.",
        **_PROD_ELEVATION,
    ),
    _ability(
        "state",
        "delete",
        CANONICAL_ADMIN,
        destructive=True,
        description="Delete persisted state for a session.",
        **_PROD_ELEVATION,
    ),
    _ability(
        "state",
        "force-unlock",
        CANONICAL_ADMIN,
        destructive=True,
        description="Break a stuck state lock.",
    ),
    # --- Remediation + approvals --------------------------------------------
    _ability("remediation", "propose", description="Raise a remediation proposal."),
    _ability(
        "remediation",
        "approve",
        CANONICAL_ADMIN,
        destructive=True,
        description="Approve a remediation proposal (executes the change).",
    ),
    _ability(
        "remediation",
        "rollback",
        CANONICAL_ADMIN,
        destructive=True,
        description="Undo an applied remediation using its rollback artifact.",
    ),
    _ability("remediation", "reject", description="Reject a remediation proposal."),
    _ability("remediation", "escalate", description="Escalate a proposal to humans."),
    _ability("remediation", "resolve-escalation", CANONICAL_ADMIN, description="Resolve an escalation."),
    _ability("change-window", "create", CANONICAL_ADMIN, description="Define a change window."),
    _ability(
        "change-window",
        "delete",
        CANONICAL_ADMIN,
        destructive=True,
        description="Delete a change window.",
    ),
    # --- Drift ---------------------------------------------------------------
    _ability("drift", "scan", description="Trigger a drift / shadow-infra scan."),
    _ability("drift", "acknowledge", description="Acknowledge a drift event."),
    _ability("drift", "snooze", description="Snooze a drift event."),
    _ability("drift", "resolve", description="Resolve a drift event."),
    # --- Import / adoption ---------------------------------------------------
    _ability("import", "session", description="Start an import (bring-your-repo) session."),
    # --- Configuration management -------------------------------------------
    _ability("cm", "bind", description="Bind a configuration-management node to a project."),
    _ability("cm", "unbind", CANONICAL_ADMIN, description="Remove a CM binding."),
    _ability("cm", "run", description="Run a CM convergence pass."),
    _ability("cm", "verify", description="Verify CM compliance for a project."),
    _ability("cm", "preview", description="Dry-run / preview CM specs."),
    # --- Quality gates -------------------------------------------------------
    _ability("gate", "run", description="Run a quality/security gate suite."),
    # --- People --------------------------------------------------------------
    _ability("member", "invite", CANONICAL_ADMIN, description="Invite somebody to the project/org."),
    _ability("member", "update", CANONICAL_ADMIN, description="Change a member's role."),
    _ability(
        "member",
        "remove",
        CANONICAL_ADMIN,
        destructive=True,
        description="Remove a member from the project/org.",
    ),
    # --- Organisation (routes land in F8.5; registry entries are contractual) -
    _ability("org", "member-remove", CANONICAL_ADMIN, destructive=True, description="Remove an org member."),
    _ability("org", "invite-revoke", CANONICAL_ADMIN, destructive=True, description="Revoke a pending invite."),
    # Voluntary exit is NOT admin-gated: every role (viewer included) must be
    # able to leave an organisation they belong to. F8.5's DELETE member route
    # selects this action when the target uid equals the caller, and
    # "org:member-remove" when removing somebody else. The last-owner guard
    # (422 LAST_OWNER_PROTECTED) still applies inside the handler.
    _ability(
        "org",
        "self-leave",
        CANONICAL_VIEWER,
        description="Leave an organisation voluntarily (own membership only).",
    ),
    # --- Licensing -----------------------------------------------------------
    _ability("license", "activate", CANONICAL_ADMIN, description="Activate an uploaded licence grant."),
    _ability(
        "license",
        "deactivate",
        CANONICAL_ADMIN,
        destructive=True,
        description="Remove the installed licence.",
    ),
    # --- Identity federation (F8.7) -----------------------------------------
    # NOT an `org:*` action: the IdP realm belongs to the INSTALLATION, so the
    # mapping is platform-level configuration (migration 045 declines an org_id
    # for exactly this reason). Writing it reshapes what the IdP may SUGGEST at
    # login - never who is already admitted - hence the admin floor; reads are
    # ungated (the registry carries no read actions, cf. routers/abilities).
    _ability(
        "identity",
        "mapping-manage",
        CANONICAL_ADMIN,
        description="Configure IdP group -> role mappings.",
    ),
    # --- SCIM provisioning (P5.4 / F8.10) ----------------------------------
    # Issuing or withdrawing an org-scoped SCIM bearer credential is privilege
    # shaping of the highest order: the holder can admit and eject members of
    # the tenant from outside the platform. Admin floor, and revocation rides
    # the SAME action (one verb, "manage", rather than a read/write split that
    # would let a viewer watch credentials circulate).
    _ability(
        "identity",
        "scim-token-manage",
        CANONICAL_ADMIN,
        description="Issue, list and revoke organisation SCIM tokens.",
    ),
    # --- Recipe gallery (P5.6) ----------------------------------------------
    # Contributing a recipe lands it PENDING MODERATION - the submit action
    # therefore carries no destructive weight and sits at the member floor.
    # Deciding OTHER PEOPLE'S submissions reshapes what the whole gallery
    # serves, so approval/rejection wears the admin floor.
    _ability(
        "recipe",
        "submit",
        description="Submit a recipe to the gallery (lands pending moderation).",
    ),
    _ability(
        "recipe",
        "moderate",
        CANONICAL_ADMIN,
        description="Approve or reject a pending recipe submission.",
    ),
)

ABILITY_INDEX: Mapping[tuple[str, str], Ability] = {
    (item.subject, item.action): item for item in ABILITIES
}

ACTION_INDEX: Mapping[str, Ability] = {item.id: item for item in ABILITIES}

#: Every action id, sorted - the payload of ``GET /api/abilities/me`` and the
#: list the frontend iterates when hiding controls.
ALL_ACTIONS: tuple[str, ...] = tuple(sorted(ACTION_INDEX))

#: ACTIONS THAT DESTROY SOMETHING. Consumers: this module's admin floor,
#: F8.8's audit sweep (every one of these gets an audit row) and F8.6's UI
#: hiding. Override-aware by construction: the floor is compared against the
#: EFFECTIVE role, so a project-level override promoting a member to
#: ``project-admin`` unlocks them exactly as far as the override goes.
DESTRUCTIVE_ACTIONS: frozenset[str] = frozenset(
    {item.id for item in ABILITIES if item.destructive}
)


#: DESTRUCTIVE actions that deliberately sit below the admin floor, mapped to
#: their written reason. Machine-readable so a review (or a test) can see every
#: deviation in one glance instead of hunting through the table.
DESTRUCTIVE_BELOW_ADMIN_FLOOR: Mapping[str, str] = {
    item.id: (item.floor_note or "")
    for item in ABILITIES
    if item.destructive and not meets_role(item.min_role, CANONICAL_ADMIN)
}


def get_ability(action: str) -> Ability | None:
    """Look an action up by its ``subject:action`` id (None when unknown)."""
    return ACTION_INDEX.get(str(action))


def is_destructive(action: str) -> bool:
    """True when the action is registered as destructive."""
    return str(action) in DESTRUCTIVE_ACTIONS


def required_role(action: str, environment: str | None = None) -> str:
    """Canonical role floor for an action in an environment.

    Unknown actions default to the ADMINISTRATIVE floor: an action nobody
    declared must not be exercisable by a viewer, and refusing loudly is the
    safe reading of "undeclared".
    """
    ability = get_ability(action)
    if ability is None:
        return CANONICAL_ADMIN
    return ability.effective_min_role(environment)


def is_known_action(action: str) -> bool:
    """True when the action appears in :data:`ABILITIES`."""
    return str(action) in ACTION_INDEX


# ---------------------------------------------------------------------------
# Effective-role resolution (app DB first, token last)
# ---------------------------------------------------------------------------

SOURCE_OVERRIDE = "override"
SOURCE_MEMBERSHIP = "membership"
SOURCE_JWT = "jwt"
SOURCE_NONE = "none"


class InsufficientPermission(PermissionError):
    """Raised by :func:`require_role_for` when the effective role is too low.

    Carries the machine-readable facts a 403 body (or an audit row) needs: the
    action asked for, the role held, the floor required and whether the action
    is destructive.
    """

    def __init__(
        self,
        *,
        action: str,
        role: str,
        required: str,
        environment: str | None = None,
        destructive: bool = False,
    ) -> None:
        super().__init__(f"role {role!r} may not perform {action!r} (needs {required!r})")
        self.action = action
        self.role = role
        self.required = required
        self.environment = environment
        self.destructive = destructive

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "role": self.role,
            "required_role": self.required,
            "environment": self.environment,
            "destructive": self.destructive,
        }


@dataclass(frozen=True)
class RoleEvidence:
    """How a role was arrived at - the audit-grade answer to "who am I"."""

    role: str
    #: One of ``override`` / ``membership`` / ``jwt`` / ``none``.
    source: str
    #: The raw spelling presented by the token (what the IdP actually claimed).
    presented: str = ""
    project_id: str | None = None
    org_id: str | None = None
    #: Project-level overrides honoured during resolution (``[{project, role}]``).
    overrides: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @property
    def backend_role(self) -> str:
        """Same decision expressed in the backend vocabulary."""
        return to_backend_role(self.role)

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready projection served by ``GET /api/abilities/me``."""
        return {
            "role": self.role,
            "source": self.source,
            "presented_role": self.presented,
            "project_id": self.project_id,
            "org_id": self.org_id,
            "overrides": [dict(item) for item in self.overrides],
        }


#: Cooldown after the tenancy layer proves unusable. Without it every request
#: pays for a failing query against a schema that is not there (fresh install,
#: SQLite test run) - and floods the log with tracebacks that mean nothing.
_LOOKUP_COOLDOWN_SECONDS = 60.0
_unavailable_until = 0.0


def _mark_lookup_unavailable(reason: str) -> None:
    global _unavailable_until
    _unavailable_until = time.monotonic() + _LOOKUP_COOLDOWN_SECONDS
    logger.debug("permissions: disabling DB role lookups for %.0fs (%s)", _LOOKUP_COOLDOWN_SECONDS, reason)


def _lookups_disabled() -> bool:
    return time.monotonic() < _unavailable_until


def reset_lookups() -> None:
    """Re-arm DB role lookups (tests, and operators fixing the schema)."""
    global _unavailable_until
    _unavailable_until = 0.0
    _no_org_seen_at.clear()


def _repository(repository: Any = None) -> Any:
    """Lazy, cached org repository (None when the tenancy layer is unusable)."""
    if repository is not None:
        return repository
    if _lookups_disabled():
        return None
    try:
        from repositories.org_repository import get_org_repository

        return get_org_repository()
    except Exception:  # noqa: BLE001 - engine/schema unavailable
        _mark_lookup_unavailable("org repository unavailable")
        return None


def _lookup_project_override(repo: Any, user_id: str, project_id: str) -> str | None:
    """Role granted to ``user_id`` on ``project_id`` by ``project_role_overrides``."""
    if repo is None or not user_id or not project_id:
        return None
    try:
        for row in repo.list_user_overrides(user_id):
            if str(row.get("project_id") or "") == str(project_id):
                role = row.get("role")
                if role:
                    return str(role)
        return None
    except Exception:  # noqa: BLE001 - degraded tenancy layer must not break authZ
        _mark_lookup_unavailable("override lookup failed")
        return None


def _collect_overrides(repo: Any, user_id: str) -> tuple[dict[str, Any], ...]:
    if repo is None or not user_id:
        return ()
    try:
        return tuple(
            {"project_id": str(row.get("project_id") or ""), "role": str(row.get("role") or "")}
            for row in repo.list_user_overrides(user_id)
        )
    except Exception:  # noqa: BLE001 - degraded tenancy layer must not break authZ
        _mark_lookup_unavailable("override listing failed")
        return ()


def _lookup_membership_role(repo: Any, org_id: str | None, user_id: str) -> str | None:
    """Role held in ``org_memberships`` for the resolved organisation."""
    if repo is None or not org_id or not user_id:
        return None
    try:
        membership = repo.get_membership(str(org_id), str(user_id))
    except Exception:  # noqa: BLE001 - degraded tenancy layer must not break authZ
        _mark_lookup_unavailable("membership lookup failed")
        return None
    if not membership:
        return None
    role = membership.get("role")
    return str(role) if role else None


#: Remembered "this user resolves to no organisation" answers. ``resolve_org_for_user``
#: swallows its own errors, so without this cache a fresh install would re-query a
#: table that is not there on EVERY mutating request.
_NO_ORG_CACHE_TTL_SECONDS = 60.0
_no_org_seen_at: dict[str, float] = {}


def _recently_known_org_less(user_id: str) -> bool:
    stamp = _no_org_seen_at.get(user_id)
    if stamp is None:
        return False
    return (time.monotonic() - stamp) < _NO_ORG_CACHE_TTL_SECONDS


def _resolve_org_id(explicit: str | None, user_id: str) -> str | None:
    """Explicit org wins; otherwise the F8.2 attribution rule (projects, then membership)."""
    if explicit:
        return str(explicit)
    if not user_id or _lookups_disabled() or _recently_known_org_less(user_id):
        return None
    try:
        from db.tenant_scope import resolve_org_for_user

        resolved = resolve_org_for_user(user_id)
    except Exception:  # noqa: BLE001 - degraded tenancy layer must not break authZ
        _mark_lookup_unavailable("org resolution unavailable")
        return None
    if resolved:
        return resolved
    _no_org_seen_at[user_id] = time.monotonic()
    return None


def user_identifier(user: Mapping[str, Any] | None) -> str:
    """Every spelling this codebase uses for "the caller's id"."""
    if not user:
        return ""
    for key in ("uid", "sub", "user_id", "id", "preferred_username"):
        value = user.get(key)
        if value:
            return str(value)
    return ""


def user_presented_role(user: Mapping[str, Any] | None) -> str:
    """Raw role claim(s) from a token, preferring the singular ``role``."""
    if not user:
        return ""
    candidates = [user.get("role")]
    realm = user.get("realm_roles")
    if isinstance(realm, (list, tuple, set)):
        candidates.extend(list(realm))
    groups = user.get("groups")
    if isinstance(groups, (list, tuple, set)):
        candidates.extend(list(groups))
    for candidate in candidates:
        if candidate:
            return str(candidate)
    return ""


def resolve_effective_role(
    user: Mapping[str, Any] | None,
    *,
    project_id: str | None = None,
    org_id: str | None = None,
    repository: Any = None,
) -> RoleEvidence:
    """Decide the caller's CURRENT role: override > membership > token.

    Database misses are invisible: they simply fall through to the next tier.
    Only a totally anonymous caller produces ``source="none"``.
    """
    presented = user_presented_role(user)
    user_id = user_identifier(user)
    repo = _repository(repository)

    override_role = _lookup_project_override(repo, user_id, project_id or "")
    if override_role:
        return RoleEvidence(
            role=to_canonical_role(override_role),
            source=SOURCE_OVERRIDE,
            presented=presented,
            project_id=str(project_id) if project_id else None,
            org_id=str(org_id) if org_id else None,
            overrides=_collect_overrides(repo, user_id),
        )

    resolved_org = _resolve_org_id(org_id, user_id)
    membership_role = _lookup_membership_role(repo, resolved_org, user_id)
    if membership_role:
        return RoleEvidence(
            role=to_canonical_role(membership_role),
            source=SOURCE_MEMBERSHIP,
            presented=presented,
            project_id=str(project_id) if project_id else None,
            org_id=resolved_org,
            overrides=_collect_overrides(repo, user_id),
        )

    if not user:
        return RoleEvidence(
            role=UNKNOWN_ROLE_FALLBACK,
            source=SOURCE_NONE,
            presented="",
            project_id=str(project_id) if project_id else None,
            org_id=resolved_org,
        )

    return RoleEvidence(
        role=to_canonical_role(presented),
        source=SOURCE_JWT,
        presented=presented,
        project_id=str(project_id) if project_id else None,
        org_id=resolved_org,
        overrides=_collect_overrides(repo, user_id),
    )


def effective_role(
    user: Mapping[str, Any] | None,
    *,
    project_id: str | None = None,
    org_id: str | None = None,
    repository: Any = None,
) -> str:
    """Convenience shorthand for :func:`resolve_effective_role` (...).role."""
    return resolve_effective_role(
        user, project_id=project_id, org_id=org_id, repository=repository
    ).role


#: Spellings that denote a PLATFORM operator (cross-org bypass holders).
OPERATOR_ROLE_SPELLINGS: frozenset[str] = frozenset(
    {"platform-admin", "platformadmin", "admin", "owner", "superadmin", "siteadmin", "super-admin"}
)

#: Realm-role spelling recognised on a validated token (mirrors
#: ``middleware.multi_tenant``'s platform-admin exemption). Compared SQUASHED.
OPERATOR_REALM_ROLE = "platformadmin"


def _realm_roles(user: Mapping[str, Any] | None) -> Sequence[str]:
    if not user:
        return ()
    realm = user.get("realm_roles")
    if isinstance(realm, (list, tuple, set)):
        return [str(item) for item in realm]
    return ()


def is_platform_operator(user: Mapping[str, Any] | None) -> bool:
    """True for platform operators - the callers that KEEP the cross-org bypass.

    Recognised however the IdP spells it (``platform-admin``, legacy ``admin``,
    ``owner``, ...) or by carrying the role in ``realm_roles``. Organisational
    OWNERSHIP (an ``org_memberships`` row saying ``owner``) is deliberately NOT
    in this set: that power is org-scoped and is served by the role ladder,
    whereas the bypass exists for operators who span organisations.
    """
    if squash_role(user_presented_role(user)) in OPERATOR_ROLE_SPELLINGS:
        return True
    return any(squash_role(item) == OPERATOR_REALM_ROLE for item in _realm_roles(user))


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _bypass_applies(user: Mapping[str, Any] | None, evidence: RoleEvidence) -> bool:
    """Operators bypass; so does an OVERRIDE that granted operator status."""
    if is_platform_operator(user):
        return True
    return evidence.source == SOURCE_OVERRIDE and evidence.role == CANONICAL_OWNER


def _identity_present(evidence: RoleEvidence) -> bool:
    """Anonymous callers hold NOTHING - not even the unknown-spelling courtesy.

    The ``member`` fallback exists for a caller whose badge is unreadable, not
    for a caller with no badge at all: no identity means no powers, and the
    route's own authentication is the second line that should already have
    stopped them.
    """
    return evidence.source != SOURCE_NONE


def can(
    user: Mapping[str, Any] | None,
    action: str,
    *,
    environment: str | None = None,
    project_id: str | None = None,
    org_id: str | None = None,
    evidence: RoleEvidence | None = None,
    repository: Any = None,
) -> bool:
    """May this caller perform ``action`` (``subject:verb``)?

    Pure apart from the best-effort role lookup; pass ``evidence`` to skip it
    (callers that already resolved the role once per request should).
    """
    ability = get_ability(action)
    if ability is None:
        # Undeclared action => nobody may. Loud, never silent-granted.
        logger.warning("permissions: undeclared ability %r - denying", action)
        return False

    resolved = evidence or resolve_effective_role(
        user, project_id=project_id, org_id=org_id, repository=repository
    )
    if not _identity_present(resolved):
        return False
    return ability.allows(resolved.role, environment, bypass=_bypass_applies(user, resolved))


def abilities_for(
    user: Mapping[str, Any] | None,
    *,
    environment: str | None = None,
    project_id: str | None = None,
    org_id: str | None = None,
    evidence: RoleEvidence | None = None,
    repository: Any = None,
) -> dict[str, bool]:
    """``{action: bool}`` for the WHOLE map - the ``can`` block of /abilities/me."""
    resolved = evidence or resolve_effective_role(
        user, project_id=project_id, org_id=org_id, repository=repository
    )
    if not _identity_present(resolved):
        return {ability.id: False for ability in ABILITIES}
    bypass = _bypass_applies(user, resolved)
    return {
        ability.id: ability.allows(resolved.role, environment, bypass=bypass)
        for ability in ABILITIES
    }


def require_role_for(
    user: Mapping[str, Any] | None,
    action: str,
    *,
    environment: str | None = None,
    project_id: str | None = None,
    org_id: str | None = None,
    evidence: RoleEvidence | None = None,
    repository: Any = None,
) -> RoleEvidence:
    """Resolve evidence and REFUSE (``InsufficientPermission``) when not allowed.

    Raises :class:`InsufficientPermission` rather than an HTTP error: the
    transport layer (``routers.abilities.require_ability``) turns it into the
    platform's 403 envelope, while services and Celery tasks can catch the
    plain exception themselves.
    """
    resolved = evidence or resolve_effective_role(
        user, project_id=project_id, org_id=org_id, repository=repository
    )
    if not can(user, action, environment=environment, evidence=resolved, repository=repository):
        raise InsufficientPermission(
            action=action,
            role=resolved.role,
            required=required_role(action, environment),
            environment=normalize_environment(environment),
            destructive=is_destructive(action),
        )
    return resolved

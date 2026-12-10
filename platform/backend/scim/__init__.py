# SPDX-License-Identifier: MPL-2.0
"""SCIM 2.0 provisioning core (P5.4 / EVOLUTION-PLAN F8.10) - ENTERPRISE CANDIDATE.

WHAT SHIPS TODAY
----------------
Machine-to-machine user/group provisioning for Okta, Entra ID and friends:
``/scim/v2/Users`` and ``/scim/v2/Groups`` backed by the F8 org model
(``org_memberships``, ``invitations``, ``project_role_overrides``) plus two
tables of their own (migration ``046_scim_provisioning``). Licensed MPL-2.0
like the rest of the core, because a self-hosted install deserves to know WHO
is in its tenant even before anyone pays.

MODULE MAP
----------
``constants``    URNs, caps, role vocabulary, the ``SCIM_ENABLED`` kill switch.
``errors``       the RFC 7644 §3.12 error vocabulary + :class:`ScimApiError`.
``protocol``     pure wire-format builders (resources, meta, ListResponse, paging).
``filters``      the ``filter`` grammar (RFC 7644 §3.4.2.2): parser + matcher.
``tokens``       org-scoped bearer credentials - issue / authenticate / revoke.
``provisioning`` the translation layer onto the tenancy tables (the interesting
                 part: joiner-leaver, holds-as-invitations, group->role).

The HTTP glue deliberately lives OUTSIDE this package, in ``routers/scim.py``,
so the directory below contains no FastAPI import at all.

THE ``ee/`` EXTRACTION BOUNDARY (why this package is shaped the way it is)
--------------------------------------------------------------------------
SCIM is a plausible BUSL-1.1 premium feature. Making that move mechanical means
honouring four rules WHILE it is still core:

1. **Framework-free.** Nothing under ``scim/`` imports FastAPI, Starlette or an
   ORM session. Routing, content negotiation and status codes belong to
   ``routers/scim.py``; refusals are raised as :class:`~scim.errors.ScimApiError`
   and rendered at the edge.
2. **Lazy, function-local collaborators.** Everything this package borrows from
   the core - ``repositories.org_repository``, ``services.idp_group_mapping``,
   ``services.audit``, ``services.email_service`` and the invite accept-link
   builder in ``routers.orgs`` - is imported INSIDE the function that uses it.
   Extraction is therefore a copy plus a handful of re-pointed import lines, and
   no import cycle can form during the transition.
3. **Constructor injection everywhere.** Repositories and the invite-notification
   hook are constructor arguments with lazy-singleton fallbacks, so an ee
   subclass can substitute its own storage/transport without touching callers.
4. **One tenant rule, stated once.** The organisation id enters ONLY through
   :class:`~scim.tokens.ScimPrincipal` (derived from the verified credential) and
   is threaded into every statement. No path segment, query parameter or body
   field can nominate a tenant - which is also what makes the cross-org tests in
   ``tests/test_scim_api.py`` meaningful rather than decorative.

Extraction recipe (unchanged since F9.5's open-core split): copy
``platform/backend/scim/`` to ``ee/scim/``, copy the two routers from
``routers/scim.py``, re-point the lazy imports at their core homes, and mount the
result behind the licence guard in ``app_factory``. No core module imports from
``ee/``, so the community build keeps compiling either way.
"""

from scim.constants import SCIM_CONTENT_TYPE, scim_enabled
from scim.errors import ScimApiError
from scim.provisioning import ScimProvisioningService
from scim.tokens import ScimPrincipal, ScimTokenRepository

__all__ = [
    "SCIM_CONTENT_TYPE",
    "ScimApiError",
    "ScimPrincipal",
    "ScimProvisioningService",
    "ScimTokenRepository",
    "scim_enabled",
]

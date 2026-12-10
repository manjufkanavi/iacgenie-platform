# SPDX-License-Identifier: MPL-2.0
"""SCIM error vocabulary (RFC 7644 §3.12) - the refusals this surface speaks.

WHY NOT THE HOUSE ENVELOPE
--------------------------
``routers/orgs.py`` and friends answer failures with ``{"error", "message",
"code"}``. A SCIM connector parses ``{"schemas": [<Error urn>], "status",
"scimType", "detail"}`` and understands nothing else; emitting the house shape
on ``/scim`` would leave Okta displaying "[HTTP 409]" where an operator needs
"uniqueness". So ``/scim`` speaks ONE dialect, encoded here.

Refusals are RAISED as :class:`ScimApiError` from anywhere inside ``scim/`` -
including deep in the provisioning service - and rendered once at the HTTP
boundary by :func:`routers.scim.register_scim_error_handler`. Keeping
``HTTPException`` out of this package is what makes it portable to ``ee/``.
"""

from __future__ import annotations

from typing import Any

from scim.constants import ERROR_SCHEMA_URI

# ---------------------------------------------------------------------------
# scimType discriminators (RFC 7644 §3.12) used by this implementation
# ---------------------------------------------------------------------------

ERR_INVALID_AUTH = "invalidAuth"
ERR_INVALID_AUTH_Z = "invalidAuthZ"
ERR_INVALID_FILTER = "invalidFilter"
ERR_INVALID_OPERATION = "invalidOperation"
ERR_INVALID_PASSWORD = "invalidPassword"
ERR_INVALID_SYNTAX = "invalidSyntax"
ERR_INVALID_VALUE = "invalidValue"
ERR_NOT_FOUND = "notFound"
ERR_TOO_MANY = "tooMany"
#: Catch-all for "we could not answer" - notably a storage outage, which is an
#: OPERATIONAL fact, not bad input. RFC 7644 lists no server-error type, so
#: connectors read the HTTP status (503) and the ``detail``.
ERR_GENERAL = "general"
ERR_UNIQUENESS = "uniqueness"
ERR_UNSUPPORTED = "unsupported"

#: HTTP status paired with each ``scimType`` above where the surface is opinionated.
_STATUS_BY_TYPE: dict[str, int] = {
    ERR_INVALID_AUTH: 401,
    ERR_INVALID_AUTH_Z: 403,
    ERR_INVALID_FILTER: 400,
    ERR_INVALID_OPERATION: 400,
    ERR_INVALID_PASSWORD: 400,
    ERR_INVALID_SYNTAX: 400,
    ERR_INVALID_VALUE: 400,
    ERR_NOT_FOUND: 404,
    ERR_TOO_MANY: 400,
    ERR_GENERAL: 500,
    ERR_UNIQUENESS: 409,
    ERR_UNSUPPORTED: 501,
}


class ScimApiError(Exception):
    """A refusal expressed in SCIM's own error vocabulary.

    Attributes:
        status_code: HTTP status to answer with.
        scim_type: the ``scimType`` discriminator clients branch on.
        detail: human-readable reason (SAFE to show an operator - never echo a
            credential, a token hash or another tenant's identifier).
    """

    def __init__(self, status_code: int, scim_type: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.scim_type = scim_type
        self.detail = detail

    def as_dict(self) -> dict[str, Any]:
        return error_body(
            self.detail, status_code=self.status_code, scim_type=self.scim_type
        )


def error_body(
    detail: str, *, status_code: int = 400, scim_type: str = ERR_INVALID_VALUE
) -> dict[str, Any]:
    """Render the §3.12 Error envelope."""
    return {
        "schemas": [ERROR_SCHEMA_URI],
        "status": str(int(status_code)),
        "scimType": scim_type,
        "detail": detail,
    }


def scim_error(
    scim_type: str, detail: str, *, status_code: int | None = None
) -> ScimApiError:
    """Build a refusal, defaulting the status from the type's usual meaning."""
    resolved = status_code if status_code is not None else _STATUS_BY_TYPE.get(
        scim_type, 400
    )
    return ScimApiError(resolved, scim_type, detail)


def err_not_found(resource_type: str, identifier: str) -> ScimApiError:
    """404 that never confirms the resource exists in ANOTHER organisation."""
    return scim_error(ERR_NOT_FOUND, f"{resource_type} {identifier} does not exist.")


def err_invalid_value(message: str) -> ScimApiError:
    return scim_error(ERR_INVALID_VALUE, message)


def err_invalid_operation(message: str) -> ScimApiError:
    return scim_error(ERR_INVALID_OPERATION, message)


def err_invalid_filter(message: str) -> ScimApiError:
    return scim_error(ERR_INVALID_FILTER, message)


def err_uniqueness(message: str) -> ScimApiError:
    return scim_error(ERR_UNIQUENESS, message)


def err_invalid_auth(message: str = "A valid SCIM bearer token is required.") -> ScimApiError:
    return scim_error(ERR_INVALID_AUTH, message)


def err_store_unavailable(store: str = "SCIM credential store") -> ScimApiError:
    """503: the database behind a SCIM operation is unreachable or unmigrated.

    Deliberately NOT a 401 - pretending a storage outage is an authentication
    failure would send an operator hunting for a revoked token instead of a dead
    pool. Mirrors ``IDP_MAPPING_STORE_UNAVAILABLE`` in ``routers/idp_mapping.py``.
    """
    return scim_error(
        ERR_GENERAL,
        f"{store} is unavailable - check the database connection and that "
        f"migration 046 has been applied.",
        status_code=503,
    )


def err_unauthorized(message: str) -> ScimApiError:
    return scim_error(ERR_INVALID_AUTH_Z, message)

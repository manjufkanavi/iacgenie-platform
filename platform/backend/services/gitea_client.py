"""Minimal Gitea client: read (and optionally write) playbook content (F1.3).

WHY THIS IS SMALL ON PURPOSE
----------------------------
The CONFIGURE stage needs exactly one thing from a Git forge: the CONTENT of a
playbook that lives in a repository the platform does not own. Everything else
(pull requests, branch protection, webhook registration, the whole repo-binding
UX) is F1.6 territory. This module therefore implements two verbs and stops:

* :func:`fetch_raw` - ``GET /api/v1/repos/{repo}/raw/{branch}/{path}``, the byte
  content of one file at one ref;
* :func:`put_file`  - ``PUT /api/v1/repos/{repo}/contents/{path}``, used to
  register GENERATED playbook content so a converge is reproducible from the
  repository rather than from a workspace scratchpad.

DEGRADATION IS THE FEATURE, NOT AN EXCEPTION
--------------------------------------------
Gitea is OPTIONAL infrastructure. When ``GITEA_URL``/``GITEA_TOKEN`` are unset,
when the repository is absent (404), or when the network blips, these coroutines
return ``None`` and log a WARNING - the caller (:mod:`agents.cm_stage_agent`)
then falls back to ``binding.config['playbook']`` semantics already implemented
by :func:`services.cm_runner.prepare_workspace`. A pipeline must never die
because a forge it merely consults had a bad afternoon; equally it must never
pretend it fetched something it did not.

THE TOKEN NEVER TRAVELS FAR
---------------------------
``GITEA_TOKEN`` is read lazily per call (so tests and rotating deployments can
change it without restarting), placed in an ``Authorization: Bearer`` header,
and NEVER logged, echoed in an exception message or embedded in a URL. Log lines
here carry the repository, the path and the HTTP status - coordinates, not
credentials - matching the OpenBao discipline in :mod:`services.cm_runner`.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

#: Environment knobs (documented alongside the CM_* vars in .env.example).
GITEA_URL_ENV = "GITEA_URL"
GITEA_TOKEN_ENV = "GITEA_TOKEN"

#: Gitea REST API version this client speaks.
API_VERSION = "v1"

#: Per-request budget. A forge that cannot answer a raw-file read in ten seconds
#: is not going to help a converge finish inside its own timeout.
REQUEST_TIMEOUT_SECONDS = 10.0

#: Commit-message convention for generated content (kept searchable in history).
GENERATED_COMMIT_PREFIX = "chore(iacgenie): "


def _base_url() -> str:
    """Trimmed ``GITEA_URL`` or ``''`` when unconfigured."""
    return (os.getenv(GITEA_URL_ENV) or "").strip().rstrip("/")


def _token() -> str:
    """Trimmed ``GITEA_TOKEN`` or ``''`` when unconfigured. Never logged."""
    return (os.getenv(GITEA_TOKEN_ENV) or "").strip()


def configured() -> bool:
    """Are BOTH halves present? A URL without a token cannot read private repos.

    Read at CALL time rather than import time: configuration arrives from the
    environment (or a secrets mount) after this module has been imported.
    """
    return bool(_base_url()) and bool(_token())


def redacted_target(url: str) -> str:
    """URL with any userinfo stripped, safe for logs and exceptions."""
    text = str(url or "")
    if "://" not in text:
        return text
    scheme, _, remainder = text.partition("://")
    if "@" in remainder.split("/", 1)[0]:
        remainder = remainder.split("@", 1)[1]
        return f"{scheme}://{remainder}"
    return text


def _headers(token: str) -> Dict[str, str]:
    headers = {"Accept": "application/json"}
    if token:
        # Bearer, not basic: Gitea tokens rotate and a bearer header keeps the
        # credential out of any URL a proxy might log.
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _clean(*parts: Any) -> Optional[str]:
    """Join non-blank path segments, or ``None`` when any segment is unusable."""
    cleaned = [str(part or "").strip().strip("/") for part in parts]
    if not all(cleaned):
        return None
    return "/".join(segment for segment in cleaned if segment)


async def fetch_raw(repo: str, branch: str, path: str) -> Optional[str]:
    """Read one file from a repository; ``None`` whenever it cannot be read.

    Args:
        repo: ``owner/name`` slug.
        branch: Branch, tag or commit sha to read from.
        path: Repository-relative file path.

    Returns:
        The decoded body, or ``None`` when Gitea is unconfigured, the inputs are
        blank, the response is 404/non-2xx, or the request raised. Callers treat
        ``None`` as "fall back to what the binding already carries".
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping raw fetch of %s/%s", repo, path)
        return None
    joined = _clean(path)
    if not repo or not str(branch or "").strip() or not joined:
        logger.warning("gitea fetch requested with incomplete coordinates")
        return None

    url = f"{_base_url()}/api/{API_VERSION}/repos/{repo}/raw/{branch}/{joined}"
    return await _request("GET", url, expect_text=True)


async def put_file(
    repo: str,
    branch: str,
    path: str,
    content: str,
    message: str,
) -> bool:
    """Create-or-update one file in a repository.

    Used to register GENERATED playbook content so the converge is auditable in
    the forge. Returns ``True`` only when the forge acknowledged the write; a
    refusal is a ``False`` plus a warning, never a silent success.
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping content write to %s/%s", repo, path)
        return False
    joined = _clean(path)
    if not repo or not str(branch or "").strip() or not joined:
        logger.warning("gitea write requested with incomplete coordinates")
        return False

    url = f"{_base_url()}/api/{API_VERSION}/repos/{repo}/contents/{joined}"
    payload = {
        "content": content,
        "message": message or f"{GENERATED_COMMIT_PREFIX}update {joined}",
        "branch": branch,
    }
    result = await _request("PUT", url, json_body=payload)
    return result is not None


async def _request(
    method: str,
    url: str,
    *,
    expect_text: bool = False,
    json_body: Optional[Dict[str, Any]] = None,
) -> Optional[Any]:
    """One HTTP round trip, collapsing every failure mode into ``None``.

    httpx is imported here (not at module scope) so environments without it -
    and unit tests that stub it - keep working, exactly as :mod:`services.cm_runner`
    keeps docker optional.
    """
    try:
        import httpx  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - a missing dependency degrades, never crashes
        logger.warning("httpx unavailable - gitea leg disabled")
        return None

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.request(
                method,
                url,
                headers=_headers(_token()),
                json=json_body,
            )
    except Exception as exc:  # noqa: BLE001 - network faults are expected weather
        # Coordinates only: the Authorization header is never part of this message.
        logger.warning(
            "gitea %s %s failed: %s",
            method,
            redacted_target(url),
            type(exc).__name__,
        )
        return None

    status = getattr(response, "status_code", 0)
    if status == 404:
        logger.warning("gitea %s %s: not found (404)", method, redacted_target(url))
        return None
    if status >= 400:
        logger.warning("gitea %s %s: HTTP %s", method, redacted_target(url), status)
        return None
    if expect_text:
        try:
            return response.text
        except Exception:  # noqa: BLE001 - an undecodable body is a miss, not a crash
            logger.warning("gitea %s: response body could not be decoded", method)
            return None
    return response

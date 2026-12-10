# SPDX-License-Identifier: MPL-2.0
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

WHAT F6.4 ADDED (WITHOUT DISTURBING ANYTHING ABOVE)
---------------------------------------------------
The brownfield ADOPTION flow needs more than "read one file / write one file":
a per-import migration branch (:func:`get_repo` for the default branch to fork
from, :func:`branch_exists` to learn whether creation must be requested,
:func:`file_sha` for the sha Gitea demands on an update), and post-adoption
CLEANUP commits (:func:`delete_file`, once the declarative import blocks have
landed in state). Those four verbs sit BELOW the originals, and :func:`put_file`
grew two KEYWORD-ONLY optional parameters (``new_branch``, ``sha``) that are
omitted from the payload when unset - so every existing positional caller
behaves byte-for-byte as before. The tri-state :func:`branch_exists` is the one
deliberate departure from "collapse failures to ``None``": it distinguishes 404
(absent) from "did not answer" (unknown), because those demand opposite
reactions from a caller.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional
from urllib.parse import quote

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
    *,
    new_branch: Optional[str] = None,
    sha: Optional[str] = None,
) -> bool:
    """Create-or-update one file in a repository.

    Used to register GENERATED playbook content so the converge is auditable in
    the forge, and (F6.4) to push a brownfield ADOPTION's generated config onto
    a per-import migration branch. Returns ``True`` only when the forge
    acknowledged the write; a refusal is a ``False`` plus a warning, never a
    silent success.

    Keyword-only extras (both OPTIONAL, so every existing positional caller is
    untouched):

    * ``new_branch`` - asks Gitea to CREATE this branch from the repository's
      default branch while writing. Without it a write to a nonexistent branch
      simply fails, and the adoption flow would need a git client (or a second
      round trip) to branch at all.
    * ``sha`` - the blob sha the contents API reported for the file being
      REPLACED. Gitea requires it on updates; supplying it turns a blind
      overwrite into an optimistic-concurrency write, so a concurrent human edit
      is refused instead of clobbered.

    Neither key enters the payload when it is ``None``: sending
    ``"new_branch": null`` confuses some Gitea builds, and an empty ``sha`` is
    read as "no expectation" rather than "unset".
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping content write to %s/%s", repo, path)
        return False
    joined = _clean(path)
    if not repo or not str(branch or "").strip() or not joined:
        logger.warning("gitea write requested with incomplete coordinates")
        return False

    url = f"{_base_url()}/api/{API_VERSION}/repos/{repo}/contents/{joined}"
    payload: Dict[str, Any] = {
        # Raw string, NOT base64: this is the convention every existing caller
        # already depends on, and switching encodings underneath them would
        # silently corrupt playbooks.
        "content": content,
        "message": message or f"{GENERATED_COMMIT_PREFIX}update {joined}",
        "branch": branch,
    }
    if new_branch:
        payload["new_branch"] = new_branch
    if sha:
        payload["sha"] = sha
    result = await _request("PUT", url, json_body=payload)
    return result is not None


# ---------------------------------------------------------------------------
# Adoption-lane verbs (F6.4). Added ADDITIVELY: nothing above changed shape, so
# every existing caller (agents.cm_stage_agent and friends) keeps behaving
# exactly as before. WHY THEY EXIST: adopting brownfield infrastructure needs a
# PER-IMPORT BRANCH (branch_exists + put_file(new_branch=...)), the CURRENT blob
# sha before replacing a file (file_sha), the repository's default branch to fork
# from (get_repo), and post-adoption CLEANUP COMMITS that delete the import
# blocks (delete_file). The forge stays advisory-but-real throughout: False/None
# is never a silent success, and the token never appears in a log line.
# ---------------------------------------------------------------------------


def _json_of(response: Any) -> Optional[Dict[str, Any]]:
    """Parsed JSON body of a response, or ``None`` when it is not a JSON object.

    Kept tiny and forgiving on purpose: a forge that answers 200 with HTML (a
    captive proxy, a misconfigured ingress) must degrade to ``None`` rather than
    raise deep inside the adoption flow.
    """
    loader = getattr(response, "json", None)
    if not callable(loader):
        return None
    try:
        parsed = loader()
    except Exception:  # noqa: BLE001 - an undecodable body is a miss, not a crash
        logger.warning("gitea: response body was not parsable JSON")
        return None
    return parsed if isinstance(parsed, dict) else None


async def get_repo(repo: str) -> Optional[Dict[str, Any]]:
    """Describe one repository; ``None`` whenever it cannot be read.

    The adoption flow needs the ``default_branch`` field to know which branch a
    NEW migration branch should fork from, and a wrong guess there produces a
    branch full of unrelated history. Any failure (unconfigured, 404, network)
    collapses to ``None`` and the caller turns that into a loud refusal.
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping repo read for %s", repo)
        return None
    if not repo or not str(repo).strip():
        logger.warning("gitea repo read requested without a repository")
        return None
    url = f"{_base_url()}/api/{API_VERSION}/repos/{repo}"
    return _json_of(await _request("GET", url))


async def branch_exists(repo: str, branch: str) -> Optional[bool]:
    """Tri-state existence probe for one branch.

    ``True`` on 2xx, ``False`` on 404, ``None`` on ANY other failure. The third
    value is the point: "the branch is absent" and "the forge did not answer"
    require DIFFERENT reactions (create versus refuse), so collapsing them --
    which :func:`_request` does by default -- would be a lie in one direction or
    the other. Callers may treat ``None`` as unknown and retry the create path
    tolerantly.
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping branch probe for %s", repo)
        return None
    if not repo or not str(branch or "").strip():
        logger.warning("gitea branch probe requested with incomplete coordinates")
        return None
    quoted = quote(str(branch).strip(), safe="")
    url = f"{_base_url()}/api/{API_VERSION}/repos/{repo}/branches/{quoted}"
    response = await _request("GET", url, allow_404=True)
    if response is None:
        return None
    status = int(getattr(response, "status_code", 0) or 0)
    if 200 <= status < 300:
        return True
    if status == 404:
        return False
    logger.warning("gitea branch probe %s@%s: HTTP %s", repo, branch, status)
    return None


async def file_sha(repo: str, ref: str, path: str) -> Optional[str]:
    """Current blob/object sha of one file at one ref; ``None`` when absent.

    Gitea REFUSES to update a file whose ``sha`` does not match what it holds,
    so an adoption that pushes several files must read each sha first -- it is
    both the price of admission for an update and an accidental form of
    optimistic concurrency against whoever else is editing the branch. The
    contents API answers with an OBJECT for a file (an array for a directory),
    hence the tolerant extraction below.
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping sha read for %s/%s", repo, path)
        return None
    joined = _clean(path)
    if not repo or not str(ref or "").strip() or not joined:
        logger.warning("gitea sha read requested with incomplete coordinates")
        return None
    url = (
        f"{_base_url()}/api/{API_VERSION}/repos/{repo}/contents/{joined}"
        f"?ref={quote(str(ref).strip(), safe='')}"
    )
    payload = _json_of(await _request("GET", url))
    if not payload:
        return None
    sha = str(payload.get("sha") or "").strip()
    return sha or None


async def delete_file(
    repo: str,
    branch: str,
    path: str,
    sha: Optional[str],
    message: str,
) -> bool:
    """Delete one file from a branch; ``True`` only on forge acknowledgement.

    Needed by the post-adoption cleanup (F6.7): once the declarative import
    blocks have landed in state, a file that held NOTHING BUT import blocks is
    deleted rather than committed as an empty husk. Deletions are commits like
    any other, so they carry a message -- and the sha when known, for the same
    concurrency reason as :func:`put_file`.
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping delete of %s/%s", repo, path)
        return False
    joined = _clean(path)
    if not repo or not str(branch or "").strip() or not joined:
        logger.warning("gitea delete requested with incomplete coordinates")
        return False
    url = f"{_base_url()}/api/{API_VERSION}/repos/{repo}/contents/{joined}"
    payload: Dict[str, Any] = {
        "branch": branch,
        "message": message or f"{GENERATED_COMMIT_PREFIX}delete {joined}",
    }
    if sha:
        payload["sha"] = sha
    result = await _request("DELETE", url, json_body=payload)
    return result is not None


async def fetch_tree(repo: str, branch: str) -> Optional[List[Dict[str, Any]]]:
    """List the repository tree at a ref (FLAT and recursive); ``None`` on any failure.

    Added by F6.5 (code-adoption path): the evaluator has to decide WHICH files
    under a directory are IaC before it can fetch a single byte of them. One
    recursive listing beats N speculative raw reads -- the forge is asked once,
    and an absent directory is answered by an empty tree rather than a pile of
    404s. Degradation contract identical to :func:`fetch_raw`: ``None`` means
    "the forge did not answer (or is not configured)", never "the repository is
    empty" -- callers must not confuse the two.
    """
    if not configured():
        logger.debug("gitea unconfigured - skipping tree listing of %s@%s", repo, branch)
        return None
    if not repo or not str(branch or "").strip():
        logger.warning("gitea tree listing requested with incomplete coordinates")
        return None
    quoted = quote(str(branch).strip(), safe="")
    url = f"{_base_url()}/api/{API_VERSION}/repos/{repo}/git/trees/{quoted}?recursive=1"
    parsed = _json_of(await _request("GET", url))
    if parsed is None:
        return None
    tree = parsed.get("tree")
    return tree if isinstance(tree, list) else None


async def _request(
    method: str,
    url: str,
    *,
    expect_text: bool = False,
    json_body: Optional[Dict[str, Any]] = None,
    allow_404: bool = False,
) -> Optional[Any]:
    """One HTTP round trip, collapsing every failure mode into ``None``.

    httpx is imported here (not at module scope) so environments without it -
    and unit tests that stub it - keep working, exactly as :mod:`services.cm_runner`
    keeps docker optional.

    ``allow_404`` (default ``False``, i.e. TODAY'S SEMANTICS UNCHANGED) hands a
    404 RESPONSE back instead of collapsing it to ``None``. Existence probes
    need that distinction: "the branch is not there" and "the forge did not
    answer" demand opposite reactions from a caller, and flattening both to
    ``None`` would make a network blip indistinguishable from a missing ref.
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
        if allow_404:
            logger.debug("gitea %s %s: not found (404, surfaced to caller)", method, redacted_target(url))
            return response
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

# SPDX-License-Identifier: MPL-2.0
"""Re-point the ``Host`` header at the host daemon when a URL uses Docker's alias.

WHY THIS SHIM EXISTS
--------------------
Inference usually runs on the HOST (Splash/Ollama/LM Studio/vLLM listening on
``127.0.0.1:8000``) while the backend lives in a CONTAINER. Containers cannot
use their own loopback, so configs point at Docker's published gateway name
``http://host.docker.internal:8000/v1`` - correct for reaching the host, WRONG
for the virtual host the daemon advertises. Two facts collide:

* the host daemon binds LOOPBACK and several of them VET ``Host`` against it,
  answering ``Host: host.docker.internal:8000`` with a bare **403** although TCP,
  TLS, the API key and the path were all fine;
* httpx, the OpenAI SDK and LiteLLM DERIVE ``Host`` from the URL they were
  handed, so the alias name goes out on the wire whether anybody wanted it or
  not. The container gateway forwards the request untouched, carrying the alias.

Before this module the only escape hatch was manual: paste
``{"Host": "127.0.0.1:8000"}`` into the model config's Custom Headers. Operators
do not guess that incantation, so the wizard blamed their credentials for a
header they never authored.

WHAT IT CHANGES (AND WHAT IT NEVER TOUCHES)
-------------------------------------------
It translates the bookkeeping NAME back into the ADDRESS the daemon wants::

    http://host.docker.internal:8000/v1  ->  {"Host": "127.0.0.1:8000"}

Three guarantees keep it safe to fold into every outbound call site:

* RESERVED NAMES ONLY - ``host.docker.internal`` (Docker Desktop/Engine) and
  ``host.containers.internal`` (Podman) are the sole triggers. A public or LAN
  endpoint keeps the Host the HTTP client already computed;
* AN EXPLICIT HOST WINS - if the caller's own headers pin ``Host`` (any casing)
  the shim stands down and returns ``{}``. An operator who wrote one meant it;
* NOTHING ELSE MOVES - no rewriting of scheme, port, path or auth. Callers lay
  the returned pair UNDER their headers, so precedence stays obvious.

THE OTHER HALF OF THE SAME TRAP: LOOPBACK INPUT
-----------------------------------------------
Knowing the alias is not enough - users type the URL they use ON THEIR HOST. The
wizard's own hint is ``http://127.0.0.1:8000/v1``, which is perfect advice for a
terminal and fatal inside a container, where ``127.0.0.1`` is the BACKEND itself:
TCP connects to whatever the backend happens to listen on and otherwise hangs up
with "connection refused" - a fault that looks like a dead daemon, not a typo.

:func:`effective_base_url` closes that gap with no configuration at all::

    http://127.0.0.1:8000/v1 -> http://host.docker.internal:8000/v1

so the user types the host-side URL, the dial leaves through Docker's gateway and
:func:`gateway_host_override` still presents ``Host: 127.0.0.1:8000``. Nothing in
between asks the operator to learn Docker networking or hand-write a header.
Services that live INSIDE the compose network are addressed by service name
(``http://vllm:8000``), never loopback, so the rewrite cannot swallow them.
"""

from urllib.parse import urlparse, urlunparse

#: Names Docker/Podman publish for "the machine running my container". They are
#: resolved by the RUNTIME, not by DNS, hence the closed set rather than a match.
HOST_GATEWAY_ALIASES = frozenset({"host.docker.internal", "host.containers.internal"})

#: What the host-side daemon actually bound to, and therefore what it accepts.
LOOPBACK_HOST = "127.0.0.1"

#: Addresses that mean "me" wherever they appear. Inside the backend container
#: they name the CONTAINER, so they can never denote a host-run inference server.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: The spelling emitted for "the machine running my container" (see above).
GATEWAY_ALIAS = "host.docker.internal"


def _claims_host(existing_headers: object) -> bool:
    """True when the caller already pinned a ``Host`` header, however spelled."""
    headers = existing_headers if isinstance(existing_headers, dict) else {}
    return any(str(key).lower() == "host" for key in headers)


def gateway_host_override(
    base_url: str, existing_headers: dict | None = None
) -> dict[str, str]:
    """Return ``{'Host': '127.0.0.1:<port>'}`` when ``base_url`` targets Docker's
    host-gateway alias, else ``{}``. Explicit Host in ``existing_headers`` wins.

    Args:
        base_url: the configured endpoint, e.g. ``http://host.docker.internal:8000/v1``.
        existing_headers: headers the caller intends to send; a ``Host`` among them
            (matched case-insensitively) suppresses the shim entirely.

    Returns:
        Zero-or-one header mapping. Empty for every ordinary endpoint, for a
        blank/unparsable URL and whenever the caller speaks for itself. Fold the
        result UNDER the caller's headers - never over them.
    """
    try:
        parsed = urlparse(str(base_url or "").strip())
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:  # malformed authority: stray bracket, non-numeric port
        return {}

    if hostname not in HOST_GATEWAY_ALIASES or _claims_host(existing_headers):
        return {}

    # Portless URLs mean the protocol default; the shim mirrors what the client
    # would dial so Host and the connect target agree.
    effective_port = port or (443 if parsed.scheme == "https" else 80)
    return {"Host": f"{LOOPBACK_HOST}:{effective_port}"}


def effective_base_url(base_url: str) -> str:
    """Translate loopback LLM endpoints to Docker's host-gateway alias.
    Inside the backend container, loopback addresses refer to the container
    itself, never to a host-run inference server (Splash etc.), so a user-typed
    http://127.0.0.1:8000/v1 is silently rewritten to
    http://host.docker.internal:8000/v1 (gateway_host_override then supplies
    the Host header Splash vets). Non-loopback URLs pass through unchanged.
    Services that legitimately run INSIDE the container network are addressed
    by compose service name (e.g. http://vllm:8000), never loopback, so this
    translation cannot collide with them.

    Args:
        base_url: the endpoint exactly as the operator typed it, loopback or not.

    Returns:
        The URL to DIAL. Loopback authorities become Docker's gateway alias with
        the port preserved (a portless URL stays portless); everything else -
        public endpoints, compose service names, blanks and unparsable junk -
        comes back byte-for-byte as supplied. Never raises: a garbled Base URL
        is somebody else's problem to report, not an exception to throw here.
    """
    try:
        parsed = urlparse(str(base_url or "").strip())
        hostname = (parsed.hostname or "").strip("[]").lower()
        port = parsed.port  # raises ValueError on a non-numeric port
    except ValueError:  # stray bracket, non-numeric port: leave it alone
        return base_url

    if hostname not in _LOOPBACK_HOSTS:
        return base_url

    # Credentials ride along in the authority; keep them or basic-auth setups
    # lose their password during the rename.
    userinfo, separator, _ = parsed.netloc.rpartition("@")
    prefix = f"{userinfo}{separator}" if separator else ""
    port_part = "" if port is None else f":{port}"
    return urlunparse(parsed._replace(netloc=f"{prefix}{GATEWAY_ALIAS}{port_part}"))

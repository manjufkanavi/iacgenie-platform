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
"""

from urllib.parse import urlparse

#: Names Docker/Podman publish for "the machine running my container". They are
#: resolved by the RUNTIME, not by DNS, hence the closed set rather than a match.
HOST_GATEWAY_ALIASES = frozenset({"host.docker.internal", "host.containers.internal"})

#: What the host-side daemon actually bound to, and therefore what it accepts.
LOOPBACK_HOST = "127.0.0.1"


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

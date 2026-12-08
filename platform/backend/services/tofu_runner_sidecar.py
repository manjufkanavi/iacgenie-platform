#!/usr/bin/env python3
"""VFY-2.1: Tofu runner sidecar HTTP server.

Exposes the TofuRunner interface over HTTP so the backend can delegate tofu
execution to this isolated container instead of running tofu in-process.

Endpoints:
  GET  /health           -> 200 OK
  POST /run              -> execute one stage, return StageResult JSON

Security posture:
  - Non-root user
  - Read-only rootfs except workspace volume
  - No docker socket
  - Internal network only (no published ports)
"""

import asyncio
import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlparse, parse_qs

# Import the runner from the mounted backend code
sys.path.insert(0, '/app')
from services.tofu_runner import TofuRunner, VALID_COMMANDS

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("tofu-runner-sidecar")

# Global runner instance (singleton)
_runner: TofuRunner | None = None


def get_runner() -> TofuRunner:
    """Lazy-initialize the singleton runner."""
    global _runner
    if _runner is None:
        _runner = TofuRunner()
        logger.info(
            "Initialized TofuRunner: workspace_root=%s tofu_bin=%s",
            _runner.workspace_root,
            _runner.tofu_bin,
        )
    return _runner


class Handler(BaseHTTPRequestHandler):
    """Simple HTTP handler for health + run endpoints."""

    def log_message(self, format, *args):
        """Override to use our logger instead of stderr."""
        logger.info("%s - %s", self.address_string(), format % args)

    def do_GET(self):
        """Health check endpoint."""
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "healthy"}).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        """Stage execution endpoint."""
        if self.path != "/run":
            self.send_response(404)
            self.end_headers()
            return

        # Read request body
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length)

        try:
            req = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"error": f"Invalid JSON: {exc}"}).encode()
            )
            return

        # Validate required fields
        session_id = req.get("session_id")
        command = req.get("command")
        attempt = req.get("attempt", 1)

        if not session_id or not command:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"error": "Missing session_id or command"}).encode()
            )
            return

        if command not in VALID_COMMANDS:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {"error": f"Unsupported command: {command}" }
                ).encode()
            )
            return

        # Execute the stage asynchronously
        try:
            result = asyncio.run(
                get_runner().run(
                    session_id=session_id,
                    command=command,
                    attempt=int(attempt),
                )
            )
            response_data = result.to_dict()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response_data).encode())
        except Exception as exc:
            logger.exception("Stage execution failed")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"error": str(exc)}).encode()
            )


def main():
    """Start the HTTP server."""
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    logger.info("Starting tofu runner sidecar on port %d", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
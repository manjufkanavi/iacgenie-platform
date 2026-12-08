#!/usr/bin/env python3
"""Dev relay: host.docker.internal:18000 -> 127.0.0.1:8000 (Splash) with Host rewrite.

Why: Splash binds 127.0.0.1 only and enforces an HTTP Host allow-list. Docker
containers reach the host via host.docker.internal, whose Host header Splash
rejects (403). This relay rewrites the Host header to 127.0.0.1:8000 so the
backend container can use Splash as an OpenAI-compatible LLM endpoint without
touching the launchd service.

Scope: dev-stack convenience only; one request/response pair per connection
(forwards Connection: close). Stdlib only. Committed dev tooling (GEN-BUG item 4); start with:
 nohup python3 scripts/dev/splash_relay.py >> ~/.iacgenie/logs/splash_relay.log 2>&1 &
"""
import re
import socket
import threading

LISTEN = ("0.0.0.0", 18000)
UPSTREAM = ("127.0.0.1", 8000)
FORWARDED_HOST = b"127.0.0.1:8000"


def pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(conn: socket.socket, addr) -> None:
    try:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        content_length = 0
        out_lines = []
        for ln in lines:
            low = ln.lower()
            if low.startswith(b"host:"):
                out_lines.append(b"Host: " + FORWARDED_HOST)
            elif low.startswith(b"connection:"):
                continue  # dropped; we append our own
            else:
                if low.startswith(b"content-length:"):
                    try:
                        content_length = int(ln.split(b":", 1)[1])
                    except ValueError:
                        pass
                out_lines.append(ln)
        out_lines.append(b"Connection: close")
        new_head = b"\r\n".join(out_lines) + b"\r\n\r\n"

        body = rest
        while len(body) < content_length:
            chunk = conn.recv(min(65536, content_length - len(body)))
            if not chunk:
                break
            body += chunk

        up = socket.create_connection(UPSTREAM, timeout=30)
        up.sendall(new_head + body)
        # Response pump (request fully sent; simple half-close model).
        while True:
            chunk = up.recv(65536)
            if not chunk:
                break
            conn.sendall(chunk)
        up.close()
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def main() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(LISTEN)
    srv.listen(64)
    print(f"splash-relay listening on {LISTEN} -> {UPSTREAM} (Host rewrite)")
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=handle, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    main()
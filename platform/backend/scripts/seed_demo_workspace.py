#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Seed a manual-demo OpenTofu workspace (developer utility — VFY-0.4).

Copies the newest completed ``generation_jobs`` code blob (or a built-in
provider-free sample) into ``$WORKSPACE_ROOT/{session_id}`` together with the
``.iacgenie-tofu.json`` authorization meta file, so the ``/api/tofu/*`` REST
endpoints can be exercised by hand with curl.

Usage inside the backend container::

    docker exec iacgenie_backend python /app/scripts/seed_demo_workspace.py \
        --session-id demo-tofu --email alice@example.com

Usage on the host (needs a reachable Postgres)::

    POSTGRES_PASSWORD=secret python platform/backend/scripts/seed_demo_workspace.py \
        --session-id demo-tofu --workspace-root "$WORKSPACE_ROOT"

Flags:
    --session-id       sandbox directory name under the workspace root
                       (must satisfy the runner's id rule:
                       ^[A-Za-z0-9][A-Za-z0-9._-]*$)
    --email            user whose id is written into the meta file (owner)
    --job-id           seed from this specific generation job instead of the
                       most recent COMPLETED one
    --broken           also write zz_undefined.tf referencing an unknown
                       variable so `tofu validate` yields real diagnostics
    --sample           ignore the DB payload and write a tiny provider-free
                       valid configuration (works offline: init/validate need
                       no registry egress)
    --workspace-root   defaults to $WORKSPACE_ROOT or /workspace/sandboxes

Exit codes: 0 = seeded, 2 = database unreachable/unusable (without --sample).

Dependencies: stdlib + sqlalchemy (psycopg2 driver). No app-module imports, so
this stays runnable from a bare shell.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote_plus

META_FILENAME = ".iacgenie-tofu.json"

#: Provider-free configuration: `tofu init` / `tofu validate` succeed offline.
SAMPLE_CONTENT = """terraform {
  required_version = ">= 1.6.0"
}

locals {
  environment = "demo"
  name        = "iacgenie-sample-${local.environment}"
}

output "sample_name" {
  value = local.name
}
"""

#: Deliberately invalid companion file (--broken) producing real diagnostics.
BROKEN_CONTENT = """output "boom" {
  value = var.this_variable_does_not_exist
}
"""

EXIT_DB_FAILURE = 2


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def build_database_url() -> str:
    """Sync SQLAlchemy URL assembled from the usual POSTGRES_* env vars."""
    host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
    port = os.environ.get("POSTGRES_PORT", "5432")
    user = os.environ.get("POSTGRES_USER", "iacgenie")
    password = os.environ.get("POSTGRES_PASSWORD", "")
    database = os.environ.get("POSTGRES_DATABASE", "iacgenie")
    return (
        f"postgresql+psycopg2://{quote_plus(user)}:{quote_plus(password)}"
        f"@{host}:{port}/{database}"
    )


def safe_relative_path(name: str) -> Optional[str]:
    """Normalize a stored file name; return None when it escapes the sandbox."""
    if not name or not isinstance(name, str):
        return None
    candidate = os.path.normpath(name.replace("\\", "/"))
    if not candidate or candidate.startswith("/") or candidate.startswith(".."):
        return None
    if candidate == "." or candidate.split(os.sep)[0] == "..":
        return None
    return candidate


def write_files(workspace_dir: Path, files: Iterable[Tuple[str, str]]) -> Tuple[int, List[str]]:
    """Write (relpath, content) pairs under ``workspace_dir``; skip unsafe names."""
    written = 0
    skipped: List[str] = []
    for raw_name, content in files:
        rel = safe_relative_path(raw_name)
        if rel is None:
            skipped.append(str(raw_name)[:120])
            continue
        dest = workspace_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content if isinstance(content, str) else str(content), encoding="utf-8")
        written += 1
    if skipped:
        print(f"WARN: rejected {len(skipped)} unsafe file name(s)", file=sys.stderr)
    return written, skipped


def iter_sample_files(broken: bool) -> Iterable[Tuple[str, str]]:
    yield ("main.tf", SAMPLE_CONTENT)
    if broken:
        yield ("zz_undefined.tf", BROKEN_CONTENT)


def parse_code_blob(blob: Any) -> List[Tuple[str, str]]:
    """Turn a generation_jobs.code payload into [(name, content), ...]."""
    if isinstance(blob, str):
        try:
            blob = json.loads(blob)
        except ValueError:
            # Treat a bare string payload as a single main.tf document.
            return [("main.tf", blob)] if blob.strip() else []
    if isinstance(blob, dict):
        blob = [blob]
    if not isinstance(blob, list):
        return []
    entries: List[Tuple[str, str]] = []
    for index, item in enumerate(blob):
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("path") or item.get("filename") or f"file_{index}.tf"
        content = item.get("content")
        if content is None:
            content = item.get("code") or ""
        entries.append((str(name), str(content)))
    return entries


def lookup_uid(engine: Any, email: str) -> Optional[str]:
    """SELECT id FROM users WHERE email = :email (raises on connection errors)."""
    from sqlalchemy import text

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, email FROM users WHERE email = :email LIMIT 1"),
            {"email": email},
        ).fetchone()
    if not row:
        return None
    mapping = row._mapping if hasattr(row, "_mapping") else dict(zip(("id", "email"), row))
    return str(mapping.get("id"))


def fetch_job(engine: Any, job_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Newest COMPLETED generation job carrying code (optionally pinned)."""
    from sqlalchemy import text

    sql = (
        "SELECT id, project_id, code FROM generation_jobs "
        "WHERE status = 'COMPLETED' AND code IS NOT NULL"
    )
    params: Dict[str, Any] = {}
    if job_id:
        sql += " AND id = :job_id"
        params["job_id"] = job_id
    sql += " ORDER BY created_at DESC LIMIT 1"
    with engine.connect() as conn:
        row = conn.execute(text(sql), params).fetchone()
    if not row:
        return None
    mapping = row._mapping if hasattr(row, "_mapping") else dict(row)
    return {
        "id": str(mapping.get("id")),
        "project_id": str(mapping.get("project_id") or ""),
        "code": mapping.get("code"),
    }


def write_meta(
    workspace_dir: Path,
    uid: str,
    email: str,
    project_id: str,
    source: str,
    broken: bool,
) -> Dict[str, Any]:
    meta = {
        "user_id": uid,
        "email": email,
        "project_id": project_id,
        "seeded_from_job": source,
        "seeded_at": datetime.now(timezone.utc).isoformat(),
        "broken": bool(broken),
    }
    (workspace_dir / META_FILENAME).write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--session-id", default="demo-tofu", help="sandbox directory name")
    parser.add_argument("--email", default="alice@example.com", help="owner email for the meta file")
    parser.add_argument("--job-id", default=None, help="specific generation job to seed from")
    parser.add_argument(
        "--broken",
        action="store_true",
        help="also write zz_undefined.tf so `tofu validate` fails realistically",
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="write a provider-free sample config instead of reading the DB",
    )
    parser.add_argument(
        "--workspace-root",
        default=os.environ.get("WORKSPACE_ROOT") or "/workspace/sandboxes",
        help="sandbox root (default: $WORKSPACE_ROOT or /workspace/sandboxes)",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    workspace_dir = Path(args.workspace_root) / args.session_id
    workspace_dir.mkdir(parents=True, exist_ok=True)

    uid = "unknown"
    project_id = ""
    source = "sample"
    files_written = 0

    # --- database access (always attempted; mandatory unless --sample) -------
    engine = None
    db_error: Optional[str] = None
    try:
        from sqlalchemy import create_engine

        engine = create_engine(build_database_url(), pool_pre_ping=True)
        resolved_uid = lookup_uid(engine, args.email)
        if resolved_uid:
            uid = resolved_uid
    except Exception as exc:  # noqa: BLE001 - CLI wants one clear message
        db_error = str(exc)

    if db_error and not args.sample:
        print(f"ERROR: database unavailable ({db_error})", file=sys.stderr)
        return EXIT_DB_FAILURE
    if db_error and args.sample:
        print(f"WARN: database unavailable ({db_error}); continuing with --sample.", file=sys.stderr)

    if not args.sample:
        if uid == "unknown":
            print(
                f"ERROR: no user with email {args.email!r} — seed/create that user first.",
                file=sys.stderr,
            )
            return EXIT_DB_FAILURE
        try:
            job = fetch_job(engine, args.job_id)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: could not read generation_jobs ({exc})", file=sys.stderr)
            return EXIT_DB_FAILURE
        if not job:
            hint = f" for id={args.job_id}" if args.job_id else ""
            print(
                f"ERROR: no COMPLETED generation_jobs row with code{hint} —"
                " rerun a generation or pass --sample.",
                file=sys.stderr,
            )
            return EXIT_DB_FAILURE
        project_id = job["project_id"]
        source = f"generation_jobs:{job['id']}"
        files_written, _skipped = write_files(workspace_dir, parse_code_blob(job["code"]))
        if files_written == 0:
            print("ERROR: selected generation job contained no writable files.", file=sys.stderr)
            return EXIT_DB_FAILURE

    # --- sample payload (explicit --sample, or forced by an unusable DB) -----
    if source == "sample":
        files_written, _skipped = write_files(workspace_dir, iter_sample_files(args.broken))
        if uid == "unknown":
            print(
                "WARN: RBAC meta holds user_id='unknown' and will therefore deny "
                "everyone; rerun with --email matching a user in a reachable DB.",
                file=sys.stderr,
            )
    elif args.broken:
        extra, _skipped = write_files(workspace_dir, [("zz_undefined.tf", BROKEN_CONTENT)])
        files_written += extra

    meta = write_meta(workspace_dir, uid, args.email, project_id, source, args.broken)

    summary = {
        "session_id": args.session_id,
        "workspace_dir": str(workspace_dir),
        "files_written": files_written,
        "source": source,
        "meta": meta,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

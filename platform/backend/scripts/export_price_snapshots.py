#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Export price snapshots into a versioned, air-gap-shippable JSON document.

WHY THIS SCRIPT EXISTS (EVOLUTION-PLAN F9.8)
--------------------------------------------
A disconnected installation cannot download AWS price lists - but it CAN receive
a file. This script freezes the contents of ``price_snapshots`` + ``price_terms``
(migration 014) into ONE self-describing JSON document that ships inside the
release bundle (``prices/price-snapshots.json``) and is replayed on arrival by
``POST /api/cost/pricing/import-snapshots``
(:func:`services.pricing.sync.import_snapshot_document`).

The document is VERSIONED and SELF-DESCRIBING on purpose:

    {
      "kind":           "iacgenie-price-snapshots",
      "schema_version": 1,
      "fetched_at":     "<newest upstream fetch stamp - the DATA's currency>",
      "exported_at":    "<when THIS file was written>",
      "origin":         "<who exported it>",
      "counts":         {"snapshots": n, "terms": m, "services": [...]},
      "prices_as_of":   {"earliest": "...", "latest": "..."},
      "snapshots": [ {"id", "service_code", "region", "effective_date", "source",
                      "checksum", "item_count", "fetched_at", "terms": [...] } ]
    }

Schema drift between exporter and loader is the classic way a bundle silently
half-installs, hence ``schema_version`` + ``kind`` in the header and a loader
that refuses an unknown revision instead of guessing.

TWO SOURCES, ONE FORMAT
-----------------------
``--database-url``/``DATABASE_URL``/``POSTGRES_*``
    Dump a LIVE installation (the normal release-build path).
``--from-seed``
    Dump the BUNDLED catalogue in :mod:`services.pricing.seed` - no database, no
    network. Used when the build host has no reachable Postgres, so a bundle is
    never shipped without SOME honest price data (clearly labelled ``source:
    seed``; it is approximate list pricing, not billing truth).

USAGE
-----
    cd platform/backend
    # live dump (inside the backend container or anywhere Postgres is reachable)
    python3 scripts/export_price_snapshots.py --out dist/prices/price-snapshots.json
    docker exec iacgenie_backend python /app/scripts/export_price_snapshots.py \\
        --out /tmp/price-snapshots.json --region us-east-1
    # curated/offline fallback for the bundle builder
    python3 scripts/export_price_snapshots.py --from-seed --out prices/price-snapshots.json

Exit codes: ``0`` = document written, ``2`` = database unreachable / bad usage.
Dependencies: stdlib + sqlalchemy (psycopg2 driver) for the live path; the
``--from-seed`` path needs neither.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:  # runnable from a bare checkout/container
    sys.path.insert(0, str(BACKEND_ROOT))

from services.pricing.seed import (  # noqa: E402  (path shim must precede imports)
    SEED_CHECKSUM,
    SEED_PRICES_AS_OF,
    SEED_REGION,
    SEED_SOURCE,
    seed_terms,
)
from services.pricing.sync import (  # noqa: E402
    PRICE_SNAPSHOT_SCHEMA_VERSION,
    build_snapshot_document,
    read_snapshot_dataset,
)

EXIT_OK = 0
EXIT_USAGE = 2

#: File name the bundle runtime (``bundle.sh``) and the docs refer to.
DEFAULT_OUTNAME = "price-snapshots.json"


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def build_database_url(explicit: Optional[str] = None) -> str:
    """Sync SQLAlchemy URL: explicit flag, then ``DATABASE_URL``, then POSTGRES_*."""
    if explicit:
        return explicit
    from_env = os.environ.get("DATABASE_URL", "").strip()
    if from_env:
        return from_env
    host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
    port = os.environ.get("POSTGRES_PORT", "5432")
    user = os.environ.get("POSTGRES_USER", "iacgenie")
    password = os.environ.get("POSTGRES_PASSWORD", "")
    database = os.environ.get("POSTGRES_DB") or os.environ.get(
        "POSTGRES_DATABASE", "iacgenie"
    )
    return (
        f"postgresql+psycopg2://{quote_plus(user)}:{quote_plus(password)}"
        f"@{host}:{port}/{database}"
    )


class SqlAlchemyAdapter:
    """Minimal duck-typed adapter so the pricing reader can speak to a raw URL.

    Mirrors the ``execute_query(sql, params)`` verb the rest of the platform uses
    (see :mod:`services.pricing.sync`), which keeps ONE reader implementation for
    the API process, this script and the tests.
    """

    def __init__(self, url: str) -> None:
        from sqlalchemy import create_engine

        self._engine = create_engine(url, pool_pre_ping=True)

    def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        from sqlalchemy import text

        with self._engine.connect() as conn:
            result = conn.execute(text(sql), params or {})
            return [dict(row) for row in result.mappings()]

    def dispose(self) -> None:
        self._engine.dispose()


def dataset_from_database(args: argparse.Namespace) -> Dict[str, Any]:
    """Read snapshots + terms out of a live PostgreSQL installation."""
    url = build_database_url(args.database_url)
    adapter = SqlAlchemyAdapter(url)
    try:
        return read_snapshot_dataset(
            adapter, service_codes=args.service_code, region=args.region
        )
    finally:
        adapter.dispose()


def dataset_from_seed(origin: str) -> Dict[str, Any]:
    """Freeze the BUNDLED catalogue (no database, no network) into the same shape.

    One pseudo-snapshot per service, stamped exactly the way
    :func:`services.pricing.sync.ensure_seed_if_empty` would store it, so an
    imported seed bundle behaves identically to a seeded installation.
    """
    grouped: Dict[Any, List[Dict[str, Any]]] = {}
    for term in seed_terms():
        key = (
            str(term.get("service_code")),
            str(term.get("region") or SEED_REGION),
        )
        grouped.setdefault(key, []).append(term)

    snapshots: List[Dict[str, Any]] = []
    terms_by_snapshot: Dict[str, List[Dict[str, Any]]] = {}
    for index, ((service_code, region), terms) in enumerate(sorted(grouped.items())):
        snapshot_id = f"seed-{service_code}-{region}-{index}"
        snapshots.append(
            {
                "id": snapshot_id,
                "service_code": service_code,
                "region": region,
                "effective_date": SEED_PRICES_AS_OF,
                "source": SEED_SOURCE,
                "checksum": SEED_CHECKSUM,
                "item_count": len(terms),
                # The catalogue carries no upstream fetch stamp: saying "unknown"
                # beats claiming a currency nobody measured.
                "fetched_at": None,
            }
        )
        terms_by_snapshot[snapshot_id] = terms

    return {
        "snapshots": snapshots,
        "terms_by_snapshot": terms_by_snapshot,
        "snapshot_count": len(snapshots),
        "term_count": sum(len(items) for items in terms_by_snapshot.values()),
        "origin": origin,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dump price_snapshots + price_terms into a versioned JSON "
        "document for air-gapped installations.",
    )
    parser.add_argument(
        "--out",
        default=os.path.join("prices", DEFAULT_OUTNAME),
        help=f"destination file (default: prices/{DEFAULT_OUTNAME})",
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="write the document to stdout instead of --out",
    )
    parser.add_argument(
        "--from-seed",
        action="store_true",
        help="export the bundled seed catalogue (no database required)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="SQLAlchemy URL (default: $DATABASE_URL, else POSTGRES_* env)",
    )
    parser.add_argument(
        "--service-code",
        action="append",
        default=[],
        metavar="CODE",
        help="restrict to one AWS bulk service code (repeatable)",
    )
    parser.add_argument("--region", default=None, help="restrict to one region")
    parser.add_argument(
        "--origin",
        default="",
        help="provenance label written into the document (host/db/bundle version)",
    )
    parser.add_argument(
        "--indent", type=int, default=2, help="JSON indentation (0 = compact)"
    )
    parser.add_argument("--quiet", action="store_true", help="suppress the summary")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    origin = args.origin or os.environ.get("HOSTNAME") or "export_price_snapshots"
    try:
        if args.from_seed:
            dataset = dataset_from_seed("bundled-seed-catalogue")
        else:
            dataset = dataset_from_database(args)
    except ImportError as exc:
        print(
            f"ERROR: sqlalchemy/psycopg2 unavailable for the live export ({exc}); "
            "rerun with --from-seed to ship the bundled catalogue instead.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    except Exception as exc:  # unreachable DB, missing table, bad credentials
        print(
            f"ERROR: could not read the price tables ({exc}). Rerun with "
            "--from-seed to ship the bundled catalogue instead.",
            file=sys.stderr,
        )
        return EXIT_USAGE

    document = build_snapshot_document(
        dataset,
        exported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        origin=origin,
    )
    # Producer identity travels with the payload: when a loader rejects a
    # document, the operator learns WHO wrote it, not just that it was rejected.
    document["generator"] = {
        "name": "export_price_snapshots",
        "schema_version": PRICE_SNAPSHOT_SCHEMA_VERSION,
    }
    payload = json.dumps(
        document,
        indent=args.indent or None,
        sort_keys=False,
        default=str,  # dates/decimals leaking from an unusual driver
    )

    if args.stdout:
        sys.stdout.write(payload + "\n")
    else:
        destination = Path(args.out)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(payload + "\n", encoding="utf-8")

    counts = document["counts"]
    if counts["snapshots"] == 0:
        # Reachable database, empty price tables: legal (a fresh install leans on
        # its compiled-in catalogue) but almost never what a RELEASE build wants,
        # so say it out loud instead of shipping a hollow file quietly.
        print(
            "WARNING: the price tables are EMPTY - the document carries no "
            "snapshots. Rerun with --from-seed to ship the bundled catalogue.",
            file=sys.stderr,
        )

    if not args.quiet:
        counts = document["counts"]
        print(
            f"wrote {len(payload)} bytes :: snapshots={counts['snapshots']} "
            f"terms={counts['terms']} services={','.join(counts['services']) or '-'} "
            f"fetched_at={document.get('fetched_at') or 'unknown'} "
            f"schema_version={PRICE_SNAPSHOT_SCHEMA_VERSION} "
            f"target={'stdout' if args.stdout else args.out}",
            file=sys.stderr,
        )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

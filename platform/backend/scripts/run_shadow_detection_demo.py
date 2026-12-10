#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Run ONE Layer-B shadow-infrastructure scan and print what it found (F2.9 demo).

PURPOSE
-------
Operator tool for the day the detector is switched on: prove the AWS credentials
really can read Config, show which resources AWS reports, which ones the tofu
state already declares, and - the whole point of F2.9 - which ones are SHADOW
infrastructure nobody declared. Complements
``scripts/send_test_aws_config_event.py``, which exercises the PUSH half of the
same integration.

Dry run by DEFAULT. Findings are only promoted into ``drift_events`` when
``--persist`` is passed, because a first scan against a busy account can file
hundreds of high-severity events and an operator deserves to see the list before
the inbox fills with it.

REQUIREMENTS
------------
* read-only AWS Config credentials in the environment (or any credential chain
  boto3 already honours - profile, instance role, IRSA);
* ``config:ListDiscoveredResources`` (see the IAM policy in
  ``platform/docs/SHADOW-INFRA.md``);
* a reachable platform database holding ``state_addresses`` (migration 036) for
  the workspace being scanned. WITHOUT it the scan reports totals and DECLINES to
  call anything shadow - by design, see the service docstring.

USAGE
-----
::

    cd platform/backend
    .venv/bin/python scripts/run_shadow_detection_demo.py --workspace-id sess-42f1

    # Wider net, several regions, and a CSV for the spreadsheet review:
    .venv/bin/python scripts/run_shadow_detection_demo.py --workspace-id sess-42f1 \\
        --region us-east-1 --region eu-west-1 \\
        --resource-type AWS::EC2::Instance --resource-type AWS::S3::Bucket \\
        --csv /tmp/shadow.csv

    # Promote the findings into the drift inbox:
    .venv/bin/python scripts/run_shadow_detection_demo.py --workspace-id sess-42f1 --persist

Exits non-zero when the scan could not run (bad arguments, unreadable state, an
AWS fault) so it composes with shell automation.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# Make ``services.*`` importable however this script is invoked (same trick the
# unit tests and the relay test-sender use: backend root on sys.path).
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from services.shadow_infra_detector import (  # noqa: E402
    DEFAULT_REGION,
    DEFAULT_RESOURCE_TYPES,
    discover_shadow_resources,
    reconcile_shadow_findings,
)

#: Columns of the CSV report, in the order an operator reads them.
CSV_COLUMNS = (
    "snapshot_id",
    "aws_region",
    "resource_id",
    "resource_type",
    "arn",
    "tags",
    "configuration",
)

#: Longest tag/config rendering kept in the console table (the CSV stays whole).
CELL_WIDTH = 60


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--workspace-id",
        required=True,
        help="Sandbox whose state_addresses rows are the declaration to compare against.",
    )
    parser.add_argument("--project-id", default=None, help="Optional project label for the scan.")
    parser.add_argument(
        "--region",
        action="append",
        dest="regions",
        default=None,
        help=f"AWS region to pull (repeatable). Defaults to $AWS_DEFAULT_REGION or {DEFAULT_REGION}.",
    )
    parser.add_argument(
        "--resource-type",
        action="append",
        dest="resource_types",
        default=None,
        help=(
            "Config resource type to sweep (repeatable). Defaults to "
            + ", ".join(DEFAULT_RESOURCE_TYPES)
        ),
    )
    parser.add_argument(
        "--csv",
        default=None,
        metavar="PATH",
        help="Write every shadow resource to this CSV file.",
    )
    parser.add_argument(
        "--persist",
        action="store_true",
        help="Promote findings into drift_events (default: DRY RUN, writes nothing).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="How many shadow resources to print on the console (default 25).",
    )
    return parser.parse_args(argv)


def _cell(value: Any) -> str:
    rendered = "" if value in (None, "", {}, []) else str(value)
    return rendered if len(rendered) <= CELL_WIDTH else rendered[:CELL_WIDTH] + "…"


def _print_table(entries: List[Dict[str, Any]], limit: int) -> None:
    print()
    print(f"{'REGION':<14} {'TYPE':<28} {'RESOURCE':<24} TAGS")
    print("-" * 96)
    for entry in entries[: max(0, limit)]:
        print(
            f"{_cell(entry.get('aws_region')):<14} "
            f"{_cell(entry.get('resource_type')):<28} "
            f"{_cell(entry.get('resource_id')):<24} "
            f"{_cell(json.dumps(entry.get('tags') or {}, sort_keys=True))}"
        )
    if len(entries) > limit:
        print(f"… {len(entries) - limit} more (pass --limit, or --csv for the full list)")


def _write_csv(path: str, snapshot_id: str, entries: List[Dict[str, Any]]) -> int:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CSV_COLUMNS))
        writer.writeheader()
        for entry in entries:
            writer.writerow(
                {
                    "snapshot_id": snapshot_id,
                    "aws_region": entry.get("aws_region"),
                    "resource_id": entry.get("resource_id"),
                    "resource_type": entry.get("resource_type"),
                    "arn": entry.get("arn"),
                    "tags": json.dumps(entry.get("tags") or {}, sort_keys=True),
                    "configuration": json.dumps(entry.get("configuration") or {}, sort_keys=True),
                }
            )
    return len(entries)


async def _run(args: argparse.Namespace) -> int:
    regions = [str(region).strip() for region in (args.regions or []) if str(region).strip()]
    resource_types = [str(kind).strip() for kind in (args.resource_types or []) if str(kind).strip()]

    grand_total = 0
    grand_shadow = 0
    written_total = 0
    failed = False

    for region in regions or [None]:
        result = await discover_shadow_resources(
            workspace_id=args.workspace_id,
            project_id=args.project_id,
            region=region,
            resource_types=resource_types or None,
        )
        chosen = str(result.get("region") or region or DEFAULT_REGION)
        print(f"\n=== shadow scan {result.get('snapshot_id')} · region {chosen} ===")
        print(
            f"reported={result.get('total_found')} declared={result.get('matched')} "
            f"shadow={result.get('shadow_count')} status={result.get('status')}"
        )
        if result.get("error"):
            # Printed, not swallowed: "state_correlation_unavailable" means the
            # scan ran but could NOT judge anything, which is not a clean result.
            print(f"!! {result['error']} - findings withheld, nothing was compared", file=sys.stderr)
            failed = True
            continue

        grand_total += int(result.get("total_found") or 0)
        grand_shadow += int(result.get("shadow_count") or 0)
        _print_table(list(result.get("shadow_resources") or []), args.limit)

        if args.csv:
            count = _write_csv(args.csv, str(result.get("snapshot_id")), list(result.get("shadow_resources") or []))
            print(f"wrote {count} row(s) to {args.csv}")

        if int(result.get("shadow_count") or 0) == 0:
            continue

        if not args.persist:
            print("(dry run: pass --persist to file these as drift events)")
            continue

        summary = await reconcile_shadow_findings(
            snapshot_id=str(result.get("snapshot_id") or ""),
            workspace_id=args.workspace_id,
            persist_events=True,
        )
        written_total += int(summary.get("events_written") or 0)
        print(
            f"filed {summary.get('events_written')} drift event(s); "
            f"{summary.get('skipped_duplicates')} already-known resource(s) skipped"
        )

    print(
        f"\nTOTAL reported={grand_total} shadow={grand_shadow} "
        f"events_written={written_total}{' (dry run)' if not args.persist else ''}"
    )
    return 1 if failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:  # pragma: no cover - interactive convenience
        print("\ninterrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - a CLI reports, it does not traceback
        print(f"shadow detection failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""VFY-1.6 E2E — in-container SQL query runner (read-mostly).

Runs INSIDE the backend container. Usage:
    python3 vfy_sql.py '<SQL>'
Prints a JSON array of row dicts (values coerced to str/int/float/bool/None).
Uses DATABASE_URL from the container env (same engine family as the app).
"""
import asyncio
import json
import os
import sys


def _coerce(v):
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


async def run(sql: str) -> int:
    import asyncpg

    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(url)
    try:
        rows = await conn.fetch(sql)
        out = [{k: _coerce(dict(r)[k]) for k in dict(r).keys()} for r in rows]
        print(json.dumps(out, default=str))
    finally:
        await conn.close()
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: vfy_sql.py '<SQL>'", file=sys.stderr)
        sys.exit(2)
    sys.exit(asyncio.run(run(sys.argv[1])))
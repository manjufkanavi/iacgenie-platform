#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""F9.4 — Vendor-side license tooling (signing/inspection).

Runs OUTSIDE the platform (release engineering machine). Generates the
Ed25519 keypair, signs Instance-ID-bound license grants, and verifies
existing envelopes. The platform only ever stores the PUBLIC half
(LICENSE_PUBLIC_KEY[_FILE]).

Examples
--------
# 1. Issue a keypair once; keep licensee-private.key secret, ship the pub:
python3 scripts/license_tool.py genkey --out-dir ./keys

# 2. Sign a 365-day enterprise grant bound to a customer instance:
python3 scripts/license_tool.py sign \\
    --private-key ./keys/licensee-private.key \\
    --customer "Acme Corp" --edition enterprise \\
    --instance-id <instance-id-from-binding-request> \\
    --days 365 --features ai,gov --out acme.lic

# 3. Wildcard grant (binds to whichever installation activates it):
python3 scripts/license_tool.py sign ... --instance-id '*' --out partner.lic

# 4. Sanity-check before shipping:
python3 scripts/license_tool.py verify --public-key ./keys/licensee-public.key --license-file acme.lic
python3 scripts/license_tool.py inspect --license-file acme.lic
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from services import license_service
from services.license_service import LicenseError


def cmd_genkey(args: argparse.Namespace) -> int:
    private_pem, public_pem = license_service.generate_keypair()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    priv_path = out_dir / "licensee-private.key"
    pub_path = out_dir / "licensee-public.key"
    priv_path.write_text(private_pem, encoding="utf-8")
    pub_path.write_text(public_pem, encoding="utf-8")
    try:
        priv_path.chmod(0o600)
    except OSError:
        pass
    print(f"wrote {priv_path} (KEEP SECRET — chmod 600)")
    print(f"wrote {pub_path} (deploy as LICENSE_PUBLIC_KEY_FILE)")
    print(f"fingerprint: {license_service.public_key_fingerprint(public_pem)}")
    return 0


def cmd_sign(args: argparse.Namespace) -> int:
    private_pem = Path(args.private_key).read_text(encoding="utf-8")
    now = datetime.now(UTC)
    if args.expires_at:
        expires_dt = license_service._parse_dt(args.expires_at, "--expires-at")
    else:
        expires_dt = now + timedelta(days=args.days)
    issued_iso = args.issued_at or now.isoformat()
    payload = {
        "license_id": str(uuid.uuid4()),
        "product": args.product,
        "edition": args.edition,
        "customer": args.customer,
        "instance_id": args.instance_id,
        "issued_at": issued_iso,
        "expires_at": expires_dt.isoformat(),
        "grace_days": args.grace_days,
        "features": [item.strip() for item in args.features.split(",") if item.strip()],
    }
    envelope = license_service.sign_license_payload(payload, private_pem, key_id=args.key_id)
    out_path = Path(args.out)
    out_path.write_text(envelope + "\n", encoding="utf-8")
    print(f"wrote {out_path}")
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    public_pem = Path(args.public_key).read_text(encoding="utf-8")
    license_text = Path(args.license_file).read_text(encoding="utf-8")
    try:
        payload = license_service.verify_license(
            license_text,
            public_key_material=public_pem,
            expected_instance_id=args.instance_id or "*",
            expected_product=args.product,
        )
    except LicenseError as exc:
        print(f"INVALID: [{exc.code}] {exc.message}", file=sys.stderr)
        return 1
    print("VALID signature + bindings")
    print(json.dumps({k: v for k, v in payload.items() if not k.startswith('_')}, indent=2, sort_keys=True))
    state = license_service.evaluate_payload(payload)
    print(f"state={state.state} expires_at={state.expires_at} grace_ends_at={state.grace_ends_at}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    license_text = Path(args.license_file).read_text(encoding="utf-8")
    try:
        envelope = license_service.parse_envelope(license_text)
    except LicenseError as exc:
        print(f"UNPARSEABLE: [{exc.code}] {exc.message}", file=sys.stderr)
        return 1
    payload = envelope["payload"]
    print(json.dumps({"envelope": {k: v for k, v in envelope.items() if k != "payload"}, "payload": payload}, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="IaCGenie license tooling (vendor side)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("genkey", help="generate an Ed25519 keypair")
    p_gen.add_argument("--out-dir", default="./keys")
    p_gen.set_defaults(func=cmd_genkey)

    p_sign = sub.add_parser("sign", help="sign a license grant")
    p_sign.add_argument("--private-key", required=True)
    p_sign.add_argument("--customer", required=True)
    p_sign.add_argument("--edition", default="enterprise")
    p_sign.add_argument("--instance-id", required=True, help="'*' for wildcard grants")
    p_sign.add_argument("--product", default=license_service.PRODUCT_NAME_DEFAULT)
    p_sign.add_argument("--days", type=int, default=365)
    p_sign.add_argument("--expires-at", default=None, help="overrides --days (ISO-8601)")
    p_sign.add_argument("--issued-at", default=None)
    p_sign.add_argument("--grace-days", type=int, default=license_service.DEFAULT_GRACE_DAYS)
    p_sign.add_argument("--features", default="")
    p_sign.add_argument("--key-id", default="primary")
    p_sign.add_argument("--out", required=True)
    p_sign.set_defaults(func=cmd_sign)

    p_ver = sub.add_parser("verify", help="verify a license envelope")
    p_ver.add_argument("--public-key", required=True)
    p_ver.add_argument("--license-file", required=True)
    p_ver.add_argument("--instance-id", default=None, help="check binding against this instance")
    p_ver.add_argument("--product", default=license_service.PRODUCT_NAME_DEFAULT)
    p_ver.set_defaults(func=cmd_verify)

    p_ins = sub.add_parser("inspect", help="print envelope + payload (no verification)")
    p_ins.add_argument("--license-file", required=True)
    p_ins.set_defaults(func=cmd_inspect)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
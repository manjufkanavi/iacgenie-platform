#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""VFY-3.3 — MANUAL live acceptance driver for the floci-native template pack lifecycle.

NOT collected by pytest (no ``test_`` prefix). Stdlib only on the host: it drives the REAL
HTTP API of a running stack and shells out to ``docker`` for in-container evidence. Every
printed artefact is meant to be quotable in the review transcript; NOTHING is fabricated —
a section only reports success when the underlying HTTP/Docker call actually said so.

Usage (section by section, state persists between invocations)::

    python3 tests/e2e/vfy33_live_acceptance.py login
    python3 tests/e2e/vfy33_live_acceptance.py seed
    python3 tests/e2e/vfy33_live_acceptance.py template
    python3 tests/e2e/vfy33_live_acceptance.py chain
    python3 tests/e2e/vfy33_live_acceptance.py verify
    python3 tests/e2e/vfy33_live_acceptance.py status
    python3 tests/e2e/vfy33_live_acceptance.py destroy
    python3 tests/e2e/vfy33_live_acceptance.py evidence
    python3 tests/e2e/vfy33_live_acceptance.py summary
    python3 tests/e2e/vfy33_live_acceptance.py all        # everything, in order

Environment knobs:
    VFY33_BASE       API base URL                 (default http://127.0.0.1:3003)
    E2E_EMAIL        login e-mail                 (default alice@example.com)
    E2E_PASSWORD     login password               (default password)
    VFY33_VARIANT    template variant             (default simple)
    VFY33_CONTAINER  backend container name       (default iacgenie_backend)

State: ``tests/e2e/vfy33_state.json``. Evidence: ``tests/e2e/vfy33_evidence/``.

Exit codes: 0 = every requested section succeeded, 2 = usage error, 1 = a section failed.
``summary`` prints ``VFY33_LIVE_ACCEPTANCE_PASSED`` ONLY when every preceding section is
flagged ok in the state file; otherwise it prints ``VFY33_LIVE_ACCEPTANCE_FAILED`` and exits
nonzero.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_PATH = HERE / "vfy33_state.json"
EV_DIR = HERE / "vfy33_evidence"
EV_DIR.mkdir(exist_ok=True)
SQL_HELPER_SRC = HERE / "incr" / "vfy_sql.py"

BASE = os.environ.get("VFY33_BASE", "http://127.0.0.1:3003")
BACKEND_CTR = os.environ.get("VFY33_CONTAINER", "iacgenie_backend")
EMAIL = os.environ.get("E2E_EMAIL", "alice@example.com")
PASSWORD = os.environ.get("E2E_PASSWORD", "password")
VARIANT = os.environ.get("VFY33_VARIANT", "simple")
FLOCI_IN_CONTAINER = "http://iacgenie-floci:4566"

#: Section order used by the ``all`` sequence and by ``summary``.
SECTIONS = ("login", "seed", "template", "chain", "verify", "status", "destroy", "evidence")


# ---------------------------------------------------------------------------
# plumbing (mirrors tests/e2e/gt4_integrated_flow.py)
# ---------------------------------------------------------------------------


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except (OSError, ValueError):
            return {}
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2, default=str))


def mark(section: str, ok: bool, state: dict | None = None) -> dict:
    """Record a section verdict so ``summary`` can be truthful across invocations."""
    st = state if state is not None else load_state()
    st.setdefault("_sections", {})[section] = bool(ok)
    st.setdefault("_timestamps", {})[section] = utcnow()
    save_state(st)
    print(f"[section:{section}] {'OK' if ok else 'FAILED'}")
    return st


def ev_write(name: str, obj) -> None:
    path = EV_DIR / name
    if isinstance(obj, str):
        path.write_text(obj)
    else:
        path.write_text(json.dumps(obj, indent=2, default=str))
    print(f"[evidence] {path}")


def http(method: str, url: str, body=None, bearer: str = "", timeout: int = 90):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        code = e.code
    except Exception as e:  # transport-level failure: report, never raise
        return 0, {"transport_error": repr(e)}
    try:
        return code, json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return code, raw


def api(method: str, path: str, **kwargs):
    return http(method, BASE + path, **kwargs)


def docker(args, timeout: int = 120, inp=None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker"] + args, capture_output=True, text=True,
                          timeout=timeout, input=inp)


def sql(query: str, timeout: int = 60):
    """Run SQL inside the backend container through the injected vfy_sql.py helper."""
    proc = docker(["exec", "-i", BACKEND_CTR, "python3", "/tmp/vfy33_sql.py", query],
                  timeout=timeout)
    if proc.returncode != 0:
        return {"error": proc.stderr.strip()[-400:]}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return {"error": "unparseable", "raw": proc.stdout[-400:]}


def ensure_sql_helper(timeout: int = 60) -> bool:
    """Inject the in-container SQL helper (idempotent); True when usable."""
    if not SQL_HELPER_SRC.is_file():
        print(f"!! SQL helper missing at {SQL_HELPER_SRC}")
        return False
    inj = docker(["exec", "-i", BACKEND_CTR, "sh", "-c", "cat > /tmp/vfy33_sql.py"],
                 timeout=timeout, inp=SQL_HELPER_SRC.read_text())
    return inj.returncode == 0


def token_of(state: dict) -> str:
    return (state.get("login") or {}).get("token") or ""


def sid_of(state: dict) -> str:
    return state.get("sid") or ""


def print_verbatim(label: str, obj) -> None:
    """Dump a JSON payload line-by-line so transcripts stay citable."""
    print(f"--- {label} ---")
    text = obj if isinstance(obj, str) else json.dumps(obj, indent=2, default=str)
    for line in text.splitlines():
        print(f"| {line}")
    print(f"--- end {label} ---")


# ---------------------------------------------------------------------------
# 1) login
# ---------------------------------------------------------------------------


def cmd_login(args):
    code, body = http("POST", BASE + "/api/auth/login",
                      body={"email": EMAIL, "password": PASSWORD}, timeout=30)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        data = body if isinstance(body, dict) else {}
    tok = data.get("token") or data.get("access_token") or ""
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    uid = user.get("uid") or user.get("id") or data.get("user_id")
    st = load_state()
    st["login"] = {"token": tok, "uid": uid, "email": EMAIL, "http": code, "at": utcnow()}
    mark("login", bool(tok) and code == 200, st)
    print(f"POST /api/auth/login ({EMAIL}) -> HTTP {code} token_len={len(tok)} uid={uid}")
    ev_write("vfy33_login.json", {"http": code, "response": body})
    return bool(tok)


# ---------------------------------------------------------------------------
# 2) seed (operator-approved pivot, same pattern as gt4 cmd_seed)
# ---------------------------------------------------------------------------


def cmd_seed(args):
    st = load_state()
    login = st.get("login") or {}
    uid, mail = login.get("uid") or "", login.get("email", EMAIL)
    sid = f"vfy33-{int(time.time())}"
    st["sid"] = sid
    meta = {"user_id": uid, "email": mail, "seeded_from_job": "vfy33-live-acceptance",
            "seeded_at": utcnow()}
    proc = docker(["exec", "-i", BACKEND_CTR, "sh", "-c",
                   f"mkdir -p /workspace/sandboxes/{sid} && "
                   f"cat > /workspace/sandboxes/{sid}/.iacgenie-tofu.json"],
                  timeout=30, inp=json.dumps(meta))
    ok = proc.returncode == 0
    # VFY-3.2 fail-closed guard: the apply path requires generation_jobs.sim_target='floci'.
    # OPERATOR-APPROVED PIVOT (same spirit as the meta seed): provision the job row that the
    # generator UI / update_generation_job write path would have created, with the floci-native
    # profile so the curated template applies AS-IS (no transform).
    job_row = None
    if ok:
        if ensure_sql_helper():
            proj = sql("SELECT id FROM projects WHERE name='Demo Infrastructure Project' LIMIT 1")
            pid = sid
            if isinstance(proj, list) and proj:
                first = proj[0]
                pid = first.get("id") if isinstance(first, dict) else str(first[0])
            upsert = (
                "INSERT INTO generation_jobs (id, prompt, model, provider, project_id,"
                f" user_id, status, sim_target, sim_profile_id) VALUES ('{sid}',"
                " 'VFY-3.3 live acceptance (seeded)', 'n/a', 'aws', '" + pid + "', '"
                + str(uid) + "', 'completed', 'floci', 'floci-native')"
                " ON CONFLICT (id) DO UPDATE SET sim_target='floci',"
                " sim_profile_id='floci-native'"
                " RETURNING id, sim_target, sim_profile_id"
            )
            job_row = sql(upsert)
            print(f"generation_jobs upsert -> {json.dumps(job_row)[:200]}")
        else:
            ok = False
            print("!! could not inject SQL helper — cannot provision sim_target row")
    mark("seed", ok, st)
    print(f"seed meta for {sid}: rc={proc.returncode} meta={json.dumps(meta)}")
    if not ok:
        print("!! meta seed failed:", proc.stderr.strip()[-300:])
    ev_write("vfy33_seed.json", {"sid": sid, "rc": proc.returncode, "meta": meta,
                                 "generation_job": job_row,
                                 "stderr": proc.stderr.strip()[-300:]})
    return ok


# ---------------------------------------------------------------------------
# 3) template materialization
# ---------------------------------------------------------------------------


def cmd_template(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("POST", f"/api/tofu/{sid}/sim-template", bearer=tok,
                     body={"variant": VARIANT}, timeout=60)
    ok = code == 200 and isinstance(body, dict) and body.get("variant") == VARIANT
    st["template"] = {"http": code, "descriptor": body}
    mark("template", ok, st)
    print(f"POST /api/tofu/{sid}/sim-template {{variant: {VARIANT}}} -> HTTP {code}")
    print_verbatim("sim-template descriptor", body)
    ev_write("vfy33_template.json", {"http": code, "response": body})
    return ok


# ---------------------------------------------------------------------------
# 4) the stage chain: init -> validate -> plan -> approve -> apply
# ---------------------------------------------------------------------------


def _stage(stage: str, timeout: int):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("POST", f"/api/tofu/{sid}/{stage}", bearer=tok,
                     body={"attempt": 1}, timeout=timeout)
    ok = code == 200 and isinstance(body, dict) and body.get("ok") is True
    print(f"POST /api/tofu/{sid}/{stage} -> HTTP {code} ok={(body or {}).get('ok') if isinstance(body, dict) else '?'} "
          f"exit={(body or {}).get('exit_code') if isinstance(body, dict) else '?'} "
          f"dur={(body or {}).get('duration_ms') if isinstance(body, dict) else '?'}ms")
    tail = (body or {}).get("stdout_tail") if isinstance(body, dict) else None
    if tail:
        print("--- stdout tail (verbatim) ---")
        for line in str(tail).splitlines():
            print(f"| {line}")
        print("--- end stdout tail ---")
    ev_write(f"vfy33_chain_{stage}.json", {"http": code, "response": body})
    return ok, body


def cmd_chain(args):
    st = load_state()
    ok_all = True
    for stage, timeout in (("init", 300), ("validate", 120), ("plan", 300)):
        ok, _ = _stage(stage, timeout)
        ok_all = ok_all and ok
        if not ok:
            break
        time.sleep(6.5)  # stage limiter courtesy margin (10/60s)
    if ok_all:
        sid, tok = sid_of(st), token_of(st)
        code, body = api("POST", f"/api/tofu/{sid}/plan/approve", bearer=tok, body={}, timeout=60)
        ok_all = code == 200
        print(f"POST /api/tofu/{sid}/plan/approve -> HTTP {code}")
        print_verbatim("plan approval", body)
        ev_write("vfy33_chain_approve.json", {"http": code, "response": body})
        time.sleep(6.5)
    if ok_all:
        ok_apply, body = _stage("apply", 600)
        ok_all = ok_apply and ok_apply
        sim = (body or {}).get("sim") if isinstance(body, dict) else None
        if isinstance(sim, dict):
            print_verbatim("sim descriptor (apply response)", sim)
            lifecycle = sim.get("lifecycle") or {}
            print_verbatim("sim.lifecycle.verify checklist (ACCEPTANCE EVIDENCE)",
                           lifecycle.get("verify"))
            print(f"sim.lifecycle.destroy_due_at = {lifecycle.get('destroy_due_at')}")
            st["destroy_due_at"] = lifecycle.get("destroy_due_at")
            st["sim"] = sim
        ok_all = ok_all and bool(isinstance(sim, dict))
    mark("chain", ok_all, st)
    return ok_all


# ---------------------------------------------------------------------------
# 5) verify / 6) status
# ---------------------------------------------------------------------------


def cmd_verify(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("POST", f"/api/tofu/{sid}/sim-verify", bearer=tok, timeout=120)
    if code == 405:  # tolerate a deployment that still exposes the GET flavour
        code, body = api("GET", f"/api/tofu/{sid}/sim-verify", bearer=tok, timeout=120)
    ok = code == 200 and isinstance(body, dict) and body.get("all_found") is True
    print(f"POST /api/tofu/{sid}/sim-verify -> HTTP {code} all_found="
          f"{(body or {}).get('all_found') if isinstance(body, dict) else '?'}")
    print_verbatim("sim-verify checklist", body)
    st["verify"] = {"http": code, "response": body}
    mark("verify", ok, st)
    ev_write("vfy33_verify.json", {"http": code, "response": body})
    return ok


def cmd_status(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("GET", f"/api/tofu/{sid}/sim-status", bearer=tok, timeout=60)
    state_doc = body.get("state") if isinstance(body, dict) else None
    ok = code == 200 and isinstance(body, dict) and body.get("status") == "retained"
    print(f"GET /api/tofu/{sid}/sim-status -> HTTP {code} status="
          f"{(body or {}).get('status') if isinstance(body, dict) else '?'}")
    print(f"destroy_due_at = {(state_doc or {}).get('destroy_due_at')}")
    print_verbatim("sim-status state document", body)
    st["status"] = {"http": code, "response": body}
    mark("status", ok, st)
    ev_write("vfy33_status.json", {"http": code, "response": body})
    return ok


# ---------------------------------------------------------------------------
# 7) destroy + emptiness proof
# ---------------------------------------------------------------------------


def cmd_destroy(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("POST", f"/api/tofu/{sid}/sim-destroy", bearer=tok, timeout=600)
    ok = (code == 200 and isinstance(body, dict) and body.get("ok") is True
          and isinstance(body.get("absence"), dict) and body["absence"].get("all_gone") is True)
    print(f"POST /api/tofu/{sid}/sim-destroy -> HTTP {code} ok="
          f"{(body or {}).get('ok') if isinstance(body, dict) else '?'} "
          f"resources_destroyed={(body or {}).get('resources_destroyed') if isinstance(body, dict) else '?'}")
    print_verbatim("sim-destroy descriptor", body)
    absence = (body or {}).get("absence") if isinstance(body, dict) else None
    print_verbatim("EMPTINESS PROOF — post-destroy absence items", absence)
    st["destroy"] = {"http": code, "response": body}
    mark("destroy", ok, st)
    ev_write("vfy33_destroy.json", {"http": code, "response": body})
    return ok


# ---------------------------------------------------------------------------
# 8) evidence: MinIO objects, DB artifact rows, post-destroy Floci inventory
# ---------------------------------------------------------------------------

_MINIO_SCRIPT = '''
import json, os
from minio import Minio
ep = os.environ.get("MINIO_ENDPOINT", "minio:9000")
secure = ep.lower().startswith("https")
host = ep.split("://")[-1].strip("/")
c = Minio(host, os.environ["MINIO_ACCESS_KEY"], os.environ["MINIO_SECRET_KEY"], secure=secure)
out = {"bucket": "artifacts", "objects": [], "error": None}
try:
    for o in c.list_objects("artifacts", recursive=True):
        out["objects"].append({"key": o.object_name, "size": o.size, "etag": o.etag})
except Exception as e:
    out["error"] = repr(e)[:300]
print(json.dumps(out))
'''

_FLOCI_SCRIPT = '''
import json, os
import boto3
ep = os.environ.get("VFY33_FLOCI_EP", "%s")
kw = dict(endpoint_url=ep, region_name="us-east-1",
          aws_access_key_id="test", aws_secret_access_key="test")
need = os.environ.get("VFY33_SID", "")
out = {"endpoint": ep, "counts": {}, "error": None}
try:
    s3 = boto3.client("s3", **kw)
    ddb = boto3.client("dynamodb", **kw)
    sqs = boto3.client("sqs", **kw)
    sns = boto3.client("sns", **kw)
    ssm = boto3.client("ssm", **kw)
    buckets = [b["Name"] for b in s3.list_buckets().get("Buckets", []) if need in b["Name"]]
    tables = [t for t in ddb.list_tables().get("TableNames", []) if need in t]
    queues = [q for q in sqs.list_queues().get("QueueUrls", []) if need in q]
    topics = [t for t in sns.list_topics().get("Topics", []) if need in t]
    params = [p["Name"] for p in ssm.describe_parameters().get("Parameters", []) if need in p["Name"]]
    out["counts"] = {"s3_buckets": len(buckets), "dynamodb_tables": len(tables),
                     "sqs_queues": len(queues), "sns_topics": len(topics),
                     "ssm_parameters": len(params)}
    out["matching"] = {"s3_buckets": buckets, "dynamodb_tables": tables,
                       "sqs_queues": queues, "sns_topics": topics, "ssm_parameters": params}
except Exception as e:
    out["error"] = repr(e)[:300]
print(json.dumps(out))
''' % FLOCI_IN_CONTAINER


def cmd_evidence(args):
    st = load_state()
    sid = sid_of(st)
    ok_all = True

    # (a) MinIO objects belonging to this session
    proc = docker(["exec", "-i", BACKEND_CTR, "python3"], timeout=90, inp=_MINIO_SCRIPT)
    try:
        listing = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        listing = {"error": (proc.stdout + proc.stderr)[-400:]}
    mine = [o for o in (listing.get("objects") or []) if sid in str(o.get("key", ""))]
    print(f"(a) MinIO objects for {sid}: {len(mine)} (container rc={proc.returncode})")
    for obj in mine:
        print(f"  key={obj.get('key')} size={obj.get('size')} etag={obj.get('etag')}")
    ev_write("vfy33_evidence_minio.json", {"listing": listing, "session_objects": mine})
    ok_all = ok_all and proc.returncode == 0 and bool(mine)

    # (b) DB rows: tofu_artifacts joined to their run (the sha256 citation)
    if not SQL_HELPER_SRC.is_file():
        print(f"!! SQL helper missing at {SQL_HELPER_SRC}")
        ok_all = False
    else:
        inj = docker(["exec", "-i", BACKEND_CTR, "sh", "-c", "cat > /tmp/vfy33_sql.py"],
                     timeout=60, inp=SQL_HELPER_SRC.read_text())
        print(f"inject vfy_sql.py -> /tmp/vfy33_sql.py rc={inj.returncode}")
        query = ("SELECT r.session_id, a.kind, a.minio_key, a.size, a.sha256 "
                 f"FROM tofu_artifacts a JOIN tofu_runs r ON r.id=a.run_id "
                 f"WHERE r.session_id='{sid}' ORDER BY a.created_at")
        rows = sql(query)
        print("(b) tofu_artifacts rows:")
        for row in (rows if isinstance(rows, list) else [rows]):
            print("  ", json.dumps(row)[:240])
        ev_write("vfy33_evidence_artifacts.json", rows)
        ok_all = ok_all and isinstance(rows, list) and len(rows) > 0

    # (c) Floci inventory AFTER destroy — every counter must be zero
    env_args = ["exec", "-e", f"VFY33_SID={sid}", "-e", f"VFY33_FLOCI_EP={FLOCI_IN_CONTAINER}",
                "-i", BACKEND_CTR, "python3"]
    proc = docker(env_args, timeout=120, inp=_FLOCI_SCRIPT)
    try:
        inventory = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        inventory = {"error": (proc.stdout + proc.stderr)[-400:]}
    counts = inventory.get("counts") or {}
    print(f"(c) Floci inventory post-destroy for prefix '{sid}': {json.dumps(counts)}")
    print_verbatim("Floci inventory detail", inventory)
    ev_write("vfy33_evidence_floci_inventory.json", inventory)
    empty = bool(counts) and all(int(v) == 0 for v in counts.values())
    ok_all = ok_all and proc.returncode == 0 and empty and not inventory.get("error")

    mark("evidence", ok_all, st)
    return ok_all


# ---------------------------------------------------------------------------
# 9) summary
# ---------------------------------------------------------------------------


def cmd_summary(args):
    st = load_state()
    sections = st.get("_sections") or {}
    missing = [s for s in SECTIONS if not sections.get(s)]
    failed = [s for s in SECTIONS if s in sections and not sections[s]]
    print("section verdicts:")
    for name in SECTIONS:
        print(f"  {name:<9} {'OK' if sections.get(name) else 'MISSING/FAILED'}")
    if missing or failed:
        print(f"VFY33_LIVE_ACCEPTANCE_FAILED (missing={missing} failed={failed})")
        return False
    print(f"sid={st.get('sid')} variant={VARIANT} due_at={st.get('destroy_due_at')}")
    print("VFY33_LIVE_ACCEPTANCE_PASSED")
    return True


COMMANDS = {
    "login": lambda a: cmd_login(a),
    "seed": lambda a: cmd_seed(a),
    "template": lambda a: cmd_template(a),
    "chain": lambda a: cmd_chain(a),
    "verify": lambda a: cmd_verify(a),
    "status": lambda a: cmd_status(a),
    "destroy": lambda a: cmd_destroy(a),
    "evidence": lambda a: cmd_evidence(a),
    "summary": lambda a: cmd_summary(a),
}


def _run_all():
    overall = True
    for name in SECTIONS:
        print(f"\n===== SECTION: {name} =====")
        try:
            ok = COMMANDS[name]([])
        except Exception as e:  # a crash is a verdict, not a silent gap
            ok = False
            print(f"!! section {name} raised: {e!r}")
            mark(name, False)
        overall = bool(ok) and overall
        if not ok and name in ("login", "seed", "template", "chain"):
            print(f"!! prerequisite section '{name}' failed — stopping the sequence")
            break
    print("\n===== SUMMARY =====")
    passed = cmd_summary([])
    return overall and passed


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS and sys.argv[1] != "all":
        print(__doc__)
        print("commands:", ", ".join(sorted(COMMANDS)), "all")
        sys.exit(2)
    if sys.argv[1] == "all":
        sys.exit(0 if _run_all() else 1)
    sys.exit(0 if COMMANDS[sys.argv[1]](sys.argv[2:]) else 1)

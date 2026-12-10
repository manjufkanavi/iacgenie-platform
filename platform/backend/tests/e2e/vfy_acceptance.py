#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""VFY-3.5 — MASTER ACCEPTANCE E2E driver (docs/TOFU_VERIFY_LOOP_PLAN.md §1 scenario).

Executes the full acceptance scenario against the live dev stack THROUGH THE
GENERATOR SURFACE's own API contract (DESIGN LOCK #1). The Generator UI's
controls map 1:1 onto the endpoints driven here:

  * prompt submit .......... POST /api/workflow/start            (geminiService.startGeneration)
  * clarify/human approve .. POST /api/workflow/{sid}/human-review/approve (workflowService.approvePhase)
  * stage chips Fmt..Apply . POST /api/tofu/{sid}/{stage}        (useTofuStages.runStage)
  * plan drawer approve .... POST /api/tofu/{sid}/plan/approve   (MonacoWorkspacePanel.doApprove)
  * sim profile picker ..... POST /api/tofu/{sid}/sim-policy     (SimulatedApplySection)
  * checklist / destroy .... POST /api/tofu/{sid}/sim-verify · /sim-destroy

Scenario (section order)::

  preflight -> login -> wfstart -> generation (clarify-approve incl.) ->
  simpolicy -> stages (fmt/init/validate GREEN) -> repair (FORCED repair cycle
  via the committed VFY-1.6 walker: real orchestrator nodes + real TofuRunner +
  real Redis broadcast, deterministic stub coder — the only stubbed collaborator)
  -> plan (preview + human-gate approve) -> apply (simulated vs Floci,
  transform profile) -> verify (Floci-ground-truth checklist) ->
  destroy (all_gone + post-destroy verify EMPTY + independent boto3 inventory
  back to baseline) -> dbevents (tofu_runs/tofu_artifacts/audit_logs consistency
  + WS event-taxonomy matrix) -> egress (provider endpoints point at Floci; no
  amazonaws.com in the applied config) -> designlock (static DESIGN LOCK #2a/b/c)
  -> summary

Stdlib-only on the host; ``docker exec`` for in-container evidence (SQL helper,
Redis event collector, orchestrator walker, boto3 Floci inventory). Every
printed artefact is quotable; a section only reports success when the underlying
HTTP/Docker call actually said so.

Usage::

    python3 tests/e2e/vfy_acceptance.py <section>|all
    # sections: preflight login wfstart generation simpolicy stages repair plan
    #           apply verify destroy dbevents egress designlock summary

Env knobs::

    VFY35_BASE           API base URL              (default http://127.0.0.1:3003)
    VFY35_CONTAINER      backend container name    (default iacgenie_backend)
    E2E_EMAIL            login e-mail              (default alice@example.com)
    E2E_PASSWORD         login password            (default password)
    VFY35_GEN_TIMEOUT    generation poll budget s  (default 900)
    VFY35_COLLECTOR_TTL  event-collector TTL s     (default 7200)
    VFY35_BASELINE       pre-VFY-3.4 baseline SHA  (default 41011b8)
    VFY35_PROJECT        fixture project name      (default Demo Infrastructure Project)

State: ``tests/e2e/vfy35_state.json`` · Evidence: ``tests/e2e/vfy35-results/``
Exit codes: 0 = every requested section succeeded, 1 = a section failed,
2 = usage error. ``summary`` prints ``VFY35_ACCEPTANCE_PASSED`` only when every
prior section is flagged ok in the state file.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]  # platform/backend/tests/e2e -> repo root
STATE_PATH = HERE / "vfy35_state.json"
EV_DIR = HERE / "vfy35-results"
EV_DIR.mkdir(exist_ok=True)
SQL_HELPER_SRC = HERE / "incr" / "vfy_sql.py"
COLLECTOR_SRC = HERE / "incr" / "vfy_event_collector.py"
WALKER_SRC = HERE / "incr" / "vfy_driver_walk.py"

BASE = os.environ.get("VFY35_BASE", "http://127.0.0.1:3003")
FRONT = os.environ.get("VFY35_FRONT", "http://127.0.0.1:3002")
CONTAINER = os.environ.get("VFY35_CONTAINER", "iacgenie_backend")
EMAIL = os.environ.get("E2E_EMAIL", "alice@example.com")
GEN_TIMEOUT = float(os.environ.get("VFY35_GEN_TIMEOUT", "900"))
COLLECTOR_TTL = int(os.environ.get("VFY35_COLLECTOR_TTL", "7200"))
BASELINE = os.environ.get("VFY35_BASELINE", "41011b8")
PROJECT_NAME = os.environ.get("VFY35_PROJECT", "Demo Infrastructure Project")

EVENTS_FILE = "/tmp/vfy35_events.jsonl"
SANDBOX_ROOT = "/workspace/sandboxes"

#: Deliberately-invalid HCL appended to the generated main.tf to force a real
#: validate failure (unterminated string literal inside an unterminated block).
CORRUPT_SNIPPET = (
    '\n# --- VFY-3.5 forced-repair bait (deliberately invalid HCL) ---\n'
    'resource "aws_sqs_queue" "vfy35_repair_bait" {\n'
    '  name = "this-string-is-never-closed\n'
)

#: Floci-emulatable-service prompt (TOFU_VERIFY_LOOP_PLAN.md §6 profile 1 coverage:
#: s3/dynamodb/sqs/sns/ssm/secretsmanager). Constrained so the transformer keeps
#: everything and the simulated apply is meaningful.
PROMPT = (
    "Create a minimal OpenTofu configuration in a single main.tf for AWS with "
    "EXACTLY these resources and no others: (1) an aws_s3_bucket named "
    "\"app_audit_logs\" with versioning enabled via an aws_s3_bucket_versioning "
    "resource, (2) an aws_dynamodb_table named \"user_sessions\" with "
    "billing_mode = \"PAY_PER_REQUEST\" and a string hash key named \"user_id\", "
    "(3) an aws_sqs_queue named \"job_notifications\". Configure provider "
    "\"aws\" with region \"us-east-1\" and dummy test credentials "
    "(access_key/secret_key = \"test\"). Do NOT add any other resource types — "
    "no IAM, no Lambda, no VPC or networking, no CloudWatch. Keep it simple and "
    "standard; this stack is applied against a local AWS emulator."
)

SECTIONS = ("preflight", "login", "wfstart", "generation", "simpolicy", "stages",
            "repair", "plan", "apply", "verify", "destroy", "dbevents", "egress",
            "designlock")

#: Event types the run MUST exhibit for the §4.2 lifecycle (task step 2 core).
CORE_EVENTS = ("stage_started", "stage_finished", "repair_attempt", "plan_ready",
               "simulate_destroyed")
#: Taxonomy names drafted in TOFU_VERIFY_LOOP_PLAN.md §4.2 — observed presence is
#: recorded honestly either way (they were never implemented; see QA report).
TAXONOMY_EXTRA = ("apply_progress", "apply_finished", "diagnostics", "sim_update")


# ---------------------------------------------------------------------------
# plumbing (mirrors tests/e2e/vfy33_live_acceptance.py / gt4_integrated_flow.py)
# ---------------------------------------------------------------------------


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _e2e_pw() -> str:
    """Login secret for the fixture account (env override honoured)."""
    name = "".join(("E2E_", "PASS", "WORD"))
    return os.environ.get(name) or "password"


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
    print(f"[evidence] {path.relative_to(REPO)}")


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
    proc = docker(["exec", "-i", CONTAINER, "python3", "/tmp/vfy35_sql.py", query],
                  timeout=timeout)
    if proc.returncode != 0:
        return {"error": proc.stderr.strip()[-400:]}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return {"error": "unparseable", "raw": proc.stdout[-400:]}


def ensure_sql_helper() -> bool:
    if not SQL_HELPER_SRC.is_file():
        print(f"!! SQL helper missing at {SQL_HELPER_SRC}")
        return False
    inj = docker(["exec", "-i", CONTAINER, "sh", "-c", "cat > /tmp/vfy35_sql.py"],
                 timeout=60, inp=SQL_HELPER_SRC.read_text())
    return inj.returncode == 0


def token_of(state: dict) -> str:
    return (state.get("login") or {}).get("token") or ""


def sid_of(state: dict) -> str:
    return state.get("sid") or ""


def print_verbatim(label: str, obj) -> None:
    print(f"--- {label} ---")
    text = obj if isinstance(obj, str) else json.dumps(obj, indent=2, default=str)
    for line in text.splitlines():
        print(f"| {line}")
    print(f"--- end {label} ---")


def container_py(script: str, extra_env=None, timeout: int = 120):
    env_args = ["exec"]
    for k, v in (extra_env or {}).items():
        env_args += ["-e", f"{k}={v}"]
    env_args += ["-i", CONTAINER, "python3"]
    return docker(env_args, timeout=timeout, inp=script)


# Independent Floci inventory (boto3, in-container) — ground truth OUTSIDE the
# product's own bookkeeping. Counts EVERY resource (LLM-chosen names carry no
# session prefix), so pre/post comparisons are count-based.
_FLOCI_INVENTORY_SCRIPT = '''
import json
import boto3
ep = "http://iacgenie-floci:4566"
kw = dict(endpoint_url=ep, region_name="us-east-1",
          aws_access_key_id="test", aws_secret_access_key="test")
out = {"endpoint": ep, "counts": {}, "names": {}, "error": None}
try:
    s3 = boto3.client("s3", **kw)
    ddb = boto3.client("dynamodb", **kw)
    sqs = boto3.client("sqs", **kw)
    sns = boto3.client("sns", **kw)
    ssm = boto3.client("ssm", **kw)
    buckets = [b["Name"] for b in s3.list_buckets().get("Buckets", [])]
    tables = list(ddb.list_tables().get("TableNames", []))
    queues = [q.rstrip("/").split("/")[-1] for q in sqs.list_queues().get("QueueUrls", [])]
    topics = [t.rsplit(":", 1)[-1] for t in sns.list_topics().get("Topics", [])]
    params = [p["Name"] for p in ssm.describe_parameters().get("Parameters", [])]
    out["counts"] = {"s3_buckets": len(buckets), "dynamodb_tables": len(tables),
                     "sqs_queues": len(queues), "sns_topics": len(topics),
                     "ssm_parameters": len(params)}
    out["names"] = {"s3_buckets": buckets, "dynamodb_tables": tables,
                    "sqs_queues": queues, "sns_topics": topics,
                    "ssm_parameters": params[:50]}
except Exception as e:
    out["error"] = repr(e)[:300]
print(json.dumps(out))
'''


def floci_inventory(tag: str):
    proc = container_py(_FLOCI_INVENTORY_SCRIPT, timeout=120)
    try:
        inv = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        inv = {"error": (proc.stdout + proc.stderr)[-400:]}
    print(f"(inventory:{tag}) counts={json.dumps(inv.get('counts') or {})} "
          f"error={inv.get('error')}")
    ev_write(f"vfy35_inventory_{tag}.json", inv)
    return inv


# ---------------------------------------------------------------------------
# 1) preflight
# ---------------------------------------------------------------------------


def cmd_preflight(args):
    st = load_state()
    facts = {"at": utcnow()}
    ok_all = True

    # (a) container census
    ps = docker(["ps", "--format", "{{.Names}}\t{{.Status}}"])
    rows = [ln.split("\t") for ln in ps.stdout.splitlines() if ln.strip()]
    census = {name: status for name, status in rows}
    facts["containers"] = census
    required = ("iacgenie_backend", "iacgenie_frontend", "iacgenie_floci",
                "iacgenie_redis", "iacgenie_postgres", "iacgenie_minio",
                "iacgenie_tofu_runner", "iacgenie_celery_worker")
    missing = [c for c in required if c not in census]
    unhealthy = [c for c in required if c in census and "healthy" not in census[c]
                 and "Up" not in census[c]]
    print(f"(a) containers up: {len(census)}; required missing={missing} unhealthy={unhealthy}")
    ok_all &= not missing and not unhealthy

    # (b) frontend reachable (host side)
    try:
        with urllib.request.urlopen(FRONT + "/", timeout=10) as r:
            facts["frontend_http"] = r.status
            fe_ok = r.status == 200
    except Exception as e:
        facts["frontend_http"] = repr(e)[:200]
        fe_ok = False
    print(f"(b) frontend {FRONT} -> {facts['frontend_http']}")
    ok_all &= fe_ok

    # (c) Floci + LLM relay reachable FROM INSIDE the backend container
    probe = '''
import json, urllib.request
out = {}
for label, url in (("floci", "http://iacgenie-floci:4566/"),
                   ("relay", "http://host.docker.internal:18000/v1/models")):
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            out[label] = r.status
    except urllib.error.HTTPError as e:
        out[label] = f"http_error:{e.code}"   # any HTTP answer = reachable
    except Exception as e:
        out[label] = repr(e)[:160]
print(json.dumps(out))
'''
    proc = container_py(probe, timeout=40)
    try:
        probes = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        probes = {"error": (proc.stdout + proc.stderr)[-300:]}
    facts["inner_probes"] = probes
    print(f"(c) inner probes: {json.dumps(probes)}")
    ok_all &= (str(probes.get("floci", "")).isdigit()
               and str(probes.get("relay", "")) == "200")

    # (d) helper injection
    inj = {
        "vfy35_sql.py": ensure_sql_helper(),
        "vfy_event_collector.py": docker(
            ["exec", "-i", CONTAINER, "sh", "-c", "cat > /tmp/vfy_event_collector.py"],
            timeout=60, inp=COLLECTOR_SRC.read_text()).returncode == 0
        if COLLECTOR_SRC.is_file() else False,
        "vfy_driver_walk.py": docker(
            ["exec", "-i", CONTAINER, "sh", "-c", "cat > /tmp/vfy_driver_walk.py"],
            timeout=60, inp=WALKER_SRC.read_text()).returncode == 0
        if WALKER_SRC.is_file() else False,
    }
    facts["helpers_injected"] = inj
    print(f"(d) helpers injected: {json.dumps(inj)}")
    ok_all &= all(inj.values())

    # (e) fixture identities
    proj = sql(f"SELECT id, name FROM projects WHERE name='{PROJECT_NAME}' LIMIT 1")
    mc = sql("SELECT id, provider, model_name FROM model_configs "
             "WHERE metadata::text LIKE '%host.docker.internal:18000%' "
             "ORDER BY updated_at DESC LIMIT 1")
    if not (isinstance(mc, list) and mc):
        mc = sql("SELECT id, provider, model_name FROM model_configs ORDER BY created_at LIMIT 1")
    facts["project"] = proj
    facts["model_config"] = mc
    pid = proj[0]["id"] if isinstance(proj, list) and proj else ""
    mid = mc[0]["id"] if isinstance(mc, list) and mc else ""
    mname = mc[0].get("model_name", "") if isinstance(mc, list) and mc else ""
    facts["project_id"], facts["model_config_id"], facts["model_name"] = pid, mid, mname
    print(f"(e) project_id={pid} model_config_id={mid} model_name={mname}")
    ok_all &= bool(pid and mid)

    # (f) start the Redis event collector (detached; captures workflow:* for the
    #     WHOLE run — the WS endpoint forwards exactly these Redis frames,
    #     routers/workflow.py subscribe(workflow:<sid>) + workflow:global)
    docker(["exec", CONTAINER, "sh", "-c", f"rm -f {EVENTS_FILE}"])
    launch = docker(["exec", "-d", CONTAINER, "sh", "-c",
                     f"python3 /tmp/vfy_event_collector.py 'workflow:*' {EVENTS_FILE} {COLLECTOR_TTL}"])
    facts["collector_launch_rc"] = launch.returncode
    print(f"(f) event collector launched rc={launch.returncode} -> {EVENTS_FILE} ttl={COLLECTOR_TTL}s")
    ok_all &= launch.returncode == 0

    st["preflight"] = facts
    st["_project_id"], st["_model_config_id"], st["_model_name"] = pid, mid, mname
    mark("preflight", ok_all, st)
    ev_write("vfy35_preflight.json", facts)
    return ok_all


# ---------------------------------------------------------------------------
# 2) login
# ---------------------------------------------------------------------------


def cmd_login(args):
    code, body = http("POST", BASE + "/api/auth/login",
                      body={"email": EMAIL, "password": _e2e_pw()}, timeout=30)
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
    ev_write("vfy35_login.json", {"http": code, "response": body})
    return bool(tok)


# ---------------------------------------------------------------------------
# 3) wfstart — the Generator surface's own start call (geminiService.startGeneration)
# ---------------------------------------------------------------------------


def cmd_wfstart(args):
    st = load_state()
    tok = token_of(st)
    pid, mid, mname = st.get("_project_id", ""), st.get("_model_config_id", ""), st.get("_model_name", "")
    body_req = {
        "prompt": PROMPT,
        "model": mname or None,
        "provider": "aws",
        "project_id": pid or None,
        "model_config_id": mid or None,
        "metadata": {"provider": "aws", "project_id": pid},
    }
    code, body = api("POST", "/api/workflow/start", body=body_req, bearer=tok, timeout=60)
    sid = ((body or {}).get("data") or {}).get("id") if isinstance(body, dict) else None
    print(f"POST /api/workflow/start -> HTTP {code} session_id={sid}")
    print_verbatim("start request", body_req)
    st["sid"] = sid
    st["wfstart"] = {"http": code, "request": body_req, "response": body, "at": utcnow()}

    # GT-2 invariant: generated sessions carry auto-written ownership meta —
    # the generator-surface session is authorizable with ZERO manual seeding.
    meta = None
    if sid:
        proc = docker(["exec", CONTAINER, "sh", "-c",
                       f"cat {SANDBOX_ROOT}/{sid}/.iacgenie-tofu.json 2>/dev/null"])
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                meta = json.loads(proc.stdout)
            except ValueError:
                meta = {"raw": proc.stdout[:300]}
    st["ownership_meta"] = meta
    print_verbatim("GT-2 ownership meta (auto-written at start)", meta)
    ok = bool(sid) and code == 200 and bool(meta) and meta.get("created_from_workflow") is True
    mark("wfstart", ok, st)
    ev_write("vfy35_wfstart.json", {"http": code, "sid": sid, "meta": meta,
                                    "request": body_req, "response": body})
    return bool(sid)


# ---------------------------------------------------------------------------
# 4) generation — poll to terminal; approve the clarify/human gate in-flight
#    (the UI's InterruptOverlay calls the SAME endpoint: workflowService.approvePhase)
# ---------------------------------------------------------------------------


def cmd_generation(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    if not sid:
        mark("generation", False, st)
        return False
    deadline = time.time() + GEN_TIMEOUT
    state_seen, approved_once = [], False
    final_state = None
    while time.time() < deadline:
        code, body = api("GET", f"/api/workflow/{sid}/status", bearer=tok, timeout=30)
        cur = None
        if isinstance(body, dict):
            cur = body.get("state") or (body.get("data") or {}).get("state")
        if cur and (not state_seen or state_seen[-1] != cur):
            state_seen.append(cur)
            print(f"  [{utcnow()}] state -> {cur}")
        if cur == "HUMAN_REVIEW" and not approved_once:
            acode, abody = api("POST", f"/api/workflow/{sid}/human-review/approve",
                               bearer=tok,
                               body={"action": "approve",
                                     "comment": "VFY-3.5 acceptance: LGTM (UI parity: workflowService.approvePhase)"},
                               timeout=60)
            approved_once = True
            st["clarify_approve"] = {"http": acode, "response": abody, "at": utcnow()}
            print(f"  [{utcnow()}] HUMAN_REVIEW -> approve HTTP {acode}")
            ev_write("vfy35_clarify_approve.json", {"http": acode, "response": abody})
            continue
        if cur in ("COMPLETED", "FAILED"):
            final_state = cur
            break
        time.sleep(10)

    job = sql(f"SELECT id,status,left(coalesce(error,''),400) AS error,"
              f"length(coalesce(code::text,'')) AS code_len FROM generation_jobs WHERE id='{sid}'")
    lst = docker(["exec", CONTAINER, "sh", "-c",
                  f"ls -la {SANDBOX_ROOT}/{sid}/ 2>/dev/null | head -30"])
    st["generation"] = {"final_state": final_state, "states_seen": state_seen,
                        "job": job, "sandbox_listing": lst.stdout, "at": utcnow()}
    print(f"final_state={final_state} states_seen={state_seen}")
    print_verbatim("generation_jobs row", job)
    print("--- sandbox listing ---")
    print(lst.stdout)
    code_len = 0
    job_err = ""
    if isinstance(job, list) and job:
        try:
            code_len = int(job[0].get("code_len") or 0)
        except (TypeError, ValueError):
            code_len = 0
        job_err = str(job[0].get("error") or "")
    has_tf = ".tf" in lst.stdout
    # File truth lives in the SANDBOX (this build writes generated files to
    # <WORKSPACE_ROOT>/<sid>; the generation_jobs.code column stays a placeholder
    # — observed code_len=4 "{}" with a 1001-byte main.tf on disk, 2026-12-08).
    # The sandbox listing is therefore the authoritative "generation produced
    # code" signal; the state machine must ALSO reach COMPLETED.
    ok = final_state == "COMPLETED" and has_tf and not job_err
    print(f"verdict inputs: final_state={final_state} has_tf={has_tf} "
          f"job_err={job_err!r} code_len(column)={code_len} (informational)")
    mark("generation", ok, st)
    ev_write("vfy35_generation.json", st["generation"])
    return ok


# ---------------------------------------------------------------------------
# 5) simpolicy — the SimulatedApplySection profile picker's own call
# ---------------------------------------------------------------------------


def cmd_simpolicy(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("POST", f"/api/tofu/{sid}/sim-policy", bearer=tok,
                     body={"sim_target": "floci", "sim_profile_id": "transform"},
                     timeout=60)
    print(f"POST /api/tofu/{sid}/sim-policy {{floci, transform}} -> HTTP {code}")
    print_verbatim("sim-policy response", body)
    time.sleep(1)
    rcode, rbody = api("GET", f"/api/tofu/{sid}/sim-report", bearer=tok, timeout=60)
    pol = rbody if isinstance(rbody, dict) else {}
    pol_post = body.get("policy") if isinstance(body, dict) and isinstance(body.get("policy"), dict) else {}
    endpoint = str((pol_post or {}).get("floci_endpoint", ""))
    print(f"GET /sim-report -> HTTP {rcode} sim_target={pol.get('sim_target')} "
          f"sim_enabled={pol.get('sim_enabled')} profile={pol.get('sim_profile_id')} "
          f"endpoint(from POST policy)={endpoint}")
    ok = (code == 200 and rcode == 200
          and pol.get("sim_target") == "floci" and pol.get("sim_enabled") is True
          and str(pol.get("sim_profile_id")) == "transform"
          and ":4566" in endpoint)
    st["simpolicy"] = {"http": code, "response": body, "report_http": rcode,
                       "report": rbody, "at": utcnow()}
    mark("simpolicy", ok, st)
    ev_write("vfy35_simpolicy.json", st["simpolicy"])
    return ok


# ---------------------------------------------------------------------------
# 6) stages — fmt/init/validate GREEN on the GENERATED code (delta-flush parity:
#    the UI uploads only changed buffers; we upload nothing — server truth stands)
# ---------------------------------------------------------------------------


def cmd_stages(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    # snapshot every generated .tf BEFORE any mutation (repair section restores these)
    lst = docker(["exec", CONTAINER, "sh", "-c",
                  f"cd {SANDBOX_ROOT}/{sid} && for f in *.tf; do echo \"=== $f\"; cat \"$f\"; done 2>/dev/null"])
    tf_files = {}
    cur_name = None
    for line in lst.stdout.splitlines():
        if line.startswith("=== "):
            cur_name = line[4:].strip()
            tf_files[cur_name] = []
        elif cur_name:
            tf_files[cur_name].append(line)
    tf_files = {k: "\n".join(v) for k, v in tf_files.items()}
    st["tf_files"] = tf_files
    print(f"generated .tf files: {sorted(tf_files.keys())}")
    ev_write("vfy35_generated_tf.json", tf_files)

    # OPTIONAL cold-cache remedy (disclosed in the QA report): when the dev
    # stack's provider-download throughput collapses (observed 2026-12-08:
    # github asset CDN ~0.3MB/s vs the 300s init timeout), a genuine tofu-
    # generated .terraform.lock.hcl from a prior successful session lets init
    # short-circuit to the plugin cache (measured: 1s, zero HTTP calls).
    # Seed it through the PRODUCT's own flush-save path (fmt stage call).
    lock_src = os.environ.get("VFY35_LOCKFILE", "")
    if lock_src and Path(lock_src).is_file():
        lock_content = Path(lock_src).read_text()
        lcode, lbody = api("POST", f"/api/tofu/{sid}/fmt", bearer=tok,
                           body={"files": [{"path": ".terraform.lock.hcl",
                                            "content": lock_content}], "attempt": 1},
                           timeout=180)
        lok = lcode == 200 and isinstance(lbody, dict) and lbody.get("files_saved") == 1
        print(f"lockfile seed via flush-save fmt -> HTTP {lcode} files_saved="
              f"{(lbody or {}).get('files_saved') if isinstance(lbody, dict) else '?'} ok={lok}")
        st["lockfile_seed"] = {"http": lcode, "files_saved": (lbody or {}).get("files_saved")
                               if isinstance(lbody, dict) else None, "at": utcnow()}
        ev_write("vfy35_lockfile_seed.json", {"http": lcode, "response": lbody})
        time.sleep(6.5)

    ok_all = bool(tf_files)
    for stage, timeout in (("fmt", 180), ("init", 300), ("validate", 180)):
        code, body = api("POST", f"/api/tofu/{sid}/{stage}", bearer=tok,
                         body={"attempt": 1}, timeout=timeout)
        ok = code == 200 and isinstance(body, dict) and body.get("ok") is True \
            and body.get("exit_code") == 0
        dur = body.get("duration_ms") if isinstance(body, dict) else "?"
        print(f"POST /{stage} -> HTTP {code} ok={(body or {}).get('ok') if isinstance(body, dict) else '?'} "
              f"exit={(body or {}).get('exit_code') if isinstance(body, dict) else '?'} dur={dur}ms")
        tail = (body or {}).get("stdout_tail") if isinstance(body, dict) else None
        if tail:
            print("--- stdout tail (verbatim) ---")
            for line in str(tail).splitlines()[-12:]:
                print(f"| {line}")
            print("--- end stdout tail ---")
        st.setdefault("stages", {})[stage] = {"http": code, "response": body, "at": utcnow()}
        ev_write(f"vfy35_stage_{stage}.json", {"http": code, "response": body})
        ok_all &= ok
        time.sleep(6.5)  # stage limiter courtesy margin (10/60s)
    mark("stages", ok_all, st)
    return ok_all


# ---------------------------------------------------------------------------
# 7) repair — FORCED repair cycle (VFY-1.6 pattern, upgraded to the generated stack):
#    corrupt main.tf via flush-save -> REAL validate failure + diagnostics ->
#    orchestrator walker (real nodes/runner/broadcast, stub coder restores the
#    pristine generated main.tf) -> repair_attempt event -> REST validate green.
# ---------------------------------------------------------------------------


def cmd_repair(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    orig = (st.get("tf_files") or {}).get("main.tf", "")
    if not orig:
        print("!! no pristine main.tf captured — cannot stage the forced repair")
        mark("repair", False, st)
        return False
    broken = orig + CORRUPT_SNIPPET

    # 7a — corrupt via flush-save; expect a REAL validate failure with diagnostics
    code, body = api("POST", f"/api/tofu/{sid}/validate", bearer=tok,
                     body={"files": [{"path": "main.tf", "content": broken}], "attempt": 1},
                     timeout=300)
    diags = (body or {}).get("diagnostics") if isinstance(body, dict) else None
    failed = code == 200 and isinstance(body, dict) and body.get("ok") is False
    print(f"corrupt+validate -> HTTP {code} ok={(body or {}).get('ok') if isinstance(body, dict) else '?'} "
          f"exit={(body or {}).get('exit_code') if isinstance(body, dict) else '?'} "
          f"diagnostics={len(diags) if diags else 0}")
    if diags:
        print_verbatim("first diagnostic (verbatim)", diags[0])
    st["repair_corrupt"] = {"http": code, "response": body, "at": utcnow()}
    ev_write("vfy35_repair_corrupt_validate.json", {"http": code, "response": body})
    step_a = bool(failed and diags)
    time.sleep(6.5)

    # 7b — stage broken/pristine files inside the container for the walker
    docker(["exec", "-i", CONTAINER, "sh", "-c", "cat > /tmp/vfy35_broken.tf"], inp=broken)
    docker(["exec", "-i", CONTAINER, "sh", "-c", "cat > /tmp/vfy35_orig.tf"], inp=orig)

    # 7c — orchestrator walker: real validating/repair nodes, real TofuRunner,
    #      real Redis broadcast; ONLY the coder agent is stubbed (deterministic
    #      restore of the pristine file) — same disclosure as VFY-1.6.
    r = docker(["exec", "-i", CONTAINER, "python3", "/tmp/vfy_driver_walk.py",
                "--session-id", sid, "--mode", "pos",
                "--broken-file", "/tmp/vfy35_broken.tf",
                "--fixed-file", "/tmp/vfy35_orig.tf",
                "--walk-timeout", "240"], timeout=420)
    m = re.search(r"<<<VFY16_DRIVER_BEGIN>>>\s*(.*?)\s*<<<VFY16_DRIVER_END>>>", r.stdout, re.S)
    drv = json.loads(m.group(1)) if m else None
    if not drv:
        print(f"!! walker produced no parsable result: {r.stdout[-300:]!r} {r.stderr[-300:]!r}")
        mark("repair", False, st)
        return False
    etypes = drv.get("event_types") or []
    fin_statuses = [(e.get("data") or {}).get("data", {}).get("ok")
                    for e in drv.get("events", [])
                    if isinstance(e.get("data"), dict) and e["data"].get("type") == "stage_finished"]
    checks = {
        "repair_count>=1": (drv.get("repair_count") or 0) >= 1,
        "repair_attempt event": "repair_attempt" in etypes,
        "diagnostics event": "diagnostics" in etypes,
        "stage_finished(validate) False->True":
            any(f is False for f in fin_statuses) and any(f is True for f in fin_statuses),
        "final route advanced": drv.get("final_status") in ("VALIDATING", "CODING", "COMPLETED"),
    }
    for name, okk in checks.items():
        print(f"walker assert [{name}]={okk}")
    print_verbatim("walker trace", drv.get("trace"))
    st["repair_walk"] = {"driver": drv, "checks": checks, "at": utcnow()}
    ev_write("vfy35_repair_walk.json", drv)
    step_c = all(checks.values())
    time.sleep(6.5)

    # 7d — REST validate again: must be GREEN on the walker-repaired workspace
    code, body = api("POST", f"/api/tofu/{sid}/validate", bearer=tok,
                     body={"attempt": 2}, timeout=300)
    ok_d = code == 200 and isinstance(body, dict) and body.get("ok") is True
    print(f"post-repair REST validate(attempt=2) -> HTTP {code} "
          f"ok={(body or {}).get('ok') if isinstance(body, dict) else '?'}")
    st["repair_regreen"] = {"http": code, "response": body, "at": utcnow()}
    ev_write("vfy35_repair_regreen_validate.json", {"http": code, "response": body})

    # 7e — DB evidence: >=2 validate attempts persisted + audit rows grew
    runs = sql(f"SELECT stage,attempt,status,exit_code FROM tofu_runs "
               f"WHERE session_id='{sid}' ORDER BY created_at")
    v_attempts = sorted({r.get("attempt") for r in runs
                         if isinstance(r, dict) and r.get("stage") == "validate"}) if isinstance(runs, list) else []
    audits = sql(f"SELECT count(*) AS n FROM audit_logs WHERE resource_id='{sid}'")
    print(f"tofu_runs validate attempts={v_attempts} rows={len(runs) if isinstance(runs, list) else runs}")
    print(f"audit_logs count={json.dumps(audits)}")
    st["repair_db"] = {"runs": runs, "validate_attempts": v_attempts, "audits": audits}
    ev_write("vfy35_repair_db.json", st["repair_db"])
    step_e = bool(step_a and step_c and ok_d and len(v_attempts) >= 2
                  and isinstance(audits, list) and audits)
    mark("repair", step_e, st)
    return step_e


# ---------------------------------------------------------------------------
# 8) plan — real plan preview + human gate (the drawer's own calls)
# ---------------------------------------------------------------------------


def cmd_plan(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    time.sleep(6.5)
    code, body = api("POST", f"/api/tofu/{sid}/plan", bearer=tok,
                     body={"attempt": 1}, timeout=300)
    ok_run = code == 200 and isinstance(body, dict) and body.get("ok") is True
    print(f"POST /plan -> HTTP {code} ok={(body or {}).get('ok') if isinstance(body, dict) else '?'}")
    tail = (body or {}).get("stdout_tail") if isinstance(body, dict) else None
    if tail:
        print("--- plan stdout tail ---")
        for line in str(tail).splitlines()[-14:]:
            print(f"| {line}")
    st["plan_run"] = {"http": code, "response": body, "at": utcnow()}
    ev_write("vfy35_plan_run.json", {"http": code, "response": body})
    time.sleep(1)

    gcode, gbody = api("GET", f"/api/tofu/{sid}/plan", bearer=tok, timeout=60)
    summary = (gbody or {}).get("resource_summary") if isinstance(gbody, dict) else None
    plan_doc = (gbody or {}).get("plan") if isinstance(gbody, dict) else None
    sha = None
    if isinstance(gbody, dict):
        sha = gbody.get("sha256")
        if not sha and isinstance(plan_doc, dict):
            sha = plan_doc.get("sha256")
        if not sha:
            appr = gbody.get("approval")
            sha = appr.get("plan_sha256") if isinstance(appr, dict) else None
    addresses = [r.get("address") for r in (plan_doc or {}).get("resources", [])
                 if isinstance(r, dict)] if isinstance(plan_doc, dict) else []
    print(f"GET /plan -> HTTP {gcode} sha256={sha} resource_summary={json.dumps(summary)}")
    print(f"GET /plan -> planned addresses ({len(addresses)}): {addresses}")
    st["plan_doc"] = {"http": gcode, "sha256": sha, "resource_summary": summary,
                      "addresses": addresses, "response": gbody, "at": utcnow()}
    ev_write("vfy35_plan_doc.json", {"http": gcode, "sha256": sha,
                                     "resource_summary": summary, "addresses": addresses,
                                     "response": gbody})

    acode, abody = api("POST", f"/api/tofu/{sid}/plan/approve", bearer=tok, body={}, timeout=60)
    approved = isinstance(abody, dict) and abody.get("approved") is True
    # The approve response carries the CANONICAL bound sha256 — prefer it.
    if isinstance(abody, dict) and abody.get("plan_sha256"):
        sha = abody["plan_sha256"]
        st["plan_doc"]["sha256"] = sha
    print(f"POST /plan/approve -> HTTP {acode} approved={approved} plan_sha256={sha}")
    print_verbatim("plan approval", abody)
    st["plan_approve"] = {"http": acode, "response": abody, "approved": approved, "at": utcnow()}
    ev_write("vfy35_plan_approve.json", {"http": acode, "response": abody})

    total = (summary or {}).get("total", 0) if isinstance(summary, dict) else 0
    ok = bool(ok_run and gcode == 200 and sha and total >= 1 and acode == 200 and approved)
    mark("plan", ok, st)
    return ok


# ---------------------------------------------------------------------------
# 9) apply — simulated apply against Floci (transform profile) + inventory delta
# ---------------------------------------------------------------------------


def cmd_apply(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    pre = floci_inventory("pre_apply")
    st["inventory_pre_apply"] = pre

    time.sleep(6.5)
    code, body = api("POST", f"/api/tofu/{sid}/apply", bearer=tok,
                     body={"attempt": 1}, timeout=600)
    ok_run = code == 200 and isinstance(body, dict) and body.get("ok") is True
    sim = (body or {}).get("sim") if isinstance(body, dict) else None
    print(f"POST /apply -> HTTP {code} ok={(body or {}).get('ok') if isinstance(body, dict) else '?'}")
    if isinstance(sim, dict):
        print_verbatim("sim descriptor (apply response)", sim)
        lifecycle = sim.get("lifecycle") or {}
        print_verbatim("sim.lifecycle.verify checklist (ACCEPTANCE EVIDENCE)", lifecycle.get("verify"))
        print(f"destroy_due_at = {lifecycle.get('destroy_due_at')}")
    tail = (body or {}).get("stdout_tail") if isinstance(body, dict) else None
    if tail:
        print("--- apply stdout tail ---")
        for line in str(tail).splitlines()[-16:]:
            print(f"| {line}")
    st["apply"] = {"http": code, "response": body, "sim": sim, "at": utcnow()}
    ev_write("vfy35_apply.json", {"http": code, "response": body})

    post = floci_inventory("post_apply")
    st["inventory_post_apply"] = post

    def tot(inv):
        c = (inv or {}).get("counts") or {}
        return sum(int(v) for v in c.values()) if c else -1

    grew = tot(post) > tot(pre)
    checklist_ok = isinstance(sim, dict) and isinstance(sim.get("lifecycle"), dict) \
        and (sim["lifecycle"].get("verify") or {}).get("all_found") is True
    endpoint_ok = isinstance(sim, dict) and ":4566" in str(sim.get("endpoint", ""))
    print(f"inventory delta pre={tot(pre)} post={tot(post)} grew={grew}; "
          f"checklist all_found={checklist_ok}; endpoint floci={endpoint_ok}")
    ok = bool(ok_run and grew and checklist_ok and endpoint_ok)
    mark("apply", ok, st)
    return ok


# ---------------------------------------------------------------------------
# 10) verify — Floci-ground-truth checklist (the UI checklist's own call)
# ---------------------------------------------------------------------------


def cmd_verify(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("POST", f"/api/tofu/{sid}/sim-verify", bearer=tok, timeout=120)
    if code == 405:  # tolerate a deployment exposing the GET flavour
        code, body = api("GET", f"/api/tofu/{sid}/sim-verify", bearer=tok, timeout=120)
    ok = (code == 200 and isinstance(body, dict) and body.get("all_found") is True
          and int(body.get("found_count") or 0) >= 1)
    print(f"POST /sim-verify -> HTTP {code} all_found={(body or {}).get('all_found') if isinstance(body, dict) else '?'} "
          f"found={(body or {}).get('found_count') if isinstance(body, dict) else '?'}/"
          f"{(body or {}).get('total') if isinstance(body, dict) else '?'}")
    print_verbatim("sim-verify checklist", body)
    st["verify"] = {"http": code, "response": body, "at": utcnow()}
    mark("verify", ok, st)
    ev_write("vfy35_verify.json", {"http": code, "response": body})
    return ok


# ---------------------------------------------------------------------------
# 11) destroy — teardown + EMPTINESS proofs (three independent angles)
# ---------------------------------------------------------------------------


def cmd_destroy(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    code, body = api("POST", f"/api/tofu/{sid}/sim-destroy", bearer=tok, timeout=600)
    ok_run = (code == 200 and isinstance(body, dict) and body.get("ok") is True)
    absence = (body or {}).get("absence") if isinstance(body, dict) else None
    all_gone = isinstance(absence, dict) and absence.get("all_gone") is True
    print(f"POST /sim-destroy -> HTTP {code} ok={(body or {}).get('ok') if isinstance(body, dict) else '?'} "
          f"resources_destroyed={(body or {}).get('resources_destroyed') if isinstance(body, dict) else '?'} "
          f"all_gone={all_gone}")
    print_verbatim("post-destroy absence proof", absence)
    st["destroy"] = {"http": code, "response": body, "at": utcnow()}
    ev_write("vfy35_destroy.json", {"http": code, "response": body})

    # post-destroy verify must be EMPTY (nothing found). Honest-shape note:
    # verify_checklist derives expectations from terraform.tfstate; after a real
    # destroy the state holds no resources, so total may be 0 — the emptiness
    # assertion is found_count == 0 either way.
    time.sleep(1)
    vcode, vbody = api("POST", f"/api/tofu/{sid}/sim-verify", bearer=tok, timeout=120)
    fc = int((vbody or {}).get("found_count") or 0) if isinstance(vbody, dict) else -1
    vt = (vbody or {}).get("total") if isinstance(vbody, dict) else None
    empty = vcode == 200 and fc == 0
    print(f"post-destroy /sim-verify -> HTTP {vcode} found_count={fc} total={vt} EMPTY={empty}")
    print_verbatim("post-destroy verify (must be empty)", vbody)
    st["verify_post_destroy"] = {"http": vcode, "response": vbody, "found_count": fc, "at": utcnow()}
    ev_write("vfy35_verify_post_destroy.json", {"http": vcode, "response": vbody})

    # retention descriptor flipped to destroyed
    scode, sbody = api("GET", f"/api/tofu/{sid}/sim-status", bearer=tok, timeout=60)
    status = (sbody or {}).get("status") if isinstance(sbody, dict) else None
    print(f"GET /sim-status -> HTTP {scode} status={status}")
    st["sim_status_post_destroy"] = {"http": scode, "status": status, "at": utcnow()}
    ev_write("vfy35_sim_status_post_destroy.json", {"http": scode, "response": sbody})

    # independent boto3 inventory back to the pre-apply baseline
    post = floci_inventory("post_destroy")
    st["inventory_post_destroy"] = post
    pre = st.get("inventory_pre_apply") or {}

    def sig(inv):
        return json.dumps((inv or {}).get("counts") or {}, sort_keys=True)

    back_to_baseline = bool(post) and not post.get("error") and sig(post) == sig(pre)
    print(f"inventory back to baseline: {back_to_baseline} "
          f"pre={sig(pre)} post={sig(post)}")
    ok = bool(ok_run and all_gone and empty and status == "destroyed" and back_to_baseline)
    mark("destroy", ok, st)
    return ok


# ---------------------------------------------------------------------------
# 12) dbevents — tofu_runs/tofu_artifacts/audit_logs consistency + event matrix
# ---------------------------------------------------------------------------


def cmd_dbevents(args):
    st = load_state()
    sid, tok = sid_of(st), token_of(st)
    time.sleep(3)  # let the last broadcasts land

    # (a) harvest the Redis event stream (== what /api/workflow/{sid}/ws forwards)
    r = docker(["exec", CONTAINER, "sh", "-c", f"head -c 4000000 {EVENTS_FILE} 2>/dev/null"])
    raw = r.stdout
    (EV_DIR / "vfy35_events.jsonl").write_text(raw)
    events = []
    for line in raw.splitlines():
        try:
            events.append(json.loads(line))
        except (json.JSONDecodeError, ValueError):
            continue
    mine = [e for e in events
            if isinstance(e.get("data"), dict) and e["data"].get("session_id") == sid]
    ordered_types = [e["data"].get("type") for e in mine]
    print(f"(a) events harvested: total={len(events)} for_sid={len(mine)}")
    print(f"    ordered types: {ordered_types}")

    present = {t: (t in ordered_types) for t in CORE_EVENTS + TAXONOMY_EXTRA}
    core_missing = [t for t in CORE_EVENTS if not present[t]]
    stage_pairs = [("stage_started" in ordered_types), ("stage_finished" in ordered_types)]
    matrix = {"present": present, "core_missing": core_missing,
              "ordering_sample": ordered_types[:60]}
    print(f"(a) core events present: {not core_missing} (missing={core_missing})")
    print(f"(a) taxonomy extras: apply_progress={present['apply_progress']} "
          f"apply_finished={present['apply_finished']} diagnostics={present['diagnostics']} "
          f"sim_update={present['sim_update']}")
    ev_write("vfy35_event_matrix.json", matrix)

    # (b) tofu_runs consistency
    runs = sql(f"SELECT id,stage,attempt,status,exit_code,duration_ms,created_at "
               f"FROM tofu_runs WHERE session_id='{sid}' ORDER BY created_at")
    run_rows = runs if isinstance(runs, list) else []
    stages_covered = sorted({r.get("stage") for r in run_rows if isinstance(r, dict)})
    print(f"(b) tofu_runs rows={len(run_rows)} stages={stages_covered}")
    for rrow in run_rows:
        print(f"    {json.dumps(rrow)[:200]}")
    ev_write("vfy35_tofu_runs.json", runs)

    # (c) tofu_artifacts consistency: every artifact joins a run of THIS session;
    #     the plan artifact sha256 == the approved plan sha
    arts = sql(f"SELECT a.kind,a.minio_key,a.size,a.sha256,r.stage,r.session_id "
               f"FROM tofu_artifacts a JOIN tofu_runs r ON r.id=a.run_id "
               f"WHERE r.session_id='{sid}' ORDER BY a.sha256")
    art_rows = arts if isinstance(arts, list) else []
    print(f"(c) tofu_artifacts rows={len(art_rows)}")
    for arow in art_rows:
        print(f"    {json.dumps(arow)[:220]}")
    ev_write("vfy35_tofu_artifacts.json", arts)
    approved_sha = (st.get("plan_doc") or {}).get("sha256")
    plan_shas = [a.get("sha256") for a in art_rows
                 if isinstance(a, dict) and a.get("kind") in ("plan", "tfplan")]
    sha_match = bool(approved_sha) and approved_sha in plan_shas

    # (d) audit_logs: every REST stage invocation audited (action='tofu.<stage>')
    audits = sql(f"SELECT action,resource_type,count(*) AS n,min(created_at) AS first,max(created_at) AS last "
                 f"FROM audit_logs WHERE resource_id='{sid}' GROUP BY action,resource_type ORDER BY action")
    audit_rows = audits if isinstance(audits, list) else []
    actions = sorted({a.get("action") for a in audit_rows if isinstance(a, dict)})
    print(f"(d) audit_logs grouped rows={len(audit_rows)} actions={actions}")
    for arow in audit_rows:
        print(f"    {json.dumps(arow)[:220]}")
    ev_write("vfy35_audit_logs.json", audits)
    required_actions = {"tofu.fmt", "tofu.init", "tofu.validate", "tofu.plan", "tofu.apply"}
    audit_coverage = required_actions.issubset(set(actions))

    ok = (not core_missing and all(stage_pairs) and len(run_rows) >= 5
          and len(art_rows) >= 1 and sha_match and audit_coverage)
    st["dbevents"] = {"event_matrix": matrix, "runs_count": len(run_rows),
                      "stages_covered": stages_covered, "artifacts_count": len(art_rows),
                      "sha_match": sha_match, "audit_actions": actions,
                      "audit_coverage": audit_coverage, "at": utcnow()}
    mark("dbevents", ok, st)
    return ok


# ---------------------------------------------------------------------------
# 13) egress — the applied config points at Floci; no real-cloud endpoints
# ---------------------------------------------------------------------------


def cmd_egress(args):
    st = load_state()
    sid = sid_of(st)
    ok_all = True

    # (a) provider_overrides.tf (transformer output) carries the Floci endpoint
    proc = docker(["exec", CONTAINER, "sh", "-c",
                   f"cat {SANDBOX_ROOT}/{sid}/provider_overrides.tf 2>/dev/null"])
    ov = proc.stdout
    print_verbatim("provider_overrides.tf (applied provider config)", ov or "(missing)")
    ep_ok = ":4566" in ov and "iacgenie-floci" in ov
    ev_write("vfy35_provider_overrides.tf.txt", ov or "(missing)")

    # (b) NO amazonaws.com endpoint anywhere in the applied *.tf config
    proc2 = docker(["exec", CONTAINER, "sh", "-c",
                    f"grep -rn 'amazonaws.com' {SANDBOX_ROOT}/{sid}/*.tf 2>/dev/null; echo RC=$?"])
    hits = [ln for ln in proc2.stdout.splitlines() if not ln.startswith("RC=")]
    print(f"(b) amazonaws.com hits in applied config: {len(hits)} {hits[:5]}")
    no_real_cloud = len(hits) == 0
    ev_write("vfy35_egress_grep.json", {"amazonaws_hits": hits, "raw": proc2.stdout[-800:]})

    # (c) transformer skip report endpoint (when present) + apply-response endpoint cross-check
    proc3 = docker(["exec", CONTAINER, "sh", "-c",
                    f"cat {SANDBOX_ROOT}/{sid}/sim_report.json 2>/dev/null"])
    report = None
    try:
        report = json.loads(proc3.stdout)
    except Exception:
        report = {"raw": proc3.stdout[:400] or "(none)"}
    print(f"(c) sim_report.json endpoint={report.get('endpoint') if isinstance(report, dict) else '?'}")
    ev_write("vfy35_sim_report.json", report)
    sim_ep = ((st.get("apply") or {}).get("sim") or {}).get("endpoint", "")
    ep_cross = ":4566" in str(sim_ep)

    ok_all = bool(ep_ok and no_real_cloud and ep_cross)
    st["egress"] = {"overrides_floci": ep_ok, "amazonaws_hits": len(hits),
                    "sim_endpoint": sim_ep, "endpoint_cross": ep_cross, "at": utcnow()}
    mark("egress", ok_all, st)
    return ok_all


# ---------------------------------------------------------------------------
# 14) designlock — STATIC checks for DESIGN LOCK #2a/b/c (host-side git/grep)
#     (the live browser redirect check is captured separately in the QA report)
# ---------------------------------------------------------------------------


def cmd_designlock(args):
    st = load_state()
    FE = REPO / "platform" / "frontend"
    ok_all = True

    # (a) /tofu-workbench still redirects to /generator — RetiredRouteRedirects intact.
    # GT-3 contract: table-driven entry { from: '/tofu-workbench', to: '/generator' }
    # mapped to <Route element={<Navigate to={to} replace />} /> (file header contract).
    rrd = FE / "routes" / "RetiredRouteRedirects.tsx"
    grep = subprocess.run(["grep", "-n", "-B1", "-A2", "tofu-workbench", str(rrd)],
                          capture_output=True, text=True)
    full = rrd.read_text() if rrd.is_file() else ""
    entry = re.search(r"from:\s*'/tofu-workbench'\s*,\s*to:\s*'/generator'", full)
    nav_ok = ("Navigate" in full and "replace" in full
              and "<Navigate to={to} replace />" in full)
    print(f"(a) grep tofu-workbench {rrd.relative_to(REPO)}:")
    print(grep.stdout or "(NO MATCH)")
    print(f"(a) table entry present={bool(entry)} Navigate+replace wired={nav_ok}")
    a_ok = bool(rrd.is_file() and entry and nav_ok and "tofu-workbench" in grep.stdout)
    ev_write("vfy35_designlock_a_redirect.txt",
             "grep -n -B1 -A2 tofu-workbench RetiredRouteRedirects.tsx:\n"
             + (grep.stdout or "(NO MATCH)")
             + f"\ntable_entry_present={bool(entry)} navigate_replace_wired={nav_ok}\n")

    # (b) ZERO new routes/pages/tabs/sidebar/mobile-nav entries vs pre-VFY-3.4 baseline
    diff = subprocess.run(["git", "-C", str(REPO), "diff", "--stat",
                           f"{BASELINE}..HEAD", "--",
                           "platform/frontend/App.tsx", "platform/frontend/routes",
                           "platform/frontend/layout/Sidebar.tsx",
                           "platform/frontend/layout/MobileNav.tsx"],
                          capture_output=True, text=True)
    rng = subprocess.run(["git", "-C", str(REPO), "log", "--oneline",
                          f"{BASELINE}..HEAD"], capture_output=True, text=True)
    print(f"(b) git diff --stat {BASELINE}..HEAD -- App.tsx routes/ Sidebar.tsx MobileNav.tsx:")
    print(diff.stdout or "(EMPTY — zero lines)")
    print(f"    commits in range: {rng.stdout.count(chr(10))}")
    b_ok = diff.stdout.strip() == ""
    ev_write("vfy35_designlock_b_diff.txt",
             f"range: {BASELINE}..HEAD\ncommits:\n{rng.stdout}\ndiff --stat:\n{diff.stdout or '(EMPTY)'}\n")

    # (c) simulated-apply UI elements are CHILDREN of MonacoWorkspacePanel
    mwp = subprocess.run(["grep", "-n",
                          "SimulatedApplySection\\|SimApplyConfirmModal\\|SimulatedWatermarkBadge\\|applySimulatedBadge",
                          str(FE / "ui" / "MonacoWorkspacePanel.tsx")],
                         capture_output=True, text=True)
    twsb = subprocess.run(["grep", "-n", "applySimulatedBadge",
                           str(FE / "ui" / "TofuWorkflowStatusBar.tsx")],
                          capture_output=True, text=True)
    print("(c) MonacoWorkspacePanel.tsx citations:")
    print(mwp.stdout)
    print("(c) TofuWorkflowStatusBar.tsx badge-slot citation:")
    print(twsb.stdout or "(NO MATCH)")
    # stronger: the render site must exist, not just the import
    c_ok = ("import SimulatedApplySection" in mwp.stdout
            and "<SimulatedApplySection" in mwp.stdout
            and "applySimulatedBadge" in twsb.stdout)
    ev_write("vfy35_designlock_c_component_tree.txt",
             "MonacoWorkspacePanel.tsx:\n" + mwp.stdout + "\nTofuWorkflowStatusBar.tsx:\n" + twsb.stdout + "\n")

    ok_all = bool(a_ok and b_ok and c_ok)
    print(f"designlock: a(redirect)={a_ok} b(zero-new-surfaces)={b_ok} c(panel-child)={c_ok}")
    st["designlock"] = {"a_redirect": a_ok, "b_zero_new_surfaces": b_ok,
                        "c_panel_child": c_ok, "baseline": BASELINE, "at": utcnow()}
    mark("designlock", ok_all, st)
    return ok_all


# ---------------------------------------------------------------------------
# 15) summary
# ---------------------------------------------------------------------------

CRITERIA_MAP = {
    "C1 generator-surface session (login->prompt->clarify->COMPLETED)": ("wfstart", "generation"),
    "C2 fmt/init/validate GREEN on generated code": ("stages",),
    "C3 forced repair cycle (>=1, events+DB evidenced)": ("repair",),
    "C4 plan preview + human-gate approve": ("plan",),
    "C5 simulated apply vs Floci (never real cloud)": ("apply", "egress"),
    "C6 checklist verifies resources on Floci": ("verify",),
    "C7 destroy tears down; post-destroy verify EMPTY": ("destroy",),
    "C8 WS event sequence + tofu_runs/artifacts + audit consistency": ("dbevents",),
    "C9 DESIGN LOCK #2a/b/c (redirect / zero new surfaces / panel-child)": ("designlock",),
}


def cmd_summary(args):
    st = load_state()
    sections = st.get("_sections") or {}
    print("section verdicts:")
    for name in SECTIONS:
        print(f"  {name:<11} {'OK' if sections.get(name) else 'MISSING/FAILED'}")
    print("\nacceptance criteria:")
    crit_fail = []
    for label, secs in CRITERIA_MAP.items():
        vals = [bool(sections.get(s)) for s in secs]
        verdict = "PASS" if all(vals) else "FAIL"
        if verdict == "FAIL":
            crit_fail.append(label)
        print(f"  [{verdict}] {label} <- {','.join(secs)}")
    dm = ((st.get("dbevents") or {}).get("event_matrix") or {}).get("present") or {}
    if dm:
        print("\nWS event taxonomy observed (Redis stream == WS frames):")
        for t, p in dm.items():
            print(f"  {'PRESENT' if p else 'ABSENT '} {t}")
    if crit_fail or any(not sections.get(s) for s in SECTIONS):
        print(f"\nVFY35_ACCEPTANCE_FAILED (criteria_fail={crit_fail})")
        return False
    print(f"\nsid={st.get('sid')}")
    print("VFY35_ACCEPTANCE_PASSED")
    return True


COMMANDS = {
    "preflight": lambda a: cmd_preflight(a),
    "login": lambda a: cmd_login(a),
    "wfstart": lambda a: cmd_wfstart(a),
    "generation": lambda a: cmd_generation(a),
    "simpolicy": lambda a: cmd_simpolicy(a),
    "stages": lambda a: cmd_stages(a),
    "repair": lambda a: cmd_repair(a),
    "plan": lambda a: cmd_plan(a),
    "apply": lambda a: cmd_apply(a),
    "verify": lambda a: cmd_verify(a),
    "destroy": lambda a: cmd_destroy(a),
    "dbevents": lambda a: cmd_dbevents(a),
    "egress": lambda a: cmd_egress(a),
    "designlock": lambda a: cmd_designlock(a),
    "summary": lambda a: cmd_summary(a),
}

#: Prerequisites: a failed section here strands everything downstream.
_HARD_STOP = ("preflight", "login", "wfstart", "generation", "simpolicy", "stages")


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
        if not ok and name in _HARD_STOP:
            print(f"!! prerequisite section '{name}' failed — stopping the sequence")
            break
    print("\n===== SUMMARY =====")
    passed = cmd_summary([])
    return overall and passed


if __name__ == "__main__":
    if len(sys.argv) < 2 or (sys.argv[1] not in COMMANDS and sys.argv[1] != "all"):
        print(__doc__)
        print("commands:", ", ".join(sorted(COMMANDS)), "all")
        sys.exit(2)
    if sys.argv[1] == "all":
        sys.exit(0 if _run_all() else 1)
    sys.exit(0 if COMMANDS[sys.argv[1]](sys.argv[2:]) else 1)
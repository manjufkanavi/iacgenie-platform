#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""GT-4 QA E2E driver — integrated tofu flow (Generator Monaco surface, no manual meta seeding).

Sections (task t_231780bf):
  WF  — ONE real workflow start (null_resource prompt) as alice; GT-2 meta + authz
        evidence immediately after start; poll to terminal/stall; classify per GEN-BUG.
  SD  — seeded-workspace pivot (operator-approved): full stage chain
        fmt->init->validate->plan with a real null_resource config, plan/approve
        sha256 binding, apply-before-approve 409, apply-after-approve, revoke re-lock.
  NG  — negatives: bob 403 on alice's session; (redirect checked in real browser separately).
  EV  — audit rows, tofu_runs, tofu_artifacts, MinIO objects for the session.

Stdlib only on the host. State: gt4_state.json. Evidence: gt4_evidence/*.json|txt.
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
STATE_PATH = HERE / "gt4_state.json"
EV_DIR = HERE / "gt4_evidence"
EV_DIR.mkdir(exist_ok=True)

BASE = os.environ.get("GT4_BASE", "http://127.0.0.1:3003")
FRONTEND = os.environ.get("GT4_FRONTEND", "http://127.0.0.1:3002")
BACKEND_CTR = "iacgenie_backend"
SID_SEED_PREFIX = "gt4seed"

WF_PROMPT = (
    "Create a minimal OpenTofu configuration containing exactly one null_resource "
    "resource named gt4_probe with a single triggers map entry. "
    "Do not include any cloud provider resources."
)

NULL_MAIN_TF = """# GT-4 QA E2E fixture — single null_resource (matches the tiny null_resource prompt).
terraform {
  required_version = ">= 1.6.0"
  required_providers {
    null = {
      source  = "hashicorp/null"
      version = "~> 3.2"
    }
  }
}

resource "null_resource" "gt4_probe" {
  triggers = {
    run_marker = "gt-4-e2e"
  }

  provisioner "local-exec" {
    command = "echo gt4 null_resource provisioned"
  }
}
"""


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {}


def save_state(st):
    STATE_PATH.write_text(json.dumps(st, indent=2, default=str))


def ev_write(name, obj):
    p = EV_DIR / name
    if isinstance(obj, str):
        p.write_text(obj)
    else:
        p.write_text(json.dumps(obj, indent=2, default=str))
    print(f"[evidence] {p}")


def http(method, url, body=None, bearer="", timeout=90):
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
    except Exception as e:
        return 0, {"transport_error": repr(e)}
    try:
        return code, json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return code, raw


def api(method, path, **kw):
    return http(method, BASE + path, **kw)


def docker(args, timeout=120, inp=None):
    cmd = ["docker"] + args
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=inp)
    return r


def sql(st, query, timeout=60):
    r = docker(["exec", "-i", BACKEND_CTR, "python3", "/tmp/gt4_sql.py", query], timeout=timeout)
    if r.returncode != 0:
        return {"error": r.stderr.strip()[-300:]}
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return {"error": "unparseable", "raw": r.stdout[-300:]}


# --------------------------------------------------------------------- login
def cmd_login(tag, email, password):
    code, body = http("POST", BASE + "/api/auth/login",
                      body={"email": email, "password": password}, timeout=30)
    data = (body or {}).get("data") if isinstance(body, dict) else None
    tok = (data or {}).get("token")
    uid = (data or {}).get("user", {}).get("uid") if isinstance(data, dict) else None
    st = load_state()
    st[tag] = {"token": tok, "uid": uid, "email": email,
               "login_http": code, "login_at": utcnow()}
    save_state(st)
    print(f"login[{tag}] {email} -> HTTP {code} token_len={len(tok) if tok else 0} uid={uid}")
    return bool(tok)


# ------------------------------------------------------------------- resolve
def cmd_resolve():
    st = load_state()
    # inject SQL helper
    src = (HERE.parent.parent.parent.parent /
           ".hermes/git_clone_dir/iacgenie-platform/platform/backend/tests/e2e/incr/vfy_sql.py")
    if not src.exists():
        src = Path("/Users/manjunathkanavi/.hermes/git_clone_dir/iacgenie-platform/"
                   "platform/backend/tests/e2e/incr/vfy_sql.py")
    r = docker(["exec", "-i", BACKEND_CTR, "sh", "-c", "cat > /tmp/gt4_sql.py"],
               timeout=60, inp=src.read_text())
    print(f"inject vfy_sql.py -> /tmp/gt4_sql.py rc={r.returncode}")
    proj = sql(st, "SELECT id, name FROM projects WHERE name='Demo Infrastructure Project' LIMIT 1")
    mc = sql(st, "SELECT id, provider, model_name, base_url FROM model_configs ORDER BY created_at LIMIT 1")
    print("project:", json.dumps(proj))
    print("model_config:", json.dumps(mc))
    st["project_id"] = proj[0]["id"] if isinstance(proj, list) and proj else ""
    if isinstance(mc, list) and mc:
        st["model_config_id"] = mc[0]["id"]
        st["model_config"] = mc[0]
    save_state(st)


# ------------------------------------------------------------------ wf start
def cmd_wfstart():
    st = load_state()
    tok = st["alice"]["token"]
    body = {
        "prompt": WF_PROMPT,
        "provider": "aws",
        "project_id": st.get("project_id") or None,
        "model_config_id": st.get("model_config_id") or None,
        "metadata": {"provider": "aws",
                     "project_id": st.get("project_id") or None},
    }
    code, resp = api("POST", "/api/workflow/start", bearer=tok, body=body, timeout=60)
    sid = ((resp or {}).get("data") or {}).get("id") if isinstance(resp, dict) else None
    print(f"POST /api/workflow/start -> HTTP {code} session_id={sid}")
    ev_write("wf_start_response.json", {"http": code, "response": resp, "sent_body": body})
    if not sid:
        print("!! no session id — aborting WF section")
        return
    st["sid_wf"] = sid
    st["wf_started_at"] = utcnow()
    save_state(st)
    time.sleep(2)  # let the start handler finish the best-effort meta write

    # GT-2 evidence #1: meta file auto-written at workflow start (NO manual seeding)
    r = docker(["exec", BACKEND_CTR, "cat", f"/workspace/sandboxes/{sid}/.iacgenie-tofu.json"],
               timeout=30)
    meta_raw = r.stdout if r.returncode == 0 else None
    print(f"GT-2 meta file (auto-written at start): rc={r.returncode} content={meta_raw}")
    ev_write("wf_gt2_meta.json", {"rc": r.returncode, "meta": json.loads(meta_raw) if meta_raw else None,
                                  "stderr": r.stderr.strip()[-200:]})

    # GT-2 evidence #2: alice GET /api/tofu/<sid>/status -> 200 (pre-GT-2: 403)
    code2, body2 = api("GET", f"/api/tofu/{sid}/status", bearer=tok, timeout=60)
    print(f"GET /api/tofu/{sid}/status (alice) -> HTTP {code2} "
          f"workspace_exists={(body2 or {}).get('workspace_exists') if isinstance(body2, dict) else '?'}")
    ev_write("wf_gt2_status_alice.json", {"http": code2, "response": body2})

    # sanity: anonymous -> 401
    code3, body3 = api("GET", f"/api/tofu/{sid}/status", timeout=30)
    print(f"GET /api/tofu/{sid}/status (anon) -> HTTP {code3}")
    ev_write("wf_gt2_status_anon.json", {"http": code3, "response": body3})


# ------------------------------------------------------------------ wf poll
TERMINAL = {"COMPLETED", "FAILED"}


def cmd_wfpoll(budget_s=360):
    st = load_state()
    sid = st["sid_wf"]
    tok = st["alice"]["token"]
    timeline = st.get("wf_timeline", [])
    approved = st.get("wf_approved", False)
    t0 = time.time()
    last = None
    while time.time() - t0 < budget_s:
        code, body = api("GET", f"/api/workflow/{sid}/status", bearer=tok, timeout=30)
        state = None
        if isinstance(body, dict):
            state = body.get("state") or (body.get("data") or {}).get("state")
        ts = utcnow()
        if state != last:
            timeline.append([ts, state])
            print(f"[{ts}] state={state}")
            last = state
        # human gate: approve once, keep polling (GEN-BUG stall is post-approve CODING)
        if state == "HUMAN_REVIEW" and not approved:
            acode, abody = api("POST", f"/api/workflow/{sid}/human-review/approve",
                               bearer=tok, body={"action": "approve", "comment": "GT-4 E2E: LGTM"},
                               timeout=60)
            approved = True
            st["wf_approved"] = True
            st["wf_timeline"] = timeline
            save_state(st)
            print(f"[{ts}] human gate approve -> HTTP {acode}")
            ev_write("wf_human_gate_approve.json", {"http": acode, "response": abody})
            continue
        if state in TERMINAL:
            break
        # file presence probe
        r = docker(["exec", BACKEND_CTR, "ls", f"/workspace/sandboxes/{sid}"], timeout=30)
        files = [x for x in r.stdout.split() if x.endswith(".tf")] if r.returncode == 0 else []
        if files and not st.get("wf_files_seen"):
            st["wf_files_seen"] = files
            st["wf_timeline"] = timeline
            save_state(st)
            print(f"[{ts}] .tf files appeared: {files}")
        time.sleep(10)
    st["wf_timeline"] = timeline
    st["wf_poll_end"] = utcnow()
    st["wf_timed_out"] = (last not in TERMINAL)
    save_state(st)
    print(f"POLL END: last_state={last} elapsed={int(time.time()-t0)}s timed_out={st['wf_timed_out']}")
    ev_write("wf_poll_result.json", {"timeline": timeline, "last_state": last,
                                     "timed_out": st["wf_timed_out"],
                                     "elapsed_s": int(time.time() - t0)})


# ------------------------------------------------------------------ wf post
def cmd_wfpost():
    st = load_state()
    sid = st["sid_wf"]
    tok = st["alice"]["token"]
    job = sql(st, f"SELECT id,status,left(coalesce(error,''),400) AS error,"
                  f"length(coalesce(code::text,'')) AS code_len FROM generation_jobs WHERE id='{sid}'")
    print("generation_jobs row:", json.dumps(job)[:500])
    r = docker(["exec", BACKEND_CTR, "ls", "-la", f"/workspace/sandboxes/{sid}"], timeout=30)
    print("sandbox listing:\n" + (r.stdout or r.stderr)[-600:])
    # backend log excerpt for this session
    lg = docker(["logs", "--since", st.get("wf_started_at_iso", "60m"), BACKEND_CTR], timeout=60)
    lines = [ln for ln in (lg.stdout + lg.stderr).splitlines() if sid[:8] in ln]
    print(f"backend log lines mentioning {sid[:8]}: {len(lines)}")
    tail = lines[-25:]
    ev_write("wf_backend_log_excerpt.txt", "\n".join(tail))
    for ln in tail[-12:]:
        print("  |", ln[-220:])
    # splash metrics delta
    import urllib.request as ur
    def metric(name):
        try:
            txt = ur.urlopen("http://127.0.0.1:8000/metrics", timeout=8).read().decode()
            for line in txt.splitlines():
                if line.startswith(name + " "):
                    return float(line.split()[1])
        except Exception:
            return None
        return None
    pre = {}
    prefile = HERE / "splash_metrics_pre.txt"
    if prefile.exists():
        for line in prefile.read_text().splitlines():
            for m in ("splash_requests_submitted_total", "splash_decode_output_tokens_total"):
                if line.startswith(m + " "):
                    pre[m] = float(line.split()[1])
    post = {m: metric(m) for m in ("splash_requests_submitted_total", "splash_decode_output_tokens_total")}
    delta = {m: (post[m] - pre[m]) if (m in pre and post.get(m) is not None) else None for m in post}
    print("splash metrics pre:", pre, "post:", post, "DELTA:", delta)
    verdict = "STALL" if st.get("wf_timed_out") and not st.get("wf_files_seen") else "PROCEEDED"
    print(f"WF VERDICT: {verdict} (last_state={st['wf_timeline'][-1][1] if st.get('wf_timeline') else '?'})")
    ev_write("wf_verdict.json", {"verdict": verdict, "job": job, "metrics_delta": delta,
                                 "timeline": st.get("wf_timeline"),
                                 "files_seen": st.get("wf_files_seen")})


# ---------------------------------------------------------------------- seed
def cmd_seed():
    st = load_state()
    tok = st["alice"]["token"]
    uid = st["alice"]["uid"]
    sid = f"{SID_SEED_PREFIX}-{int(time.time())}"
    st["sid_seed"] = sid
    save_state(st)
    # OPERATOR-APPROVED PIVOT: manual meta seeding for the stage-chain proof.
    # Legitimate here because the GT-2 defect was specifically about GENERATED
    # sessions lacking meta (proved separately in the WF section above).
    meta = {"user_id": uid, "email": st["alice"]["email"], "project_id": st.get("project_id"),
            "seeded_from_job": "gt4-qa-pivot", "seeded_at": utcnow(), "broken": False}
    r = docker(["exec", "-i", BACKEND_CTR, "sh", "-c",
                f"mkdir -p /workspace/sandboxes/{sid} && cat > /workspace/sandboxes/{sid}/.iacgenie-tofu.json"],
               timeout=30, inp=json.dumps(meta))
    print(f"seed meta for {sid}: rc={r.returncode}")
    if r.returncode != 0:
        print("!! meta seed failed"); return
    # stage chain with flush-save on fmt
    results = {}
    for stage, body in (("fmt", {"files": [{"path": "main.tf", "content": NULL_MAIN_TF}], "attempt": 1}),
                        ("init", {"attempt": 1}),
                        ("validate", {"attempt": 1})):
        code, resp = api("POST", f"/api/tofu/{sid}/{stage}", bearer=tok, body=body, timeout=300)
        ok = code == 200 and isinstance(resp, dict) and resp.get("ok") is True
        results[stage] = {"http": code, "ok": resp.get("ok") if isinstance(resp, dict) else None,
                          "exit_code": resp.get("exit_code") if isinstance(resp, dict) else None,
                          "duration_ms": resp.get("duration_ms") if isinstance(resp, dict) else None,
                          "files_saved": resp.get("files_saved") if isinstance(resp, dict) else None}
        print(f"POST /{stage} -> HTTP {code} ok={results[stage]['ok']} exit={results[stage]['exit_code']} "
              f"dur={results[stage]['duration_ms']}ms files_saved={results[stage]['files_saved']}")
        ev_write(f"sd_{stage}_response.json", {"http": code, "response": resp})
        time.sleep(6.5)  # stage limiter courtesy margin (10/60s)
    st["sd_stages"] = results
    save_state(st)
    # status endpoint: 200 WITH files (GT-2 authz on the pivoted session too)
    code, body = api("GET", f"/api/tofu/{sid}/status", bearer=tok, timeout=60)
    files = (body or {}).get("files") if isinstance(body, dict) else None
    print(f"GET /status -> HTTP {code} workspace_exists={(body or {}).get('workspace_exists')} "
          f"file_count={(body or {}).get('file_count')} files={[f.get('path') if isinstance(f, dict) else f for f in (files or [])][:5]}")
    ev_write("sd_status.json", {"http": code, "response": body})


# ---------------------------------------------------------------------- plan
def cmd_plan():
    st = load_state()
    sid, tok = st["sid_seed"], st["alice"]["token"]
    code, resp = api("POST", f"/api/tofu/{sid}/plan", bearer=tok, body={"attempt": 1}, timeout=300)
    print(f"POST /plan -> HTTP {code} ok={(resp or {}).get('ok') if isinstance(resp, dict) else '?'}")
    ev_write("sd_plan_run.json", {"http": code, "response": resp})
    time.sleep(6.5)
    code2, plan = api("GET", f"/api/tofu/{sid}/plan", bearer=tok, timeout=60)
    rs = (plan or {}).get("resource_summary") if isinstance(plan, dict) else None
    sha = (plan or {}).get("plan_sha256") if isinstance(plan, dict) else None
    appr = (plan or {}).get("approved") if isinstance(plan, dict) else None
    print(f"GET /plan -> HTTP {code2} resource_summary={json.dumps(rs)} sha256={sha} approved={appr}")
    ev_write("sd_plan_get.json", {"http": code2, "response": plan})
    st["sd_plan_sha"] = sha
    st["sd_resource_summary"] = rs
    save_state(st)


# ------------------------------------------------------- gate / approve / apply
def cmd_gate409():
    st = load_state()
    sid, tok = st["sid_seed"], st["alice"]["token"]
    code, resp = api("POST", f"/api/tofu/{sid}/apply", bearer=tok, body={"attempt": 1}, timeout=120)
    detail = (resp or {}).get("detail") if isinstance(resp, dict) else resp
    print(f"POST /apply WITHOUT approve -> HTTP {code} detail={json.dumps(detail)[:300]}")
    ev_write("sd_apply_before_approve.json", {"http": code, "response": resp})
    st["sd_gate409_http"] = code
    save_state(st)


def cmd_approve():
    st = load_state()
    sid, tok = st["sid_seed"], st["alice"]["token"]
    code, resp = api("POST", f"/api/tofu/{sid}/plan/approve", bearer=tok, body={}, timeout=60)
    print(f"POST /plan/approve -> HTTP {code} response={json.dumps(resp)[:400]}")
    ev_write("sd_approve.json", {"http": code, "response": resp})
    time.sleep(1)
    code2, plan = api("GET", f"/api/tofu/{sid}/plan", bearer=tok, timeout=60)
    appr = (plan or {}).get("approved")
    sha = (plan or {}).get("plan_sha256")
    bound = (plan or {}).get("approved_sha256") or (plan or {}).get("approval", {}) if isinstance(plan, dict) else None
    print(f"GET /plan after approve -> approved={appr} sha={sha} approval_fields={json.dumps(bound)[:300]}")
    ev_write("sd_plan_after_approve.json", {"http": code2, "response": plan})
    st["sd_approved"] = bool(appr)
    st["sd_approved_sha_match"] = (sha == st.get("sd_plan_sha"))
    save_state(st)


def cmd_apply():
    st = load_state()
    sid, tok = st["sid_seed"], st["alice"]["token"]
    code, resp = api("POST", f"/api/tofu/{sid}/apply", bearer=tok, body={"attempt": 1}, timeout=300)
    d = resp if isinstance(resp, dict) else {}
    print(f"POST /apply AFTER approve -> HTTP {code} ok={d.get('ok')} exit={d.get('exit_code')} "
          f"simulated={d.get('simulated')} dur={d.get('duration_ms')}ms")
    for k in ("added", "changed", "destroyed", "apply_summary", "stdout_tail", "output"):
        if k in d:
            v = d[k]
            print(f"  {k}: {str(v)[:220]}")
    ev_write("sd_apply.json", {"http": code, "response": resp})
    st["sd_apply_http"] = code
    st["sd_apply_ok"] = d.get("ok")
    save_state(st)


def cmd_relock():
    """Bonus regression (GT-1 §7): revoke re-locks Apply instantly."""
    st = load_state()
    sid, tok = st["sid_seed"], st["alice"]["token"]
    code, resp = api("POST", f"/api/tofu/{sid}/plan/revoke", bearer=tok, body={}, timeout=60)
    print(f"POST /plan/revoke -> HTTP {code} {json.dumps(resp)[:200]}")
    ev_write("sd_revoke.json", {"http": code, "response": resp})
    time.sleep(1)
    code2, plan = api("GET", f"/api/tofu/{sid}/plan", bearer=tok, timeout=60)
    print(f"GET /plan after revoke -> approved={(plan or {}).get('approved')}")
    ev_write("sd_plan_after_revoke.json", {"http": code2, "response": plan})
    time.sleep(6.5)
    code3, resp3 = api("POST", f"/api/tofu/{sid}/apply", bearer=tok, body={"attempt": 2}, timeout=120)
    detail = (resp3 or {}).get("detail") if isinstance(resp3, dict) else resp3
    print(f"POST /apply after revoke -> HTTP {code3} detail={json.dumps(detail)[:250]}")
    ev_write("sd_apply_after_revoke.json", {"http": code3, "response": resp3})
    st["sd_relock_http"] = code3
    save_state(st)


# ------------------------------------------------------------------- negatives
def cmd_bob403():
    st = load_state()
    sid = st["sid_seed"]
    btok = st.get("bob", {}).get("token")
    if not btok:
        print("!! bob not logged in"); return
    code, resp = api("POST", f"/api/tofu/{sid}/validate", bearer=btok, body={"attempt": 1}, timeout=60)
    detail = (resp or {}).get("detail") if isinstance(resp, dict) else resp
    print(f"BOB POST /validate on alice session -> HTTP {code} detail={json.dumps(detail)[:200]}")
    ev_write("ng_bob_validate.json", {"http": code, "response": resp})
    code2, resp2 = api("GET", f"/api/tofu/{sid}/status", bearer=btok, timeout=60)
    print(f"BOB GET /status on alice session -> HTTP {code2}")
    ev_write("ng_bob_status.json", {"http": code2, "response": resp2})
    code3, resp3 = api("POST", f"/api/tofu/{sid}/plan/approve", bearer=btok, body={}, timeout=60)
    print(f"BOB POST /plan/approve on alice session -> HTTP {code3}")
    ev_write("ng_bob_approve.json", {"http": code3, "response": resp3})


# -------------------------------------------------------------------- evidence
def cmd_evidence():
    st = load_state()
    sid = st["sid_seed"]
    audits = sql(st, f"SELECT action,resource_id,left(coalesce(details::text,''),160) AS det,created_at "
                     f"FROM audit_logs WHERE resource_id='{sid}' ORDER BY created_at")
    print("audit_logs rows:")
    for a in (audits if isinstance(audits, list) else []):
        print("  ", json.dumps(a)[:240])
    runs = sql(st, f"SELECT stage,attempt,status,exit_code,duration_ms,created_at FROM tofu_runs "
                   f"WHERE session_id='{sid}' ORDER BY created_at")
    print(f"tofu_runs rows: {len(runs) if isinstance(runs, list) else runs}")
    for rn in (runs if isinstance(runs, list) else []):
        print("  ", json.dumps(rn)[:200])
    arts = sql(st, f"SELECT kind,left(coalesce(object_name,''),120) AS obj,left(coalesce(checksum,''),16) AS ck,"
                   f"size_bytes,created_at FROM tofu_artifacts WHERE session_id='{sid}' ORDER BY created_at")
    print("tofu_artifacts rows:")
    for art in (arts if isinstance(arts, list) else []):
        print("  ", json.dumps(art)[:240])
    ev_write("ev_audit.json", audits)
    ev_write("ev_runs.json", runs)
    ev_write("ev_artifacts.json", arts)
    # MinIO listing via in-container minio client
    ls_script = '''
import os, json
from minio import Minio
c = Minio(os.environ["MINIO_ENDPOINT"].replace("minio:9000", "127.0.0.1:9000") if os.environ.get("MINIO_ENDPOINT")=="minio:9000" else os.environ["MINIO_ENDPOINT"],
          os.environ["MINIO_ACCESS_KEY"], os.environ["MINIO_SECRET_KEY"], secure=False)
buckets = [b.name for b in c.list_buckets()]
out = {"buckets": buckets, "objects": []}
for b in buckets:
    try:
        for o in c.list_objects(b, recursive=True):
            out["objects"].append({"bucket": b, "key": o.object_name, "size": o.size})
    except Exception as e:
        out["objects"].append({"bucket": b, "error": str(e)[:120]})
print(json.dumps(out))
'''
    r = docker(["exec", "-i", BACKEND_CTR, "python3"], timeout=90, inp=ls_script)
    try:
        ml = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        ml = {"error": r.stdout[-300:] + r.stderr[-300:]}
    objs = ml.get("objects", []) if isinstance(ml, dict) else []
    sid_objs = [o for o in objs if sid in str(o.get("key", ""))]
    print(f"MinIO buckets: {ml.get('buckets') if isinstance(ml, dict) else '?'}; "
          f"objects total={len(objs)} for session {sid}: {len(sid_objs)}")
    for o in sid_objs[:12]:
        print("  ", json.dumps(o)[:200])
    ev_write("ev_minio.json", ml)


COMMANDS = {
    "login": lambda a: cmd_login(a[0], a[1], a[2]),
    "resolve": lambda a: cmd_resolve(),
    "wfstart": lambda a: cmd_wfstart(),
    "wfpoll": lambda a: cmd_wfpoll(float(a[0]) if a else 360),
    "wfpost": lambda a: cmd_wfpost(),
    "seed": lambda a: cmd_seed(),
    "plan": lambda a: cmd_plan(),
    "gate409": lambda a: cmd_gate409(),
    "approve": lambda a: cmd_approve(),
    "apply": lambda a: cmd_apply(),
    "relock": lambda a: cmd_relock(),
    "bob403": lambda a: cmd_bob403(),
    "evidence": lambda a: cmd_evidence(),
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        print("commands:", ", ".join(COMMANDS))
        sys.exit(2)
    COMMANDS[sys.argv[1]](sys.argv[2:])
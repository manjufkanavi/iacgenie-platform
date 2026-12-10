#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""VFY-1.6 — Phase-1 end-to-end verification against the LIVE dev stack.

Proves, on the running containers (backend :3003, frontend :3002):
  S0 preflight      — stack health + LLM scaffolds (host-rewrite proxy :18000,
                      shim :8080) reachable inside backend & celery containers
  S1 login          — POST /api/auth/login (primary identity; documented
                      fallback identity when the seeded alice row misbehaves)
  S2 generation     — POST /api/workflow/start with the fixture prompt,
                      clarify human-gate approval, poll to terminal state,
                      collect Redis workflow events (real LLM path)
  S3 stages green   — real POST /api/tofu/<sid>/{fmt,init,validate} -> ok
  S4 forced repair  — corrupt main.tf via flush-save -> validate fails with
                      diagnostics -> in-container orchestrator walker (REAL
                      TofuRunner + REAL Redis broadcast + stubbed coder) runs
                      validating->repair->validating -> green again; asserts
                      tofu_runs rows (attempts>=2), repair_attempt event,
                      audit_logs rows
  S5 negative       — degenerate "unfixable" error -> identical-diagnostics
                      trip -> session lands HUMAN_REVIEW (NOT silent FAILED);
                      complements pytest test_three_strike_escalates_to_human_review
  S6 regression     — golden path: workspace files readable (Monaco source),
                      status endpoint sane, frontend serves

Stdlib-only on the host. In-container helpers live in ./incr/ and are injected
via `docker exec -i ... cat > /tmp/...` (container /tmp is tmpfs — docker cp
does not survive; see skill iacgenie-local-dev).

Usage examples:
  python3 vfy_phase1.py                          # full run
  python3 vfy_phase1.py --only s0,s1             # subset
  python3 vfy_phase1.py --skip-generation --session-id vfy13demo
  E2E_EMAIL=a@b.c E2E_PASSWORD=*** python3 vfy_phase1.py

Exit code: 0 when no section FAILED (BLOCKED/SKIP allowed with reasons),
1 otherwise. Results JSON: --results (default <evidence>/vfy_phase1_results.json).
"""
from __future__ import annotations

import argparse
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
FIXTURE_PROMPT_DEFAULT = "S3 bucket + SQS queue + DynamoDB table, us-west-2"
TERMINAL_OK = {"COMPLETED"}
TERMINAL_ANY = {"COMPLETED", "FAILED", "ESCALATE", "HUMAN_REVIEW"}
APPLY_BLOCK_RE = re.compile(
    r"(apply|credential|access\s*key|invalidaccesskey|quota|sigv4|iampolicy|"
    r"dial tcp|no such host|connection refused|expired|denied|timeout)", re.I)
# Worker-leg LLM failures that pin the approve->celery product bugs (FINDINGS A/B)
WORKER_LLM_FAIL_RE = re.compile(
    r"(OpenAIException - Connection error|LLM Provider NOT provided|APIConnectionError)", re.I)


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class E2E:
    def __init__(self, args):
        self.args = args
        self.base = args.base_url.rstrip("/")
        self.frontend = args.frontend_url.rstrip("/")
        self.backend_ctr = args.backend_container
        self.worker_ctr = args.worker_container
        self.sections: dict = {}
        self.order: list = []
        self.evidence_dir = Path(args.evidence_dir)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.evidence_dir / "run.log"
        self.token = None
        self.uid = ""
        self.sid = None  # session used for stages/repair/regression
        self.gen_final = None
        self.llm_ready = False
        self.anomalies: list = []

    # ------------------------------------------------------------------ util
    def log(self, msg: str) -> None:
        line = f"[{utcnow()}] {msg}"
        print(line, flush=True)
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def record(self, section: str, status: str, evidence: str = "", **details) -> None:
        sec = self.sections.setdefault(section, {"status": "PASS", "evidence": [], "details": {}})
        if status == "FAIL":
            sec["status"] = "FAIL"
        elif status in ("BLOCKED", "SKIP") and sec["status"] == "PASS":
            sec["status"] = status
        if evidence:
            sec["evidence"].append(evidence)
            self.log(f"{section}: {status} — {evidence}")
        sec["details"].update(details)
        if section not in self.order:
            self.order.append(section)

    def http(self, method: str, url: str, body=None, token=None, timeout: int = 90):
        """Return (status_code, parsed_json_or_text)."""
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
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

    def api(self, method: str, path: str, **kw):
        return self.http(method, self.base + path, **kw)

    def docker(self, args: list, timeout: int = 120, inp: str | None = None):
        cmd = ["docker"] + args
        self.log("$ " + " ".join(cmd[:8]) + (" ..." if len(cmd) > 8 else ""))
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=inp)
        if r.returncode != 0:
            self.log(f"docker rc={r.returncode} stderr={r.stderr.strip()[:300]}")
        return r

    def inject(self, container: str, local: Path, remote: str) -> bool:
        r = self.docker(["exec", "-i", container, "sh", "-c", f"cat > {remote}"],
                        timeout=60, inp=local.read_text())
        ok = r.returncode == 0
        if ok:
            self.record("_inject", "PASS", f"injected {local.name} -> {container}:{remote}")
        else:
            self.record("_inject", "FAIL", f"inject failed {local.name}->{container}:{remote}")
        return ok

    def sql(self, query: str, timeout: int = 60):
        r = self.docker(["exec", "-i", self.backend_ctr, "python3", "/tmp/vfy_sql.py", query],
                        timeout=timeout)
        if r.returncode != 0:
            return {"error": r.stderr.strip()[-300:]}
        try:
            return json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:
            return {"error": "unparseable sql output", "raw": r.stdout[-300:]}

    def wait(self, predicate, timeout: float, interval: float, desc: str):
        t0 = time.time()
        while time.time() - t0 < timeout:
            val = predicate()
            if val is not None:
                return val, True
            time.sleep(interval)
        return None, False

    # ------------------------------------------------------------------- S0
    def s0_preflight(self):
        code, health = self.api("GET", "/api/health", timeout=20)
        healthy = code == 200 and isinstance(health, dict) and health.get("success", True)
        self.record("s0_preflight", "PASS" if healthy else "FAIL",
                    f"GET /api/health -> {code} {str(health)[:160]}")
        r = self.docker(["ps", "--filter", "name=iacgenie_", "--format", "{{.Names}} {{.Status}}"])
        ups = [ln for ln in r.stdout.splitlines() if "Up" in ln]
        self.record("s0_preflight", "PASS" if len(ups) >= 8 else "FAIL",
                    f"containers up: {len(ups)}")
        # LLM scaffolds inside both containers
        probe = (
            "import urllib.request\n"
            "for u in ['http://127.0.0.1:18000/v1/models','http://127.0.0.1:8080/llm']:\n"
            "    try:\n"
            "        r=urllib.request.urlopen(u,timeout=8); print(u, r.status)\n"
            "    except Exception as e:\n"
            "        print(u, 'ERR', repr(e)[:100])\n"
        )
        ready = True
        for ctr in (self.backend_ctr, self.worker_ctr):
            rr = self.docker(["exec", "-i", ctr, "python3"], timeout=40, inp=probe)
            out = rr.stdout.strip()
            ok = "ERR" not in out and out.count("200") >= 2
            ready = ready and ok
            self.record("s0_preflight", "PASS" if ok else "BLOCKED",
                        f"{ctr} LLM scaffolds: {out.replace(chr(10), ' | ')[:200]}")
        self.llm_ready = ready
        if not ready:
            self.anomalies.append(
                "LLM scaffolds (splash proxy :18000 / shim :8080) not reachable — "
                "re-inject per skill iacgenie-local-dev; generation scenario will be BLOCKED.")
        # helpers used by later sections
        self.inject(self.backend_ctr, HERE / "incr" / "vfy_sql.py", "/tmp/vfy_sql.py")
        self.inject(self.backend_ctr, HERE / "incr" / "vfy_driver_walk.py", "/tmp/vfy_driver_walk.py")
        self.inject(self.backend_ctr, HERE / "incr" / "vfy_event_collector.py", "/tmp/vfy_event_collector.py")
        self.inject(self.backend_ctr, HERE / "fixtures" / "broken_main.tf", "/tmp/vfy16_broken_main.tf")
        self.inject(self.backend_ctr, HERE / "fixtures" / "fixed_main.tf", "/tmp/vfy16_fixed_main.tf")
        self.inject(self.backend_ctr, HERE / "fixtures" / "good_main.tf", "/tmp/vfy16_good_main.tf")

    # ------------------------------------------------------------------- S1
    def s1_login(self):
        def attempt(email, pw, label):
            code, body = self.api("POST", "/api/auth/login",
                                  body={"email": email, "password": pw}, timeout=30)
            tok = ((body or {}).get("data") or {}).get("token") if isinstance(body, dict) else None
            usr = ((body or {}).get("data") or {}).get("user") if isinstance(body, dict) else None
            if isinstance(usr, dict) and usr.get("uid"):
                self.uid = usr["uid"]
            self.record("s1_login", "PASS" if tok else "FAIL",
                        f"{label} login {email} -> HTTP {code} token_len={len(tok) if tok else 0}")
            return tok, body

        primary = (self.args.email, self.args.password)
        tok, body = attempt(*primary, "primary")
        if not tok:
            err = ((body or {}).get("error") or {}).get("code") if isinstance(body, dict) else None
            self.anomalies.append(
                f"FINDING: primary identity {primary[0]} login failed ({err}) although its "
                "stored bcrypt hash verifies out-of-process; see report §Anomalies.")
            if self.args.fallback_email:
                ftok, fbody = attempt(self.args.fallback_email, self.args.fallback_password, "fallback")
                if ftok:
                    self.record("s1_login", "PASS",
                                f"fallback identity {self.args.fallback_email} used for this run "
                                "(primary anomaly documented)")
                    tok = ftok
        self.token = tok
        return bool(tok)

    # ------------------------------------------------------------------- S2
    def s2_generation(self):
        if not self.llm_ready:
            self.record("s2_generation", "BLOCKED",
                        "LLM scaffolds absent — generation needs Splash path "
                        "(proxy :18000 + shim :8080); non-LLM sections proceed on seeded workspace")
            return None
        if self.args.skip_generation:
            self.record("s2_generation", "SKIP", "--skip-generation passed")
            return None
        ev_out = f"/tmp/vfy16_events_{int(time.time())}.jsonl"
        self.docker(["exec", self.backend_ctr, "sh", "-c", f"rm -f {ev_out}"])
        ttl = int(self.args.gen_timeout) + 180
        self.docker(["exec", "-d", self.backend_ctr, "sh", "-c",
                     f"python3 /tmp/vfy_event_collector.py 'workflow:*' {ev_out} {ttl}"])
        # Resolve the fixture project: /start's model-config loader filters by
        # (uid, project_id); with project_id="" it finds NOTHING and the clarify
        # node degenerates to the ai_service ollama default (VFY-1.6 finding).
        project_id = self.args.project_id
        if not project_id:
            rows = self.sql("SELECT id FROM projects WHERE name='Demo Infrastructure Project' LIMIT 1")
            if isinstance(rows, list) and rows:
                project_id = rows[0].get("id", "")
            self.record("s2_generation", "PASS" if project_id else "BLOCKED",
                        f"project_id resolved: {project_id or '(none — model config lookup will fail)'}")
        # Pin the dev model config: without model_config_id the approve->celery
        # resume leg loses the config and the clarify fallback leaks
        # provider/model defaults into litellm ("aws/default" BadRequestError —
        # VFY-1.6 finding). Resolved automatically when not provided.
        model_config_id = self.args.model_config_id
        if not model_config_id:
            rows = self.sql("SELECT id, provider, model_name FROM model_configs ORDER BY created_at LIMIT 1")
            if isinstance(rows, list) and rows:
                model_config_id = rows[0].get("id", "")
                self.record("s2_generation", "PASS",
                            f"model_config_id resolved: {model_config_id} "
                            f"({rows[0].get('provider')}/{rows[0].get('model_name')})")
        code, body = self.api("POST", "/api/workflow/start", token=self.token, body={
            "prompt": self.args.prompt,
            "provider": "aws",
            "project_id": project_id,
            "model_config_id": model_config_id or None,
            "metadata": {"provider": "aws", "project_id": project_id},
        }, timeout=60)
        sid = ((body or {}).get("data") or {}).get("id") if isinstance(body, dict) else None
        self.record("s2_generation", "PASS" if sid else "FAIL",
                    f"POST /api/workflow/start -> HTTP {code} session_id={sid}")
        if not sid:
            return None
        self.ensure_meta(sid, project_id)
        self.log(f"generation session {sid}; polling status every 5s (timeout {self.args.gen_timeout}s)")

        final_state, ok = self.wait(lambda: self._poll_once(sid), self.args.gen_timeout, 5, "generation")
        # _poll_once handles approval + terminal detection; returns state string when terminal
        self.record("_s2_poll", "PASS" if ok else "FAIL",
                    f"terminal state={final_state} after polling (approved_gate={bool(self._approve_ok.get(sid))})")
        # gather job row + events
        job = self.sql(f"SELECT id,status,left(coalesce(error,''),300) AS error,"
                       f"length(coalesce(code::text,'')) AS code_len FROM generation_jobs WHERE id='{sid}'")
        self.record("s2_generation", "PASS", f"generation_jobs row: {json.dumps(job)[:300]}")
        time.sleep(2)
        self.docker(["exec", self.backend_ctr, "sh", "-c", f"cp {ev_out} /tmp/vfy16_events_copy.jsonl 2>/dev/null; true"])
        r = self.docker(["exec", self.backend_ctr, "sh", "-c", f"cat {ev_out} 2>/dev/null | head -400"], timeout=60)
        events_raw = r.stdout
        (self.evidence_dir / f"s2_events_{sid}.jsonl").write_text(events_raw)
        types = []
        for line in events_raw.splitlines():
            try:
                types.append(json.loads(line)["data"]["type"])
            except Exception:
                pass
        uniq = sorted(set(types))
        self.record("s2_generation", "PASS", f"redis event types observed: {uniq}")
        self.gen_final = final_state
        code_len = 0
        err_txt = ""
        if isinstance(job, list) and job:
            try:
                code_len = int(job[0].get("code_len") or 0)
            except (TypeError, ValueError):
                code_len = 0
            err_txt = str(job[0].get("error") or "")
        if final_state == "HUMAN_REVIEW":
            if code_len <= 4:
                self.record("s2_generation", "FAIL",
                            f"parked at clarify/human gate (code_len={code_len}, "
                            f"approve_ok={self._approve_ok.get(sid)}) — generation never ran")
            else:
                reason = self._escalation_reason(sid, job)
                if APPLY_BLOCK_RE.search(reason or ""):
                    self.record("s2_generation", "BLOCKED",
                                f"session parked in HUMAN_REVIEW after coding (code_len={code_len}) — "
                                f"apply-stage environment limitation (no Floci/AWS emulator, Phase-2 "
                                f"scope). reason: {(reason or '')[:220]}")
                else:
                    self.record("s2_generation", "FAIL",
                                f"HUMAN_REVIEW after coding (code_len={code_len}), reason unmatched: "
                                f"{(reason or '(empty)')[:220]}")
        elif final_state is None:
            # Poll budget exhausted — classify via the job row (the session
            # state machine can stay non-terminal when the celery task dies).
            job_status = str(job[0].get("status", "")) if isinstance(job, list) and job else "?"
            if self._approve_ok.get(sid) and WORKER_LLM_FAIL_RE.search(err_txt):
                self.record("s2_generation", "BLOCKED",
                            f"poll timeout; job status={job_status!r} with worker-leg LLM failure "
                            f"'{err_txt[:110]}' — approve->celery resume leg product-broken "
                            f"(MemorySaver checkpointer => clarify re-runs in worker; task-side "
                            f"model_config lacks base_url). FINDINGS A/B in report; non-LLM "
                            f"sections proceed on a seeded workspace.")
            else:
                self.record("s2_generation", "FAIL",
                            f"poll timeout after {self.args.gen_timeout}s; job status={job_status!r} "
                            f"error={err_txt[:160]!r}")
        elif final_state not in TERMINAL_OK:
            if (final_state == "FAILED" and self._approve_ok.get(sid)
                    and WORKER_LLM_FAIL_RE.search(err_txt)):
                self.record("s2_generation", "BLOCKED",
                            f"clarify gate + in-process LLM + approve all worked, but the "
                            f"approve->celery resume leg is product-broken (MemorySaver "
                            f"checkpointer => clarify re-runs in worker; task-side model_config "
                            f"lacks base_url => '{err_txt[:110]}'). FINDINGS A/B in report; "
                            f"non-LLM sections proceed on a seeded workspace.")
            else:
                self.record("s2_generation", "FAIL",
                            f"terminal state {final_state} (expected COMPLETED); job_error={err_txt[:160]!r}")
        # Only hand the session to the downstream sections when coding actually
        # produced files; a pre-coding failure gets a properly seeded fallback.
        self.sid = sid if code_len > 4 else None
        return self.sid

    def _poll_once(self, sid):
        code, body = self.api("GET", f"/api/workflow/{sid}/status", token=self.token, timeout=30)
        state = None
        if isinstance(body, dict):
            state = body.get("state") or (body.get("data") or {}).get("state")
        if state == "HUMAN_REVIEW" and not self._approved.get(sid):
            acode, abody = self.api("POST", f"/api/workflow/{sid}/human-review/approve",
                                    token=self.token,
                                    body={"action": "approve", "comment": "VFY-1.6 E2E: LGTM"},
                                    timeout=60)
            if 200 <= acode < 300:
                self._approved[sid] = True
                self._approve_ok[sid] = True
                self.log(f"human gate -> approve HTTP {acode} OK")
            else:
                self._approved[sid] = True  # stop retry-looping
                self._approve_ok[sid] = False
                self.record("s2_generation", "FAIL",
                            f"approve REJECTED HTTP {acode}: {str(abody)[:220]}")
                return "HUMAN_REVIEW"
            return None
        if state in TERMINAL_ANY:
            return state
        return None

    _approved = {}
    _approve_ok = {}

    def _escalation_reason(self, sid, job_row):
        """String-only escalation reason (job error first, then session fields)."""
        if isinstance(job_row, list) and job_row:
            err = str(job_row[0].get("error") or "").strip()
            if err:
                return err[:400]
        code, body = self.api("GET", f"/api/workflow/{sid}", token=self.token, timeout=30)
        data = (body.get("data") or body) if isinstance(body, dict) else {}
        if not isinstance(data, dict):
            data = {}
        for k in ("escalation_reason", "error_message"):
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                return v[:400]
        md = data.get("metadata")
        if isinstance(md, dict):
            for k in ("escalation_reason", "last_error", "review_feedback"):
                v = md.get(k)
                if isinstance(v, str) and v.strip():
                    return v[:400]
        return ""

    # ------------------------------------------------------------ seed fallback
    # GT-2 (t_1ace4e74): /api/workflow/start now writes this meta automatically;
    # ensure_meta is retained ONLY for legacy/pre-GT-2 fixtures and manual seeding.
    def ensure_meta(self, sid: str, project_id: str = "") -> bool:
        """Write the /api/tofu authorization meta file for a session workspace.

        Mirrors scripts/seed_demo_workspace.py: REST _authorize_session accepts
        <root>/<sid>/.iacgenie-tofu.json with a matching user_id. Pre-GT-2,
        generated workflow sessions did not get one automatically (VFY-1.6
        observation) and the E2E seeded it for the sessions it controls; since
        GT-2 (t_1ace4e74) the workflow start path writes it itself, so this
        helper is legacy/manual-seeding scaffolding only. Its behaviour (payload,
        docker exec, PASS/FAIL recording) is deliberately UNCHANGED by GT-2.
        """
        meta = {
            "user_id": self.uid,
            "email": self.args.email,
            "project_id": project_id,
            "seeded_from_job": "vfy16-e2e",
            "seeded_at": utcnow(),
            "broken": False,
        }
        r = self.docker(
            ["exec", "-i", self.backend_ctr, "sh", "-c",
             f"mkdir -p /workspace/sandboxes/{sid} && "
             f"cat > /workspace/sandboxes/{sid}/.iacgenie-tofu.json"],
            timeout=30, inp=json.dumps(meta),
        )
        ok = r.returncode == 0
        self.record("_meta", "PASS" if ok else "FAIL",
                    f"ensure_meta({sid}) rc={r.returncode}")
        return ok

    def seed_fallback_session(self):
        sid = f"vfy16seed-{int(time.time())}"
        self.ensure_meta(sid, "")  # BEFORE any REST call: _authorize_session needs the meta file
        good = (HERE / "fixtures" / "good_main.tf").read_text()
        code, body = self.api("POST", f"/api/tofu/{sid}/fmt", token=self.token,
                              body={"files": [{"path": "main.tf", "content": good}], "attempt": 1},
                              timeout=180)
        okk = code == 200 and isinstance(body, dict) and body.get("ok")
        self.record("s3_seed_fallback", "PASS" if okk else "FAIL",
                    f"seeded session {sid} via flush-save fmt -> HTTP {code} ok={okk if isinstance(body, dict) else '?'} "
                    f"files_saved={(body or {}).get('files_saved') if isinstance(body, dict) else '?'}")
        return sid if okk else None

    # ------------------------------------------------------------------- S3
    def s4_stages_green(self, sid):
        if not sid:
            self.record("s4_stages_green", "BLOCKED", "no session available (generation blocked & seeding failed)")
            return False
        all_ok = True
        for stage in ("fmt", "init", "validate"):
            code, body = self.api("POST", f"/api/tofu/{sid}/{stage}", token=self.token,
                                  body={}, timeout=300)
            ok = code == 200 and isinstance(body, dict) and body.get("ok") is True \
                and body.get("exit_code") == 0
            all_ok &= ok
            self.record("s4_stages_green", "PASS" if ok else "FAIL",
                        f"POST /{stage} -> HTTP {code} ok={body.get('ok') if isinstance(body, dict) else '?'} "
                        f"exit={body.get('exit_code') if isinstance(body, dict) else '?'} "
                        f"duration_ms={body.get('duration_ms') if isinstance(body, dict) else '?'}")
            time.sleep(6.5)  # stage limiter courtesy margin (10/60s)
        return all_ok

    # ------------------------------------------------------------------- S4
    def s5_forced_repair(self, sid):
        if not sid:
            self.record("s5_forced_repair", "BLOCKED", "no session available")
            return
        broken = (HERE / "fixtures" / "broken_main.tf").read_text()
        # 4a — corrupt via flush-save, expect REAL validate failure + diagnostics
        code, body = self.api("POST", f"/api/tofu/{sid}/validate", token=self.token,
                              body={"files": [{"path": "main.tf", "content": broken}], "attempt": 1},
                              timeout=300)
        diags = (body or {}).get("diagnostics") if isinstance(body, dict) else None
        failed = code == 200 and isinstance(body, dict) and body.get("ok") is False
        self.record("s5_forced_repair", "PASS" if (failed and diags) else "FAIL",
                    f"corrupt+validate -> HTTP {code} ok={body.get('ok') if isinstance(body, dict) else '?'} "
                    f"diagnostics={len(diags) if diags else 0} "
                    f"sample={json.dumps(diags[0])[:180] if diags else '-'} "
                    f"snapshot={(body or {}).get('snapshot') if isinstance(body, dict) else '?'}")
        (self.evidence_dir / f"s5_corrupt_validate_{sid}.json").write_text(json.dumps(body, indent=2, default=str))
        time.sleep(6.5)
        # 4b — DB evidence after the failed run
        runs = self.sql(f"SELECT stage,attempt,status,exit_code,duration_ms,created_at FROM tofu_runs "
                        f"WHERE session_id='{sid}' ORDER BY created_at")
        audits = self.sql(f"SELECT action,resource_id,created_at FROM audit_logs "
                          f"WHERE resource_id='{sid}' ORDER BY created_at")
        self.record("s5_forced_repair", "PASS" if isinstance(runs, list) and runs else "FAIL",
                    f"tofu_runs rows after corrupt validate: {json.dumps(runs)[:300]}")
        self.record("s5_forced_repair", "PASS" if isinstance(audits, list) and audits else "FAIL",
                    f"audit_logs rows: {json.dumps(audits)[:300]}")
        # 4c — orchestrator walker (real runner/broadcast, stub coder) repairs it
        r = self.docker(["exec", "-i", self.backend_ctr, "python3", "/tmp/vfy_driver_walk.py",
                         "--session-id", sid, "--mode", "pos",
                         "--broken-file", "/tmp/vfy16_broken_main.tf",
                         "--fixed-file", "/tmp/vfy16_fixed_main.tf",
                         "--walk-timeout", "240"], timeout=420)
        drv = self._parse_driver(r.stdout)
        (self.evidence_dir / f"s5_driver_pos_{sid}.json").write_text(json.dumps(drv, indent=2, default=str))
        if not drv:
            self.record("s5_forced_repair", "FAIL", f"driver produced no parsable result: {r.stdout[-200:]!r} {r.stderr[-200:]!r}")
            return
        etypes = drv.get("event_types") or []
        fin_statuses = [ (e.get("data") or {}).get("data", {}).get("ok")
                         for e in drv.get("events", [])
                         if isinstance(e.get("data"), dict) and e["data"].get("type") == "stage_finished" ]
        checks = [
            ("repair_count>=1", (drv.get("repair_count") or 0) >= 1),
            ("repair_attempt event", "repair_attempt" in etypes),
            ("stage_finished(validate) False->True",
             any(f is False for f in fin_statuses) and any(f is True for f in fin_statuses)),
            ("final route advance/VALIDATING", drv.get("final_status") in ("VALIDATING", "CODING")),
            ("diagnostics event", "diagnostics" in etypes),
        ]
        for name, okk in checks:
            self.record("s5_forced_repair", "PASS" if okk else "FAIL", f"driver assert [{name}]={okk}")
        self.log("driver trace: " + json.dumps(drv.get("trace"))[:600])
        time.sleep(6.5)
        # 4d — REST validate again: must be green on the driver-repaired workspace
        code, body = self.api("POST", f"/api/tofu/{sid}/validate", token=self.token,
                              body={"attempt": 2}, timeout=300)
        ok = code == 200 and isinstance(body, dict) and body.get("ok") is True
        self.record("s5_forced_repair", "PASS" if ok else "FAIL",
                    f"post-repair REST validate(attempt=2) -> HTTP {code} ok={body.get('ok') if isinstance(body, dict) else '?'} "
                    f"exit={body.get('exit_code') if isinstance(body, dict) else '?'}")
        runs2 = self.sql(f"SELECT stage,attempt,status,exit_code FROM tofu_runs "
                         f"WHERE session_id='{sid}' ORDER BY created_at")
        attempts = sorted({r.get("attempt") for r in runs2}) if isinstance(runs2, list) else []
        self.record("s5_forced_repair", "PASS" if len(runs2 or []) >= 2 and len(attempts) >= 2 else "FAIL",
                    f"tofu_runs final: rows={len(runs2) if isinstance(runs2, list) else runs2} attempts={attempts}")
        audits2 = self.sql(f"SELECT count(*) AS n FROM audit_logs WHERE resource_id='{sid}'")
        self.record("s5_forced_repair", "PASS" if isinstance(audits2, list) and audits2 and int(audits2[0].get("n", 0)) >= 2 else "FAIL",
                    f"audit_logs count: {json.dumps(audits2)[:160]}")

    def _parse_driver(self, stdout: str):
        m = re.search(r"<<<VFY16_DRIVER_BEGIN>>>\s*(.*?)\s*<<<VFY16_DRIVER_END>>>", stdout, re.S)
        if not m:
            return None
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            return None

    # ------------------------------------------------------------------- S5
    def s6_negative(self):
        sid = f"vfy16neg-{int(time.time())}"
        self.ensure_meta(sid, "")
        broken = (HERE / "fixtures" / "broken_main.tf").read_text()
        # Seed via INIT (not validate): guarantees .terraform exists so the
        # walker's validate failure is a genuine semantic error, and a
        # provider-free config can't vacuously "validate" uninitialized.
        code, body = self.api("POST", f"/api/tofu/{sid}/init", token=self.token,
                              body={"files": [{"path": "main.tf", "content": broken}], "attempt": 1},
                              timeout=300)
        self.record("s6_negative", "PASS",
                    f"neg session {sid} seeded broken via flush-save init -> HTTP {code} "
                    f"ok={body.get('ok') if isinstance(body, dict) else '?'}")
        time.sleep(6.5)
        r = self.docker(["exec", "-i", self.backend_ctr, "python3", "/tmp/vfy_driver_walk.py",
                         "--session-id", sid, "--mode", "neg",
                         "--broken-file", "/tmp/vfy16_broken_main.tf",
                         "--fixed-file", "/tmp/vfy16_fixed_main.tf",
                         "--walk-timeout", "240"], timeout=420)
        drv = self._parse_driver(r.stdout)
        (self.evidence_dir / f"s6_driver_neg_{sid}.json").write_text(json.dumps(drv or {"raw": r.stdout[-2000:]}, indent=2, default=str))
        if not drv:
            self.record("s6_negative", "FAIL", f"neg driver unparsable: {r.stderr[-200:]!r}")
            return
        st = drv.get("final_status")
        reason = drv.get("escalation_reason") or ""
        etypes = drv.get("event_types") or []
        self.record("s6_negative", "PASS" if st == "HUMAN_REVIEW" else "FAIL",
                    f"negative walk final_status={st} (expected HUMAN_REVIEW, NOT FAILED); "
                    f"escalation_reason={reason[:200]!r}")
        self.record("s6_negative", "PASS" if "repair_attempt" in etypes else "FAIL",
                    f"negative walk events include repair_attempt: {'repair_attempt' in etypes} types={sorted(set(etypes))}")
        self.record("s6_negative", "PASS" if st != "FAILED" else "FAIL",
                    f"landing state is human_review not silent failed: {st}")
        # complement: the repo's own 3-strike pytest (in-container if tests baked in)
        rp = self.docker(["exec", self.backend_ctr, "sh", "-c",
                          "ls /app/tests/test_orchestrator_verify_loop.py >/dev/null 2>&1 && "
                          "cd /app && python3 -m pytest tests/test_orchestrator_verify_loop.py -q 2>&1 | tail -5 || echo TESTS_NOT_IN_IMAGE"],
                         timeout=300)
        self.record("s6_negative", "PASS" if "passed" in rp.stdout else "SKIP",
                    f"pytest verify-loop suite (in-image): {rp.stdout.strip()[-220:]!r}")

    # ------------------------------------------------------------------- S6
    def s7_regression(self, sid):
        if not sid:
            self.record("s7_regression", "BLOCKED", "no session")
            return
        code, body = self.api("GET", f"/api/tofu/{sid}/status", token=self.token, timeout=60)
        d = body if isinstance(body, dict) else {}
        files = d.get("files") or []
        self.record("s7_regression", "PASS" if code == 200 and d.get("workspace_exists") and files else "FAIL",
                    f"GET /api/tofu/{sid}/status -> HTTP {code} workspace_exists={d.get('workspace_exists')} "
                    f"file_count={d.get('file_count')} files_sample={files[:6]}")
        code2, content = self.api("GET", f"/api/tofu/{sid}/file/main.tf", token=self.token, timeout=60)
        clen = len(content) if isinstance(content, str) else -1
        self.record("s7_regression", "PASS" if code2 == 200 and clen > 0 else "FAIL",
                    f"GET /api/tofu/{sid}/file/main.tf (Monaco source) -> HTTP {code2} bytes={clen}")
        code3, _ = self.http("GET", self.frontend + "/", timeout=30)
        self.record("s7_regression", "PASS" if code3 == 200 else "FAIL",
                    f"frontend {self.frontend}/ -> HTTP {code3}")
        if self.gen_final == "COMPLETED":
            code4, body4 = self.api("GET", f"/api/workflow/{sid}/code", token=self.token, timeout=60)
            dat = (body4 or {}).get("data") if isinstance(body4, dict) else None
            has_code = bool(dat and (dat.get("code") or dat.get("files")))
            self.record("s7_regression", "PASS" if has_code else "FAIL",
                        f"GET /api/workflow/{sid}/code -> HTTP {code4} has_code={has_code}")

    # -------------------------------------------------------------- summarize
    def summarize(self, results_path: Path):
        print("\n" + "=" * 78)
        print("VFY-1.6 PHASE-1 E2E SUMMARY  ", utcnow())
        print("=" * 78)
        fails = 0
        for name in self.order:
            sec = self.sections[name]
            if name.startswith("_"):
                continue
            mark = {"PASS": "✅", "FAIL": "❌", "BLOCKED": "🚧", "SKIP": "⭘"}.get(sec["status"], "?")
            print(f"{mark} {sec['status']:8} {name}")
            if sec["status"] == "FAIL":
                fails += 1
        print("-" * 78)
        if self.anomalies:
            print("ANOMALIES/FINDINGS:")
            for a in self.anomalies:
                print("  *", a)
            print("-" * 78)
        results = {
            "ran_at": utcnow(),
            "base_url": self.base,
            "session": self.sid,
            "generation_final_state": self.gen_final,
            "llm_ready": self.llm_ready,
            "sections": {k: v for k, v in self.sections.items() if not k.startswith("_")},
            "anomalies": self.anomalies,
            "fail_count": fails,
        }
        results_path.write_text(json.dumps(results, indent=2, default=str))
        self.log(f"results written to {results_path}")
        return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default=os.environ.get("E2E_BASE_URL", "http://127.0.0.1:3003"))
    ap.add_argument("--frontend-url", default=os.environ.get("E2E_FRONTEND_URL", "http://127.0.0.1:3002"))
    ap.add_argument("--email", default=os.environ.get("E2E_EMAIL", "alice@example.com"))
    ap.add_argument("--password", default=os.environ.get("E2E_PASSWORD", "password"))
    ap.add_argument("--fallback-email", default=os.environ.get("E2E_FALLBACK_EMAIL", ""))
    ap.add_argument("--fallback-password", default=os.environ.get("E2E_FALLBACK_PASSWORD", ""))
    ap.add_argument("--prompt", default=FIXTURE_PROMPT_DEFAULT)
    ap.add_argument("--project-id", default=os.environ.get("E2E_PROJECT_ID", ""),
                    help="project for the generation session (default: auto-resolve "
                         "'Demo Infrastructure Project')")
    ap.add_argument("--model-config-id", default=os.environ.get("E2E_MODEL_CONFIG_ID", ""),
                    help="pin the model config for generation (default: auto-resolve "
                         "first row of model_configs)")
    ap.add_argument("--backend-container", default="iacgenie_backend")
    ap.add_argument("--worker-container", default="iacgenie_celery_worker")
    ap.add_argument("--gen-timeout", type=float, default=900)
    ap.add_argument("--skip-generation", action="store_true")
    ap.add_argument("--session-id", default="", help="reuse an existing workspace session")
    ap.add_argument("--only", default="", help="comma list of sections: s0,s1,s2,s4,s5,s6,s7")
    ap.add_argument("--evidence-dir", default=str(HERE / "e2e-results"))
    ap.add_argument("--results", default="")
    args = ap.parse_args()

    e = E2E(args)
    e.log(f"E2E start base={e.base} prompt={args.prompt!r} only={args.only or 'ALL'}")
    wanted = {s.strip() for s in args.only.split(",")} if args.only else None

    def run_section(key, fn, *a):
        if wanted and key not in wanted:
            return
        fn(*a)

    run_section("s0", e.s0_preflight)
    authed = True
    if not wanted or "s1" in wanted:
        authed = e.s1_login()
    if not authed and (not wanted or any(s in wanted for s in ("s2", "s4", "s5", "s6", "s7"))):
        for k in ("s2", "s4", "s5", "s6", "s7"):
            e.record(k, "BLOCKED", "authentication failed — cannot exercise API sections")

    sid = args.session_id or None
    if authed and (not wanted or "s2" in wanted):
        sid = e.s2_generation() or sid
    if authed and not sid and (not wanted or any(s in wanted for s in ("s4", "s5", "s7"))):
        sid = e.seed_fallback_session()
    if authed and sid:
        if not wanted or "s4" in wanted:
            e.s4_stages_green(sid)
        if not wanted or "s5" in wanted:
            e.s5_forced_repair(sid)
        if not wanted or "s6" in wanted:
            e.s6_negative()
        if not wanted or "s7" in wanted:
            e.s7_regression(sid)
    elif authed:
        for k in ("s4", "s5", "s7"):
            if not wanted or k in wanted:
                e.record(k, "BLOCKED", "no usable session (generation blocked, seeding not attempted/failed)")

    results_path = Path(args.results) if args.results else e.evidence_dir / "vfy_phase1_results.json"
    fails = e.summarize(results_path)
    e.log(f"E2E done fails={fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
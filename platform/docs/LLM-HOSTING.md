# Hosting Your Own LLM (EVOLUTION-PLAN F9.9)

IaCGenie needs a language model to generate, review and repair infrastructure
code. It does **not** need anyone's cloud. Every model call leaves the platform
as ordinary HTTP against an **OpenAI-compatible endpoint**, so the model server
is your choice: vLLM on a CUDA box, Ollama on a workstation, an MLX server on
Apple Silicon, or an internal gateway somebody already runs.

This guide covers the self-hosted paths, how to size the boxes, how weights get
onto a host **without us redistributing them**, and how the UI tells you the
truth about whether your endpoint is alive.

Related: `platform/docs/DEV-STACK.md` (local stack, port reservations),
`platform/docs/AIRGAP.md` (disconnected installations),
`docs/INSTALLATION_GUIDE.md` (control-plane prerequisites),
`platform/docs/EVOLUTION-PLAN.md` §F9 (rationale) and §5 U1.2 (health probe).

---

## 1. Ground rules

* **Endpoint-agnostic by construction.** The platform speaks
  [`litellm`](https://github.com/BerriAI/litellm) (`litellm[proxy]>=1.53.0`,
  `platform/backend/requirements.txt`) over any OpenAI-compatible
  `/v1` surface. Switching engines is a **configuration change**, never a code
  change or a redeploy.
* **Weights are not in the bundle.** A checkpoint is tens of gigabytes and
  carries its own licence; the distribution bundle stays lean and the weights
  come from the hub you trust (§6). This mirrors the Chef/Puppet stance already
  taken for the runner images: we ship the tooling, the licensed artefacts stay
  with their publishers (`infra/runner-images/README.md`).
* **No phone-home.** Nothing here contacts a model hub at runtime. Once a model
  server is reachable, generations stay inside your network — the same posture
  as the rest of the self-hosted stack.
* **Nothing to uninstall later.** Because the contract is just HTTP, migrating
  away from any particular server, quantisation or hub costs you a
  `base_url` + `model_name` edit.

The minimum contract your endpoint must satisfy:

| Requirement | Used by |
|---|---|
| `GET  <base_url>/models` | UI health probe (browser-side), model dropdown auto-detection |
| `POST <base_url>/chat/completions` | every generation, review and repair leg |

Both are answered by vLLM, Ollama, llama.cpp-style servers, LM Studio and most
commercial gateways. If a server implements them, the platform already speaks
it.

---

## 2. Sizing

**The control plane and the model host are different budgets.** The IaCGenie
stack (Postgres, Redis, MinIO, OpenBao, Keycloak, backend, worker, frontend)
runs comfortably in **~4 GB RAM excluding any LLM**, with ~20 GB disk
(`docs/INSTALLATION_GUIDE.md`). Co-locate a model server only if you enjoy
OOM-killed generations.

Planning figures for a dense decoder at 4-bit weights. They are **orders of
magnitude, not guarantees** — KV cache, context length and batching move the
numbers, and MoE checkpoints consume memory proportional to *total* parameters
while running at the speed of *active* ones. Measure on your workload.

| Class of GPU | Practical tier | Typical use |
|---|---|---|
| none (CPU) | 1–3 B, heavily quantised | smoke tests, CI-shaped trials; slow for real generations |
| 8 GB | 7–8 B @ 4-bit | solo experimentation, short prompts |
| 12–16 GB | 13–14 B @ 4-bit | small-team assistant duty |
| 24 GB | 32 B @ 4-bit | the comfortable centre of gravity for infrastructure codegen |
| 2 × 24–48 GB | 70 B @ 4-bit (tensor-parallel) | larger estates, longer contexts |
| ≥ 80 GB or aggressive offload | 70 B+ at higher precision | rarely justified for this workload |

Levers, in the order they pay off:

1. **Quantisation** — 4-bit weights roughly quarter the footprint of fp16.
2. **Context length** — KV cache scales with it. Halving `--max-model-len`
   frequently buys back room for a bigger model or more concurrency.
3. **Concurrency** — parallel sequences multiply KV cache. Fewer slots, faster
   replies.
4. **Tensor parallelism** — spreads one model over several GPUs; needs NVLink or
   at least a fast interconnect to be worthwhile.

Disk on the model host: budget the checkpoint size **twice** while downloading
(staging partial + final file) plus headroom for the second model you will
inevitably trial.

---

## 3. Linux + CUDA prerequisites

Applies to the GPU path (§4.1). The CPU path (§4.2) needs none of this.

* **Host OS + Docker Engine + Compose v2** — the same substrate as the rest of
  the stack; see `platform/docs/DEV-STACK.md`.
* **An NVIDIA driver installed on the HOST.** Containers do not carry drivers.
* **NVIDIA Container Toolkit** (`nvidia-container-toolkit`) wired into Docker,
  then confirm the daemon can actually see a GPU before blaming the model:

  ```bash
  nvidia-smi                                  # driver + GPUs on the host
  docker run --rm --gpus all ubuntu:24.04 nvidia-smi   # …and inside a container
  ```

  If the second command fails, no amount of vLLM tuning will help.
* **Shared memory.** Inference servers allocate generously; give the container a
  real `/dev/shm` (`shm_size: "8gb"` in compose) instead of Docker's 64 MB
  default when you see cryptic allocation failures.
* **Driver/module housekeeping** that bites in practice: DKMS rebuilds after a
  kernel upgrade, Secure Boot rejecting an unsigned module, and a daemon that
  keeps the old driver loaded until restarted.

> **On certified combinations: we deliberately publish none.** A CUDA
> container ships its own runtime; what has to line up is the *host driver*, the
> container toolkit and the kernel — a triangle that changes monthly and differs
> per distribution. Rather than freeze a matrix that rots, this guide states the
> invariant (driver on host, toolkit in Docker, GPU visible inside the
> container) and points at the upstream compatibility documents. Symptom
> translation: *"CUDA initialization error"*, *no devices found*, or a container
> that starts but never allocates almost always means the driver/toolkit
> handshake, not the model.

---

## 4. Serving a model

### 4.1 vLLM (GPU, high throughput)

Pin a release tag — never `:latest` (repo-wide rule; the bundle manifest and the
runner images do the same).

```bash
docker pull vllm/vllm-openai:v0.6.6.post1        # choose the tag you validated

docker run -d --name vllm --gpus all \
  -p 127.0.0.1:8000:8000 \
  -v "$HOME/.iacgenie/models:/models:ro" \
  vllm/vllm-openai:v0.6.6.post1 \
    --model /models/qwen2_5-coder-32b-instruct-q4_k_m.gguf \
    --served-model-name qwen2.5-coder-32b \
    --max-model-len 32768 \
    --gpu-memory-utilization 0.90 \
    --api-key "$VLLM_API_KEY"
```

Flags worth understanding:

| Flag | Why it matters here |
|---|---|
| `--model` | Local path (preferred, offline-friendly) or a hub identifier. Mount the cache dir read-only so the server cannot rewrite your verified weights. |
| `--served-model-name` | **Must equal `model_name` in the model config**, or every call asks for a model the server does not serve. |
| `--max-model-len` | Context ceiling; the biggest single lever on KV-cache memory (§2). |
| `--gpu-memory-utilization` | Fraction of VRAM the engine may claim. Raise cautiously — the OS and any display need slack. |
| `--tensor-parallel-size N` | Spread one checkpoint across N GPUs. |
| `--api-key` | Turn on auth even on a loopback bind; defence in depth. |
| `-p 127.0.0.1:8000:8000` | Loopback-only by default. Widen it only behind your proxy/TLS (§7). |

Compose flavour (drop into your own overlay — the shipped compose files carry no
LLM service on purpose):

```yaml
services:
  vllm:
    image: vllm/vllm-openai:v0.6.6.post1
    command: ["--model", "/models/<checkpoint>", "--served-model-name", "<name>",
              "--max-model-len", "32768"]
    ipc: host                       # or shm_size: "8gb"
    volumes:
      - ${IACGENIE_DATA_DIR:-$HOME/.iacgenie}/models:/models:ro
    ports:
      - "127.0.0.1:8000:8000"
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://localhost:8000/v1/models || exit 1"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 120s            # weight loading is slow; be patient
```

Weight formats (safetensors vs GGUF) and the exact flag set evolve with each
engine release — check the engine's current documentation for the checkpoint you
picked rather than trusting a frozen example.

### 4.2 Ollama (simplest path; CPU or GPU)

```bash
docker run -d --name ollama -p 127.0.0.1:11434:11434 \
  -v ollama:/root/.ollama ollama/ollama:0.5.7        # pinned tag, again
docker exec -it ollama ollama pull qwen2.5-coder:32b
curl -s http://127.0.0.1:11434/api/tags | head       # what is installed
```

* Weights are managed by `ollama pull` — content-addressed, resumable, and
  **outside** the scope of `checksums/models.sha256` (§6).
* `OLLAMA_HOST=0.0.0.0` widens the listen address; `OLLAMA_KEEP_ALIVE` controls
  how long a model stays resident (an unloaded model answers the *next* request
  slowly — see §7); `OLLAMA_NUM_PARALLEL` / `OLLAMA_MAX_LOADED_MODELS` trade
  memory against concurrency.
* An OpenAI-compatible surface lives at `/v1`, so Ollama satisfies the contract
  in §1 directly.

**Read this before configuring it.** Three places in the codebase hold opinions
about Ollama's URL, and they are not identical:

| Place | Value it assumes |
|---|---|
| Provider registry (`platform/frontend/constants/providers.ts`) | Prefills `http://localhost:11434/v1/chat/completions` for the `ollama` preset |
| LiteLLM path (orchestrator + Celery worker) | Uses `base_url` as given; its built-in fallback for `ollama` is the bare `http://localhost:1234` |
| Dedicated provider (`platform/backend/models/ollama.py`) | Appends `/v1/chat/completions` itself, so it wants a bare host, and prefers the native `/api/tags` probe |

Practical guidance: configure a self-hosted server as **Custom
(OpenAI-compatible)** with the `/v1` root (`http://<host>:11434/v1`). That single
shape is what the health probe, the dropdown and the litellm call path all agree
on — the probe even strips a trailing `/chat/completions` before dialling, so a
registry-prefilled URL still probes correctly. Whichever preset you keep, prove
it with the model config's **test** action (§5) rather than assuming.

### 4.3 Anything else

llama.cpp's server, LM Studio, a corporate AI gateway, or a hosted provider all
qualify provided they answer the two routes in §1. Prove it by hand before
touching the UI:

```bash
curl -sS "$BASE_URL/models" | head -c 400
curl -sS -X POST "$BASE_URL/chat/completions" -H 'Content-Type: application/json' \
     -d '{"model":"<name>","messages":[{"role":"user","content":"ping"}],"max_tokens":8}'
```

---

## 5. Pointing the platform at your endpoint

Model configuration is **per-project database state**, not a compose variable —
`infra/docker-compose/docker-compose.base.yml` deliberately passes no LLM
environment through. Two surfaces write the same rows:

* **UI** — Settings → **AI Models** (deep link `/settings/model-config`; a
  project must exist first). Pick **Custom (OpenAI-compatible)** in the provider
  picker, then supply `base_url`, `model_name`, key and token limits. The custom
  path validates the endpoint explicitly (U1.6): it must begin with `http://` or
  `https://`, and an empty value is refused instead of silently inheriting the
  registry's placeholder. Local-server presets (`ollama`, `lmstudio`) additionally
  auto-populate the model list from `GET <base_url>/models`.
* **REST** — `GET|POST /api/model-configs/{project_id}`,
  `PUT|DELETE /{config_id}`, `POST /{config_id}/test`, `POST /{config_id}/rotate`
  (owners/admins only).

Columns that matter in `model_configs`
(`platform/backend/migrations/versions/0001_initial_schema.py`): `provider`,
`model_name`, `base_url`, `api_key_encrypted`, `max_tokens`, `temperature`,
`timeout`, `headers`, `metadata`.

**Resolution order at call time** — `platform/backend/llm/model_config.py`:

1. `base_url` from the row, searched top-level, then `config`, then
   `metadata.config` (adapters disagree on nesting; one shared normaliser exists
   precisely because the API and the Celery worker used to disagree — QA
   VFY-1.7 FINDING B).
2. Otherwise `resolve_fallback_base_url(provider)`: the `{PROVIDER}_API_BASE`
   environment variable first (the prefix is the provider id upper-cased: `CUSTOM_API_BASE`,
   `OLLAMA_API_BASE`, `LMSTUDIO_API_BASE`), then
   the historical workstation defaults — `http://127.0.0.1:1234/v1` generally,
   `http://localhost:1234` for `ollama`, `http://localhost:1234/v1/chat/completions`
   for `lmstudio`.

Those localhost defaults are inherited from a single-developer workstation.
**Set `base_url` explicitly on every server install** so neither the API nor the
worker can quietly drift to a loopback address that does not exist there. If you
do prefer the env route, remember the worker is a separate process: export the
variable to backend *and* `iacgenie-celery-worker`.

Two more sharp edges:

* Temperatures are stored as **percentages** (`70` ⇒ `0.7`, see
  `scale_temperature`); some adapters already hand back a fraction. The code
  documents this wart rather than hiding it — keep one convention per project.
* Request ceilings live in `platform/backend/config/llm_config.py` under the
  `LLM_` env prefix (`LLM_REQUEST_TIMEOUT`, `LLM_CONNECT_TIMEOUT`,
  `LLM_MAX_TOKENS`, circuit-breaker and rate-limit knobs). A slow 70 B model on
  a busy night wants a longer timeout than the defaults.

Server-side checks that do not depend on a browser:

```bash
curl -sS -H "Authorization: Bearer $ADMIN_JWT" "$BACKEND/api/llm/health"
# {"status":"healthy","router_type":"litellm.Router","models_configured":N,…}
curl -sS -X POST -H "Authorization: Bearer $ADMIN_JWT" \
     "$BACKEND/api/model-configs/$PROJECT_ID/$CONFIG_ID/test"
```

---

## 6. Getting weights onto the host

Weights are fetched from the hub of your choosing and verified — never shipped
by us. Tooling: **`scripts/download_models.sh`** + **`checksums/models.sha256`**.

```bash
# 1. see what is pinned and what is already cached
scripts/download_models.sh --list

# 2. curate a digest once, from the hub you actually trust
scripts/download_models.sh --repo Qwen/Qwen2.5-Coder-32B-Instruct-GGUF \
    --file qwen2_5-coder-32b-instruct-q4_k_m.gguf --record --yes
#    …reviews the appended lines, then commit checksums/models.sha256

# 3. fetch (interrupted transfers resume automatically)
scripts/download_models.sh --all

# 4. prove the cache before pointing a server at it
scripts/download_models.sh --verify-only
```

Conventions worth knowing:

* **Cache directory** — `$IACGENIE_DATA_DIR/models` when that variable is set,
  otherwise `~/.iacgenie/models`; override with `--dest`. Keeping weights under
  the same root as the rest of the host state simplifies backups and mounts
  (`-v …:/models:ro` in §4.1).
* **Fail-closed integrity** — an entry with no recorded digest is refused before
  a single byte moves; a mismatch parks the suspect bytes as `<name>.mismatch`
  instead of silently accepting them or deleting gigabytes for you.
* **Manifest ships empty on purpose.** Publishing digests nobody measured would
  be theatre, so each site records what *its* download produced and reviews the
  diff. Pin a revision (commit sha) rather than a moving branch for reproducibility.
* **Hub flexibility** — `--hub-base` aims the downloader at an intranet mirror;
  `--allow-http` permits a mirror that terminates TLS elsewhere (warns loudly).
* **Gated or private checkpoints** — the downloader carries **no credentials**
  (a token on a command line is public to the host). Fetch them with your own
  authenticated tooling into the cache dir, then `--record` and `--verify-only`.

**Air-gapped hosts:** carry the cache directory and the manifest across the gap
through your approved transfer process, then run `--verify-only` — it opens no
socket. That is the model-weight counterpart of the price-snapshot procedure in
`platform/docs/AIRGAP.md`.

**Licences remain the publishers'.** Following a link to a hub and downloading
under its terms is the whole arrangement; IaCGenie neither mirrors nor
re-hosts checkpoints, and the platform imposes no requirement to use any
particular hub, engine or quantisation.

---

## 7. Health probe: what the UI actually checks (U1.2)

Three surfaces share one probe — `platform/frontend/services/llmHealth.ts`:
the **model pill** in the top bar (`components/ModelHealthPill.tsx`), the
first-run wizard's **Connect LLM** step (`components/FirstRunWizard.tsx`) and the
generation pre-flight (`hooks/useGenerationPreflight.ts`, which raises
`ProviderUnreachableDialog` instead of letting a doomed run start). Knowing how
it probes prevents an hour of confusion:

* It performs `GET <base_url>/models` **from the browser**, with a 4-second
  timeout, results cached 60 s, concurrent callers sharing one request.
* Transport failure or HTTP 5xx ⇒ **red**. A 401/403/404 ⇒ *reachable but
  refusing*: reported with the status spelled out, because blocking generation
  on a credentials problem would be a lie in the other direction.
* The documented default endpoint is `http://127.0.0.1:8000/v1`
  (`DEFAULT_LOCAL_LLM_BASE_URL`); `ProviderUnreachableDialog` explains a dead
  endpoint and offers a way forward instead of a spinner.

Operational consequences:

| Situation | Effect | Remedy |
|---|---|---|
| Browser is on a different machine than the GPU host | `127.0.0.1` in the config points at the *visitor's* laptop | Bind the server to an address the browser can reach, and store that address in `base_url` |
| Server omits CORS headers | The probe looks dead although the backend reaches it perfectly | Serve the endpoint from the UI's own origin (reverse proxy) or enable CORS on the server |
| UI on HTTPS, endpoint on plain HTTP | Blocked as mixed content | Terminate TLS at the proxy in front of the model server |
| Cold model load (> 4 s) | Pill reddens on the first hit | Warm the model (`ollama run …`, or one priming request) before judging it |
| Endpoint behind mutual TLS / IP allow-list | Probe fails from the browser only | Keep the browser path proxied; verify server-side with `/api/llm/health` |

Rule of thumb: **the pill describes the browser's view; `/api/llm/health`
describes the server's.** When they disagree, the network between them is the
suspect — not the model.

---

## 8. macOS / Apple Silicon: keeping dev continuity

Development on a Mac predates all of this and keeps working unchanged:

* **Host `:8000` is reserved by the local Splash server**, so the backend
  container listens on 8010 and compose maps `127.0.0.1:3003 → 8010`
  (`platform/docs/DEV-STACK.md`). Do not reclaim 8000 casually.
* Splash binds loopback and enforces a Host allow-list, which containers cannot
  satisfy — `scripts/dev/splash_relay.py` bridges
  `host.docker.internal:18000 → 127.0.0.1:8000` rewriting the Host header.
* Several code paths still speak the workstation dialect: default model strings
  such as `Qwen3.6-27B-UD-MLX-4bit`, and a worker heuristic that maps
  MLX-flavoured names onto the `lmstudio` provider. Harmless, but it explains
  surprising provider values in older generations.

Continuity guidance:

* Run an MLX-based server (MLX-LM, LM Studio, Ollama's Metal build) exposing the
  same `/v1` contract on `:1234` or `:8000`. From the platform's perspective an
  MLX server and a vLLM server are the same thing — nothing distinguishes them.
* **Docker Desktop on macOS has no NVIDIA GPU**: §§3 and 4.1 do not apply
  locally. Develop against the local endpoint, then promote the *shape* of the
  configuration to the Linux host, changing only `base_url` and `model_name`.
* Keep dev and production model configs distinct per project/environment rather
  than repointing one row — the probe, the dropdown and the pre-flight all read
  the same row, so a swapped endpoint silently changes what every screen shows.

---

## 9. Operating notes

* **Expose the model server like any other internal service** — loopback or
  private network, behind the same reverse proxy and TLS as the UI, with an API
  key enabled and stored in the model config's encrypted key field. An unauthenticated
  inference port on a routable interface is an invitation.
* **Swapping models is a settings edit.** Change `model_name`/`base_url`, watch
  the pill go green, and the next generation uses it. No restart, no redeploy.
* **Watch the worker too.** Long generations run in the Celery lane; a timeout
  tuned only on the API leaves repairs dying in the background.
* **Capacity is empirical.** Latency depends on quantisation, context, batching
  and hardware far more than on any figure quoted here — benchmark the workload
  you actually run.
* **No lock-in, restated.** Engines, hubs, quantisations and precisions are
  interchangeable behind one HTTP contract; weights stay under their publishers'
  licences and on your disks.

---

## 10. Where to read next

| Topic | Document |
|---|---|
| Local stack, ports, Splash reservation | `platform/docs/DEV-STACK.md` |
| Disconnected installations, price snapshots | `platform/docs/AIRGAP.md` |
| Control-plane prerequisites | `docs/INSTALLATION_GUIDE.md` |
| Licence activation on self-hosted installs | `platform/docs/LICENSING.md` |
| Upgrades and restores | `docs/RUNBOOK-upgrades.md`, `docs/RUNBOOK-backup-dr.md` |
| BYO-artefact precedent for runner images | `infra/runner-images/README.md` |
| Feature rationale (F9) and UX findings (U1.2) | `platform/docs/EVOLUTION-PLAN.md` |

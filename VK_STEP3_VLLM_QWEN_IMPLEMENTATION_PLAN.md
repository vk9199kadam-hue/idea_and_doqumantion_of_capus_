# VK_STEP3_VLLM_QWEN_IMPLEMENTATION_PLAN.md

**Organization:** VK Organization  
**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Phase:** Step 3 — Dual-Backend Laptop Readiness (`3A`) & Hardware-Gated GPU Deployment (`3B`)  
**Required Prerequisite (`Step 3.0`):** Reconcile & verify Step 1 (`eb4f75c`) and Step 2 (`a35beec`) baselines on GitHub before starting `3A`  
**Target Environments:**  
* **Track 3A (Laptop Dev / Immediate):** Windows 11 + Docker Desktop + WSL2 (`mock_llm` + `Ollama qwen3.5:2b`, 4 GB GTX 1050 Ti / 15.88 GB RAM)  
* **Track 3B (Production / Hardware-Gated):** College Ubuntu Server (22.04/24.04) + NVIDIA GPU + NVIDIA Container Toolkit (`vLLM` + `Qwen4-35B-A3B`)  

---

## 1. Strategic Architecture: Step 3.0 → 3A → Steps 4–8 → 3B

`FastAPI` remains the VK Campus AI control plane, `LiteLLM` remains the exclusive inference gateway, and the inference engine stays replaceable without rewriting the rest of the platform:

```text
[ FastAPI Control Plane ]  (edge_net, control_net, gateway_net)
         │  Authorization: Bearer LITELLM_GATEWAY_KEY + X-Request-ID / X-VK-Trace-Id
         ▼
[ LiteLLM AI Gateway ]     (gateway_net + litellm_db_net [+ inference_net ONLY in nvidia])
         │
         ├──► Track 3A (Laptop Dev — Simultaneous, Independent Aliases, No GPU Wait):
         │      ├──► vk-campus-*       ──► [ mock_llm ]             (gateway_net, deterministic tests)
         │      └──► vk-demo-qwen35    ──► [ Ollama: qwen3.5:2b ]   (gateway_net, CPU-first real AI)
         │
         └──► Track 3B (College GPU Prod — Blocked Until Step 3B.1 Hardware Audit Passes):
                └──► vk-campus-*       ──► [ vLLM: Qwen4-35B-A3B ]  (inference_net ONLY, --api-key, :ro weights)
```

### Mandatory Architecture & Network Rules
1. **`FastAPI` never joins `inference_net`**, and **`vLLM` never joins `gateway_net`**. `LiteLLM` bridges both **only** in NVIDIA production mode (`docker-compose.nvidia.yml` must not attach any other service to `inference_net`):
   * `FastAPI → LiteLLM`: **Allowed**
   * `LiteLLM → vLLM`: **Allowed** (in NVIDIA mode over `inference_net`)
   * `FastAPI → vLLM`: **Blocked**
   * `vLLM → PostgreSQL/Redis`: **Blocked**
   * `vLLM → Public Internet`: **Blocked** during offline operation (verified from inside the running container, not assumed from `internal: true` alone)
2. **`PostgreSQL` and `Redis`** stay isolated on `control_net`; **`litellm_db`** stays isolated on `litellm_db_net`.
3. **Zero published host ports** for `LiteLLM`, `litellm_db`, `mock_llm`, `Ollama`, `vLLM`, `PostgreSQL`, or `Redis`.
4. **No silent fallback** between `mock_llm`, `Ollama`, and `vLLM`.
5. **No production readiness claim** until Track `3B` passes on the actual college GPU server.

---

## 2. Step 3.0 — Step 2 Baseline Verification (Critical Prerequisite)

Before implementing Track `3A`, verify that the complete Step 2 implementation exists in the working repository and is reconciled with GitHub `main`:
* Verify `litellm` service, `litellm_db`, `litellm_db_net`, `litellm/config/config.yaml`, `mock_llm`, `backend/app/services/llm_gateway.py`, and `scripts/validate-step2.sh`.
* Verify `LiteLLM` and `mock_llm` work independently, `FastAPI` reaches `LiteLLM`, all three `vk-campus-*` aliases route cleanly, and `LITELLM_GATEWAY_KEY` vs. `LITELLM_TEST_KEY` vs. `LITELLM_ADMIN_KEY` separation holds.
* Run `validate-step1.sh` and `validate-step2.sh` and record **full 40-character Git commit SHAs** (not abbreviated hashes only), e.g., `eb4f75c46ca134a4710e07265d362a42319b88b4` and `a35beec0641163bef3efa4d9d270dace9e8d7e11`.
* **Mandatory Stop Condition:** If Step 2 is missing or differs from the approved architecture, **STOP** and reconcile the branch history with GitHub `main` before starting Track `3A` (never rebuild Step 2 unnecessarily if it exists locally).

---

## 3. Track 3A — Laptop Dual-Backend Readiness (No College GPU Required)

### 3A.1 Ollama `qwen3.5:2b` Configuration, Experimental Memory Check & Readiness
* **Candidate Model:** Official Ollama library `qwen3.5:2b` (~2.7–3.1 GB download; download size ≠ total runtime memory).
* **CPU-First Evaluation & Experimental GPU Offload (15.88 GB RAM / 4 GB GTX 1050 Ti):**
  * Evaluate **CPU-first**; do **not** make GPU offload a mandatory pass condition. Record GPU offload as an experimental result: **GPU layers offloaded**, **VRAM before/during generation**, **Windows/WSL2 & Docker system RAM during generation**, **CPU utilization**, **generation speed**, and **stability alongside `PostgreSQL`, `Redis`, `FastAPI`, `LiteLLM`, and `mock_llm`**.
  * If CPU inference is stable while GPU offload is unavailable/unreliable, Track `3A` passes with documented CPU-only operation. Stop if memory pressure causes instability; **never** silently substitute another model.
* **Initial Limits:** `4K` context limit, `1` parallel request (`OLLAMA_NUM_PARALLEL=1`), documented RAM/CPU resource budget.
* **Persistence, Two-Part Readiness & Startup Failure Rule:** Dedicated persistent named volume (`vk_ollama_data`), plus two separate checks:
  1. **Service health:** Ollama API responds.
  2. **Model readiness:** Exact pinned `qwen3.5:2b` model is pre-downloaded/present and a test generation succeeds. **If the exact pinned model is unavailable, the demo backend must report `not ready` and must NOT auto-download another model or silently route to `mock_llm`.**
* **Pinning:** Record exact Ollama model tag, digest, and quantization from installed model metadata.

### 3A.2 Exact Model Allowlists (No Wildcards) & Simultaneous Alias Routing
Do **not** assume LiteLLM supports `vk-campus-*` wildcards in virtual-key allowlists. Explicitly list every permitted alias in **both FastAPI and LiteLLM**, using separate gateway secrets for laptop vs. production:

| Credential | Laptop Dev Explicit Allowlist | Production Explicit Allowlist | Test Env Explicit Allowlist |
| :--- | :--- | :--- | :--- |
| `LITELLM_GATEWAY_KEY` | `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`, `vk-demo-qwen35` | `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` **only** (rejects `vk-demo-qwen35`) | *(N/A)* |
| `LITELLM_TEST_KEY` | *(excluded from FastAPI runtime)* | *(excluded from prod)* | `vk-test-success`, `vk-test-timeout`, `vk-test-unavailable`, `vk-test-conn-refused`, `vk-test-malformed` **only** |
| `LITELLM_ADMIN_KEY` | LiteLLM admin only | LiteLLM admin only | LiteLLM admin only |

* **FastAPI Demo-Alias Validation:** Update FastAPI's own permitted-model validation so laptop config permits `vk-demo-qwen35`, production config rejects `vk-demo-qwen35`, and both FastAPI and LiteLLM enforce environment-specific permissions consistently.

| Model Alias | Laptop (`--profile laptop` + `laptop-demo`) | Production (`--profile nvidia`) |
| :--- | :--- | :--- |
| `vk-campus-default` | `mock_llm` | `vLLM` → `Qwen4-35B-A3B` (normal generation) |
| `vk-campus-fast` | `mock_llm` | `vLLM` → `Qwen4-35B-A3B` (lower reasoning effort, shorter output limits) |
| `vk-campus-reasoning` | `mock_llm` | `vLLM` → `Qwen4-35B-A3B` (higher reasoning effort, larger output limits) |
| `vk-demo-qwen35` | `Ollama` (`qwen3.5:2b`) | **Disabled** |

*(Note: Do **not** assume LiteLLM auto-translates aliases into Qwen4 chat-template settings—verify the exact `FastAPI → LiteLLM → vLLM` request transformation. In Step 6, account for prompt, completion, and reasoning-token usage **without double-counting** reasoning tokens already included in completion usage.)*

### 3A.3 Enforceable Profile & Override Separation
Use separate Compose override files and validated startup scripts (checking both CLI flags **and** `COMPOSE_PROFILES`):
* **Allowed together:** `laptop` + `laptop-demo`
* **Strictly rejected:** `laptop + nvidia`, `laptop-demo + nvidia`, `laptop + laptop-demo + nvidia`

```text
VK-AI-INFRASTRUCTURE/
├── docker-compose.yml              # Core + Step 1/2 baseline
├── docker-compose.laptop-demo.yml  # Adds Ollama (qwen3.5:2b) on gateway_net + vk_ollama_data
├── docker-compose.nvidia.yml       # Adds vLLM on inference_net + attaches LiteLLM to inference_net
├── litellm/config/
│   ├── config.yaml                 # Laptop: vk-campus-* (mock_llm) + vk-demo-qwen35 (ollama)
│   └── config.nvidia.yaml          # Prod: vk-campus-* -> http://vllm:8000/v1 (no mock/demo)
└── scripts/
    ├── start-laptop.sh             # Validates profiles & COMPOSE_PROFILES (blocks nvidia)
    ├── start-nvidia.sh             # Validates GPU/weights & blocks laptop/laptop-demo
    ├── validate-step1.sh           # Preserved unchanged
    ├── validate-step2.sh           # Preserved
    └── validate-step3.sh           # Validates Track 3A (laptop) or Track 3B (nvidia) separately
```

---

## 4. Track 3B — Production GPU Inference (Hardware-Gated)

### 3B.1 Three-Budget College Hardware Audit Gate
Before approving `Qwen4`, calculate **three separate budgets** on the actual college Ubuntu GPU server:
1. **GPU Budget:** Model weights (`FP8`: `39.7 GB`, `BF16`: `72.7 GB`), runtime activations, KV cache, CUDA graph allocations, architecture (Hopper/Blackwell), multi-GPU tensor-parallel & PCIe/NVLink support, plus headroom.
2. **Host RAM Budget:** N-gram embedding table (`FP8`: `~20.5 GB`, `BF16`: `~41 GB`) + OS + Docker + PostgreSQL/Redis/FastAPI/LiteLLM + runtime overhead.
3. **NVMe Budget:** Complete model repo, MTP files, tokenizer, download staging space, and writable cache separate from `:ro` weights.

### 3B.2 vLLM Image, Model Revision & Text-Only Configuration
* **vLLM Image:** Start from official `vllm/vllm-openai:qwen4`, verify actual `vLLM` version inside, CUDA/driver/FlashInfer/quantization compatibility, and successful model-loading test—then pin the exact **SHA-256 digest** *after* compatibility passes.
* **Model, Tokenizer & Separate MTP Pinning:** Track the **main model revision** and **MTP revision** separately (e.g., `Qwen/Qwen4-35B-A3B` or `Qwen/Qwen4-35B-A3B-FP8` main weights + December 7 MTP update + reference tokenizer + chat-template compatibility + manifest checksums). Review pinned remote code before enabling `--trust-remote-code`.
* **Text-Only Flag:** Use **`--language-model-only`** (verified against the pinned image) to skip loading the vision encoder.
* **Qwen4 Parsers, Cache & Reasoning Mapping:** Verify `--reasoning-parser qwen4`, `--tool-call-parser qwen4`, `--enable-prefix-caching`, `--kv-cache-dtype nvfp4`, and `--attention-config.indexer_kv_dtype fp8` against the chosen image and hardware (do **not** copy blindly). Explicitly map each production alias's reasoning-effort chat-template setting (`normal`, `low`/`off`, `high`), set a longer startup grace period, separate writable cache from `:ro` weights, and keep MTP **disabled first** then test separately.
* **Secret Protection:** Pass internal vLLM auth safely (avoid exposing keys in logs/shell history; restrict host/Docker daemon inspection), and expose vLLM `/metrics` cleanly for Step 8 monitoring handoff.

### 3B.3 Conservative Progressive Benchmarking
Start with conservative context length and `1` request at a time, then scale `1 → 2 → 5 → 10 → 25` (only if hardware permits). Record TTFT, inter-token latency, tokens/sec, P50/P95 latency, prompt/completion token counts, GPU VRAM & utilization, host RAM, KV-cache %, queue time, and failed requests.

---

## 5. Revised Implementation Order

| Order | Task | Dependency |
| :--- | :--- | :--- |
| **3.0** | Verify Step 2 implementation & reconcile GitHub baseline | Existing repository |
| **3A.1** | Add `Ollama` / `qwen3.5:2b` configuration (`docker-compose.laptop-demo.yml`) | Step 2 (`3.0`) |
| **3A.2** | Verify CPU-first resource usage, tag, digest & quantization on laptop | Laptop |
| **3A.3** | Configure simultaneous `mock_llm` (`vk-campus-*`) + `Ollama` (`vk-demo-qwen35`) routing | Step 2 (`3.0`) |
| **3A.4** | Enforce `laptop`/`laptop-demo` vs. `nvidia` profile mutual exclusion (`COMPOSE_PROFILES` + CLI) | Compose |
| **3A.5** | Run Track 3A laptop acceptance & Step 1+2 regression tests | `3A.1–3A.4` |
| **4–8** | Build Auth, Tier 1/2, Atomic Quotas, Admin Dashboard & Monitoring against laptop backends | `3A.5` |
| **3B.1** | College GPU hardware compatibility audit (3 budgets) | Actual college server |
| **3B.2** | Approve `Qwen4` checkpoint & precision (`BF16` vs `FP8` or separate proposal if incompatible) | `3B.1` |
| **3B.3** | Pin `vllm/vllm-openai:qwen4` digest & exact HF model/tokenizer/MTP revision | `3B.2` |
| **3B.4** | Download & verify persistent model files on NVMe | `3B.3` |
| **3B.5** | Configure `docker-compose.nvidia.yml` & isolated `inference_net` | `3B.4` |
| **3B.6** | Configure production `LiteLLM` aliases (`config.nvidia.yaml`, reasoning effort, no demo alias) | `3B.5` |
| **3B.7** | Test real inference, token usage & progressive concurrency benchmarks | `3B.6` |
| **3B.8** | Test offline DNS/network isolation, restart recovery, documentation & separate Step 3 commit | `3B.7` |

---

## 6. Three-Group Acceptance Criteria

### A. Laptop Readiness & Enforcement (Track 3A — 11 Checks)
- [ ] Step 2 gateway baseline verified (full 40-char commit SHAs recorded) and reconciled on GitHub `main`.
- [ ] `Ollama qwen3.5:2b` exact model identifier, digest, and quantization recorded; pre-downloaded with separate **service health** and **model readiness** checks.
- [ ] **Model Missing Failure Check:** If `qwen3.5:2b` is missing, readiness fails (`not ready`) with **no automatic download** and **no silent fallback to `mock_llm`**.
- [ ] **Ollama Unavailable Check:** When Ollama is stopped/unreachable, `vk-demo-qwen35` returns unavailable cleanly without touching `mock_llm`.
- [ ] CPU-first memory & experimental offload check recorded (`4K` context, `1` parallel request): GPU layers, VRAM before/during, Windows/WSL2 & Docker RAM, CPU %, generation speed, and platform stability alongside `PostgreSQL`, `Redis`, `FastAPI`, `LiteLLM`, and `mock_llm`.
- [ ] `mock_llm` and `Ollama` run **simultaneously**; **Invalid Compose Profile Check:** startup script refuses `laptop + nvidia`, `laptop-demo + nvidia`, or `COMPOSE_PROFILES` conflicts.
- [ ] Explicit allowlists (`vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`, `vk-demo-qwen35`) enforced in **both FastAPI and LiteLLM**; **Demo Alias in Production Check:** `vk-demo-qwen35` rejected by both FastAPI and LiteLLM in production config.
- [ ] **Test Key Isolation Check:** `FastAPI` runtime rejects/never holds `LITELLM_TEST_KEY` or `LITELLM_ADMIN_KEY`.
- [ ] Real token `usage` counts verified from `Ollama` via `FastAPI → LiteLLM`.
- [ ] Step 1 (`validate-step1.sh`) and Step 2 (`validate-step2.sh`) regression tests pass.
- [ ] Track 3A documented cleanly without claiming production GPU readiness.

### B. Production Readiness (Track 3B — 14 Checks, Hardware-Gated)
- [ ] College GPU hardware audit approved (GPU, Host RAM, and NVMe budgets verified).
- [ ] `Qwen4` checkpoint (`BF16` vs `FP8`) and precision explicitly approved.
- [ ] `vllm/vllm-openai:qwen4` image digest and internal `vLLM` version pinned after compatibility test.
- [ ] Exact HF model, tokenizer, chat-template, and MTP revisions pinned and checksum-verified.
- [ ] Model weights stored on persistent NVMe and mounted `:ro` (separate writable cache).
- [ ] Text-only encoder configuration (`--language-model-only`) verified.
- [ ] `vLLM` isolated on `inference_net` (`internal: true`, zero host ports).
- [ ] Tested from inside running `fastapi` container that `FastAPI` cannot reach `vLLM` directly.
- [ ] `LiteLLM` authenticates to `vLLM` (`VLLM_INTERNAL_API_KEY`).
- [ ] End-to-end `FastAPI → LiteLLM → vLLM → qwen4-35b-a3b` response and usage accounting verified.
- [ ] Progressive concurrency benchmark (`1 → 2 → 5 → 10 → 25` if supported) completed and recorded.
- [ ] Container restart recovery verified without re-downloading weights.
- [ ] Actual offline verification passed from inside `vLLM`: (1) external DNS resolution check, (2) actual outbound network connection block on `inference_net` (`internal: true` only), (3) `HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` active, and (4) model load + inference succeed offline.
- [ ] Zero secrets or sensitive prompts appear in logs.

### C. Final Platform Integration (Post-Steps 4–8 + 3B — 7 Checks)
- [ ] Steps 4–8 tested against both deterministic (`mock_llm`) and real-AI (`Ollama` / `vLLM`) backends.
- [ ] Authentication, Tier 1/Tier 2 policies, and atomic quotas (including reasoning tokens) verified.
- [ ] Admin Dashboard integration verified.
- [ ] Monitoring integration (Prometheus, Grafana, DCGM, vLLM metrics) verified.
- [ ] Backup and recovery tested across all databases.
- [ ] Full production acceptance performed on the actual college server.
- [ ] Documentation updated and separate Step 3 commit completed.

# VK_STEP3_VLLM_QWEN_IMPLEMENTATION_PLAN.md

**Organization:** VK Organization  
**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Phase:** Step 3 — vLLM Inference Engine & Qwen Model Deployment  
**Baseline:** Completed Step 1 (`eb4f75c`) & Step 2 (`a35beec`, Audited & Approved)  
**Target Environments:**  
* **Production / GPU Target:** College Ubuntu Server (22.04/24.04) + NVIDIA GPU + NVIDIA Container Toolkit (`--profile nvidia`)  
* **Laptop Dev / Regression Target:** Windows 11 + Docker Desktop + WSL2 (`--profile laptop` with `mock_llm` preserved)  

---

## 1. Step 3 Objective, Pluggable Strategy & Architecture

Replace the Step 2 `mock_llm` upstream with a real GPU-accelerated **vLLM** inference engine on the college's NVIDIA GPU server (`Qwen4-35B-A3B` when hardware passes Step 3.1, or a separately approved GPU-matched model if incompatible), while keeping `--profile laptop` (`mock_llm`) active for GPU-free Windows development and platform progression.

### Pluggable Inference & Dual-Backend Laptop Strategy (No GPU Bottleneck)
Because **FastAPI** calls stable VK aliases (`vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`) through **LiteLLM**, the rest of the VK Campus AI platform does **not** have to wait for the college GPU server:
* **Laptop Deterministic Testing (`mock_llm`, `--profile laptop`):** Simulates OpenAI completions deterministically on Windows Docker Desktop + WSL2 for automated `pytest` suites (auth, quotas, timeouts, failures, recovery).
* **Laptop Real-AI Testing (Optional Small Local LLM, `--profile laptop-demo`):** Uses a small, laptop-compatible quantized model (e.g., `Ollama` + `qwen2.5:1.5b` for 4 GB GTX 1050 Ti / 15.88 GB RAM) behind `LiteLLM` to test real AI responses, prompt behavior, and real token usage counts locally—kept strictly isolated from production `--profile nvidia`.
* **Production Inference (`vLLM` + `Qwen4-35B-A3B` or Approved Compatible Model, `--profile nvidia`):** Plugs behind `LiteLLM` on `inference_net` when the college GPU server passes Step 3.1—with **zero rewrite** of FastAPI, PostgreSQL, Redis, or the Admin Dashboard.

#### 10-Phase Migration & Safeguards
1. Keep `mock_llm` for deterministic testing; add the small local demo LLM (`--profile laptop-demo`) for real-AI local testing.
2. Complete **Steps 4–8** (Auth, Tier 1/2, Atomic Quotas, Dashboard, Monitoring) against both dev backends via `LiteLLM`.
3. Obtain college GPU specs → pass **Step 3.1** → download approved production model → deploy `vLLM` + `LiteLLM` (`--profile nvidia`) → run full production acceptance tests.
4. Exclude `mock_llm` and the small demo LLM from production deployment (while retaining their configs and test fixtures in the dev repo).
5. **Safeguards:** Never remove dev backends before testing is complete; keep `FastAPI` model-agnostic; test real vs. mock token accounting carefully; never claim production readiness until actual college GPU tests pass.

```text
[ Step 1 + Step 2 FastAPI Control Plane ]  (edge_net, control_net, gateway_net)
         │  Authorization: Bearer LITELLM_GATEWAY_KEY (restricted virtual key)
         │  + X-Request-ID / X-VK-Trace-Id
         ▼
[ LiteLLM AI Gateway ]                     (gateway_net + litellm_db_net + inference_net — ZERO host ports)
         │  Routes aliases (vk-campus-default / fast / reasoning)
         ├──► (--profile nvidia via inference_net + VLLM_INTERNAL_API_KEY)
         │         ──► [ vLLM Engine: --served-model-name qwen4-35b-a3b ]  (inference_net ONLY, GPU, :ro weights)
         └──► (--profile laptop via gateway_net)
                   ──► [ mock_llm ]                                        (gateway_net ONLY, Windows/WSL2 tests)
```

### Mandatory Step 3 Rules
* **Explicit GPU Dependency Gate:** Steps 3.1–3.10 cover production inference deployment; GPU-dependent tasks (model selection, `vLLM` deployment, real inference, GPU benchmarking) **must wait** until the college hardware passes Step 3.1. Meanwhile, **Steps 4–8 proceed independently** on `--profile laptop` (`mock_llm`). Never claim production Qwen deployment is complete until tested on the actual college server.
* **Zero FastAPI Gateway Rewrite:** `backend/app/services/llm_gateway.py` continues calling `LITELLM_BASE_URL` with VK model aliases (`vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`).
* **Strict `inference_net` Isolation (No LiteLLM Bypass):** `vLLM` attaches **only** to `inference_net` (`internal: true`). `FastAPI` never attaches to `inference_net` and cannot reach `vLLM` directly. `LiteLLM` attaches to `inference_net` **only** in NVIDIA mode (never in laptop mode).
* **API-Level Protection Between LiteLLM & vLLM:** `vLLM` requires an internal `--api-key` (`VLLM_INTERNAL_API_KEY`) supplied only by `LiteLLM`.
* **Mutually Exclusive Profiles (Compose Override / Selection):** Use Compose override files (`docker-compose.laptop.yml` vs `docker-compose.nvidia.yml`) or validated startup scripts so `laptop` and `nvidia` can never run together.
* **Model Selection Safeguards:** Never auto-select BF16 or FP8, never assume quantization kernel support, verify exact revision + `vLLM` digest + MTP files, and **stop + propose separately** if `Qwen4` is incompatible (never silently switch models).
* **Text-Only Scope in V1.0 Step 3:** Explicitly configure the official Qwen4/vLLM recipe's **`text_only` configuration** (disabling the vision/multimodal encoder rather than merely restricting API payloads)—do **not** enable image/video multimodal pipelines in Step 3.
* **No Weights Baked Into Images:** Model weights live on persistent host storage and are bind-mounted **read-only (`:ro`)** into the `vllm` container.
* **Verified Offline Runtime:** `vLLM` runs on `inference_net` (`internal: true`) with `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `VLLM_NO_USAGE_STATS=1`, verified by live network/DNS isolation tests.

---

## 2. Step 3 Implementation Scope (10 Tasks)

1. **Step 3.1 — Strict GPU & Model Compatibility Gate:** Evaluate GPU count, VRAM per GPU and total VRAM, GPU architecture/compute capability (Hopper/Blackwell day-one support; do **not** assume H100 80 GB, A100 80 GB, or L40S 48 GB are interchangeable), PCIe bandwidth & NVLink availability, multi-GPU tensor-parallel compatibility, **host RAM available after reserving memory for OS and other services** (N-gram table alone requires `~41 GB` BF16 or `~20.5 GB` FP8), NVMe free space + read/write throughput + download staging space, and FlashInfer/NVFP4/quantization kernel support before selecting the checkpoint (`Qwen/Qwen4-35B-A3B` BF16 = `72.7 GB` vs. `Qwen/Qwen4-35B-A3B-FP8` FP8 = `39.7 GB`).
2. **Step 3.2 — Pin Qwen4-Compatible `vLLM` Image & Dependencies:** Select and pin the official Qwen4-compatible release (`vLLM 0.36.0+ nightly` / `vllm/vllm-openai:qwen4@sha256:<verified-digest>`)—do **not** blindly pin an older generic stable vLLM image. Verify FlashInfer/NVFP4 requirements against the college GPU driver.
3. **Step 3.3 — Pin & Download Exact Model Revision (`scripts/download-model.sh`):** Download an **exact pinned HuggingFace commit/revision** of the selected repository (`Qwen/Qwen4-35B-A3B` or `Qwen/Qwen4-35B-A3B-FP8`, never an unspecified `main`), including file manifest, checksums, tokenizer, config, main weights, and required MTP files into persistent NVMe storage (`VK_MODEL_STORAGE_PATH`).
4. **Step 3.4 — Docker Compose `--profile nvidia` & `inference_net` Isolation:** Add `vllm` under `profiles: ["nvidia"]` attached **only** to `inference_net` (`internal: true`), with GPU reservation, `--shm-size`, `:ro` model mount, `--served-model-name qwen4-35b-a3b`, official **`text_only`** configuration, `--api-key ${VLLM_INTERNAL_API_KEY}`, zero host ports, and `/health` check. Enforce mutually exclusive `laptop`/`nvidia` startup validation.
5. **Step 3.5 — Connect LiteLLM to vLLM (`litellm/config/config.nvidia.yaml`):** Attach `litellm` to `inference_net` (only under `nvidia` or as internal route), mapping `vk-campus-default`, `vk-campus-fast`, and `vk-campus-reasoning` to `openai/qwen4-35b-a3b` at `api_base: http://vllm:8000/v1` with `VLLM_INTERNAL_API_KEY`, `num_retries: 0`, and no silent fallback.
6. **Step 3.6 — Timeout & Payload Alignment:** Benchmark real text-only `Qwen4-35B-A3B` latency and align `vLLM` generation limits, `LiteLLM` upstream timeout, and `FastAPI` read timeout (`LiteLLM timeout < FastAPI read timeout`).
7. **Step 3.7 — End-to-End Text Inference Verification:** Test text chat/generation through `FastAPI → LiteLLM → vLLM → qwen4-35b-a3b`, verifying normalized `GatewayChatResponse`, `usage` token counts, `X-Request-ID`, `max_tokens` clamping, and direct `FastAPI → vLLM` network block.
8. **Step 3.8 — Progressive Concurrency & Resource Benchmarking:** Run progressive concurrency tests (`1 → 2 → 5 → 10`, and `25` only if hardware capacity permits), recording prompt length, generated token count, TTFT, tokens/sec, P50/P95 latency, GPU VRAM, host RAM, KV-cache %, queue time, and failed requests.
9. **Step 3.9 — Preserve Laptop Mock & Step 1+2 Regression:** Ensure `--profile laptop` (`mock_llm`), `./scripts/validate-step1.sh`, and `./scripts/validate-step2.sh` continue passing 100% on Windows Docker Desktop + WSL2.
10. **Step 3.10 — Restart Recovery, Actual Offline Isolation & Documentation:** Verify container restart recovery without re-downloading weights, run actual network/DNS isolation tests from inside `vllm` (confirming external hosts are unreachable), update `docs/linux-deployment.md`, `docs/architecture.md`, and `README.md`, and commit Step 3 separately in Git.

---

## 3. Pre-Deployment Hardware & Model Pinning Matrix

Before pinning `docker-compose.yml` for `--profile nvidia`, verify and record these values on the actual college GPU server:

| Parameter | To Verify on College GPU Server |
| :--- | :--- |
| **GPU Architecture, Count & VRAM** | GPU count, VRAM per GPU & total VRAM, compute capability (Hopper/Blackwell), PCIe/NVLink & tensor-parallel support |
| **Host System RAM & NVMe** | Host RAM available **after OS/service reservation** (`~41 GB` BF16 / `~20.5 GB` FP8 N-gram + headroom) + NVMe space, R/W throughput & staging |
| **NVIDIA Driver & CUDA** | Driver version + `nvidia-container-toolkit` runtime test |
| **vLLM Container Image** | `vllm/vllm-openai:qwen4@sha256:<digest>` (`vLLM 0.36.0+ nightly`, FlashInfer/NVFP4 verified) |
| **Qwen4 Model & Pinned Revision** | `Qwen/Qwen4-35B-A3B` (BF16: `72.7 GB`) or `Qwen/Qwen4-35B-A3B-FP8` (FP8: `39.7 GB`) + exact HF commit hash + checksums + MTP files |
| **Served Model Name & Mode** | `--served-model-name qwen4-35b-a3b` (LiteLLM: `openai/qwen4-35b-a3b`) + official **`text_only`** config |
| **Precision / Quantization** | Selected by hardware audit (`bfloat16` vs `fp8`) + supported kernels |
| **Context & Output Limits** | `--max-model-len` & `max_tokens` cap (text-only) |
| **GPU Memory Utilization** | `--gpu-memory-utilization` (e.g., `0.85`–`0.90`, leaving headroom) |
| **Shared Memory (`shm_size`)** | e.g., `8gb`–`16gb` (required for PyTorch/NCCL/vLLM stability) |

---

## 4. Docker Compose & Network Design (Laptop vs. NVIDIA Separation)

Use Compose override files (`docker-compose.laptop.yml` vs `docker-compose.nvidia.yml`) or equivalent validated selection so `LiteLLM` **never** attaches to `inference_net` in `laptop` mode:

| Component | Laptop Profile (`mock_llm`) | NVIDIA Profile (`vLLM`) | Host Ports |
| :--- | :--- | :--- | :--- |
| `FastAPI` | `edge_net`, `control_net`, `gateway_net` | `edge_net`, `control_net`, `gateway_net` | `127.0.0.1:8000` |
| `LiteLLM` | `gateway_net`, `litellm_db_net` | `gateway_net`, `litellm_db_net`, `inference_net` | **None** |
| `mock_llm` | `gateway_net` (with optional `ollama` demo LLM in `--profile laptop-demo`) | **Disabled** | **None** |
| `vLLM` | **Disabled** | `inference_net` (`internal: true`) | **None** |
| `litellm_db` | `litellm_db_net` | `litellm_db_net` | **None** |
| `postgres`, `redis` | `control_net` | `control_net` | **None** |

### Development vs. Production Validation Matrix
| Test Category | Laptop Mock (`mock_llm`) | College GPU (`vLLM` + `Qwen4`) |
| :--- | :--- | :--- |
| API integration & error normalization | **Yes** | **Yes** |
| Authentication & quotas (Steps 4–6) | **Yes** | **Yes** |
| Gateway routing (`vk-campus-*`) | **Yes** | **Yes** |
| Dashboard integration (Step 7) | **Yes** | **Yes** |
| Real AI responses | **No (simulated)** | **Yes** |
| `Qwen4` inference & GPU VRAM/perf benchmarks | **No** | **Yes** |

---

## 5. Model Alias Mapping (Step 3)

| Model Alias | `--profile laptop` | `--profile nvidia` (Step 3) |
| :--- | :--- | :--- |
| `vk-campus-default` | `mock_llm` | `vLLM` → `Qwen4-35B-A3B` |
| `vk-campus-fast` | `mock_llm` | `vLLM` → `Qwen4-35B-A3B` (or dedicated fast model if provisioned later) |
| `vk-campus-reasoning` | `mock_llm` | `vLLM` → `Qwen4-35B-A3B` (or dedicated reasoning model if provisioned later) |

* **No Silent Fallback:** Unknown or unavailable aliases still fail explicitly.
* **Test Isolation:** `vk-test-*` aliases remain excluded from `LITELLM_GATEWAY_KEY` and are never routed to production `vLLM` via campus keys.

---

## 6. Proposed File Additions & Updates

```text
VK-AI-INFRASTRUCTURE/
├── docker-compose.yml              # Add vllm service (--profile nvidia) & config mount selector
├── .env.example                    # Add VK_MODEL_STORAGE_PATH, VLLM_IMAGE, VLLM_MODEL_PATH, VLLM_MAX_MODEL_LEN
├── litellm/
│   └── config/
│       ├── config.yaml             # Preserved for --profile laptop (mock_llm)
│       └── config.nvidia.yaml      # Routes vk-campus-* to http://vllm:8000/v1
├── llm/
│   └── model-config/
│       └── qwen4-35b-a3b.env.example # Pinned vLLM flags (precision, max-model-len, gpu-mem)
├── scripts/
│   ├── download-model.sh           # Downloads Qwen4-35B-A3B to persistent host storage
│   ├── start-nvidia.sh             # Validates GPU/weights & starts --profile nvidia
│   └── validate-step3.sh           # Verifies vLLM health, real inference, concurrency, offline & port isolation
└── docs/
    ├── architecture.md             # Updated with Step 3 vLLM + Qwen4-35B-A3B
    └── linux-deployment.md         # Full Ubuntu + NVIDIA Container Toolkit + vLLM runbook
```

---

## 7. Strictly Excluded From Step 3 (Do NOT Implement Yet)

* **Step 4:** User registration, login, and College SSO.
* **Step 5:** Tier 1 / Tier 2 user policy engine.
* **Step 6:** Atomic quota reservation, renewable leases, and PostgreSQL transactional outbox.
* **Step 7:** React + TypeScript Admin Dashboard.
* **Step 8:** Prometheus, Grafana, and DCGM Exporter stack.
* **Stage 2 / V2.0:** Qdrant, RAG, Embeddings, MCP agents, Coding Studio, AVer integration, and offline licensing/DRM.

---

## 8. Step 3 Acceptance Criteria (13 Checks)

- [ ] College GPU server verified (`nvidia-smi`, Hopper/Blackwell architecture/VRAM, host RAM + headroom, NVMe, CUDA driver, Docker + NVIDIA Container Toolkit) and exact `Qwen4` checkpoint (`BF16` vs `FP8`) proven.
- [ ] Qwen4-compatible `vLLM` image (`vllm/vllm-openai:qwen4`, `0.36.0+ nightly`) pinned by version + SHA-256 digest.
- [ ] Selected repository (`Qwen/Qwen4-35B-A3B` or `Qwen/Qwen4-35B-A3B-FP8`) pinned by exact HuggingFace commit/revision + checksums + MTP files, stored on persistent host NVMe and mounted `:ro` (not baked into image).
- [ ] `vllm` starts cleanly under `--profile nvidia` (mutually exclusive from `laptop`), uses official **`text_only`** config, exposes **zero** host ports, attaches **only** to `inference_net` (`internal: true`), and requires `VLLM_INTERNAL_API_KEY`.
- [ ] Tested **from inside the running `fastapi` container** that `FastAPI` cannot resolve or reach `vLLM` directly (`FastAPI` stays on `gateway_net`, never `inference_net`; `LiteLLM` bridges both).
- [ ] Actual offline network isolation verified from inside `vllm` (external DNS/outbound calls fail + `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `VLLM_NO_USAGE_STATS=1`).
- [ ] `LiteLLM` connects to `vLLM` (`openai/qwen4-35b-a3b` at `http://vllm:8000/v1`) and routes `vk-campus-default`, `vk-campus-fast`, and `vk-campus-reasoning` (text-only).
- [ ] End-to-end `FastAPI → LiteLLM → vLLM → qwen4-35b-a3b` returns valid normalized completions and token `usage`.
- [ ] Progressive concurrency benchmarks (`1 → 2 → 5 → 10`, `25` if capacity permits) recorded with prompt/output token counts, TTFT, tokens/sec, P50/P95, VRAM, host RAM, and KV-cache %.
- [ ] Container restart recovery verified without re-downloading model weights.
- [ ] Zero keys or sensitive prompts appear in logs.
- [ ] `--profile laptop` (`validate-step1.sh` + `validate-step2.sh`) still passes 100% on Windows WSL2.
- [ ] Documentation (`linux-deployment.md`, `architecture.md`, `README.md`) updated and Step 3 committed separately in Git.

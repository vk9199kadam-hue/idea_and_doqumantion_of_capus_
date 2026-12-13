# VK Campus AI — Track 3B Production GPU Deployment Report

**Report Date:** 2026-12-13  
**Phase:** Step 3 — Track 3B (College Ubuntu GPU Server & vLLM / Qwen4-35B-A3B)  
**Source of Truth:** `VK_STEP3_VLLM_QWEN_IMPLEMENTATION_PLAN.md` & [VK_STEP3_1_HARDWARE_AUDIT_REPORT.md](VK_STEP3_1_HARDWARE_AUDIT_REPORT.md)  
**Operational Status:** **`TRACK 3B BLOCKED — HARDWARE NOT VERIFIED`**

---

## 1. Hardware Gate Determination (Step 3B.1)

Per mandatory Step 3B execution rules, **Track 3B deployment remains strictly blocked** until direct verification is performed on the actual college Ubuntu GPU server:

* **College Ubuntu GPU Server:** **NOT VERIFIED** — No SSH credentials, server telemetry, `nvidia-smi`, host RAM, NVMe `df -hT` / throughput, NVIDIA Container Toolkit (`nvidia-ctk`), or `docker run --rm --gpus all <cuda-image> nvidia-smi` outputs exist in this environment.
* **Local Development Laptop (Audited Reference):** **INCOMPATIBLE** — `NVIDIA GeForce GTX 1050 Ti` (`4,096 MiB` VRAM, Pascal CC `6.1`, CUDA `11.6`), `15.88 GB` total system RAM, no NVIDIA Container Toolkit inside Docker Desktop. Cannot host `Qwen/Qwen4-35B-A3B` BF16 (`~72.7 GB` weights / `~41 GB` N-gram host RAM) or FP8 (`~39.7 GB` weights / `~20.5 GB` N-gram host RAM).

---

## 2. Staged Architecture Blueprints (Untested on GPU Hardware)

While production execution is blocked, the pluggable infrastructure skeletons have been staged and validated syntactically against `docker compose ... --profile nvidia config` without activating `vllm` or pinning unverified GPU flags:

| Artifact | Purpose | Enforcement / Gate Status |
| :--- | :--- | :--- |
| `docker-compose.yml` (`inference_net`) | Declares internal-only bridge `inference_net` (`internal: true`) | Verified (`nvidia` config resolves `internal: true`; FastAPI never joins `inference_net`) |
| `docker-compose.nvidia.yml` | Defines `vllm` on `inference_net` only (no host ports, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, read-only weights mount, separate cache volume, internal `VLLM_API_KEY`) and bridges `litellm` across `gateway_net`, `litellm_db_net`, and `inference_net`; hard-restricts `ALLOWED_GATEWAY_MODELS` to the 3 campus aliases | **NOT DEPLOYED / NOT TESTED** (syntactically validated; image `@sha256` digest & model flags explicitly left to pin after Step 3B.1/3B.3 hardware verification) |
| `litellm/config/config.nvidia.yaml` | Routes `vk-campus-default`, `vk-campus-fast` (`reasoning_effort: "low"`), and `vk-campus-reasoning` (`reasoning_effort: "high"`) to `http://vllm:8000/v1`; completely omits `vk-demo-qwen35` and `vk-test-*`; enforces `num_retries: 0` & `fallbacks: []` | Validated by `validate-step3.sh` schema/security checks (`PASS`); live vLLM routing **BLOCKED** |
| `scripts/start-nvidia.sh` | Rejects `laptop`/`laptop-demo` combinations (`CLI` & `COMPOSE_PROFILES`), requires `nvidia-smi` + `nvidia-ctk`, and enforces `VK_STEP3B_HARDWARE_APPROVED=true` hardware gate | Gate rejection verified (`PASS`); live GPU execution **BLOCKED** |

---

## 3. Track 3B Acceptance Status Matrix

| Stage | Description | Status |
| :--- | :--- | :--- |
| 3B.1 | College Ubuntu GPU server hardware audit (GPU/VRAM/CC, Host RAM N-gram budget, NVMe, CUDA, `nvidia-ctk`, GPU container test) | **BLOCKED** (`NOT VERIFIED`) |
| 3B.2 | `Qwen4-35B-A3B` BF16 vs FP8 checkpoint selection & revision approval | **BLOCKED** |
| 3B.3 | `vllm/vllm-openai:qwen4` digest pinning & tokenizer/MTP/remote-code review | **BLOCKED** |
| 3B.4 | Text-only (`--language-model-only`), reasoning/tool parser & KV-cache dtype flag verification | **NOT TESTED** |
| 3B.5–3B.6 | Live `FastAPI -> LiteLLM -> vLLM` deployment on `inference_net` | **NOT TESTED** |
| 3B.7 | Progressive concurrency benchmarks (`1 -> 2 -> 5 -> 10 -> 25`) | **NOT TESTED** |
| 3B.8 | Live offline (`HF_HUB_OFFLINE=1`, DNS block, restart recovery) inside running `vllm` container | **NOT TESTED** |

---

## 4. Required Unblock Criteria

To authorize Track 3B execution, provide verified command outputs from the **college Ubuntu GPU server**:
1. `nvidia-smi` and `nvidia-smi --query-gpu=name,compute_cap,memory.total --format=csv`
2. `free -h` and `nvidia-smi topo -m`
3. `df -hT` and sequential NVMe read/write throughput on target model storage path
4. `docker --version`, `docker compose version`, `nvidia-ctk --version`, and `docker run --rm --gpus all <compatible-cuda-image> nvidia-smi`

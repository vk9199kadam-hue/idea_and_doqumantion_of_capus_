# VK Campus AI — Track 3A Laptop Dual-Backend Acceptance Report

**Report Date:** 2026-12-13  
**Phase:** Step 3 — Track 3A (Laptop Dual-Backend Readiness)  
**Source of Truth:** `VK_STEP3_VLLM_QWEN_IMPLEMENTATION_PLAN.md`  
**Base Git Commit (`main` & `origin/main`):** `4a8a720f57677fb7b69e9a8437acef90ecc45d3e`  
**Preserved Ancestor Baselines:** Step 1 (`eb4f75c46ca134a4710e07265d362a42319b88b4`), Step 2 (`a35beec0641163bef3efa4d9d270dace9e8d7e11`), Step 2 Subtree Integration (`3b8b423e13b4fd7717343d9eb0fa07e429ba74bf`)  
**Track 3A Working Tree State:** Implemented and verified on laptop; uncommitted pending separate commit/push authorization.

---

## 1. Environment & Pinned Image / Model Identifiers

* **Host OS:** Windows 11 Home Single Language (`10.0.22631`, 64-bit) with WSL2 (`Ubuntu`, `7.7 GiB` VM RAM, `2.0 GiB` swap)
* **Host Hardware:** Intel Core i7-7700HQ, `15.88 GB` physical RAM, NVIDIA GeForce GTX 1050 Ti (`4,096 MiB` VRAM, CUDA `11.6`, driver `512.78`), NVMe `C:\` (`256 GB`) + SATA 1 TB HDD `D:\` (`D:\DockerData` virtual disk)
* **Docker Engine / Compose:** Docker `29.10.1` (`DefaultRuntime=runc`, no NVIDIA Container Toolkit in Docker Desktop), Docker Compose `v5.8.1`
* **Container Images:**
  * `fastapi`: local build from `python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` (manifest list `sha256:6b38e9baf8fe4ccdc1154c413bb26b05f7478fff73568711eec730f668a33d4b`, non-root uid `999`)
  * `litellm`: `ghcr.io/berriai/litellm:main-stable@sha256:81d3e9bd0f7f2009b8da0fcf2c047f8b83b1dabbd040e62db613cb43ea597bed` (`litellm 1.113.4`)
  * `mock_llm`: local build from `python:3.12-slim` (manifest list `sha256:c9686a0fa69aee2416fbc4cfe78a0a1d30487da16b8e7f189ad1dabde9b2619a`)
  * `ollama`: `ollama/ollama:0.40.22@sha256:d7edb5650ebf7affccf385e66c64dd65c73bb4d49b8d56f9d1250f5873ffcc06`
  * `postgres` & `litellm_db`: `postgres:16-alpine@sha256:38fc304aa5b136f221507ef048367b45c83eb46f171b72bb944de128966a79d6`
  * `redis`: `redis:7-alpine@sha256:6ab0b6e7381779332f97b8ca76193e45b0756f38d4c0dcda72dbb3c32061ab99`
* **Pinned Ollama Demo Model:**
  * Tag: `qwen3.5:2b`
  * Ollama Model ID: `0689d44085e0` (`2.7 GB` volume size)
  * Architecture / Parameters / Quantization: `qwen35`, `1.9B` LLM + `331.42M` `clip` projector, `Q8_0`
  * Thinking Capability: `false, true` (`default: true`)
  * Model Blobs: LLM `sha256-e8bf47d40c5ba68baf8f3e503ee36710da6e8641cb0a670a508cff5b3f0cfbf7` (`1908.35 MiB` CPU buffer), `mmproj` `sha256-5ddf560e34046fd958b2576324f2a9b57d70f297afe6526958d60a23f3bfc20b` (`640.25 MiB`)
  * Configured Runtime Bounds: `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_CONTEXT_LENGTH=4096`, `OLLAMA_KEEP_ALIVE=10m`, `mem_limit: 4608m`, zero published host ports.

---

## 2. Track 3A Acceptance Test Matrix (All 21 Required Checks)

Executed end-to-end via `./scripts/validate-step3.sh` in Ubuntu WSL2:

| # | Acceptance Criterion | Evidence / Observed Result | Status |
| :--- | :--- | :--- | :--- |
| 1 | Laptop stack startup | `./scripts/start-laptop.sh --with-demo` brought all 7 services (`postgres`, `redis`, `fastapi`, `litellm_db`, `litellm`, `mock_llm`, `ollama`) to `healthy` and passed Alembic `upgrade head` + `/health/ready`. | **PASS** |
| 2 | Mock backend health | `mock_llm` healthy on `gateway_net`; `/_test/stats` & `/health` verified. | **PASS** |
| 3 | Ollama health (separate from model readiness) | `test_ollama_service_health_separate_from_exact_model_readiness` verified `/api/version` & `/api/tags` (`200 OK`) independently. | **PASS** |
| 4 | Exact model readiness | `ollama list`, `ollama show qwen3.5:2b`, and `/api/show` verified `qwen3.5:2b` (`architecture=qwen35`, `Q8_0`, `0689d44085e0`) inside `vk_ollama_data`. | **PASS** |
| 5 | Missing model behavior | `test_missing_ollama_model_reports_not_ready_without_silent_download` verified missing tag returns `404 not found` without downloading weights or contacting `mock_llm`. | **PASS** |
| 6 | Model unavailable behavior | `test_ollama_stopped_returns_503_with_zero_fallback` stopped `ollama` container; `vk-demo-qwen35` returned `503 gateway_unavailable` and `mock_llm` hit count remained `0` (`{}`), then `ollama` restored `healthy`. | **PASS** |
| 7 | Campus alias routing | `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` routed exclusively to `mock_llm`. | **PASS** |
| 8 | Demo alias routing | `vk-demo-qwen35` routed through `FastAPI -> LiteLLM -> Ollama qwen3.5:2b` returning real non-mock model completion and usage counts. | **PASS** |
| 9 | Simultaneous Mock + Ollama requests | `test_dual_backend_simultaneous_mock_and_ollama_routing` executed all 3 campus aliases and `vk-demo-qwen35` concurrently via `asyncio.gather` with exact 1:1 mock stats (`{default: 1, fast: 1, reasoning: 1}`) and real Ollama output. | **PASS** |
| 10 | No silent fallback | `fallbacks: []`, `context_window_fallbacks: []`, `content_policy_fallbacks: []`, `num_retries: 0` verified in LiteLLM config; stopped Ollama produced zero `mock_llm` invocations. | **PASS** |
| 11 | API-key isolation | Persistent FastAPI env excludes `LITELLM_ADMIN_KEY` and `LITELLM_TEST_KEY`; production virtual-key probe rejected `vk-demo-qwen35` with `HTTP 403`; FastAPI production allowlist rejected `vk-demo-qwen35` with `400 invalid_model` prior to network I/O; wildcards stripped. | **PASS** |
| 12 | Test-key restrictions | `LITELLM_TEST_KEY` rejected with `HTTP 403` on both `vk-campus-default` and `vk-demo-qwen35`; allowed only on `vk-test-*`. | **PASS** |
| 13 | Admin-key restrictions | `LITELLM_ADMIN_KEY` confirmed absent from `fastapi` container environment (`test_credential_isolation_and_test_key_rejects_demo_and_campus` + stage `[4/9]`). | **PASS** |
| 14 | Reasoning configuration | `reasoning_effort` pass-through verified (`none` suppresses thinking; `low` populates `reasoning_content` + `content`); `config.nvidia.yaml` enforces `low` on `vk-campus-fast` and `high` on `vk-campus-reasoning`. | **PASS** |
| 15 | Token accounting | Unit (`test_reasoning_effort_forwarded_and_reasoning_tokens_not_double_counted`) and live Ollama (`test_ollama_reasoning_effort_low_live_accounting`) verified `reasoning_tokens` is never double-counted in `completion_tokens` or `total_tokens`. | **PASS** |
| 16 | Resource measurements | Recorded real CPU-first metrics across `ollama ps`, `docker stats`, `free -h`, `nvidia-smi`, and Windows RAM (Section 3). | **PASS** |
| 17 | Profile conflict rejection | All 7 invalid invocations rejected cleanly (`--nvidia`, `COMPOSE_PROFILES=laptop,nvidia`, `laptop,laptop-demo,nvidia`, `start-nvidia.sh --laptop/--with-demo`, `laptop-demo,nvidia`, unapproved hardware gate). | **PASS** |
| 18 | Step 1 regression tests | `./scripts/validate-step1.sh` passed (`11 passed, 8 skipped in 1.86s`, `/health*` 200 OK, Alembic `upgrade head`, non-root uid `999`). | **PASS** |
| 19 | Step 2 regression tests | `./scripts/validate-step2.sh` passed (`19 passed in 47.86s`, `0` failed, `0` skipped). | **PASS** |
| 20 | Network isolation | `control_net`, `gateway_net`, `litellm_db_net` (`Internal=true` live) + `inference_net` (`internal: true` in `nvidia` Compose config); `ollama` strictly on `gateway_net`; zero host ports on all 6 internal containers; `fastapi` bound `127.0.0.1:8000`. | **PASS** |
| 21 | Secret & prompt leakage checks | Log hygiene scan (`[9/9]`) verified zero API keys or secret prompt canaries in container logs. | **PASS** |

---

## 3. Observed Resource & Performance Measurements (CPU-First Laptop)

| Metric | Measured Value | Notes |
| :--- | :--- | :--- |
| Processor / Execution Mode | `100% CPU` (`llamacpp`, `0` GPU layers offloaded) | Docker Desktop has no NVIDIA runtime (`DefaultRuntime=runc`); GTX 1050 Ti stayed at `0 MiB / 4096 MiB` VRAM, `1%` util |
| Cold Weight Load (`load_duration`) | `154.00 s` | Reading `1908 MiB` model + `640 MiB` `mmproj` (`--load-mode none`) from `D:\DockerData` on SATA 1 TB HDD (`ST1000LM049`) |
| Prompt Eval Speed (warm) | `~20.1 tok/s` (`14` tokens in `0.695 s`) | Measured directly against `/api/chat` |
| Generation Speed (warm) | `~9.35 tok/s` (`8` tokens in `0.855 s`) | Matches ~`5–9 tok/s` end-to-end across LiteLLM |
| Warm Non-Streaming (`reasoning_effort=none`) | `5.78 s` | `content="OK_QWEN35"`, `prompt=22`, `completion=7`, `total=29` |
| Warm Streaming (`reasoning_effort=none`) | `ttft=3.23 s`, `total=8.09 s` (`27` chunks) | `completion_tokens=31`, `reasoning_tokens=0`, `text_tokens=31`, `total_tokens=51` |
| Warm Thinking (`reasoning_effort=low`, `max_tokens=512`) | `30.05 s` | `content="Four"` + `reasoning_content` (`prompt=22`, `completion=271`, `total=293`) |
| Container Memory (`ollama-1` loaded) | `3.462 GiB / 4.5 GiB` (`76.92%`) | `CPU 267%–364.8%` active; `251.9 MiB` when idle |
| Supporting Containers RAM | `litellm` `757.5 MiB`, `fastapi` `54.97 MiB`, `mock_llm` `35.57 MiB`, `litellm_db` `38.99 MiB`, `postgres` `27.89 MiB`, `redis` `13.04 MiB` | `OOMKilled=false`, `RestartCount=0` |
| WSL2 / Windows Host RAM | WSL2 `used 4.8Gi / 7.7Gi` (`256Mi` swap); Windows free RAM `0.68–1.63 GB / 15.88 GB` | Earlier heavy concurrent load while aborting `120s` cold requests dropped Windows free RAM to `0.94 GB` and caused one transient `Wsl/Service/WSAETIMEDOUT` |

---

## 4. Known Laptop Limitations

1. **Cold Load Latency (~2.5 minutes):** Because `D:\DockerData` resides on a 1 TB SATA HDD and Ollama disables `mmap` on CPU, first-ever load after container start takes `~154 s`. Timeout settings (`vk-demo-qwen35: 240s` in `config.yaml`, `LITELLM_READ_TIMEOUT_SECONDS=240.0` in `.env`, and `OLLAMA_KEEP_ALIVE=10m`) absorb this cleanly without altering `45 s` `vk-test-timeout`.
2. **Default Thinking Chain Length:** `qwen3.5:2b` defaults to `thinking: true`. Callers using low `max_tokens` (e.g., `< 128`) without `reasoning_effort="none"` may exhaust `max_tokens` inside `reasoning_content` (`finish_reason="length"`).
3. **Not Production GPU Capacity:** Track 3A validates gateway pluggability, routing, allowlists, and token/reasoning semantics on a laptop only. It does **not** establish readiness for `Qwen4-35B-A3B` on the college server.

---

## 5. Final Track 3A Decision

* **Track 3A Status:** **PASS / ACCEPTED** (All 21 acceptance checks executed and passed on laptop dual-backend stack.)

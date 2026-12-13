# Windows Development Guide (Docker Desktop + WSL2)

## Prerequisites

* Windows 10/11 64-bit with **WSL2** enabled (`wsl --status`).
* **Docker Desktop** configured with **Use the WSL 2 based engine**.
* **Disk Space:** Ensure Docker Desktop's disk image location points to a drive with sufficient free space (e.g., `D:\DockerData`).
* **Git Line Endings:** `.gitattributes` enforces `eol=lf` on all `*.sh` files.

## Running & Validating Laptop Modes (WSL2 Ubuntu)

```bash
cp .env.example .env

# Option A: Fast deterministic Step 1 + Step 2 mode (mock_llm only)
./scripts/start-laptop.sh
./scripts/provision-litellm-keys.sh --laptop
./scripts/start-laptop.sh
./scripts/validate-step1.sh
./scripts/validate-step2.sh

# Option B: Track 3A dual-backend mode (mock_llm + Ollama qwen3.5:2b on CPU)
./scripts/pull-demo-model.sh
./scripts/start-laptop.sh --with-demo
./scripts/provision-litellm-keys.sh --laptop
./scripts/start-laptop.sh --with-demo
./scripts/validate-step3.sh

./scripts/stop-laptop.sh
```

## Profile Mutual Exclusion Rules

* **Allowed:** `laptop` alone, or `laptop` + `laptop-demo` (`--with-demo`).
* **Rejected:** Any combination of `laptop` / `laptop-demo` with `nvidia` (validated across both CLI flags and `COMPOSE_PROFILES`).

## Hardware Notes (`qwen3.5:2b` CPU-First Demo)

* Docker Desktop on Windows without NVIDIA Container Toolkit runs Ollama inside WSL2 on CPU (`mem_limit: 4608m`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_CONTEXT_LENGTH=4096`).
* Cold loading `qwen3.5:2b` (`1.9 GB` weights + `640 MiB` vision projector) from a SATA HDD WSL2 virtual disk takes ~2.5 minutes (`154s` measured), after which warm replies complete in ~`5–15s` (`OLLAMA_KEEP_ALIVE=10m`).
* This laptop demo validates gateway architecture; local laptop hardware (`4 GB` GTX 1050 Ti, `15.88 GB` RAM) cannot run production `Qwen4-35B-A3B`.

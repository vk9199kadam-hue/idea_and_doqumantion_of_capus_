# Linux Server Deployment Guide (Track 3B GPU Target — HARDWARE-GATED)

> **Status:** `TRACK 3B BLOCKED — HARDWARE NOT VERIFIED`.
> Do **not** run `./scripts/start-nvidia.sh` on unverified hardware or laptops. The `nvidia` profile is strictly gated until Step 3B.1 hardware checks pass on the actual college Ubuntu GPU server (see [VK_STEP3_1_HARDWARE_AUDIT_REPORT.md](VK_STEP3_1_HARDWARE_AUDIT_REPORT.md) and [VK_STEP3B_GPU_DEPLOYMENT_REPORT.md](VK_STEP3B_GPU_DEPLOYMENT_REPORT.md)).

## Required College Server Prerequisites (Must Be Audited Before Track 3B)

* Ubuntu Server 22.04 LTS or 24.04 LTS
* Verified NVIDIA GPU(s), VRAM, compute capability, host RAM (N-gram headroom), and NVMe space matching Qwen4-35B-A3B (`BF16` or `FP8`)
* Compatible NVIDIA driver + CUDA runtime (`nvidia-smi`)
* Docker Engine + Docker Compose v2 plugin
* NVIDIA Container Toolkit (`nvidia-ctk`) + passing `docker run --rm --gpus all <cuda-image> nvidia-smi`
* Root-owned `0600` `.env` (never committed to Git) with production-only allowlist (`ALLOWED_GATEWAY_MODELS=vk-campus-default,vk-campus-fast,vk-campus-reasoning`)

## Pre-GPU Validation on Ubuntu (Step 1–2 Baseline Only)

```bash
chmod 600 .env
./scripts/start-laptop.sh
./scripts/provision-litellm-keys.sh --laptop
./scripts/validate-step1.sh
./scripts/validate-step2.sh
```

## Staged Track 3B Production Activation Flow (Do Not Run Until Hardware Approved)

1. Complete Step 3B.1 hardware audit and select BF16 vs FP8 checkpoint.
2. Pin immutable `vllm/vllm-openai:qwen4@sha256:...` digest, model/tokenizer/MTP revisions, and verified CLI flags in `docker-compose.nvidia.yml` + `litellm/config/config.nvidia.yaml`.
3. Provision production virtual keys (`./scripts/provision-litellm-keys.sh --prod`) excluding `vk-demo-qwen35`.
4. After explicit Step 3B authorization (`VK_STEP3B_HARDWARE_APPROVED=true`), start exclusively via `./scripts/start-nvidia.sh`.

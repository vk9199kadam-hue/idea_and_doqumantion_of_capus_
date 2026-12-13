# VK Campus AI — Step 3.1 Hardware Compatibility Audit Report

**Audit Date:** 2026-12-13  
**Phase:** Step 3.1 — Strict GPU & Model Compatibility Audit Gate  
**Source of Truth:** [VK_STEP3_VLLM_QWEN_IMPLEMENTATION_PLAN.md](../../idea_and_doqumantion_of_capus_/VK_STEP3_VLLM_QWEN_IMPLEMENTATION_PLAN.md)  
**Git Baseline Preserved:** Step 1 (`eb4f75c`), Step 2 (`a35beec`) — zero code, config, or Git changes made.

---

## 1. Audited Environments & Scope Clarification

* **Target Production Server (College Ubuntu GPU Server):** **NOT REACHABLE / UNAVAILABLE** from this session (no SSH access, remote host details, or server command outputs were available on this machine). Per Step 3.1 stop conditions, all college GPU server checks are marked **`NOT VERIFIED`**.
* **Local Machine Inspected (Primary Development Laptop):** Microsoft Windows 11 Home Single Language (`10.0.22631` 64-bit) with WSL2 (`Ubuntu` v2) and Docker Desktop (`29.10.1` / Compose `v5.8.1`). Local hardware facts were collected read-only to confirm whether any local GPU/CUDA runtime could support Step 3 (`vLLM` + `Qwen4-35B-A3B`)—confirmed **INCOMPATIBLE** as expected for a `--profile laptop` dev machine.

---

## 2. Hardware Audit Results (College GPU Server vs. Local Laptop)

| # | Audit Area | College Ubuntu GPU Server (Target) | Local Windows 11 Laptop (Observed) |
| :--- | :--- | :--- | :--- |
| 1 | **GPU (`nvidia-smi`, model, arch, compute cap, VRAM, count)** | **NOT VERIFIED** (no access to server) | `NVIDIA GeForce GTX 1050 Ti` (1 GPU, **4,096 MiB / 4 GB VRAM**, Pascal CC `6.1`, `0%` util) + `Intel(R) HD Graphics 630` (`1 GB`). **INCOMPATIBLE** for Qwen4-35B-A3B. |
| 2 | **Host RAM (total, available, swap)** | **NOT VERIFIED** | `15.88 GB` total physical RAM (`4.61 GB` currently free). **INCOMPATIBLE** against Qwen4 host N-gram memory (~`41 GB` BF16 / ~`20.5 GB` FP8 + headroom). |
| 3 | **NVMe / Storage (capacity, FS, mount, throughput)** | **NOT VERIFIED** | `C:` `23.05 GB` free, `D:` `703.51 GB` free (NTFS; throughput not benchmarked). |
| 4 | **NVIDIA Driver & CUDA Compatibility** | **NOT VERIFIED** | Windows driver `512.78` (`NVIDIA-SMI 510.73.01` in WSL2, **CUDA `11.6`**). Too old for modern `vLLM` / `FlashInfer` / `FP8` kernels. |
| 5 | **Docker Engine & Compose** | **NOT VERIFIED** | Docker `29.10.1` (`OSType=linux`, `DefaultRuntime=runc`), Docker Compose `v5.8.1` (**PASS** for `--profile laptop`). |
| 6 | **NVIDIA Container Toolkit (`nvidia-ctk`)** | **NOT VERIFIED** | Not installed (`Runtimes` shows `io.containerd.runc.v2` and `runc` only; no `nvidia` runtime). |
| 7 | **GPU Container Runtime Test (`docker run --rm --gpus all ...`)** | **NOT VERIFIED** | **NOT EXECUTED** (no `nvidia` runtime on Docker Desktop and local CUDA `11.6` / 4 GB GPU cannot host Qwen4). |

### Observed Local Command Outputs
* `Get-CimInstance Win32_OperatingSystem`: `Microsoft Windows 11 Home Single Language | 10.0.22631 | 64-bit`
* `wsl -d Ubuntu -e bash -c "/usr/lib/wsl/lib/nvidia-smi"`:
  ```text
  NVIDIA-SMI 510.73.01    Driver Version: 512.78       CUDA Version: 11.6
  0  NVIDIA GeForce GTX 1050 Ti ... | 0MiB / 4096MiB | 0% Default
  ```
* `Get-CimInstance Win32_ComputerSystem`: `TotalRAM_GB: 15.88` (`FreeRAM_GB: 4.61`)
* `docker --version` / `docker compose version`: `Docker version 29.10.1, build c48360f` / `Docker Compose version v5.8.1`
* `docker info`: `Runtimes={"io.containerd.runc.v2":..., "runc":...}`, `DefaultRuntime=runc`

---

## 3. Qwen4-35B-A3B Hardware Compatibility Assessment (BF16 & FP8 Separately)

Read-only Hugging Face API metadata (`?blobs=true`) was inspected for repository sizing (no weights downloaded and no revision pinned in project files):

* **`Qwen/Qwen4-35B-A3B` (BF16 Checkpoint):**
  * **Planned GPU Weight Size:** `~72.7 GB` GPU weights; full Hugging Face repository contains `55` files totaling **`105.87 GB`** on disk (including auxiliary/MTP shards).
  * **Host RAM N-Gram Requirement:** `~41 GB` just for the host-side N-gram table, plus Python/vLLM/OS runtime headroom (practically requiring `>= 64–96+ GB` host RAM).
  * **GPU Architecture & VRAM Need:** Does **not** fit on 48 GB GPUs (L40S) or comfortably with usable KV cache on single 80 GB GPUs (H100/A100 80 GB leaves `< 7.3 GB` before activations/CUDA graphs); targets higher-VRAM Hopper/Blackwell nodes (e.g., H200 `141 GB` or multi-GPU tensor parallel).
  * **College Server Assessment:** **NOT VERIFIED** (server hardware unavailable).
  * **Local Laptop Assessment:** **INCOMPATIBLE** (4 GB VRAM, 15.88 GB RAM, CUDA 11.6).

* **`Qwen/Qwen4-35B-A3B-FP8` (FP8 Checkpoint):**
  * **Planned GPU Weight Size:** `~39.7 GB` GPU weights; full Hugging Face repository contains `55` files totaling **`56.07 GB`** on disk.
  * **Host RAM N-Gram Requirement:** `~20.5 GB` for the host-side N-gram table, plus vLLM/OS runtime headroom (practically requiring `>= 48–64 GB` host RAM).
  * **GPU Architecture & Kernel Need:** Requires native FP8 / Hopper (`SM 9.0`, e.g., H100/H200) or Blackwell (`SM 10.0`) compute capability and compatible CUDA (`12.x+`) / FlashInfer kernels. Cannot be assumed to run natively on A100 (`SM 8.0`, lacks native FP8 tensor cores) without explicit recipe verification.
  * **College Server Assessment:** **NOT VERIFIED** (server hardware unavailable).
  * **Local Laptop Assessment:** **INCOMPATIBLE** (Pascal CC `6.1` / 4 GB VRAM, 15.88 GB RAM, CUDA 11.6).

*(Note: Neither BF16 nor FP8 has been selected or configured, in strict compliance with Step 3.1 restrictions.)*

---

## 4. Missing Information & Unresolved Risks

To complete Step 3.1, the following verified outputs must be collected directly on the **college Ubuntu GPU server**:
1. `nvidia-smi` and `nvidia-smi --query-gpu=name,compute_cap,memory.total --format=csv` (exact GPU count, model, Hopper/Blackwell compute capability, and VRAM).
2. `free -h` and `cat /proc/meminfo | head -n 5` (total/available host RAM and swap against `~41 GB` BF16 / `~20.5 GB` FP8 N-gram table + runtime headroom).
3. `df -hT` and NVMe throughput (`fio` or `dd` sequential read test) on the target `VK_MODEL_STORAGE_PATH` mount point (must comfortably hold `56–106+ GB` weights plus OS/Docker images).
4. Host PCIe / NVLink topology (`nvidia-smi topo -m`) for GPU-to-host / multi-GPU bandwidth.
5. `docker --version`, `docker compose version`, `nvidia-ctk --version`, and `/etc/docker/daemon.json`.
6. Successful live execution of `docker run --rm --gpus all <driver-compatible-cuda-image> nvidia-smi` on the Ubuntu server.
7. Confirmation of exact `vllm/vllm-openai:qwen4` CUDA / driver minimum version requirement against the server's installed NVIDIA driver.

---

## 5. Final Verdict & Step 3.2 Authorization Recommendation

* **Final Step 3.1 Verdict:** **INCOMPLETE**  
  *(College Ubuntu GPU server checks are `NOT VERIFIED` because the target GPU server is inaccessible from this Windows 11 laptop; local laptop hardware is confirmed `INCOMPATIBLE` for Qwen4-35B-A3B.)*
* **Recommendation on Step 3.2 Authorization:** **DO NOT AUTHORIZE Step 3.2 yet.**  
  Step 3.2 (pinning the Qwen4-compatible `vLLM` image, selecting BF16 vs. FP8, and configuring `--profile nvidia`) must wait until the audit commands above are executed on the actual college Ubuntu GPU server and Step 3.1 achieves a **PASS** verdict.

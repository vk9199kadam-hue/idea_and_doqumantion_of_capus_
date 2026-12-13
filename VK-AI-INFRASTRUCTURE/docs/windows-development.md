# Windows Development Guide (Docker Desktop + WSL2)

## Prerequisites

* Windows 10/11 64-bit with **WSL2** enabled (`wsl --status`).
* **Docker Desktop** configured with **Use the WSL 2 based engine**.
* **Disk Space:** Ensure Docker Desktop's disk image location (Settings → VM resources → Disk image location) points to a drive with sufficient free space (e.g., `D:\DockerData`).
* **Git Line Endings:** `.gitattributes` enforces `eol=lf` on all `*.sh` files so Linux init and helper scripts never fail with CRLF errors inside containers.

## Running & Validating Step 1 (PowerShell)

```powershell
Copy-Item .env.example .env
docker compose --profile laptop config
docker compose --profile laptop up -d --build --wait
```

Helper bash scripts in `scripts/` (`start-laptop.sh`, `stop-laptop.sh`, `validate-step1.sh`) can also be executed directly from WSL2 Ubuntu or Git Bash:

```bash
./scripts/start-laptop.sh
./scripts/validate-step1.sh
./scripts/stop-laptop.sh
```

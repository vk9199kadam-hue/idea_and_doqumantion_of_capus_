"""H4 Operations Automation test suite (H4.1 - H4.5)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def make_executable(path: Path, content: str) -> Path:
    path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


def create_valid_env_content(
    *,
    app_env: str = "production",
    auth_cookie_secure: str = "true",
    frontend_origins: str = "https://ai.campus.example",
    allowed_models: str = "vk-campus-default,vk-campus-fast,vk-campus-reasoning",
    weak_hmac: bool = False,
    vllm_key: str = "strong-vllm-api-key-0123456789abcdef0123456789",
) -> str:
    s1 = "strong-pg-pass-0123456789abcdef0123456789abcdef"
    s2 = "strong-mig-pass-0123456789abcdef0123456789abcdef"
    s3 = "strong-app-pass-0123456789abcdef0123456789abcdef"
    s4 = "strong-redis-pass-0123456789abcdef0123456789abc"
    s5 = "strong-litellm-db-0123456789abcdef0123456789abc"
    s6 = "sk-vk-admin-0123456789abcdef0123456789abcdef0123"
    s7 = "sk-vk-salt-0123456789abcdef0123456789abcdef01234"
    s8 = "strong-jwt-secret-0123456789abcdef0123456789abc"
    s9 = "strong-csrf-secret-0123456789abcdef0123456789ab"
    hmac = "placeholder_short" if weak_hmac else "strong-hmac-secret-0123456789abcdef0123456789ab"
    return textwrap.dedent(
        f"""
        APP_NAME="VK AI Control Plane"
        APP_ENV={app_env}
        AUTH_COOKIE_SECURE={auth_cookie_secure}
        ENABLE_DEV_GATEWAY_ROUTE=false
        FRONTEND_ORIGINS={frontend_origins}
        POSTGRES_DB=vk_ai_db
        POSTGRES_TEST_DB=vk_ai_test
        POSTGRES_USER=vk_postgres_admin
        POSTGRES_PASSWORD={s1}
        VK_DB_MIGRATION_USER=vk_migrator
        VK_DB_MIGRATION_PASSWORD={s2}
        VK_DB_APP_USER=vk_app_user
        VK_DB_APP_PASSWORD={s3}
        DATABASE_URL=postgresql+psycopg://vk_app_user:{s3}@postgres:5432/vk_ai_db
        MIGRATION_DATABASE_URL=postgresql+psycopg://vk_migrator:{s2}@postgres:5432/vk_ai_db
        TEST_DATABASE_URL=postgresql+psycopg://vk_migrator:{s2}@postgres:5432/vk_ai_test
        REDIS_PASSWORD={s4}
        REDIS_URL=redis://:{s4}@redis:6379/0
        LITELLM_DB_NAME=litellm_db
        LITELLM_DB_USER=litellm_user
        LITELLM_DB_PASSWORD={s5}
        LITELLM_DATABASE_URL=postgresql://litellm_user:{s5}@litellm_db:5432/litellm_db
        LITELLM_ADMIN_KEY={s6}
        LITELLM_SALT_KEY={s7}
        JWT_SECRET_KEY={s8}
        CSRF_SECRET_KEY={s9}
        API_KEY_HMAC_SECRET={hmac}
        ALLOWED_GATEWAY_MODELS={allowed_models}
        POSTGRES_EXPORTER_PASSWORD=strong-mon-secret-0123456789abcdef
        GRAFANA_ADMIN_PASSWORD=strong-grafana-pass-0123456789abcdef
        VLLM_API_KEY={vllm_key}
        """
    ).strip() + "\n"


def generate_self_signed_cert(cert_dir: Path) -> tuple[Path, Path]:
    cert_path = cert_dir / "fullchain.pem"
    key_path = cert_dir / "privkey.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "30",
            "-subj",
            "/CN=ai.campus.example",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    key_path.chmod(0o600)
    cert_path.chmod(0o644)
    return cert_path, key_path


class TestH41InstallProd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vk_h41_test_"))
        self.shim_bin = self.tmp / "bin"
        self.shim_bin.mkdir()
        self.os_release_2404 = self.tmp / "os-release-2404"
        self.os_release_2404.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
        self.os_release_2204 = self.tmp / "os-release-2204"
        self.os_release_2204.write_text('ID=ubuntu\nVERSION_ID="22.04"\n', encoding="utf-8")
        self.meminfo_ok = self.tmp / "meminfo_ok"
        self.meminfo_ok.write_text("MemTotal:       16384000 kB\n", encoding="utf-8")
        self.cert_path, self.key_path = generate_self_signed_cert(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _base_env(self, *, extra_path: Path | None = None) -> dict[str, str]:
        env = os.environ.copy()
        path_prefix = str(extra_path) if extra_path else str(self.shim_bin)
        env["PATH"] = f"{path_prefix}:{env.get('PATH', '')}"
        env["VK_OS_RELEASE_FILE"] = str(self.os_release_2404)
        env["VK_MEMINFO_FILE"] = str(self.meminfo_ok)
        env["VK_MIN_CPU_CORES"] = "1"
        env["VK_MIN_RAM_MB"] = "1024"
        env["VK_MIN_DISK_MB"] = "100"
        return env

    def _run_install(self, args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPTS_DIR / "install-prod.sh"), *args],
            cwd=str(REPO_ROOT),
            env=env or self._base_env(),
            capture_output=True,
            text=True,
        )

    def test_rejects_unsupported_os_version(self) -> None:
        bad_os = self.tmp / "os-bad"
        bad_os.write_text('ID=debian\nVERSION_ID="12"\n', encoding="utf-8")
        env = self._base_env()
        env["VK_OS_RELEASE_FILE"] = str(bad_os)
        res = self._run_install(["--profile", "external", "--prepare-only", "--skip-port-check", "--skip-tls-check", "--dry-run"], env=env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Unsupported Linux distribution", res.stderr)

        bad_ubuntu = self.tmp / "os-ubuntu-2004"
        bad_ubuntu.write_text('ID=ubuntu\nVERSION_ID="20.04"\n', encoding="utf-8")
        env["VK_OS_RELEASE_FILE"] = str(bad_ubuntu)
        res2 = self._run_install(["--profile", "external", "--prepare-only", "--skip-port-check", "--skip-tls-check", "--dry-run"], env=env)
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("Unsupported Ubuntu version", res2.stderr)

    def test_accepts_ubuntu_2204_and_checks_docker_compose_v2(self) -> None:
        bad_bin = self.tmp / "bad_docker_bin"
        bad_bin.mkdir()
        make_executable(
            bad_bin / "docker",
            """
            #!/usr/bin/env bash
            if [ "$1" = "info" ]; then exit 0; fi
            if [ "$1" = "compose" ] && [ "$2" = "version" ]; then echo "v1.29.2"; exit 0; fi
            exit 1
            """,
        )
        env = self._base_env(extra_path=bad_bin)
        env["VK_OS_RELEASE_FILE"] = str(self.os_release_2204)
        res = self._run_install(["--profile", "external", "--prepare-only", "--skip-port-check", "--skip-tls-check", "--dry-run"], env=env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Docker Compose v2+ required", res.stderr)

    def test_rejects_missing_and_weak_env_variables(self) -> None:
        env_file = self.tmp / "weak.env"
        env_file.write_text(create_valid_env_content(weak_hmac=True), encoding="utf-8")
        env_file.chmod(0o600)
        res = self._run_install(
            [
                "--profile", "external",
                "--env-file", str(env_file),
                "--tls-cert", str(self.cert_path),
                "--tls-key", str(self.key_path),
                "--skip-port-check",
            ]
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("API_KEY_HMAC_SECRET", res.stderr)
        self.assertNotIn("placeholder_short", res.stderr)

    def test_generates_strong_csprng_secrets_sets_0600_and_hides_values(self) -> None:
        env_file = self.tmp / "prod.env"
        template = self.tmp / "prod.template"
        template.write_text(
            (REPO_ROOT / ".env.example").read_text(encoding="utf-8").replace(
                "APP_ENV=development", "APP_ENV=production"
            ).replace(
                "AUTH_COOKIE_SECURE=false", "AUTH_COOKIE_SECURE=true"
            ).replace(
                "FRONTEND_ORIGINS=http://localhost:3001,http://127.0.0.1:3001",
                "FRONTEND_ORIGINS=https://ai.campus.example",
            ).replace(
                "ALLOWED_GATEWAY_MODELS=vk-campus-default,vk-campus-fast,vk-campus-reasoning,vk-demo-qwen35",
                "ALLOWED_GATEWAY_MODELS=vk-campus-default,vk-campus-fast,vk-campus-reasoning",
            ),
            encoding="utf-8",
        )
        res = self._run_install(
            [
                "--profile", "nvidia",
                "--prepare-only",
                "--env-file", str(env_file),
                "--template", str(template),
                "--generate-secrets",
                "--tls-cert", str(self.cert_path),
                "--tls-key", str(self.key_path),
                "--skip-port-check",
            ]
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
        mode = stat.S_IMODE(env_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

        generated = {}
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                generated[k.strip()] = v.strip()

        for secret_key in (
            "POSTGRES_PASSWORD",
            "VK_DB_MIGRATION_PASSWORD",
            "VK_DB_APP_PASSWORD",
            "REDIS_PASSWORD",
            "LITELLM_DB_PASSWORD",
            "LITELLM_ADMIN_KEY",
            "LITELLM_SALT_KEY",
            "JWT_SECRET_KEY",
            "CSRF_SECRET_KEY",
            "API_KEY_HMAC_SECRET",
            "VLLM_API_KEY",
        ):
            val = generated[secret_key]
            self.assertGreaterEqual(len(val.encode("utf-8")), 32, f"{secret_key} too short")
            self.assertNotIn(val, res.stdout)
            self.assertNotIn(val, res.stderr)

    def test_preserves_existing_secrets_without_confirmation(self) -> None:
        env_file = self.tmp / "existing.env"
        env_file.write_text(create_valid_env_content(), encoding="utf-8")
        env_file.chmod(0o600)
        before_jwt = "strong-jwt-secret-0123456789abcdef0123456789abc"

        # Without overwrite flags, existing strong secret MUST remain untouched
        res = self._run_install(
            [
                "--profile", "external",
                "--env-file", str(env_file),
                "--generate-secrets",
                "--tls-cert", str(self.cert_path),
                "--tls-key", str(self.key_path),
                "--skip-port-check",
            ]
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn(f"JWT_SECRET_KEY={before_jwt}", env_file.read_text(encoding="utf-8"))

        # --overwrite-secrets without --confirm-overwrite-secrets MUST fail
        res_refused = self._run_install(
            [
                "--profile", "external",
                "--env-file", str(env_file),
                "--generate-secrets",
                "--overwrite-secrets",
                "--tls-cert", str(self.cert_path),
                "--tls-key", str(self.key_path),
                "--skip-port-check",
            ]
        )
        self.assertNotEqual(res_refused.returncode, 0)
        self.assertIn("--confirm-overwrite-secrets", res_refused.stderr)
        self.assertIn(f"JWT_SECRET_KEY={before_jwt}", env_file.read_text(encoding="utf-8"))

    def test_rejects_unsafe_tls_key_permissions_and_mismatched_cert(self) -> None:
        env_file = self.tmp / "tls.env"
        env_file.write_text(create_valid_env_content(), encoding="utf-8")
        env_file.chmod(0o600)

        # World-readable private key MUST fail
        self.key_path.chmod(0o644)
        res = self._run_install(
            [
                "--profile", "external",
                "--env-file", str(env_file),
                "--tls-cert", str(self.cert_path),
                "--tls-key", str(self.key_path),
                "--skip-port-check",
            ]
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unsafe permissions", res.stderr)

        # Mismatched cert & key MUST fail
        self.key_path.chmod(0o600)
        other_dir = self.tmp / "other_cert"
        other_dir.mkdir()
        other_cert, _ = generate_self_signed_cert(other_dir)
        res2 = self._run_install(
            [
                "--profile", "external",
                "--env-file", str(env_file),
                "--tls-cert", str(other_cert),
                "--tls-key", str(self.key_path),
                "--skip-port-check",
            ]
        )
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("does not match private key", res2.stderr)

    def test_rejects_insufficient_ram(self) -> None:
        low_mem = self.tmp / "meminfo_low"
        low_mem.write_text("MemTotal:        524288 kB\n", encoding="utf-8")
        env = self._base_env()
        env["VK_MEMINFO_FILE"] = str(low_mem)
        res = self._run_install(["--profile", "external", "--prepare-only", "--skip-port-check", "--skip-tls-check", "--dry-run"], env=env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Insufficient host RAM", res.stderr)


class TestH42Upgrade(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vk_h42_test_"))
        self.shim_bin = self.tmp / "bin"
        self.shim_bin.mkdir()
        self.backup_root = self.tmp / "backups"
        self.backup_root.mkdir()
        self.env_file = self.tmp / "upgrade.env"
        self.env_file.write_text(
            create_valid_env_content(app_env="development", auth_cookie_secure="false", frontend_origins="http://127.0.0.1:3001"),
            encoding="utf-8",
        )
        self.env_file.chmod(0o600)
        self.log_file = self.tmp / "docker_calls.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_fake_backup(self, *, fail: bool = False, corrupt_checksum: bool = False) -> Path:
        script = self.tmp / "fake_backup.sh"
        backup_log = self.tmp / "backup_calls.log"
        if fail:
            make_executable(
                script,
                """
                #!/usr/bin/env bash
                echo "SIMULATED_BACKUP_FAIL" >&2
                exit 1
                """,
            )
            return script
        make_executable(
            script,
            f"""
            #!/usr/bin/env bash
            set -euo pipefail
            echo "backup $*" >> "{backup_log}"
            out_dir=""
            while [ "$#" -gt 0 ]; do
                case "$1" in
                    --output-dir) out_dir="$2"; shift 2 ;;
                    *) shift ;;
                esac
            done
            mkdir -p "${{out_dir}}"
            echo "-- PostgreSQL database dump complete" > "${{out_dir}}/vk_ai_db.sql"
            echo "-- PostgreSQL database dump complete" > "${{out_dir}}/litellm_db.sql"
            echo '{{"status":"ok"}}' > "${{out_dir}}/metadata.json"
            (cd "${{out_dir}}" && sha256sum vk_ai_db.sql litellm_db.sql metadata.json > SHA256SUMS)
            {"sed -i 's/^[0-9a-f]/f/' \"${out_dir}/SHA256SUMS\"" if corrupt_checksum else ""}
            """,
        )
        return script

    def _write_docker_shim(
        self,
        *,
        unpinned_image: bool = False,
        fail_migration: bool = False,
        ready_timeout: bool = False,
        nginx_conf_path: Path | None = None,
        http_health_status: int = 200,
        http_health_redirect_to_200: bool = False,
        tls_host_port: int | None = None,
    ) -> Path:
        img_line = (
            "    image: vllm/vllm-openai:latest"
            if unpinned_image
            else "    image: postgres:16-alpine@sha256:38fc304aa5b136f221507ef048367b45c83eb46f171b72bb944de128966a79d6"
        )
        mig_rc = "1" if fail_migration else "0"
        ready_body = 'sys.exit(1)' if ready_timeout else 'print("ready"); sys.exit(0)'
        ngx_conf = str(nginx_conf_path or (REPO_ROOT / "frontend" / "nginx.conf"))
        if http_health_redirect_to_200:
            ngx_http_out = (
                "  HTTP/1.1 301 Moved Permanently\\n"
                "  Location: https://ai.campus.example/nginx-health\\n"
                "  HTTP/1.1 200 OK\\n"
                "---VK_BODY---\\nok\\n"
            )
            ngx_http_rc = "0"
        elif http_health_status == 200:
            ngx_http_out = "  HTTP/1.1 200 OK\\n  Content-Type: text/plain\\n---VK_BODY---\\nok\\n"
            ngx_http_rc = "0"
        else:
            ngx_http_out = f"  HTTP/1.1 {http_health_status} Error\\n---VK_BODY---\\nerr\\n"
            ngx_http_rc = "1"
        tls_port_out = f"0.0.0.0:{tls_host_port}" if tls_host_port is not None else ""

        docker_shim = self.shim_bin / "docker"
        make_executable(
            docker_shim,
            f"""
            #!/usr/bin/env bash
            set -euo pipefail
            echo "docker $*" >> "{self.log_file}"
            args=("$@")
            if [ "${{1:-}}" = "image" ] && [ "${{2:-}}" = "inspect" ]; then
                exit 0
            fi
            if [ "${{1:-}}" = "compose" ]; then
                for tok in "${{args[@]}}"; do
                    if [ "${{tok}}" = "config" ]; then
                        cat <<'YAML'
name: vk-test
services:
  postgres:
{img_line}
  redis:
    image: redis:7-alpine@sha256:6ab0b6e7381779332f97b8ca76193e45b0756f38d4c0dcda72dbb3c32061ab99
YAML
                        exit 0
                    fi
                done
                cmd_str="$*"
                if [[ "${{cmd_str}}" == *" port frontend "* ]]; then
                    echo "{tls_port_out}"
                    exit 0
                fi
                if [[ "${{cmd_str}}" == *"cat /etc/nginx/conf.d/default.conf"* ]]; then
                    cat "{ngx_conf}"
                    exit 0
                fi
                if [[ "${{cmd_str}}" == *"/nginx-health"* ]]; then
                    printf '{ngx_http_out}'
                    exit {ngx_http_rc}
                fi
                if [[ "${{cmd_str}}" == *"alembic upgrade head"* ]]; then
                    echo "ALEMBIC_UPGRADE_ATTEMPTED" >> "{self.log_file}"
                    exit {mig_rc}
                fi
                if [[ "${{cmd_str}}" == *"alembic current"* ]]; then
                    echo "0006_model_registry (head)"
                    exit 0
                fi
                if [[ "${{cmd_str}}" == *"alembic heads"* ]]; then
                    echo "0006_model_registry (head)"
                    exit 0
                fi
                if [[ "${{cmd_str}}" == *"/health/ready"* ]]; then
                    if [[ "${{cmd_str}}" == *"urllib.error"* ]]; then
                        exit 0
                    fi
                    python3 -c 'import sys; {ready_body}'
                    exit $?
                fi
                exit 0
            fi
            exit 0
            """,
        )
        return docker_shim

    def _run_upgrade(
        self,
        *,
        backup_script: Path,
        env_file: Path | None = None,
        extra_args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.shim_bin}:{env.get('PATH', '')}"
        env["VK_BACKUP_SCRIPT"] = str(backup_script)
        env["VK_READY_TIMEOUT_SECONDS"] = "2"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                "bash",
                str(SCRIPTS_DIR / "upgrade.sh"),
                "--profile", "laptop",
                "--env-file", str(env_file or self.env_file),
                "--backup-dir", str(self.backup_root),
                *(extra_args or []),
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )

    def test_successful_upgrade_workflow_order(self) -> None:
        self._write_docker_shim()
        backup_script = self._write_fake_backup()
        res = self._run_upgrade(backup_script=backup_script)
        self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
        calls = self.log_file.read_text(encoding="utf-8")
        self.assertIn("ALEMBIC_UPGRADE_ATTEMPTED", calls)
        self.assertNotIn("downgrade", calls.lower())
        self.assertNotIn(" down -v", calls)
        self.assertIn("Upgrade completed cleanly.", res.stdout)

    def test_backup_failure_blocks_upgrade_before_migration(self) -> None:
        self._write_docker_shim()
        backup_script = self._write_fake_backup(fail=True)
        res = self._run_upgrade(backup_script=backup_script)
        self.assertNotEqual(res.returncode, 0)
        calls = self.log_file.read_text(encoding="utf-8") if self.log_file.exists() else ""
        self.assertNotIn("ALEMBIC_UPGRADE_ATTEMPTED", calls)
        self.assertNotIn(" up -d", calls)

    def test_corrupt_backup_checksum_blocks_upgrade(self) -> None:
        self._write_docker_shim()
        backup_script = self._write_fake_backup(corrupt_checksum=True)
        res = self._run_upgrade(backup_script=backup_script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("checksum verification failed", res.stderr)
        calls = self.log_file.read_text(encoding="utf-8") if self.log_file.exists() else ""
        self.assertNotIn("ALEMBIC_UPGRADE_ATTEMPTED", calls)

    def test_migration_failure_stops_safely_without_downgrade(self) -> None:
        self._write_docker_shim(fail_migration=True)
        backup_script = self._write_fake_backup()
        res = self._run_upgrade(backup_script=backup_script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("do NOT auto-downgrade", res.stderr)
        self.assertIn("NO automatic downgrade", res.stderr)
        calls = self.log_file.read_text(encoding="utf-8")
        self.assertNotIn("alembic downgrade", calls)
        self.assertNotIn(" down -v", calls)

    def test_health_ready_timeout_fails_without_false_rollback(self) -> None:
        self._write_docker_shim(ready_timeout=True)
        backup_script = self._write_fake_backup()
        res = self._run_upgrade(backup_script=backup_script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Timed out waiting for FastAPI /health/ready", res.stderr)
        self.assertIn("NO automatic downgrade or rollback executed", res.stderr)

    def test_rejects_unpinned_or_latest_image(self) -> None:
        self._write_docker_shim(unpinned_image=True)
        backup_script = self._write_fake_backup()
        res = self._run_upgrade(backup_script=backup_script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(":latest", res.stderr)

    def test_real_nvidia_compose_detects_unpinned_gpu_placeholders(self) -> None:
        backup_script = self._write_fake_backup()
        # Real docker compose nvidia profile has unpinned vllm/vllm-openai:qwen4 placeholder until 3B.1
        res = subprocess.run(
            [
                "bash",
                str(SCRIPTS_DIR / "upgrade.sh"),
                "--profile", "nvidia",
                "--env-file", str(self.env_file),
                "--dry-run",
            ],
            cwd=str(REPO_ROOT),
            env={**os.environ, "VK_BACKUP_SCRIPT": str(backup_script)},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("@sha256", res.stderr)

    def _start_ephemeral_tls_server(
        self,
        cert_path: Path,
        key_path: Path,
        *,
        status_code: int = 200,
        body: bytes = b"ok\n",
        delay_seconds: float = 0.0,
    ) -> tuple[object, int, object]:
        import http.server
        import ssl
        import threading
        import time

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if delay_seconds > 0:
                    time.sleep(delay_seconds)
                self.send_response(status_code)
                if status_code in (301, 302):
                    self.send_header("Location", "https://ai.campus.example/nginx-health")
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, port, thread

    def _generate_san_cert(self, cert_dir: Path, dns_name: str) -> tuple[Path, Path]:
        cert_path = cert_dir / "fullchain.pem"
        key_path = cert_dir / "privkey.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_path),
                "-out", str(cert_path),
                "-days", "30",
                "-subj", f"/CN={dns_name}",
                "-addext", f"subjectAltName=DNS:{dns_name}",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        key_path.chmod(0o600)
        return cert_path, key_path

    def test_missing_and_invalid_compose_override_rejected(self) -> None:
        self._write_docker_shim()
        backup_script = self._write_fake_backup()

        # Non-existent override file
        res_missing = self._run_upgrade(
            backup_script=backup_script,
            extra_args=["--compose-override", str(self.tmp / "does_not_exist.yml"), "--dry-run"],
        )
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertIn("Compose override file not found", res_missing.stderr)

        # Directory instead of regular file
        res_dir = self._run_upgrade(
            backup_script=backup_script,
            extra_args=["--compose-override", str(self.tmp), "--dry-run"],
        )
        self.assertNotEqual(res_dir.returncode, 0)
        self.assertIn("not a regular file", res_dir.stderr)

        # Unreadable override file (on non-root Linux filesystem)
        if os.geteuid() != 0:
            unreadable = self.tmp / "unreadable.yml"
            unreadable.write_text("services: {}\n", encoding="utf-8")
            unreadable.chmod(0o000)
            try:
                res_perm = self._run_upgrade(
                    backup_script=backup_script,
                    extra_args=["--compose-override", str(unreadable), "--dry-run"],
                )
                self.assertNotEqual(res_perm.returncode, 0)
                self.assertIn("not readable", res_perm.stderr)
            finally:
                unreadable.chmod(0o600)

    def test_valid_compose_override_passed_consistently_across_ops(self) -> None:
        self._write_docker_shim()
        backup_script = self._write_fake_backup()
        override = self.tmp / "custom_override.yml"
        override.write_text("services: {}\n", encoding="utf-8")
        resolved_override = str(override.resolve())

        res = self._run_upgrade(
            backup_script=backup_script,
            extra_args=["--compose-override", str(override)],
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)

        docker_calls = self.log_file.read_text(encoding="utf-8").splitlines()
        compose_calls = [ln for ln in docker_calls if ln.startswith("docker compose ")]
        self.assertGreaterEqual(len(compose_calls), 6)
        for ln in compose_calls:
            self.assertIn(f"-f {resolved_override}", ln, f"Override missing from compose call: {ln}")

        backup_calls = (self.tmp / "backup_calls.log").read_text(encoding="utf-8")
        self.assertIn(f"--compose-override {resolved_override}", backup_calls)

    def test_http_301_redirect_rejected_as_readiness(self) -> None:
        self._write_docker_shim(http_health_redirect_to_200=True)
        backup_script = self._write_fake_backup()
        res = self._run_upgrade(backup_script=backup_script)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("redirect", res.stderr.lower())

    def test_prod_tls_health_check_selection_and_https_verification(self) -> None:
        cert_path, key_path = self._generate_san_cert(self.tmp, "ai.campus.example")
        prod_env = self.tmp / "prod_tls.env"
        prod_env.write_text(
            create_valid_env_content(
                app_env="production",
                auth_cookie_secure="true",
                frontend_origins="https://ai.campus.example",
            ) + f"\nVK_TLS_CERT_PATH={cert_path}\nVK_TLS_KEY_PATH={key_path}\n",
            encoding="utf-8",
        )
        prod_env.chmod(0o600)

        httpd, tls_port, _ = self._start_ephemeral_tls_server(cert_path, key_path, status_code=200, body=b"ok\n")
        try:
            self._write_docker_shim(
                nginx_conf_path=REPO_ROOT / "deploy" / "nginx" / "prod-tls.conf",
                tls_host_port=tls_port,
            )
            backup_script = self._write_fake_backup()
            override = REPO_ROOT / "deploy" / "nginx" / "docker-compose.prod-tls.yml"

            res = self._run_upgrade(
                backup_script=backup_script,
                env_file=prod_env,
                extra_args=["--compose-override", str(override)],
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
            self.assertIn("Frontend Nginx /nginx-health verified (2 active listener(s)).", res.stdout)
            docker_calls = self.log_file.read_text(encoding="utf-8")
            self.assertIn("http://127.0.0.1:8081/nginx-health", docker_calls)
            self.assertNotIn("http://127.0.0.1:8080/nginx-health", docker_calls)
            self.assertIn("port frontend 8443", docker_calls)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_https_301_redirect_and_bad_cert_and_timeout_stop_safely(self) -> None:
        cert_dir_a = self.tmp / "cert_a"
        cert_dir_b = self.tmp / "cert_b"
        cert_dir_a.mkdir()
        cert_dir_b.mkdir()
        cert_a, key_a = self._generate_san_cert(cert_dir_a, "ai.campus.example")
        cert_b, _ = self._generate_san_cert(cert_dir_b, "wrong.campus.example")

        prod_env = self.tmp / "prod_tls_fail.env"
        prod_env.write_text(
            create_valid_env_content(
                app_env="production",
                auth_cookie_secure="true",
                frontend_origins="https://ai.campus.example",
            ) + f"\nVK_TLS_CERT_PATH={cert_a}\nVK_TLS_KEY_PATH={key_a}\n",
            encoding="utf-8",
        )
        prod_env.chmod(0o600)
        override = REPO_ROOT / "deploy" / "nginx" / "docker-compose.prod-tls.yml"

        # 1) HTTPS returning 301 redirect MUST fail cleanly
        httpd_301, port_301, _ = self._start_ephemeral_tls_server(cert_a, key_a, status_code=301, body=b"redirect")
        try:
            self._write_docker_shim(
                nginx_conf_path=REPO_ROOT / "deploy" / "nginx" / "prod-tls.conf",
                tls_host_port=port_301,
            )
            res_301 = self._run_upgrade(
                backup_script=self._write_fake_backup(),
                env_file=prod_env,
                extra_args=["--compose-override", str(override)],
            )
            self.assertNotEqual(res_301.returncode, 0)
            self.assertIn("expected 200, got 301", res_301.stderr)
            self.assertIn("NO automatic downgrade or rollback executed", res_301.stderr)
        finally:
            httpd_301.shutdown()
            httpd_301.server_close()

        # 2) Untrusted/mismatched CA cert MUST fail strict TLS verification (never globally disabled)
        httpd_ok, port_ok, _ = self._start_ephemeral_tls_server(cert_a, key_a, status_code=200, body=b"ok\n")
        try:
            self._write_docker_shim(
                nginx_conf_path=REPO_ROOT / "deploy" / "nginx" / "prod-tls.conf",
                tls_host_port=port_ok,
            )
            res_cert = self._run_upgrade(
                backup_script=self._write_fake_backup(),
                env_file=prod_env,
                extra_args=["--compose-override", str(override)],
                extra_env={"VK_TLS_CA_CERT_PATH": str(cert_b)},
            )
            self.assertNotEqual(res_cert.returncode, 0)
            self.assertIn("NO automatic downgrade or rollback executed", res_cert.stderr)
        finally:
            httpd_ok.shutdown()
            httpd_ok.server_close()

        # 3) Connection failure / unavailable HTTPS port MUST stop safely
        self._write_docker_shim(
            nginx_conf_path=REPO_ROOT / "deploy" / "nginx" / "prod-tls.conf",
            tls_host_port=1,  # unreachable closed port
        )
        res_down = self._run_upgrade(
            backup_script=self._write_fake_backup(),
            env_file=prod_env,
            extra_args=["--compose-override", str(override)],
        )
        self.assertNotEqual(res_down.returncode, 0)
        self.assertIn("NO automatic downgrade or rollback executed", res_down.stderr)


class TestH43BackupAndRestore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vk_h43_test_"))
        self.disposable_project = "vk_h43_disposable_restore"
        self.override_file = self.tmp / "no_host_ports.yml"
        self.override_file.write_text(
            textwrap.dedent(
                """
                services:
                  fastapi:
                    image: vk-ai-infrastructure-fastapi:latest
                    pull_policy: never
                    ports: !reset []
                  frontend:
                    image: vk-ai-infrastructure-frontend:latest
                    pull_policy: never
                    ports: !reset []
                  litellm_sync:
                    image: vk-ai-infrastructure-litellm_sync:latest
                    pull_policy: never
                  llm_egress_proxy:
                    image: vk-ai-infrastructure-llm_egress_proxy:latest
                    pull_policy: never
                  mock_llm:
                    image: vk-ai-infrastructure-mock_llm:latest
                    pull_policy: never
                """
            ).strip() + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        # Always tear down ONLY our disposable test project and volumes
        subprocess.run(
            [
                "docker", "compose",
                "-p", self.disposable_project,
                "-f", "docker-compose.yml",
                "-f", str(self.override_file),
                "--profile", "laptop",
                "down", "-v", "--remove-orphans",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_restore_safety_gates_reject_unconfirmed_or_prod_without_flag(self) -> None:
        bak_dir = self.tmp / "dummy_bak"
        bak_dir.mkdir()

        # Missing --target-project
        r1 = subprocess.run(
            ["bash", str(SCRIPTS_DIR / "restore.sh"), "--backup-dir", str(bak_dir), "--confirm-overwrite"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r1.returncode, 0)
        self.assertIn("--target-project", r1.stderr)

        # Missing --confirm-overwrite
        r2 = subprocess.run(
            ["bash", str(SCRIPTS_DIR / "restore.sh"), "--backup-dir", str(bak_dir), "--target-project", "vk_test"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("--confirm-overwrite", r2.stderr)

        # Production APP_ENV without --allow-production-restore
        prod_env = self.tmp / "prod.env"
        prod_env.write_text(create_valid_env_content(app_env="production", auth_cookie_secure="true"), encoding="utf-8")
        prod_env.chmod(0o600)
        r3 = subprocess.run(
            [
                "bash", str(SCRIPTS_DIR / "restore.sh"),
                "--backup-dir", str(bak_dir),
                "--target-project", "vk_test",
                "--confirm-overwrite",
                "--env-file", str(prod_env),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("--allow-production-restore", r3.stderr)

    def test_live_backup_secret_exclusion_corruption_rejection_and_disposable_restore(self) -> None:
        import json

        bak_dir = self.tmp / "live_backup"
        bak_res = subprocess.run(
            [
                "bash", str(SCRIPTS_DIR / "backup.sh"),
                "--profile", "laptop",
                "--monitoring",
                "--output-dir", str(bak_dir),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(bak_res.returncode, 0, msg=bak_res.stderr + "\n" + bak_res.stdout)

        # Verify directory/file permissions on ext4 /tmp
        self.assertEqual(stat.S_IMODE(bak_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((bak_dir / "vk_ai_db.sql").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((bak_dir / "litellm_db.sql").stat().st_mode), 0o600)
        self.assertFalse((bak_dir / ".env").exists())
        self.assertFalse((bak_dir / "config" / ".env").exists())

        meta = json.loads((bak_dir / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["profile"], "laptop")
        self.assertTrue(meta["monitoring_enabled"])
        self.assertEqual(meta["components"]["vk_ai_db"]["status"], "backed_up")
        self.assertEqual(meta["components"]["litellm_db"]["status"], "backed_up")
        # Future B1 components are absent today and MUST NOT be faked
        self.assertEqual(meta["components"]["qdrant"]["status"], "not_present")
        self.assertFalse(meta["components"]["qdrant"]["backed_up"])
        self.assertEqual(meta["components"]["mcp_replay_ledger"]["status"], "not_present")
        self.assertFalse(meta["components"]["mcp_replay_ledger"]["backed_up"])

        # Tampered backup MUST be rejected before any restore action
        tampered_dir = self.tmp / "tampered_backup"
        shutil.copytree(bak_dir, tampered_dir)
        with (tampered_dir / "vk_ai_db.sql").open("a", encoding="utf-8") as fh:
            fh.write("\n-- TAMPERED\n")
        tamper_res = subprocess.run(
            [
                "bash", str(SCRIPTS_DIR / "restore.sh"),
                "--backup-dir", str(tampered_dir),
                "--target-project", self.disposable_project,
                "--confirm-overwrite",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(tamper_res.returncode, 0)
        self.assertIn("SHA256SUMS verification failed", tamper_res.stderr)

        # Full end-to-end restore into fresh disposable containers & volumes
        restore_res = subprocess.run(
            [
                "bash", str(SCRIPTS_DIR / "restore.sh"),
                "--backup-dir", str(bak_dir),
                "--target-project", self.disposable_project,
                "--confirm-overwrite",
                "--profile", "laptop",
                "--compose-override", str(self.override_file),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(restore_res.returncode, 0, msg=restore_res.stderr + "\n" + restore_res.stdout)
        self.assertIn("0006_model_registry (head)", restore_res.stdout)
        self.assertIn("Restore completed and verified cleanly", restore_res.stdout)

        # Compare key table counts between live vk_ai_db and disposable restored vk_ai_db
        src_users = subprocess.run(
            ["docker", "compose", "-f", "docker-compose.yml", "--profile", "laptop", "exec", "-T", "postgres", "psql", "-U", "vk_postgres_admin", "-d", "vk_ai_db", "-tAc", "SELECT COUNT(*) FROM users;"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=True,
        ).stdout.strip()
        dst_users = subprocess.run(
            ["docker", "compose", "-p", self.disposable_project, "-f", "docker-compose.yml", "-f", str(self.override_file), "--profile", "laptop", "exec", "-T", "postgres", "psql", "-U", "vk_postgres_admin", "-d", "vk_ai_db", "-tAc", "SELECT COUNT(*) FROM users;"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(src_users, dst_users)


class TestH44ProductionTLS(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vk_h44_test_"))
        self.cert_path, self.key_path = generate_self_signed_cert(self.tmp)

    def tearDown(self) -> None:
        subprocess.run(["docker", "rm", "-f", "vk_h44_nginx_tls_test"], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_prod_env_template_with_install_prod_and_compose_tls_overlay(self) -> None:
        env_file = self.tmp / "prod.env"
        os_rel = self.tmp / "os-release"
        os_rel.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
        mem_ok = self.tmp / "meminfo"
        mem_ok.write_text("MemTotal:       16384000 kB\n", encoding="utf-8")

        env = os.environ.copy()
        env["VK_OS_RELEASE_FILE"] = str(os_rel)
        env["VK_MEMINFO_FILE"] = str(mem_ok)
        env["VK_MIN_CPU_CORES"] = "1"
        env["VK_MIN_RAM_MB"] = "1024"
        env["VK_MIN_DISK_MB"] = "100"

        res = subprocess.run(
            [
                "bash", str(SCRIPTS_DIR / "install-prod.sh"),
                "--profile", "external",
                "--monitoring",
                "--env-file", str(env_file),
                "--template", str(REPO_ROOT / ".env.production.example"),
                "--generate-secrets",
                "--tls-cert", str(self.cert_path),
                "--tls-key", str(self.key_path),
                "--skip-port-check",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
        text = env_file.read_text(encoding="utf-8")
        self.assertIn("APP_ENV=production", text)
        self.assertIn("AUTH_COOKIE_SECURE=true", text)
        self.assertIn("ALLOWED_GATEWAY_MODELS=vk-campus-default,vk-campus-fast,vk-campus-reasoning\n", text)

        # Verify Compose TLS overlay removes direct FastAPI port and publishes only 80/443 on frontend
        cfg = subprocess.run(
            [
                "docker", "compose",
                "--env-file", str(env_file),
                "-f", "docker-compose.yml",
                "-f", "deploy/nginx/docker-compose.prod-tls.yml",
                "--profile", "laptop",
                "config",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn("published: \"80\"", cfg)
        self.assertIn("published: \"443\"", cfg)
        self.assertNotIn("5432:5432", cfg)
        self.assertNotIn("6379:6379", cfg)
        self.assertNotIn("published: \"8000\"", cfg)

    def test_nginx_prod_tls_conf_directives_and_live_container_tls(self) -> None:
        conf_text = (REPO_ROOT / "deploy" / "nginx" / "prod-tls.conf").read_text(encoding="utf-8")
        for required in (
            "return 301 https://$host$request_uri;",
            "ssl_protocols TLSv1.2 TLSv1.3;",
            "Strict-Transport-Security",
            "X-Content-Type-Options",
            "X-Frame-Options",
            "Content-Security-Policy",
            "proxy_buffering off;",
            "proxy_cache off;",
            "proxy_request_buffering off;",
            "proxy_read_timeout 300s;",
            'add_header X-Accel-Buffering "no" always;',
            "proxy_set_header X-Forwarded-Proto https;",
            "location /v1/",
            "location = /api/v1/chat/completions",
            "auth_request /_internal_grafana_auth;",
        ):
            self.assertIn(required, conf_text, f"Missing Nginx directive: {required}")

        # Make temporary cert/key readable by container UID 101 for isolated Nginx test
        self.tmp.chmod(0o755)
        self.key_path.chmod(0o444)
        html_dir = self.tmp / "html"
        html_dir.mkdir(mode=0o755)
        (html_dir / "index.html").write_text("<html><title>VK Campus AI</title></html>\n", encoding="utf-8")
        (html_dir / "index.html").chmod(0o644)

        image_ref = "nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0"
        run_res = subprocess.run(
            [
                "docker", "run", "-d", "--name", "vk_h44_nginx_tls_test",
                "--add-host", "fastapi:127.0.0.1",
                "--add-host", "grafana:127.0.0.1",
                "-p", "127.0.0.1:18080:8080",
                "-p", "127.0.0.1:18443:8443",
                "-v", f"{REPO_ROOT / 'deploy' / 'nginx' / 'prod-tls.conf'}:/etc/nginx/conf.d/default.conf:ro",
                "-v", f"{self.cert_path}:/etc/nginx/certs/fullchain.pem:ro",
                "-v", f"{self.key_path}:/etc/nginx/certs/privkey.pem:ro",
                "-v", f"{html_dir}:/usr/share/nginx/html:ro",
                image_ref,
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(run_res.returncode, 0, msg=run_res.stderr)

        # Syntax check inside actual Nginx 1.27 container
        syntax = subprocess.run(
            ["docker", "exec", "vk_h44_nginx_tls_test", "nginx", "-t"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(syntax.returncode, 0, msg=syntax.stderr)

        # Verify HTTP -> HTTPS 301 redirect and HTTPS headers + blocked internal paths
        import time, urllib.error, urllib.request, ssl

        ctx = ssl._create_unverified_context()
        for _ in range(10):
            try:
                req = urllib.request.urlopen("https://127.0.0.1:18443/nginx-health", context=ctx, timeout=2)
                if req.status == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            self.fail("Nginx TLS test container did not respond on https://127.0.0.1:18443/nginx-health")

        # HTTP port 18080 must return 301 to https://
        redir = subprocess.run(
            ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}|%{redirect_url}", "http://127.0.0.1:18080/"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertTrue(redir.startswith("301|https://"), msg=f"Unexpected HTTP redirect: {redir}")

        # HTTPS root must return 200 + HSTS + security headers
        hdrs = subprocess.run(
            ["curl", "-skSI", "https://127.0.0.1:18443/"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("200", hdrs.splitlines()[0])
        hdrs_low = hdrs.lower()
        self.assertIn("strict-transport-security:", hdrs_low)
        self.assertIn("x-content-type-options: nosniff", hdrs_low)
        self.assertIn("x-frame-options: deny", hdrs_low)
        self.assertIn("content-security-policy:", hdrs_low)

        # Internal endpoints must return 404 over HTTPS
        for blocked in ("/metrics", "/prometheus/", "/alertmanager/", "/api/v1/admin/monitoring/auth-check", "/docs", "/redoc", "/openapi.json"):
            code = subprocess.run(
                ["curl", "-skS", "-o", "/dev/null", "-w", "%{http_code}", f"https://127.0.0.1:18443{blocked}"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(code, "404", f"Expected 404 for {blocked}, got {code}")


class TestH45ValidateHosting(unittest.TestCase):
    def test_validate_hosting_skip_and_blocked_accounting(self) -> None:
        # Skipping heavy suites MUST show SKIP and BLOCKED counters explicitly and NOT inflate PASS
        res = subprocess.run(
            [
                "bash", str(SCRIPTS_DIR / "validate-hosting.sh"),
                "--profile", "laptop",
                "--monitoring",
                "--skip-pytest",
                "--skip-frontend-build",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
        self.assertIn("[SKIP] Backend pytest suite skipped", res.stdout)
        self.assertIn("[SKIP] Frontend builder check skipped", res.stdout)
        self.assertIn("[SKIP] Live Nginx TLS container runtime test skipped", res.stdout)
        self.assertIn("[SKIP] Isolated disposable DB restore test skipped", res.stdout)
        self.assertIn("[BLOCKED] Track C NVIDIA GPU Qwen4 inference", res.stdout)
        self.assertIn("FAIL: 0 | SKIP: 4 | BLOCKED: 1", res.stdout)

    def test_validate_hosting_nvidia_blocked_when_unapproved(self) -> None:
        res = subprocess.run(
            [
                "bash", str(SCRIPTS_DIR / "validate-hosting.sh"),
                "--profile", "nvidia",
                "--skip-pytest",
                "--skip-frontend-build",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("[BLOCKED] Track C NVIDIA GPU profile not runnable", res.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)

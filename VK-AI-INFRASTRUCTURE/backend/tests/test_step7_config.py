"""Phase 7.1 tests for Step 7 monitoring configuration, validation, and secret safety."""

from pydantic import ValidationError
import pytest

from app.core.config import Settings, get_settings
from app.main import create_app


def _make_settings(**overrides: object) -> Settings:
    base = get_settings()
    params: dict[str, object] = {
        "_env_file": None,
        "database_url": base.database_url.get_secret_value(),
        "redis_url": base.redis_url.get_secret_value(),
    }
    params.update(overrides)
    return Settings(**params)


def test_step7_valid_default_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_key in (
        "PROMETHEUS_RETENTION_TIME",
        "METRICS_ENABLED",
        "METRICS_BIND_HOST",
        "METRICS_INTERNAL_PORT",
        "POSTGRES_EXPORTER_USER",
        "POSTGRES_EXPORTER_PASSWORD",
        "GRAFANA_ADMIN_USER",
        "GRAFANA_ADMIN_PASSWORD",
        "GRAFANA_PROXY_SESSION_TTL_SECONDS",
        "VK_GPU_MONITORING_ENABLED",
    ):
        monkeypatch.delenv(env_key, raising=False)
    settings = _make_settings()
    validated = settings.validate_step7_monitoring_settings()
    assert validated is settings

    assert settings.prometheus_retention_time == "15d"
    assert settings.metrics_enabled is True
    assert settings.metrics_bind_host == "0.0.0.0"
    assert settings.metrics_internal_port == 9101
    assert settings.metrics_file_path == "/var/lib/vk-metrics/metrics.prom"
    assert settings.metrics_freshness_seconds == 30
    assert settings.postgres_exporter_user == "vk_monitoring_user"
    assert settings.postgres_exporter_password.get_secret_value() == ""
    assert settings.grafana_admin_user == "vk_grafana_admin"
    assert settings.grafana_admin_password.get_secret_value() == ""
    assert settings.grafana_proxy_session_ttl_seconds == 900
    assert settings.vk_gpu_monitoring_enabled is False

    assert settings.metrics_bridge_cpu_limit == pytest.approx(0.10)
    assert settings.metrics_bridge_memory_limit == "32m"
    assert settings.prometheus_cpu_limit == pytest.approx(0.50)
    assert settings.prometheus_memory_limit == "512m"
    assert settings.grafana_cpu_limit == pytest.approx(0.50)
    assert settings.grafana_memory_limit == "384m"
    assert settings.alertmanager_cpu_limit == pytest.approx(0.25)
    assert settings.alertmanager_memory_limit == "128m"
    assert settings.postgres_exporter_cpu_limit == pytest.approx(0.25)
    assert settings.postgres_exporter_memory_limit == "128m"
    assert settings.redis_exporter_cpu_limit == pytest.approx(0.25)
    assert settings.redis_exporter_memory_limit == "96m"
    assert settings.dcgm_exporter_cpu_limit == pytest.approx(0.50)
    assert settings.dcgm_exporter_memory_limit == "256m"


@pytest.mark.parametrize(
    "bad_retention",
    ["", "0d", "-5d", "15", "15m", "15s", "15x", "366d", "2y", "8761h"],
)
def test_step7_rejects_invalid_prometheus_retention(bad_retention: str) -> None:
    with pytest.raises(ValidationError):
        _make_settings(prometheus_retention_time=bad_retention)


@pytest.mark.parametrize(
    "bad_port",
    [0, -1, 80, 1023, 3000, 3001, 4000, 5432, 6379, 8000, 8080, 9090, 65536, "abc", "", True],
)
def test_step7_rejects_invalid_or_conflicting_metrics_ports(bad_port: object) -> None:
    with pytest.raises(ValidationError):
        _make_settings(metrics_internal_port=bad_port)


@pytest.mark.parametrize(
    "bad_host",
    ["", "   ", "http://0.0.0.0", "0.0.0.0/0", "bad host", "host:9101"],
)
def test_step7_rejects_invalid_metrics_bind_host(bad_host: str) -> None:
    with pytest.raises(ValidationError):
        _make_settings(metrics_bind_host=bad_host)


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("metrics_enabled", "maybe"),
        ("metrics_enabled", ""),
        ("metrics_enabled", 2),
        ("vk_gpu_monitoring_enabled", "invalid"),
        ("vk_gpu_monitoring_enabled", ""),
        ("grafana_proxy_session_ttl_seconds", 59),
        ("grafana_proxy_session_ttl_seconds", 3601),
        ("grafana_proxy_session_ttl_seconds", "abc"),
        ("grafana_proxy_session_ttl_seconds", False),
        ("metrics_freshness_seconds", 4),
        ("metrics_freshness_seconds", 301),
        ("metrics_freshness_seconds", "abc"),
        ("metrics_freshness_seconds", True),
        ("metrics_file_path", "relative/metrics.prom"),
        ("metrics_file_path", "/var/lib/vk-metrics/../etc/passwd.prom"),
        ("metrics_file_path", "/var/lib/vk-metrics/metrics.txt"),
        ("metrics_file_path", ""),
    ],
)
def test_step7_rejects_invalid_monitoring_booleans_and_ttl(
    field_name: str, bad_value: object
) -> None:
    with pytest.raises(ValidationError):
        _make_settings(**{field_name: bad_value})


@pytest.mark.parametrize(
    "bad_role",
    [
        "",
        "postgres",
        "vk_postgres_admin",
        "vk_migrator",
        "vk_app_user",
        "litellm_user",
        "Bad-Role",
        "1monitoring",
        "role;DROP ROLE",
    ],
)
def test_step7_rejects_unsafe_or_invalid_exporter_role(bad_role: str) -> None:
    with pytest.raises(ValidationError):
        _make_settings(postgres_exporter_user=bad_role)


@pytest.mark.parametrize(
    "bad_user",
    ["", "ab", "admin", "ADMIN", "root", "grafana", "user", "test", "postgres", "bad user"],
)
def test_step7_rejects_unsafe_grafana_admin_user(bad_user: str) -> None:
    with pytest.raises(ValidationError):
        _make_settings(grafana_admin_user=bad_user)


@pytest.mark.parametrize(
    "weak_secret",
    [
        "changeme",
        "change_me_postgres_exporter_pass",
        "placeholder_secret_123456",
        "replace_with_csprng_secret",
        "short123",
        "aaaaaaaaaaaaaaaaaaaa",
    ],
)
def test_step7_rejects_weak_or_placeholder_monitoring_secrets(weak_secret: str) -> None:
    with pytest.raises(ValidationError):
        _make_settings(postgres_exporter_password=weak_secret)
    with pytest.raises(ValidationError):
        _make_settings(grafana_admin_password=weak_secret)


def test_step7_validate_monitoring_credentials_enforces_required_secrets() -> None:
    settings = _make_settings(postgres_exporter_password="", grafana_admin_password="")
    settings.validate_monitoring_credentials(
        require_postgres_exporter=False, require_grafana_admin=False
    )
    with pytest.raises(ValueError, match="POSTGRES_EXPORTER_PASSWORD"):
        settings.validate_monitoring_credentials(require_postgres_exporter=True)
    with pytest.raises(ValueError, match="GRAFANA_ADMIN_PASSWORD"):
        settings.validate_monitoring_credentials(require_grafana_admin=True)

    strong = _make_settings(
        postgres_exporter_password="VkMon!9qX#2pL7vR4mZ8",
        grafana_admin_password="VkGraf!4tK@8wN2yB6sP",
    )
    strong.validate_monitoring_credentials(
        require_postgres_exporter=True, require_grafana_admin=True
    )


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("metrics_bridge_cpu_limit", 0),
        ("prometheus_cpu_limit", 0.01),
        ("grafana_cpu_limit", -0.5),
        ("alertmanager_cpu_limit", 16.5),
        ("postgres_exporter_cpu_limit", "nan"),
        ("redis_exporter_cpu_limit", "inf"),
        ("dcgm_exporter_cpu_limit", True),
        ("metrics_bridge_cpu_limit", ""),
        ("metrics_bridge_memory_limit", "8m"),
        ("prometheus_memory_limit", "512"),
        ("grafana_memory_limit", "384k"),
        ("alertmanager_memory_limit", "17g"),
        ("postgres_exporter_memory_limit", "-128m"),
        ("redis_exporter_memory_limit", ""),
        ("dcgm_exporter_memory_limit", 256),
    ],
)
def test_step7_rejects_invalid_resource_caps(field_name: str, bad_value: object) -> None:
    with pytest.raises(ValidationError):
        _make_settings(**{field_name: bad_value})


def test_step7_startup_rejects_invalid_monitoring_env_without_secret_exposure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = get_settings()
    sentinel_db = base.database_url.get_secret_value()
    sentinel_redis = base.redis_url.get_secret_value()

    get_settings.cache_clear()
    try:
        monkeypatch.setenv("METRICS_INTERNAL_PORT", "8000")
        with pytest.raises(ValidationError) as exc_info:
            create_app()
        err_text = str(exc_info.value)
        assert "METRICS_INTERNAL_PORT" in err_text
        assert sentinel_db not in err_text
        assert sentinel_redis not in err_text
    finally:
        monkeypatch.delenv("METRICS_INTERNAL_PORT", raising=False)
        get_settings.cache_clear()

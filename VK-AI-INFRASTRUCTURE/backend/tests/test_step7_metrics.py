"""Step 7.4 unit and instrumentation tests for FastAPI Prometheus metrics."""

from httpx import ASGITransport, AsyncClient
import pytest
from prometheus_client.parser import text_string_to_metric_families

from app.main import app
from app.services.metrics import (
    MetricsRuntimeSnapshot,
    VkMetricsRegistry,
    get_metrics_registry,
    normalize_http_method,
    normalize_model_label,
    normalize_route_template,
    normalize_status_class,
    record_auth_event,
    record_billed_tokens,
    record_gateway_request,
    record_gateway_upstream_error,
    record_quota_decision,
    record_quota_reconciliation,
    record_quota_settlement,
    record_quota_worker_iteration,
    reset_metrics_state_for_tests,
)


@pytest.fixture(autouse=True)
def _clean_metrics():
    reset_metrics_state_for_tests()
    yield
    reset_metrics_state_for_tests()


def test_label_normalization_enforces_strict_low_cardinality() -> None:
    assert normalize_http_method("post") == "POST"
    assert normalize_http_method("TRACE") == "OTHER"
    assert normalize_status_class(204) == "2xx"
    assert normalize_status_class(429) == "4xx"
    assert normalize_status_class(503) == "5xx"

    assert normalize_route_template("/api/v1/admin/users/{user_id}") == "/api/v1/admin/users/{user_id}"
    assert normalize_route_template(None) == "__unmatched__"
    assert normalize_route_template("/probe?token=vk-user-abc") == "__unmatched__"

    allowed = {"vk-demo-qwen35", "vk-campus-general"}
    assert normalize_model_label("vk-demo-qwen35", allowed) == "vk-demo-qwen35"
    assert normalize_model_label("arbitrary-user-injected-model-xyz", allowed) == "unlisted"
    assert normalize_model_label("", allowed) == "unknown"


def test_metrics_export_parses_cleanly_and_contains_no_pii_or_secrets() -> None:
    reg = VkMetricsRegistry()
    allowed = {"vk-demo-qwen35"}

    record_auth_event(auth_type="login", outcome="success", registry=reg)
    record_auth_event(auth_type="api_key", outcome="throttled", registry=reg)
    from app.services.metrics import record_http_request

    record_http_request(
        method="GET",
        route_template="/health/live",
        status_code=200,
        duration_seconds=0.012,
        registry=reg,
    )
    record_gateway_request(
        auth_method="api_key_tier2",
        model="vk-demo-qwen35",
        status_code=200,
        duration_seconds=0.42,
        allowed_models=allowed,
        registry=reg,
    )
    record_gateway_request(
        auth_method="jwt",
        model="secret-model-probe-user@example.com",
        status_code=400,
        duration_seconds=0.05,
        allowed_models=allowed,
        registry=reg,
    )
    record_gateway_upstream_error(backend="litellm", error_type="timeout", registry=reg)
    record_billed_tokens(
        auth_method="api_key_tier2",
        model="vk-demo-qwen35",
        input_tokens=120,
        output_tokens=45,
        reasoning_tokens=10,
        total_tokens=165,
        allowed_models=allowed,
        registry=reg,
    )
    record_quota_decision(auth_method="jwt", outcome="rejected_rpm", registry=reg)
    record_quota_settlement(settlement_type="completed", outcome="success", registry=reg)
    record_quota_reconciliation(result="executed", registry=reg)
    record_quota_worker_iteration(succeeded=True, registry=reg)
    record_quota_worker_iteration(succeeded=False, registry=reg)
    reg.apply_snapshot(
        MetricsRuntimeSnapshot(
            postgres_up=True,
            redis_up=True,
            litellm_up=False,
            outbox_pending=3,
            outbox_dead_letter=1,
            outbox_oldest_pending_age_seconds=44.5,
            inference_unknown=2,
            inference_in_flight=4,
            inference_stale=1,
        )
    )

    text_out = reg.render_prometheus_text()
    assert "user@example.com" not in text_out
    assert "vk-user-" not in text_out
    assert "vk-campus-" not in text_out
    assert "secret-model-probe" not in text_out

    families = {f.name: f for f in text_string_to_metric_families(text_out)}
    expected_names = {
        "vk_http_requests",
        "vk_http_request_duration_seconds",
        "vk_http_requests_in_progress",
        "vk_auth_events",
        "vk_gateway_requests",
        "vk_gateway_request_duration_seconds",
        "vk_gateway_upstream_errors",
        "vk_gateway_tokens",
        "vk_quota_decisions",
        "vk_quota_settlements",
        "vk_quota_reconciliations",
        "vk_quota_outbox_pending",
        "vk_quota_outbox_dead_letter",
        "vk_quota_outbox_oldest_pending_age_seconds",
        "vk_inference_requests_unknown",
        "vk_inference_requests_in_flight",
        "vk_inference_requests_stale",
        "vk_dependency_up",
        "vk_quota_worker_last_iteration_timestamp_seconds",
        "vk_quota_worker_iteration_failures",
        "vk_metrics_writer_failures",
        "vk_metrics_writer_last_success_timestamp_seconds",
        "vk_metrics_writer_last_duration_seconds",
        "vk_metrics_writer_up",
    }
    assert expected_names.issubset(families.keys())

    # Check label boundaries on dependency_up
    dep_samples = {s.labels["dependency"]: s.value for s in families["vk_dependency_up"].samples}
    assert dep_samples == {"postgres": 1.0, "redis": 1.0, "litellm": 0.0}


@pytest.mark.asyncio
async def test_http_middleware_records_route_templates_and_collapses_unknown_paths() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ok_resp = await client.get("/health/live")
        assert ok_resp.status_code == 200
        probe_resp = await client.get("/api/v1/unknown/email@vk.edu/vk-user-secret999")
        assert probe_resp.status_code == 404

    reg = get_metrics_registry()
    rendered = reg.render_prometheus_text()
    assert "email@vk.edu" not in rendered
    assert "vk-user-secret999" not in rendered

    families = {f.name: f for f in text_string_to_metric_families(rendered)}
    req_samples = families["vk_http_requests"].samples
    routes_seen = {(s.labels["route_template"], s.labels["status_class"]): s.value for s in req_samples if s.name == "vk_http_requests_total"}
    assert routes_seen.get(("/health/live", "2xx"), 0) >= 1.0
    assert routes_seen.get(("__unmatched__", "4xx"), 0) >= 1.0

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { clearSessionTokens } from "../lib/apiClient";

const SAMPLE_ADMIN = {
  id: "22222222-2222-2222-2222-222222222222",
  email: "admin@vk.edu",
  campus_id: "ADM-001",
  full_name: "Dr. Admin",
  department: "Infrastructure",
  role: "admin" as const,
  is_active: true,
  is_locked: false,
  must_change_password: false,
  last_login_at: "2026-12-15T10:00:00Z",
  created_at: "2026-12-15T09:00:00Z",
  updated_at: "2026-12-15T10:00:00Z",
  allowed_models: ["vk-campus-default", "vk-demo-qwen35"],
};

const SAMPLE_STUDENT = {
  ...SAMPLE_ADMIN,
  id: "11111111-1111-1111-1111-111111111111",
  email: "student@vk.edu",
  full_name: "Aarav Patel",
  role: "student" as const,
};

const SAMPLE_OVERVIEW = {
  status: "ready",
  health_status: "degraded" as const,
  last_checked_at: "2026-12-15T17:10:00Z",
  postgres: "up",
  redis: "up",
  litellm: "up",
  deployment_mode: "laptop-demo",
  allowed_gateway_models: ["vk-campus-default", "vk-demo-qwen35"],
  total_users: 12,
  active_users: 11,
  active_refresh_sessions: 3,
  degraded_reasons: ["inference_unknown_requests_present"],
  core_services: [
    { name: "PostgreSQL", status: "healthy" as const, category: "core" as const, latency_ms: 1.2 },
    { name: "Redis", status: "healthy" as const, category: "core" as const, latency_ms: 0.8 },
    { name: "LiteLLM Gateway", status: "healthy" as const, category: "core" as const, latency_ms: 4.5 },
  ],
  inference_backends: [
    { name: "Mock LLM Backend", status: "healthy" as const, category: "inference" as const, latency_ms: 2.1 },
    { name: "Ollama Demo Backend", status: "healthy" as const, category: "inference" as const, latency_ms: 8.4 },
    {
      name: "NVIDIA vLLM Backend",
      status: "disabled" as const,
      category: "inference" as const,
      reason: "hardware_gated_nvidia_profile_inactive",
    },
  ],
  monitoring_services: [
    { name: "FastAPI Metrics Writer", status: "healthy" as const, category: "monitoring" as const },
    {
      name: "Prometheus",
      status: "unknown" as const,
      category: "monitoring" as const,
      reason: "isolated_on_monitoring_net",
    },
    {
      name: "Grafana",
      status: "unknown" as const,
      category: "monitoring" as const,
      reason: "isolated_on_grafana_net",
    },
  ],
  quota_recovery: {
    outbox_pending: 2,
    outbox_dead_letter: 0,
    outbox_oldest_pending_age_seconds: 12.5,
    inference_unknown: 1,
    inference_in_flight: 0,
    inference_stale: 0,
    worker_last_iteration_at: "2026-12-15T17:09:50Z",
    last_reconciliation_at: null,
    last_reconciliation_outcome: null,
  },
  metrics_collection: {
    enabled: true,
    status: "healthy" as const,
    freshness_limit_seconds: 30,
    file_exists: true,
    file_age_seconds: 4.2,
    last_success_at: "2026-12-15T17:09:56Z",
    last_error: null,
    failure_count: 0,
  },
  grafana_launch_path: "/grafana/",
};

describe("AdminSystemPage & Monitoring UI", () => {
  beforeEach(() => {
    clearSessionTokens();
    document.cookie = "vk_csrf_token=csrf-test-token; path=/";
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders extended monitoring sections, honest unknown isolation states, and launches Grafana via proxy session", async () => {
    const openMock = vi.fn().mockReturnValue({});
    vi.stubGlobal("open", openMock);

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/v1/auth/refresh") {
        return new Response(
          JSON.stringify({
            access_token: "admin-jwt",
            expires_in: 900,
            csrf_token: "csrf-test-token",
            user: SAMPLE_ADMIN,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/admin/system/overview") {
        return new Response(JSON.stringify(SAMPLE_OVERVIEW), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/v1/admin/monitoring/grafana-session" && init?.method === "POST") {
        const headers = init.headers as Record<string, string>;
        expect(headers["X-CSRF-Token"]).toBe("csrf-test-token");
        return new Response(
          JSON.stringify({
            status: "grafana_session_active",
            expires_in: 900,
            grafana_path: "/grafana/",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ error: { message: "Unhandled" } }), { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/admin/system"]}>
        <App />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/System Infrastructure & Monitoring Health/i)).toBeInTheDocument();
    });

    expect(screen.getByText("inference_unknown_requests_present")).toBeInTheDocument();
    expect(screen.getByText("Ollama Demo Backend")).toBeInTheDocument();
    expect(screen.getByText("isolated_on_monitoring_net")).toBeInTheDocument();
    expect(screen.getByText(/metrics\.prom: present/i)).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Open Grafana/i }));

    await waitFor(() => {
      expect(openMock).toHaveBeenCalledWith("/grafana/", "_blank", "noopener,noreferrer");
      expect(screen.getByText(/Grafana proxy session active/i)).toBeInTheDocument();
    });
  });

  it("blocks student access from /admin/system", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/v1/auth/refresh") {
        return new Response(
          JSON.stringify({
            access_token: "student-jwt",
            expires_in: 900,
            csrf_token: "csrf-test-token",
            user: SAMPLE_STUDENT,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/v1/user/usage")) {
        return new Response(
          JSON.stringify({
            period_day: "2026-12-15",
            period_month: "2026-12",
            scopes: [],
            total_requests_today: 0,
            total_tokens_today: 0,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/admin/system"]}>
        <App />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /Open Grafana/i })).not.toBeInTheDocument();
    });
  });
});

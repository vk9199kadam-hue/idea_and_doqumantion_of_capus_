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
  last_login_at: "2026-12-16T10:00:00Z",
  created_at: "2026-12-16T09:00:00Z",
  updated_at: "2026-12-16T10:00:00Z",
  allowed_models: ["vk-campus-default"],
};

const SAMPLE_STUDENT = {
  ...SAMPLE_ADMIN,
  id: "11111111-1111-1111-1111-111111111111",
  email: "student@vk.edu",
  full_name: "Aarav Patel",
  role: "student" as const,
};

const SAMPLE_MODEL = {
  id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  alias: "vk-campus-qwen-ext",
  display_name: "Qwen 4 External",
  provider_type: "external_vllm" as const,
  upstream_model_id: "Qwen/Qwen4-35B-A3B",
  api_base: "https://10.240.1.10:8443/v1",
  secret_ref: "VLLM_API_KEY",
  has_secret_ref: true,
  context_length: 8192,
  max_output_tokens: 2048,
  supports_streaming: true,
  supports_reasoning: false,
  supports_tools: false,
  student_allowed: true,
  scope: "campus" as const,
  is_active: false,
  is_default: false,
  config_version: 1,
  sync_status: "pending" as const,
  synced_config_version: null,
  is_drifted: false,
  litellm_model_id: null,
  last_synced_at: null,
  last_sync_error: null,
  health_status: "unknown" as const,
  last_health_checked_at: null,
  last_health_error: null,
  deactivated_at: null,
  created_by_user_id: SAMPLE_ADMIN.id,
  updated_by_user_id: SAMPLE_ADMIN.id,
  created_at: "2026-12-16T10:00:00Z",
  updated_at: "2026-12-16T10:00:00Z",
};

describe("Admin Model Registry UI", () => {
  beforeEach(() => {
    clearSessionTokens();
    document.cookie = "vk_csrf_token=csrf-h2; path=/";
    vi.restoreAllMocks();
  });

  afterEach(() => {
    clearSessionTokens();
  });

  it("renders registered models and triggers activate action safely without exposing raw secrets", async () => {
    let modelState = { ...SAMPLE_MODEL };

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/auth/refresh")) {
        return new Response(
          JSON.stringify({
            access_token: "admin-access-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-h2",
            user: SAMPLE_ADMIN,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.endsWith("/api/v1/auth/me")) {
        return new Response(JSON.stringify(SAMPLE_ADMIN), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/v1/admin/models/audit?limit=20")) {
        return new Response(
          JSON.stringify({
            items: [
              {
                id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                model_id: modelState.id,
                model_alias: modelState.alias,
                config_version: modelState.config_version,
                action: "registered",
                actor_kind: "admin_user",
                actor_user_id: SAMPLE_ADMIN.id,
                diff_summary: { secret_ref: "VLLM_API_KEY" },
                client_ip: "127.0.0.1",
                created_at: "2026-12-16T10:00:00Z",
              },
            ],
            total: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.endsWith("/api/v1/admin/models") && (!init || init.method === undefined || init.method === "GET")) {
        return new Response(
          JSON.stringify({
            items: [modelState],
            total: 1,
            active_count: modelState.is_active ? 1 : 0,
            synced_count: 0,
            drifted_count: 0,
            failed_sync_count: 0,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.endsWith(`/api/v1/admin/models/${modelState.id}/activate`) && init?.method === "POST") {
        modelState = { ...modelState, is_active: true, config_version: 2 };
        return new Response(JSON.stringify(modelState), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "not mocked" }), { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/admin/models"]}>
        <App />
      </MemoryRouter>
    );

    const matches = await screen.findAllByText("vk-campus-qwen-ext");
    expect(matches.length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("VLLM_API_KEY")).toBeInTheDocument();
    expect(screen.getByText("Inactive")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /^Activate$/i }));

    await waitFor(() => {
      expect(screen.getByText(/Activated 'vk-campus-qwen-ext'/i)).toBeInTheDocument();
      expect(screen.getByText("Active")).toBeInTheDocument();
    });
  });

  it("blocks non-admin student access to /admin/models", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/auth/refresh")) {
        return new Response(
          JSON.stringify({
            access_token: "student-access-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-s",
            user: SAMPLE_STUDENT,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.endsWith("/api/v1/portal/overview")) {
        return new Response(
          JSON.stringify({
            user: SAMPLE_STUDENT,
            active_sessions_count: 1,
            deployment_mode: "development",
            allowed_models: ["vk-campus-default"],
            quota_engine_status: "active",
            quota_summary: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ detail: "forbidden" }), { status: 403 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/admin/models"]}>
        <App />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.queryByText("Dynamic Model Registry")).not.toBeInTheDocument();
    });
  });
});

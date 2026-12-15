import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { clearSessionTokens } from "../lib/apiClient";
import type {
  AdminUsageSummaryResponse,
  QuotaPolicyPage,
  UserApiKeyItem,
  UserApiKeyUsage,
  UserUsageSummary,
} from "../types/api";

const STUDENT_USER = {
  id: "11111111-1111-1111-1111-111111111111",
  email: "student@vk.edu",
  campus_id: "STU-101",
  full_name: "Aarav Patel",
  department: "Computer Science",
  role: "student" as const,
  is_active: true,
  is_locked: false,
  must_change_password: false,
  last_login_at: "2026-12-15T10:00:00Z",
  created_at: "2026-12-15T09:00:00Z",
  updated_at: "2026-12-15T10:00:00Z",
  allowed_models: ["vk-campus-default", "vk-campus-fast"],
};

const ADMIN_USER = {
  ...STUDENT_USER,
  id: "22222222-2222-2222-2222-222222222222",
  email: "admin@vk.edu",
  full_name: "Dr. Admin",
  role: "admin" as const,
  allowed_models: ["vk-campus-default", "vk-campus-fast", "vk-campus-reasoning"],
};

const SAMPLE_KEY: UserApiKeyItem = {
  id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  key_prefix: "vk-user-0123456789ab",
  tier: "tier2",
  status: "active",
  effective_status: "active",
  is_expired: false,
  hmac_key_version: 1,
  owner_user_id: STUDENT_USER.id,
  name: "Thesis CLI Key",
  description: "Personal research",
  allowed_models: ["vk-campus-default"],
  effective_allowed_models: ["vk-campus-default"],
  expires_at: "2027-03-15T10:00:00Z",
  last_used_at: null,
  revoked_at: null,
  revocation_reason: null,
  created_at: "2026-12-15T10:00:00Z",
  updated_at: "2026-12-15T10:00:00Z",
};

const ACTIVE_USER_USAGE: UserUsageSummary = {
  user_id: STUDENT_USER.id,
  role: "student",
  quota_engine_status: "active",
  quota_day: "2026-12-15",
  quota_month: "2026-12",
  user_scope: {
    scope_id: `user:${STUDENT_USER.id}`,
    scope_kind: "user",
    policy_source: "config_role_student",
    rpm_limit: 12,
    rpm_used: 3,
    rpm_remaining: 9,
    tpm_limit: 24000,
    tpm_used: 1200,
    tpm_remaining: 22800,
    daily_token_limit: 60000,
    daily_tokens_used: 4500,
    daily_tokens_remaining: 55500,
    monthly_token_limit: 600000,
    monthly_tokens_used: 18500,
    monthly_tokens_remaining: 581500,
    max_output_tokens: 1500,
    quota_day: "2026-12-15",
    quota_month: "2026-12",
    rpm_reset_at: "2026-12-15T10:05:00Z",
    tpm_reset_at: "2026-12-15T10:05:00Z",
    daily_reset_at: "2026-12-16T00:00:00Z",
    monthly_reset_at: "2027-01-01T00:00:00Z",
  },
  today_requests: 5,
  today_input_tokens: 1500,
  today_output_tokens: 3000,
  today_reasoning_tokens: 200,
  today_total_tokens: 4500,
  month_requests: 21,
  month_input_tokens: 6500,
  month_output_tokens: 12000,
  month_reasoning_tokens: 900,
  month_total_tokens: 18500,
};

const KEY_USAGE_RESPONSE: UserApiKeyUsage = {
  api_key_id: SAMPLE_KEY.id,
  key_prefix: SAMPLE_KEY.key_prefix,
  name: SAMPLE_KEY.name,
  tier: "tier2",
  status: "active",
  quota_engine_status: "active",
  quota_day: "2026-12-15",
  quota_month: "2026-12",
  key_scope: {
    ...ACTIVE_USER_USAGE.user_scope,
    scope_id: `key:${SAMPLE_KEY.id}`,
    scope_kind: "api_key",
    policy_source: "config_tier2_default",
    daily_token_limit: 50000,
    daily_tokens_used: 1200,
    daily_tokens_remaining: 48800,
  },
  owner_user_scope: ACTIVE_USER_USAGE.user_scope,
  shared_user_budget_note:
    "Tier 2 personal API keys enforce both key-level limits and the shared owner user budget across all personal keys and portal Playground sessions.",
  today_key_requests: 2,
  today_key_total_tokens: 1200,
  month_key_requests: 4,
  month_key_total_tokens: 3400,
};

const ADMIN_POLICY_PAGE: QuotaPolicyPage = {
  items: [
    {
      id: "pppppppp-pppp-pppp-pppp-pppppppppppp",
      scope_type: "user_override",
      scope_key: `user:${STUDENT_USER.id}`,
      role_name: null,
      user_id: STUDENT_USER.id,
      api_key_id: null,
      rpm_limit: 25,
      tpm_limit: 30000,
      daily_token_limit: 80000,
      monthly_token_limit: 500000,
      max_output_tokens: 1800,
      is_enabled: true,
      notes: "Lab exemption",
      created_at: "2026-12-15T09:00:00Z",
      updated_at: "2026-12-15T10:00:00Z",
    },
  ],
  total: 1,
  page: 1,
  page_size: 20,
  configurable_defaults: {
    "role:student": {
      rpm_limit: 12,
      tpm_limit: 24000,
      daily_token_limit: 60000,
      monthly_token_limit: 600000,
      max_output_tokens: 1500,
    },
    "role:teacher": {
      rpm_limit: 30,
      tpm_limit: 60000,
      daily_token_limit: 250000,
      monthly_token_limit: 2500000,
      max_output_tokens: 2048,
    },
    "role:admin": {
      rpm_limit: 60,
      tpm_limit: 120000,
      daily_token_limit: 500000,
      monthly_token_limit: 5000000,
      max_output_tokens: 4096,
    },
  },
  safety_ceilings: {
    rpm_limit: 300,
    tpm_limit: 1000000,
    daily_token_limit: 10000000,
    monthly_token_limit: 100000000,
    max_output_tokens: 8192,
  },
};

const ADMIN_USAGE_SUMMARY: AdminUsageSummaryResponse = {
  items: [
    {
      group_key: "api_key_tier1:college-chatbot:vk-campus-default",
      caller_kind: "service",
      auth_method: "api_key_tier1",
      user_id: null,
      user_email: null,
      user_role: null,
      api_key_id: "cccccccc-cccc-cccc-cccc-cccccccccccc",
      service_name: "college-chatbot",
      model: "vk-campus-default",
      request_count: 14,
      completed_count: 14,
      failed_count: 0,
      unknown_settled_count: 0,
      input_tokens: 4200,
      output_tokens: 6800,
      reasoning_tokens: 0,
      total_tokens: 11000,
    },
  ],
  totals: {
    request_count: 14,
    completed_count: 14,
    failed_count: 0,
    unknown_settled_count: 0,
    input_tokens: 4200,
    output_tokens: 6800,
    reasoning_tokens: 0,
    total_tokens: 11000,
  },
  total: 1,
  page: 1,
  page_size: 20,
  group_by: "caller",
};

describe("Phase 6.8 Quota & Usage Portal UI", () => {
  beforeEach(() => {
    clearSessionTokens();
    document.cookie = "vk_csrf_token=csrf-p68-test; path=/;";
    localStorage.clear();
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders user quota headroom and withholds unavailable counters as degraded", async () => {
    let degradedMode = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/auth/refresh") {
        return new Response(
          JSON.stringify({
            access_token: "student-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: null,
            refresh_token: null,
            user: STUDENT_USER,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/user/usage") {
        const payload: UserUsageSummary = degradedMode
          ? {
              ...ACTIVE_USER_USAGE,
              quota_engine_status: "degraded",
              user_scope: {
                ...ACTIVE_USER_USAGE.user_scope,
                rpm_used: 0,
                rpm_remaining: 12,
                daily_tokens_used: 0,
                daily_tokens_remaining: 60000,
              },
            }
          : ACTIVE_USER_USAGE;
        return new Response(JSON.stringify(payload), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("Not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/usage"]}>
        <App />
      </MemoryRouter>
    );

    expect(await screen.findByText(/Quota Engine Active/i)).toBeInTheDocument();
    expect(screen.getByText(/1,500 tokens/i)).toBeInTheDocument();
    expect(screen.getByText(/55,500 remaining/i)).toBeInTheDocument();
    expect(screen.getByText(/581,500 remaining/i)).toBeInTheDocument();
    expect(screen.getByText(/18,500 tokens/i)).toBeInTheDocument();
    expect(screen.queryByText(/Quota Governance/i)).not.toBeInTheDocument();

    // Switch to degraded state and refresh: live remaining counters must NOT appear as valid
    degradedMode = true;
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Refresh/i }));

    expect(await screen.findByText(/Quota Engine Degraded \/ Unavailable/i)).toBeInTheDocument();
    expect(screen.getAllByText(/Live counter unavailable/i).length).toBe(4);
    expect(screen.queryByText(/55,500 remaining/i)).not.toBeInTheDocument();
  });

  it("displays Tier 2 API key usage alongside shared owner-user budget in /keys", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/auth/refresh") {
        return new Response(
          JSON.stringify({
            access_token: "student-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: null,
            refresh_token: null,
            user: STUDENT_USER,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/v1/user/api-keys?")) {
        return new Response(
          JSON.stringify({ items: [SAMPLE_KEY], total: 1, page: 1, page_size: 12 }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === `/api/v1/user/api-keys/${SAMPLE_KEY.id}/usage`) {
        return new Response(JSON.stringify(KEY_USAGE_RESPONSE), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("Not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/keys"]}>
        <App />
      </MemoryRouter>
    );

    const keyTitles = await screen.findAllByText("Thesis CLI Key");
    expect(keyTitles.length).toBeGreaterThanOrEqual(1);
    const user = userEvent.setup();
    await user.click(screen.getAllByRole("button", { name: /^Usage$/i })[0]);

    expect(await screen.findByText(/API Key Quota & Usage: Thesis CLI Key/i)).toBeInTheDocument();
    expect(screen.getByText(/Shared Owner Budget/i)).toBeInTheDocument();
    expect(screen.getByText(/1,200 \/ 50,000/i)).toBeInTheDocument();
    expect(screen.getByText(/4,500 \/ 60,000/i)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("key_hash");
  });

  it("supports admin quota policies, overrides, usage summary, and confirmed Redis reconciliation", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";

      if (url === "/api/v1/auth/refresh") {
        return new Response(
          JSON.stringify({
            access_token: "admin-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: null,
            refresh_token: null,
            user: ADMIN_USER,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/v1/admin/quotas/policies?")) {
        return new Response(JSON.stringify(ADMIN_POLICY_PAGE), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/api/v1/admin/users?")) {
        return new Response(JSON.stringify({ items: [], total: 0, page: 1, page_size: 50 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/api/v1/admin/api-keys?")) {
        return new Response(JSON.stringify({ items: [], total: 0, page: 1, page_size: 50 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/v1/admin/quotas/policies/role/student" && method === "PUT") {
        return new Response(
          JSON.stringify({
            ...ADMIN_POLICY_PAGE.items[0],
            scope_type: "role_default",
            scope_key: "role:student",
            role_name: "student",
            user_id: null,
            rpm_limit: 18,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === `/api/v1/admin/quotas/users/${STUDENT_USER.id}` && method === "DELETE") {
        return new Response(
          JSON.stringify({ status: "deleted", scope_type: "user_override", scope_key: `user:${STUDENT_USER.id}` }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/v1/admin/usage/summary?")) {
        return new Response(JSON.stringify(ADMIN_USAGE_SUMMARY), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/v1/admin/quotas/reconcile" && method === "POST") {
        return new Response(
          JSON.stringify({
            executed: true,
            reason: "ok",
            epoch: 7,
            quota_day: "2026-12-15",
            quota_month: "2026-12",
            scopes_rebuilt: 4,
            journal_entries_replayed: 1,
            superseded_outbox_count: 2,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response("Not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/admin/quotas"]}>
        <App />
      </MemoryRouter>
    );

    expect(await screen.findByText(/Deployment Safety Ceilings/i)).toBeInTheDocument();
    expect(screen.getByText("100,000,000")).toBeInTheDocument();

    const user = userEvent.setup();
    const rpmInput = screen.getByLabelText("RPM Limit") as HTMLInputElement;
    await user.clear(rpmInput);
    await user.type(rpmInput, "18");
    await user.click(screen.getByRole("button", { name: /Save Policy/i }));
    expect(await screen.findByText(/Saved quota policy for role:student/i)).toBeInTheDocument();

    // Remove user override
    await user.click(screen.getByRole("button", { name: /^Delete$/i }));
    expect(await screen.findByText(/Removed override user:/i)).toBeInTheDocument();

    // Switch to Campus Usage tab
    await user.click(screen.getByRole("button", { name: /Campus Usage/i }));
    expect(await screen.findByText("college-chatbot")).toBeInTheDocument();
    expect(screen.getAllByText("11,000").length).toBeGreaterThanOrEqual(1);

    // Switch to Reconcile Redis tab and verify confirmation step
    await user.click(screen.getByRole("button", { name: /Reconcile Redis/i }));
    await user.click(screen.getByRole("button", { name: /Rebuild Redis Quotas/i }));
    expect(await screen.findByText(/Confirm Administrator Redis Quota Reconciliation/i)).toBeInTheDocument();
    await user.type(screen.getByLabelText("Reconciliation reason"), "Audit test");
    await user.click(screen.getByRole("button", { name: /Confirm Rebuild/i }));

    expect(await screen.findByText(/Redis rebuild completed at epoch 7/i)).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText("7")).toBeInTheDocument();
    });
  });
});

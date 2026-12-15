import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { clearSessionTokens } from "../lib/apiClient";
import type { AdminApiKeyItem, UserApiKeyItem } from "../types/api";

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

const SAMPLE_TIER2_KEY: UserApiKeyItem = {
  id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  key_prefix: "vk-user-0123456789ab",
  tier: "tier2",
  status: "active",
  effective_status: "active",
  is_expired: false,
  hmac_key_version: 1,
  owner_user_id: STUDENT_USER.id,
  name: "Lab Notebook Key",
  description: "Personal CLI access",
  allowed_models: ["vk-campus-default"],
  effective_allowed_models: ["vk-campus-default"],
  expires_at: "2027-03-15T10:00:00Z",
  last_used_at: null,
  revoked_at: null,
  revocation_reason: null,
  created_at: "2026-12-15T10:00:00Z",
  updated_at: "2026-12-15T10:00:00Z",
};

const SAMPLE_TIER1_KEY: AdminApiKeyItem = {
  id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
  key_prefix: "vk-campus-fedcba987654",
  tier: "tier1",
  status: "active",
  effective_status: "active",
  is_expired: false,
  hmac_key_version: 1,
  service_name: "college-chatbot",
  owner_user_id: null,
  name: "Chatbot Prod Key",
  description: "Trusted college chatbot backend",
  allowed_models: ["vk-campus-default", "vk-campus-fast"],
  effective_allowed_models: ["vk-campus-default", "vk-campus-fast"],
  created_by_user_id: ADMIN_USER.id,
  revoked_by_user_id: null,
  rotated_from_key_id: null,
  replaced_by_key_id: null,
  expires_at: null,
  last_used_at: "2026-12-15T10:30:00Z",
  revoked_at: null,
  revocation_reason: null,
  created_at: "2026-12-15T10:00:00Z",
  updated_at: "2026-12-15T10:30:00Z",
};

describe("Phase 5.8 API Key Management UI", () => {
  beforeEach(() => {
    clearSessionTokens();
    document.cookie = "vk_csrf_token=csrf-ui-test; path=/;";
    localStorage.clear();
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("supports Tier 2 empty state, creation, one-time copy/clear, inspect, revoke, and error handling", async () => {
    const rawTier2Secret = `vk-user-0123456789ab.${"S".repeat(43)}`;
    let userKeys: UserApiKeyItem[] = [];

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      const headers = (init?.headers || {}) as Record<string, string>;

      if (url === "/api/v1/auth/refresh") {
        return new Response(
          JSON.stringify({
            access_token: "student-mem-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-ui-test",
            refresh_token: null,
            user: STUDENT_USER,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/v1/user/api-keys?") && method === "GET") {
        expect(headers["Authorization"]).toBe("Bearer student-mem-jwt");
        return new Response(
          JSON.stringify({
            items: userKeys,
            total: userKeys.length,
            page: 1,
            page_size: 12,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/user/api-keys" && method === "POST") {
        expect(headers["Authorization"]).toBe("Bearer student-mem-jwt");
        expect(headers["X-CSRF-Token"]).toBe("csrf-ui-test");
        expect(headers["Authorization"]).not.toContain("vk-user-");
        if (userKeys.length >= 1) {
          return new Response(
            JSON.stringify({
              error: {
                type: "max_active_api_keys_exceeded",
                message: "Maximum limit of 10 active personal API keys reached.",
              },
            }),
            { status: 409, headers: { "Content-Type": "application/json" } }
          );
        }
        userKeys = [SAMPLE_TIER2_KEY];
        return new Response(
          JSON.stringify({ ...SAMPLE_TIER2_KEY, api_key: rawTier2Secret }),
          { status: 201, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === `/api/v1/user/api-keys/${SAMPLE_TIER2_KEY.id}` && method === "GET") {
        return new Response(JSON.stringify(SAMPLE_TIER2_KEY), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === `/api/v1/user/api-keys/${SAMPLE_TIER2_KEY.id}/revoke` && method === "POST") {
        const revoked = {
          ...SAMPLE_TIER2_KEY,
          status: "revoked" as const,
          effective_status: "revoked" as const,
          revoked_at: "2026-12-15T11:00:00Z",
          revocation_reason: "workstation rotated",
        };
        userKeys = [revoked];
        return new Response(JSON.stringify(revoked), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/v1/portal/overview") {
        return new Response(
          JSON.stringify({
            user: STUDENT_USER,
            active_sessions_count: 1,
            deployment_mode: "laptop-demo",
            allowed_models: STUDENT_USER.allowed_models,
            quota_engine_status: "step5_6_pending",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response("Not Found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/keys"]}>
        <App />
      </MemoryRouter>
    );

    // Loading then empty state
    expect(await screen.findByText(/No personal API keys found/i)).toBeInTheDocument();
    expect(screen.getByText(/10 active personal keys/i)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Service Keys/i })).not.toBeInTheDocument();

    const user = userEvent.setup();
    const writeTextMock = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);

    // Open mobile menu drawer cleanly to confirm mobile navigation includes API Keys
    await user.click(screen.getByRole("button", { name: /Toggle navigation menu/i }));
    expect(screen.getAllByRole("link", { name: /API Keys/i }).length).toBeGreaterThanOrEqual(1);

    // Create Tier 2 personal key
    await user.click(screen.getByRole("button", { name: /New Personal Key/i }));
    await user.type(screen.getByLabelText(/Key Name/i), "Lab Notebook Key");
    await user.click(screen.getByRole("button", { name: /^Create Key$/i }));

    // One-time reveal dialog shows secret + warning + Copy action
    expect(await screen.findByText(/Save Your New API Key Now/i)).toBeInTheDocument();
    const revealedInput = screen.getByLabelText(/One-Time Raw API Key/i) as HTMLInputElement;
    expect(revealedInput.value).toBe(rawTier2Secret);

    await user.click(screen.getByRole("button", { name: /Copy Key/i }));
    expect(writeTextMock).toHaveBeenCalledWith(rawTier2Secret);
    expect(await screen.findByText(/Copied/i)).toBeInTheDocument();

    // Closing clears raw secret from DOM/memory and never stored in localStorage/sessionStorage
    await user.click(screen.getByRole("button", { name: /I Have Saved This Key/i }));
    expect(screen.queryByDisplayValue(rawTier2Secret)).not.toBeInTheDocument();
    expect(JSON.stringify(localStorage)).not.toContain(rawTier2Secret);
    expect(JSON.stringify(sessionStorage)).not.toContain(rawTier2Secret);

    // Inspect metadata modal
    await user.click(screen.getAllByRole("button", { name: /Inspect/i })[0]);
    expect(await screen.findByText(/API Key Metadata/i)).toBeInTheDocument();
    expect(screen.getByText(/Personal CLI access/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Close$/i }));

    // Trigger 409 max-active-keys error display
    await user.click(screen.getByRole("button", { name: /New Personal Key/i }));
    await user.type(screen.getByLabelText(/Key Name/i), "Over Limit Key");
    await user.click(screen.getByRole("button", { name: /^Create Key$/i }));
    expect(
      await screen.findByText(/Maximum limit of 10 active personal API keys reached/i)
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Close create dialog/i }));

    // Revoke with confirmation modal
    await user.click(screen.getAllByRole("button", { name: /Revoke/i })[0]);
    expect(await screen.findByText(/Revoke API Key\?/i)).toBeInTheDocument();
    await user.type(screen.getByLabelText(/Revocation Reason/i), "workstation rotated");
    await user.click(screen.getByRole("button", { name: /Confirm Revoke/i }));
    expect(await screen.findByText(/Revoked personal API key/i)).toBeInTheDocument();
  });

  it("blocks students from /admin/api-keys and lets admins create/inspect/revoke Tier 1 service keys", async () => {
    const rawTier1Secret = `vk-campus-fedcba987654.${"T".repeat(43)}`;
    let adminKeys: AdminApiKeyItem[] = [];
    let currentUser = STUDENT_USER as typeof STUDENT_USER | typeof ADMIN_USER;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();

      if (url === "/api/v1/auth/refresh") {
        return new Response(
          JSON.stringify({
            access_token: currentUser.role === "admin" ? "admin-mem-jwt" : "stu-mem-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-ui-test",
            refresh_token: null,
            user: currentUser,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/portal/overview") {
        return new Response(
          JSON.stringify({
            user: currentUser,
            active_sessions_count: 1,
            deployment_mode: "laptop-demo",
            allowed_models: currentUser.allowed_models,
            quota_engine_status: "step5_6_pending",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/admin/system/overview") {
        return new Response(
          JSON.stringify({
            status: "ready",
            postgres: "up",
            redis: "up",
            litellm: "up",
            deployment_mode: "laptop-demo",
            allowed_gateway_models: ADMIN_USER.allowed_models,
            total_users: 2,
            active_users: 2,
            active_refresh_sessions: 1,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/v1/admin/api-keys?") && method === "GET") {
        return new Response(
          JSON.stringify({
            items: adminKeys,
            total: adminKeys.length,
            page: 1,
            page_size: 12,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/admin/api-keys/tier1" && method === "POST") {
        adminKeys = [SAMPLE_TIER1_KEY];
        return new Response(
          JSON.stringify({ ...SAMPLE_TIER1_KEY, api_key: rawTier1Secret }),
          { status: 201, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === `/api/v1/admin/api-keys/${SAMPLE_TIER1_KEY.id}` && method === "GET") {
        return new Response(JSON.stringify(SAMPLE_TIER1_KEY), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === `/api/v1/admin/api-keys/${SAMPLE_TIER1_KEY.id}/revoke` && method === "POST") {
        const revoked = {
          ...SAMPLE_TIER1_KEY,
          status: "revoked" as const,
          effective_status: "revoked" as const,
          revoked_at: "2026-12-15T11:15:00Z",
          revocation_reason: "retired",
        };
        adminKeys = [revoked];
        return new Response(JSON.stringify(revoked), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("Not Found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    // 1. Student visiting /admin/api-keys directly is redirected to Dashboard
    const { unmount } = render(
      <MemoryRouter initialEntries={["/admin/api-keys"]}>
        <App />
      </MemoryRouter>
    );
    expect(await screen.findByText(/Welcome, Aarav Patel/i)).toBeInTheDocument();
    expect(screen.queryByText(/Provision Tier 1 Service Key/i)).not.toBeInTheDocument();
    unmount();

    // 2. Admin visits /admin/api-keys, provisions Tier 1 key, inspects, and revokes
    clearSessionTokens();
    currentUser = ADMIN_USER;
    render(
      <MemoryRouter initialEntries={["/admin/api-keys"]}>
        <App />
      </MemoryRouter>
    );

    expect(await screen.findByText(/Tier 1 Service & Campus API Keys/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Service Keys/i })).toBeInTheDocument();

    const user = userEvent.setup();
    const writeTextMock = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    await user.click(screen.getByRole("button", { name: /New Tier 1 Service Key/i }));
    await user.type(screen.getByLabelText(/Key Label \/ Name/i), "Chatbot Prod Key");
    await user.click(screen.getByRole("button", { name: /Create Tier 1 Key/i }));

    expect(await screen.findByDisplayValue(rawTier1Secret)).toBeInTheDocument();
    expect(screen.getByText(/exclusively for trusted server-side applications/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Copy Key/i }));
    expect(writeTextMock).toHaveBeenCalledWith(rawTier1Secret);
    await user.click(screen.getByRole("button", { name: /I Have Saved This Key/i }));
    await waitFor(() => {
      expect(screen.queryByDisplayValue(rawTier1Secret)).not.toBeInTheDocument();
    });

    await user.click(screen.getAllByRole("button", { name: /Inspect/i })[0]);
    expect(await screen.findByText(/Trusted college chatbot backend/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Close$/i }));

    await user.click(screen.getAllByRole("button", { name: /Revoke/i })[0]);
    await user.click(screen.getByRole("button", { name: /Confirm Revoke/i }));
    expect(await screen.findByText(/Revoked TIER1 key/i)).toBeInTheDocument();
  });
});

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { clearSessionTokens, singleFlightRefresh } from "../lib/apiClient";

const SAMPLE_STUDENT = {
  id: "11111111-1111-1111-1111-111111111111",
  email: "student@vk.edu",
  campus_id: "STU-101",
  full_name: "Aarav Patel",
  department: "Computer Science",
  role: "student" as const,
  is_active: true,
  is_locked: false,
  must_change_password: false,
  last_login_at: "2026-12-14T10:00:00Z",
  created_at: "2026-12-14T09:00:00Z",
  updated_at: "2026-12-14T10:00:00Z",
  allowed_models: ["vk-campus-default", "vk-campus-fast"],
};

const SAMPLE_ADMIN = {
  ...SAMPLE_STUDENT,
  id: "22222222-2222-2222-2222-222222222222",
  email: "admin@vk.edu",
  full_name: "Dr. Admin",
  role: "admin" as const,
  allowed_models: ["vk-campus-default", "vk-campus-fast", "vk-campus-reasoning"],
};

describe("VK Campus AI Frontend Portal", () => {
  beforeEach(() => {
    clearSessionTokens();
    document.cookie = "vk_csrf_token=; expires=Thu, 01 Jan 1970 00:00:00 UTC; path=/;";
    localStorage.clear();
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders login screen when unauthenticated and hides admin links from students", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/auth/login") {
        return new Response(
          JSON.stringify({
            access_token: "mem-only-jwt-token",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-sig-123",
            refresh_token: null,
            user: SAMPLE_STUDENT,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/portal/overview") {
        return new Response(
          JSON.stringify({
            user: SAMPLE_STUDENT,
            active_sessions_count: 1,
            deployment_mode: "laptop-demo",
            allowed_models: SAMPLE_STUDENT.allowed_models,
            quota_engine_status: "step5_6_pending",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response("Not Found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/"]}>
        <App />
      </MemoryRouter>
    );

    expect(await screen.findByText(/Sign in with your campus account/i)).toBeInTheDocument();

    const user = userEvent.setup();
    await user.type(screen.getByLabelText(/Campus Email/i), "student@vk.edu");
    await user.type(screen.getByLabelText(/Password/i), "CampusPass123!");
    await user.click(screen.getByRole("button", { name: /Sign In/i }));

    expect(await screen.findByText(/Welcome, Aarav Patel/i)).toBeInTheDocument();
    expect(screen.queryByText(/User Directory/i)).not.toBeInTheDocument();
    // Verify access token was NEVER placed in localStorage or sessionStorage
    expect(JSON.stringify(localStorage)).not.toContain("mem-only-jwt-token");
    expect(JSON.stringify(sessionStorage)).not.toContain("mem-only-jwt-token");
  });

  it("shows Admin Directory navigation links only for admin role", async () => {
    document.cookie = "vk_csrf_token=csrf-cookie-xyz; path=/;";
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/auth/refresh") {
        const headers = init?.headers as Record<string, string>;
        expect(headers["X-CSRF-Token"]).toBe("csrf-cookie-xyz");
        return new Response(
          JSON.stringify({
            access_token: "admin-mem-jwt",
            token_type: "bearer",
            expires_in: 900,
            csrf_token: "csrf-cookie-xyz",
            refresh_token: null,
            user: SAMPLE_ADMIN,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url === "/api/v1/portal/overview") {
        return new Response(
          JSON.stringify({
            user: SAMPLE_ADMIN,
            active_sessions_count: 2,
            deployment_mode: "development",
            allowed_models: SAMPLE_ADMIN.allowed_models,
            quota_engine_status: "step5_6_pending",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response("Not Found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/"]}>
        <App />
      </MemoryRouter>
    );

    expect(await screen.findByText(/Welcome, Dr. Admin/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /User Directory/i })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Audit Logs/i })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /System Health/i })).toBeInTheDocument();
  });

  it("deduplicates concurrent refresh calls into a single-flight HTTP request", async () => {
    document.cookie = "vk_csrf_token=csrf-single-flight; path=/;";
    let refreshCount = 0;
    const fetchMock = vi.fn(async () => {
      refreshCount += 1;
      await new Promise((r) => setTimeout(r, 20));
      return new Response(
        JSON.stringify({
          access_token: "fresh-jwt",
          token_type: "bearer",
          expires_in: 900,
          csrf_token: "csrf-single-flight-2",
          refresh_token: null,
          user: SAMPLE_STUDENT,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    const [a, b, c] = await Promise.all([
      singleFlightRefresh(),
      singleFlightRefresh(),
      singleFlightRefresh(),
    ]);
    await waitFor(() => {
      expect(refreshCount).toBe(1);
    });
    expect(a?.access_token).toBe("fresh-jwt");
    expect(b?.access_token).toBe("fresh-jwt");
    expect(c?.access_token).toBe("fresh-jwt");
  });
});

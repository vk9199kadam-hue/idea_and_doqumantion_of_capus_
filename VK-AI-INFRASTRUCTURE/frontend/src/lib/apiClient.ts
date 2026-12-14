import type { TokenAuthResponse } from "../types/api";

/**
 * Memory-only security store: Access JWT NEVER touches localStorage, sessionStorage, or IndexedDB.
 */
let accessTokenMemory: string | null = null;
let csrfTokenMemory: string | null = null;
let refreshInFlight: Promise<TokenAuthResponse | null> | null = null;
let unauthorizedListener: (() => void) | null = null;

export class ApiClientError extends Error {
  readonly status: number;
  readonly errorType: string;
  readonly requestId: string | null;

  constructor(status: number, errorType: string, message: string, requestId: string | null = null) {
    super(message);
    this.status = status;
    this.errorType = errorType;
    this.requestId = requestId;
  }
}

export function setSessionTokens(accessToken: string | null, csrfToken: string | null = null): void {
  accessTokenMemory = accessToken;
  if (csrfToken !== null) {
    csrfTokenMemory = csrfToken;
  }
}

export function clearSessionTokens(): void {
  accessTokenMemory = null;
  csrfTokenMemory = null;
}

export function getAccessTokenInMemory(): string | null {
  return accessTokenMemory;
}

export function registerUnauthorizedListener(fn: (() => void) | null): void {
  unauthorizedListener = fn;
}

export function readCsrfCookie(): string | null {
  if (typeof document !== "undefined" && document.cookie) {
    const parts = document.cookie.split(";");
    for (const part of parts) {
      const idx = part.indexOf("=");
      if (idx === -1) continue;
      const name = part.slice(0, idx).trim();
      if (name === "vk_csrf_token") {
        return decodeURIComponent(part.slice(idx + 1).trim());
      }
    }
  }
  return csrfTokenMemory;
}

function makeRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `vk-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

async function parseErrorResponse(res: Response): Promise<ApiClientError> {
  const reqId = res.headers.get("X-Request-ID");
  try {
    const data = (await res.json()) as {
      error?: { type?: string; message?: string; request_id?: string };
      detail?: string | Array<{ msg?: string }>;
    };
    if (data?.error?.message) {
      return new ApiClientError(
        res.status,
        data.error.type || "api_error",
        data.error.message,
        data.error.request_id || reqId
      );
    }
    if (typeof data?.detail === "string") {
      return new ApiClientError(res.status, "api_error", data.detail, reqId);
    }
    if (Array.isArray(data?.detail) && data.detail[0]?.msg) {
      return new ApiClientError(res.status, "validation_error", data.detail[0].msg, reqId);
    }
  } catch {
    // fallback below
  }
  return new ApiClientError(res.status, "http_error", `Request failed with status ${res.status}.`, reqId);
}

/**
 * Single-flight refresh call: concurrent callers share one active Promise so refresh rotation
 * cannot race into false reuse detection.
 */
export async function singleFlightRefresh(): Promise<TokenAuthResponse | null> {
  if (refreshInFlight) {
    return refreshInFlight;
  }

  refreshInFlight = (async () => {
    const csrf = readCsrfCookie();
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      "X-Request-ID": makeRequestId(),
    };
    if (csrf) {
      headers["X-CSRF-Token"] = csrf;
    }

    try {
      const res = await fetch("/api/v1/auth/refresh", {
        method: "POST",
        credentials: "include",
        headers,
        body: JSON.stringify({ client_mode: "browser" }),
      });
      if (!res.ok) {
        clearSessionTokens();
        return null;
      }
      const data = (await res.json()) as TokenAuthResponse;
      setSessionTokens(data.access_token, data.csrf_token);
      return data;
    } catch {
      clearSessionTokens();
      return null;
    } finally {
      refreshInFlight = null;
    }
  })();

  return refreshInFlight;
}

export async function apiFetch<T>(
  path: string,
  options: RequestInit & { retryOnAuthError?: boolean } = {}
): Promise<T> {
  const { retryOnAuthError = true, headers: extraHeaders, ...rest } = options;
  const method = (rest.method || "GET").toUpperCase();
  const headers: Record<string, string> = {
    "X-Request-ID": makeRequestId(),
    ...(extraHeaders as Record<string, string> | undefined),
  };

  if (rest.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  if (accessTokenMemory) {
    headers["Authorization"] = `Bearer ${accessTokenMemory}`;
  }
  if (method !== "GET" && method !== "HEAD" && method !== "OPTIONS") {
    const csrf = readCsrfCookie();
    if (csrf && !headers["X-CSRF-Token"]) {
      headers["X-CSRF-Token"] = csrf;
    }
  }

  const res = await fetch(path, {
    ...rest,
    method,
    credentials: "include",
    headers,
  });

  if (
    res.status === 401 &&
    retryOnAuthError &&
    !path.startsWith("/api/v1/auth/login") &&
    !path.startsWith("/api/v1/auth/refresh")
  ) {
    const refreshed = await singleFlightRefresh();
    if (refreshed?.access_token) {
      return apiFetch<T>(path, { ...options, retryOnAuthError: false });
    }
    unauthorizedListener?.();
  }

  if (!res.ok) {
    throw await parseErrorResponse(res);
  }
  return (await res.json()) as T;
}

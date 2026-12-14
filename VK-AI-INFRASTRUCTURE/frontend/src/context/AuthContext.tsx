import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import {
  apiFetch,
  clearSessionTokens,
  readCsrfCookie,
  registerUnauthorizedListener,
  setSessionTokens,
  singleFlightRefresh,
} from "../lib/apiClient";
import type { TokenAuthResponse, UserPublic } from "../types/api";

interface AuthContextValue {
  user: UserPublic | null;
  loading: boolean;
  login: (email: string, password: string) => Promise<UserPublic>;
  logout: () => Promise<void>;
  logoutAll: () => Promise<number>;
  refreshUser: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [user, setUser] = useState<UserPublic | null>(null);
  const [loading, setLoading] = useState<boolean>(true);

  useEffect(() => {
    registerUnauthorizedListener(() => {
      clearSessionTokens();
      setUser(null);
    });
    return () => registerUnauthorizedListener(null);
  }, []);

  useEffect(() => {
    let active = true;
    const init = async () => {
      // Only attempt silent refresh bootstrap if CSRF session hint cookie exists.
      if (!readCsrfCookie()) {
        if (active) setLoading(false);
        return;
      }
      const data = await singleFlightRefresh();
      if (active) {
        setUser(data?.user ?? null);
        setLoading(false);
      }
    };
    void init();
    return () => {
      active = false;
    };
  }, []);

  const login = useCallback(async (email: string, password: string): Promise<UserPublic> => {
    const data = await apiFetch<TokenAuthResponse>("/api/v1/auth/login", {
      method: "POST",
      retryOnAuthError: false,
      body: JSON.stringify({ email, password, client_mode: "browser" }),
    });
    setSessionTokens(data.access_token, data.csrf_token);
    setUser(data.user);
    return data.user;
  }, []);

  const refreshUser = useCallback(async (): Promise<void> => {
    const me = await apiFetch<UserPublic>("/api/v1/auth/me");
    setUser(me);
  }, []);

  const logout = useCallback(async (): Promise<void> => {
    try {
      await apiFetch("/api/v1/auth/logout", {
        method: "POST",
        retryOnAuthError: false,
        body: JSON.stringify({}),
      });
    } finally {
      clearSessionTokens();
      setUser(null);
    }
  }, []);

  const logoutAll = useCallback(async (): Promise<number> => {
    try {
      const res = await apiFetch<{ status: string; revoked_sessions?: number }>(
        "/api/v1/auth/logout-all",
        {
          method: "POST",
          retryOnAuthError: false,
        }
      );
      return res.revoked_sessions ?? 0;
    } finally {
      clearSessionTokens();
      setUser(null);
    }
  }, []);

  return (
    <AuthContext.Provider value={{ user, loading, login, logout, logoutAll, refreshUser }}>
      {children}
    </AuthContext.Provider>
  );
};

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}

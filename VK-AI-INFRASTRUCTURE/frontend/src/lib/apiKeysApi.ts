import { apiFetch } from "./apiClient";
import type {
  AdminApiKeyCreateResponse,
  AdminApiKeyItem,
  AdminApiKeyPage,
  CreateTier1ApiKeyPayload,
  CreateUserApiKeyPayload,
  UserApiKeyCreateResponse,
  UserApiKeyItem,
  UserApiKeyPage,
} from "../types/api";

export interface ListUserKeysParams {
  page?: number;
  page_size?: number;
  status?: string;
  search?: string;
}

export interface ListAdminKeysParams extends ListUserKeysParams {
  tier?: string;
  service_name?: string;
}

export function listUserApiKeys(params: ListUserKeysParams = {}): Promise<UserApiKeyPage> {
  const qs = new URLSearchParams({
    page: String(params.page ?? 1),
    page_size: String(params.page_size ?? 12),
  });
  if (params.status) qs.set("status", params.status);
  if (params.search?.trim()) qs.set("search", params.search.trim());
  return apiFetch<UserApiKeyPage>(`/api/v1/user/api-keys?${qs.toString()}`);
}

export function createUserApiKey(
  payload: CreateUserApiKeyPayload
): Promise<UserApiKeyCreateResponse> {
  return apiFetch<UserApiKeyCreateResponse>("/api/v1/user/api-keys", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function getUserApiKeyDetail(keyId: string): Promise<UserApiKeyItem> {
  return apiFetch<UserApiKeyItem>(`/api/v1/user/api-keys/${encodeURIComponent(keyId)}`);
}

export function revokeUserApiKey(
  keyId: string,
  reason?: string | null
): Promise<UserApiKeyItem> {
  return apiFetch<UserApiKeyItem>(`/api/v1/user/api-keys/${encodeURIComponent(keyId)}/revoke`, {
    method: "POST",
    body: JSON.stringify(reason?.trim() ? { reason: reason.trim() } : {}),
  });
}

export function listAdminApiKeys(params: ListAdminKeysParams = {}): Promise<AdminApiKeyPage> {
  const qs = new URLSearchParams({
    page: String(params.page ?? 1),
    page_size: String(params.page_size ?? 12),
  });
  if (params.tier) qs.set("tier", params.tier);
  if (params.status) qs.set("status", params.status);
  if (params.service_name?.trim()) qs.set("service_name", params.service_name.trim());
  if (params.search?.trim()) qs.set("search", params.search.trim());
  return apiFetch<AdminApiKeyPage>(`/api/v1/admin/api-keys?${qs.toString()}`);
}

export function createTier1ApiKey(
  payload: CreateTier1ApiKeyPayload
): Promise<AdminApiKeyCreateResponse> {
  return apiFetch<AdminApiKeyCreateResponse>("/api/v1/admin/api-keys/tier1", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function getAdminApiKeyDetail(keyId: string): Promise<AdminApiKeyItem> {
  return apiFetch<AdminApiKeyItem>(`/api/v1/admin/api-keys/${encodeURIComponent(keyId)}`);
}

export function revokeAdminApiKey(
  keyId: string,
  reason?: string | null
): Promise<AdminApiKeyItem> {
  return apiFetch<AdminApiKeyItem>(`/api/v1/admin/api-keys/${encodeURIComponent(keyId)}/revoke`, {
    method: "POST",
    body: JSON.stringify(reason?.trim() ? { reason: reason.trim() } : {}),
  });
}

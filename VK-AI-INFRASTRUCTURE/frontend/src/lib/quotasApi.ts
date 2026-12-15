import { apiFetch } from "./apiClient";
import type {
  AdminUsageSummaryResponse,
  QuotaPolicyDeleteResponse,
  QuotaPolicyItem,
  QuotaPolicyPage,
  QuotaPolicyUpsertPayload,
  QuotaReconcileResponse,
  UsageGroupBy,
  UserApiKeyUsage,
  UserRole,
  UserUsageSummary,
} from "../types/api";

export interface ListQuotaPoliciesParams {
  scope_type?: string;
  scope_key?: string;
  is_enabled?: boolean;
  page?: number;
  page_size?: number;
}

export interface AdminUsageSummaryParams {
  quota_month?: string;
  quota_day?: string;
  auth_method?: string;
  service_name?: string;
  model?: string;
  group_by?: UsageGroupBy;
  page?: number;
  page_size?: number;
}

export function getUserUsage(): Promise<UserUsageSummary> {
  return apiFetch<UserUsageSummary>("/api/v1/user/usage");
}

export function getUserApiKeyUsage(keyId: string): Promise<UserApiKeyUsage> {
  return apiFetch<UserApiKeyUsage>(`/api/v1/user/api-keys/${encodeURIComponent(keyId)}/usage`);
}

export function listAdminQuotaPolicies(
  params: ListQuotaPoliciesParams = {}
): Promise<QuotaPolicyPage> {
  const qs = new URLSearchParams({
    page: String(params.page ?? 1),
    page_size: String(params.page_size ?? 25),
  });
  if (params.scope_type) qs.set("scope_type", params.scope_type);
  if (params.scope_key?.trim()) qs.set("scope_key", params.scope_key.trim());
  if (params.is_enabled !== undefined) qs.set("is_enabled", String(params.is_enabled));
  return apiFetch<QuotaPolicyPage>(`/api/v1/admin/quotas/policies?${qs.toString()}`);
}

export function upsertRoleQuotaPolicy(
  roleName: UserRole,
  payload: QuotaPolicyUpsertPayload
): Promise<QuotaPolicyItem> {
  return apiFetch<QuotaPolicyItem>(
    `/api/v1/admin/quotas/policies/role/${encodeURIComponent(roleName)}`,
    {
      method: "PUT",
      body: JSON.stringify(payload),
    }
  );
}

export function upsertUserQuotaOverride(
  userId: string,
  payload: QuotaPolicyUpsertPayload
): Promise<QuotaPolicyItem> {
  return apiFetch<QuotaPolicyItem>(
    `/api/v1/admin/quotas/users/${encodeURIComponent(userId)}`,
    {
      method: "PUT",
      body: JSON.stringify(payload),
    }
  );
}

export function deleteUserQuotaOverride(userId: string): Promise<QuotaPolicyDeleteResponse> {
  return apiFetch<QuotaPolicyDeleteResponse>(
    `/api/v1/admin/quotas/users/${encodeURIComponent(userId)}`,
    { method: "DELETE" }
  );
}

export function upsertApiKeyQuotaOverride(
  keyId: string,
  payload: QuotaPolicyUpsertPayload
): Promise<QuotaPolicyItem> {
  return apiFetch<QuotaPolicyItem>(
    `/api/v1/admin/quotas/api-keys/${encodeURIComponent(keyId)}`,
    {
      method: "PUT",
      body: JSON.stringify(payload),
    }
  );
}

export function deleteApiKeyQuotaOverride(keyId: string): Promise<QuotaPolicyDeleteResponse> {
  return apiFetch<QuotaPolicyDeleteResponse>(
    `/api/v1/admin/quotas/api-keys/${encodeURIComponent(keyId)}`,
    { method: "DELETE" }
  );
}

export function getAdminUsageSummary(
  params: AdminUsageSummaryParams = {}
): Promise<AdminUsageSummaryResponse> {
  const qs = new URLSearchParams({
    page: String(params.page ?? 1),
    page_size: String(params.page_size ?? 20),
    group_by: params.group_by ?? "caller",
  });
  if (params.quota_month?.trim()) qs.set("quota_month", params.quota_month.trim());
  if (params.quota_day?.trim()) qs.set("quota_day", params.quota_day.trim());
  if (params.auth_method) qs.set("auth_method", params.auth_method);
  if (params.service_name?.trim()) qs.set("service_name", params.service_name.trim());
  if (params.model?.trim()) qs.set("model", params.model.trim());
  return apiFetch<AdminUsageSummaryResponse>(`/api/v1/admin/usage/summary?${qs.toString()}`);
}

export function reconcileRedisQuotas(
  reason?: string | null
): Promise<QuotaReconcileResponse> {
  return apiFetch<QuotaReconcileResponse>("/api/v1/admin/quotas/reconcile", {
    method: "POST",
    body: JSON.stringify(reason?.trim() ? { reason: reason.trim() } : {}),
  });
}

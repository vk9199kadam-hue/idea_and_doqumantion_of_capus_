import { apiFetch } from "./apiClient";
import type {
  ModelProviderType,
  ModelRegistryAuditListResponse,
  ModelRegistryCreatePayload,
  ModelRegistryHealthResponse,
  ModelRegistryItem,
  ModelRegistryListResponse,
  ModelRegistryUpdatePayload,
} from "../types/api";

export interface ListAdminModelsParams {
  provider_type?: ModelProviderType;
  is_active?: boolean;
}

export function listAdminModels(
  params: ListAdminModelsParams = {}
): Promise<ModelRegistryListResponse> {
  const qs = new URLSearchParams();
  if (params.provider_type) qs.set("provider_type", params.provider_type);
  if (params.is_active !== undefined) qs.set("is_active", String(params.is_active));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return apiFetch<ModelRegistryListResponse>(`/api/v1/admin/models${suffix}`);
}

export function registerAdminModel(
  payload: ModelRegistryCreatePayload
): Promise<ModelRegistryItem> {
  return apiFetch<ModelRegistryItem>("/api/v1/admin/models", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function updateAdminModel(
  modelId: string,
  payload: ModelRegistryUpdatePayload
): Promise<ModelRegistryItem> {
  return apiFetch<ModelRegistryItem>(`/api/v1/admin/models/${encodeURIComponent(modelId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export function activateAdminModel(modelId: string): Promise<ModelRegistryItem> {
  return apiFetch<ModelRegistryItem>(
    `/api/v1/admin/models/${encodeURIComponent(modelId)}/activate`,
    { method: "POST" }
  );
}

export function deactivateAdminModel(modelId: string): Promise<ModelRegistryItem> {
  return apiFetch<ModelRegistryItem>(
    `/api/v1/admin/models/${encodeURIComponent(modelId)}/deactivate`,
    { method: "POST" }
  );
}

export function setDefaultAdminModel(modelId: string): Promise<ModelRegistryItem> {
  return apiFetch<ModelRegistryItem>(
    `/api/v1/admin/models/${encodeURIComponent(modelId)}/default`,
    { method: "POST" }
  );
}

export function checkAdminModelHealth(
  modelId: string,
  force = false
): Promise<ModelRegistryHealthResponse> {
  const qs = force ? "?force=true" : "";
  return apiFetch<ModelRegistryHealthResponse>(
    `/api/v1/admin/models/${encodeURIComponent(modelId)}/health-check${qs}`,
    { method: "POST" }
  );
}

export function listAdminModelAudit(
  modelId?: string,
  limit = 25
): Promise<ModelRegistryAuditListResponse> {
  if (modelId) {
    return apiFetch<ModelRegistryAuditListResponse>(
      `/api/v1/admin/models/${encodeURIComponent(modelId)}/audit?limit=${limit}`
    );
  }
  return apiFetch<ModelRegistryAuditListResponse>(`/api/v1/admin/models/audit?limit=${limit}`);
}

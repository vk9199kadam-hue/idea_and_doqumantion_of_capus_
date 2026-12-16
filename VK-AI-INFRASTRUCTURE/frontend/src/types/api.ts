export type UserRole = "student" | "teacher" | "admin";

export interface UserPublic {
  id: string;
  email: string;
  campus_id: string | null;
  full_name: string;
  department: string | null;
  role: UserRole;
  is_active: boolean;
  is_locked: boolean;
  must_change_password: boolean;
  last_login_at: string | null;
  created_at: string;
  updated_at: string;
  allowed_models: string[];
}

export interface TokenAuthResponse {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
  csrf_token: string | null;
  refresh_token: string | null;
  user: UserPublic;
}

export interface PortalQuotaSummary {
  quota_engine_status: "active" | "degraded";
  policy_source: string;
  rpm_limit: number;
  rpm_used: number;
  rpm_remaining: number;
  tpm_limit: number;
  tpm_used: number;
  tpm_remaining: number;
  daily_token_limit: number;
  daily_tokens_used: number;
  daily_tokens_remaining: number;
  monthly_token_limit: number;
  monthly_tokens_used: number;
  monthly_tokens_remaining: number;
  max_output_tokens: number;
  quota_day: string;
  quota_month: string;
}

export interface PortalOverview {
  user: UserPublic;
  active_sessions_count: number;
  deployment_mode: string;
  allowed_models: string[];
  quota_engine_status: string;
  quota_summary?: PortalQuotaSummary | null;
}

export interface ChatMessageInput {
  role: "system" | "user" | "assistant";
  content: string;
}

export interface ChatCompletionResponse {
  request_id: string;
  model: string;
  content: string;
  reasoning_content: string | null;
  usage: {
    prompt_tokens: number;
    completion_tokens: number;
    reasoning_tokens: number;
    total_tokens: number;
  };
}

export interface AdminUserItem {
  id: string;
  email: string;
  campus_id: string | null;
  full_name: string;
  department: string | null;
  role: UserRole;
  token_version: number;
  is_active: boolean;
  is_locked: boolean;
  failed_login_attempts: number;
  locked_until: string | null;
  must_change_password: boolean;
  created_by: string | null;
  last_login_at: string | null;
  created_at: string;
  updated_at: string;
  active_sessions_count: number;
}

export interface AdminUsersPage {
  items: AdminUserItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface AuditLogItem {
  id: string;
  actor_user_id: string | null;
  target_user_id: string | null;
  event_type: string;
  outcome: "success" | "failure" | "blocked";
  ip_address: string | null;
  user_agent: string | null;
  request_id: string | null;
  details_json: Record<string, unknown>;
  created_at: string;
}

export interface AuditLogsPage {
  items: AuditLogItem[];
  total: number;
  page: number;
  page_size: number;
}

export type ServiceHealthStatus =
  | "healthy"
  | "degraded"
  | "unavailable"
  | "disabled"
  | "unknown";

export interface ServiceStatusEntry {
  name: string;
  status: ServiceHealthStatus;
  category: "core" | "inference" | "monitoring";
  reason?: string | null;
  latency_ms?: number | null;
}

export interface QuotaRecoveryOverview {
  outbox_pending: number;
  outbox_dead_letter: number;
  outbox_oldest_pending_age_seconds: number;
  inference_unknown: number;
  inference_in_flight: number;
  inference_stale: number;
  worker_last_iteration_at?: string | null;
  last_reconciliation_at?: string | null;
  last_reconciliation_outcome?: string | null;
}

export interface MetricsCollectionOverview {
  enabled: boolean;
  status: ServiceHealthStatus;
  freshness_limit_seconds: number;
  file_exists: boolean;
  file_age_seconds?: number | null;
  last_success_at?: string | null;
  last_error?: string | null;
  failure_count: number;
}

export interface GrafanaSessionResponse {
  status: string;
  expires_in: number;
  grafana_path: string;
}

export interface AdminSystemOverview {
  status: string;
  health_status?: "healthy" | "degraded" | "unavailable";
  last_checked_at?: string;
  postgres: string;
  redis: string;
  litellm: string;
  deployment_mode: string;
  allowed_gateway_models: string[];
  total_users: number;
  active_users: number;
  active_refresh_sessions: number;
  degraded_reasons?: string[];
  core_services?: ServiceStatusEntry[];
  inference_backends?: ServiceStatusEntry[];
  monitoring_services?: ServiceStatusEntry[];
  quota_recovery?: QuotaRecoveryOverview;
  metrics_collection?: MetricsCollectionOverview;
  grafana_launch_path?: string;
}

export type ApiKeyTier = "tier1" | "tier2";
export type ApiKeyPersistedStatus = "active" | "revoked" | "rotated";
export type ApiKeyEffectiveStatus = ApiKeyPersistedStatus | "expired";

export interface UserApiKeyItem {
  id: string;
  key_prefix: string;
  tier: ApiKeyTier;
  status: ApiKeyPersistedStatus;
  effective_status: ApiKeyEffectiveStatus | string;
  is_expired: boolean;
  hmac_key_version: number;
  owner_user_id: string;
  name: string;
  description: string | null;
  allowed_models: string[] | null;
  effective_allowed_models: string[];
  expires_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  revocation_reason: string | null;
  created_at: string;
  updated_at: string;
}

export interface UserApiKeyCreateResponse extends UserApiKeyItem {
  api_key: string;
}

export interface UserApiKeyPage {
  items: UserApiKeyItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface CreateUserApiKeyPayload {
  name: string;
  description?: string | null;
  allowed_models?: string[] | null;
  expires_in_days?: number | null;
}

export interface AdminApiKeyItem {
  id: string;
  key_prefix: string;
  tier: ApiKeyTier;
  status: ApiKeyPersistedStatus;
  effective_status: ApiKeyEffectiveStatus | string;
  is_expired: boolean;
  hmac_key_version: number;
  service_name: string | null;
  owner_user_id: string | null;
  name: string;
  description: string | null;
  allowed_models: string[] | null;
  effective_allowed_models: string[];
  created_by_user_id: string | null;
  revoked_by_user_id: string | null;
  rotated_from_key_id: string | null;
  replaced_by_key_id: string | null;
  expires_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  revocation_reason: string | null;
  created_at: string;
  updated_at: string;
}

export interface AdminApiKeyCreateResponse extends AdminApiKeyItem {
  api_key: string;
}

export interface AdminApiKeyPage {
  items: AdminApiKeyItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface CreateTier1ApiKeyPayload {
  service_name: string;
  name: string;
  description?: string | null;
  allowed_models?: string[] | null;
  expires_in_days?: number | null;
}

export interface ScopeQuotaStatus {
  scope_id: string;
  scope_kind: string;
  policy_source: string;
  rpm_limit: number;
  rpm_used: number;
  rpm_remaining: number;
  tpm_limit: number;
  tpm_used: number;
  tpm_remaining: number;
  daily_token_limit: number;
  daily_tokens_used: number;
  daily_tokens_remaining: number;
  monthly_token_limit: number;
  monthly_tokens_used: number;
  monthly_tokens_remaining: number;
  max_output_tokens: number;
  quota_day: string;
  quota_month: string;
  rpm_reset_at: string;
  tpm_reset_at: string;
  daily_reset_at: string;
  monthly_reset_at: string;
}

export interface UserUsageSummary {
  user_id: string;
  role: UserRole;
  quota_engine_status: "active" | "degraded";
  quota_day: string;
  quota_month: string;
  user_scope: ScopeQuotaStatus;
  today_requests: number;
  today_input_tokens: number;
  today_output_tokens: number;
  today_reasoning_tokens: number;
  today_total_tokens: number;
  month_requests: number;
  month_input_tokens: number;
  month_output_tokens: number;
  month_reasoning_tokens: number;
  month_total_tokens: number;
}

export interface UserApiKeyUsage {
  api_key_id: string;
  key_prefix: string;
  name: string;
  tier: ApiKeyTier;
  status: string;
  quota_engine_status: "active" | "degraded";
  quota_day: string;
  quota_month: string;
  key_scope: ScopeQuotaStatus;
  owner_user_scope: ScopeQuotaStatus;
  shared_user_budget_note: string;
  today_key_requests: number;
  today_key_total_tokens: number;
  month_key_requests: number;
  month_key_total_tokens: number;
}

export interface QuotaLimitsSnapshot {
  rpm_limit: number;
  tpm_limit: number;
  daily_token_limit: number;
  monthly_token_limit: number;
  max_output_tokens: number;
}

export interface QuotaPolicyUpsertPayload extends QuotaLimitsSnapshot {
  is_enabled: boolean;
  notes?: string | null;
}

export interface QuotaPolicyItem {
  id: string;
  scope_type: string;
  scope_key: string;
  role_name: string | null;
  user_id: string | null;
  api_key_id: string | null;
  rpm_limit: number;
  tpm_limit: number;
  daily_token_limit: number;
  monthly_token_limit: number;
  max_output_tokens: number;
  is_enabled: boolean;
  notes: string | null;
  created_at: string;
  updated_at: string;
}

export interface QuotaPolicyPage {
  items: QuotaPolicyItem[];
  total: number;
  page: number;
  page_size: number;
  configurable_defaults: Record<string, QuotaLimitsSnapshot>;
  safety_ceilings: QuotaLimitsSnapshot;
}

export interface QuotaPolicyDeleteResponse {
  status: "deleted";
  scope_type: string;
  scope_key: string;
}

export interface AdminUsageSummaryItem {
  group_key: string;
  caller_kind: string;
  auth_method: string;
  user_id: string | null;
  user_email: string | null;
  user_role: string | null;
  api_key_id: string | null;
  service_name: string | null;
  model: string | null;
  request_count: number;
  completed_count: number;
  failed_count: number;
  unknown_settled_count: number;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
}

export interface AdminUsageTotals {
  request_count: number;
  completed_count: number;
  failed_count: number;
  unknown_settled_count: number;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
}

export type UsageGroupBy = "caller" | "model" | "service" | "user";

export interface AdminUsageSummaryResponse {
  items: AdminUsageSummaryItem[];
  totals: AdminUsageTotals;
  total: number;
  page: number;
  page_size: number;
  group_by: UsageGroupBy;
}

export interface QuotaReconcileResponse {
  executed: boolean;
  reason: string;
  epoch: number;
  quota_day: string;
  quota_month: string;
  scopes_rebuilt: number;
  journal_entries_replayed: number;
  superseded_outbox_count: number;
}

export type ModelProviderType = "mock_llm" | "ollama" | "docker_vllm" | "external_vllm";
export type ModelScope = "campus" | "demo" | "internal";
export type ModelSyncStatus = "pending" | "synced" | "failed" | "drifted" | "disabled";
export type ModelHealthStatus = "unknown" | "healthy" | "degraded" | "unavailable";

export interface ModelRegistryItem {
  id: string;
  alias: string;
  display_name: string;
  provider_type: ModelProviderType;
  upstream_model_id: string;
  api_base: string;
  secret_ref: string | null;
  has_secret_ref: boolean;
  context_length: number;
  max_output_tokens: number;
  supports_streaming: boolean;
  supports_reasoning: boolean;
  supports_tools: boolean;
  student_allowed: boolean;
  scope: ModelScope;
  is_active: boolean;
  is_default: boolean;
  config_version: number;
  sync_status: ModelSyncStatus;
  synced_config_version: number | null;
  is_drifted: boolean;
  litellm_model_id: string | null;
  last_synced_at: string | null;
  last_sync_error: string | null;
  health_status: ModelHealthStatus;
  last_health_checked_at: string | null;
  last_health_error: string | null;
  deactivated_at: string | null;
  created_by_user_id: string | null;
  updated_by_user_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface ModelRegistryListResponse {
  items: ModelRegistryItem[];
  total: number;
  active_count: number;
  synced_count: number;
  drifted_count: number;
  failed_sync_count: number;
}

export interface ModelRegistryCreatePayload {
  alias: string;
  display_name: string;
  provider_type: ModelProviderType;
  upstream_model_id: string;
  api_base: string;
  secret_ref: string | null;
  context_length: number;
  max_output_tokens: number;
  supports_streaming: boolean;
  supports_reasoning: boolean;
  supports_tools: boolean;
  student_allowed: boolean;
  scope: ModelScope;
}

export interface ModelRegistryUpdatePayload {
  display_name?: string;
  upstream_model_id?: string;
  api_base?: string;
  secret_ref?: string | null;
  clear_secret_ref?: boolean;
  context_length?: number;
  max_output_tokens?: number;
  supports_streaming?: boolean;
  supports_reasoning?: boolean;
  supports_tools?: boolean;
  student_allowed?: boolean;
}

export interface ModelRegistryHealthResponse {
  model: ModelRegistryItem;
  probe_status_code: number | null;
  rate_limited: boolean;
}

export interface ModelRegistryAuditItem {
  id: string;
  model_id: string;
  model_alias: string;
  config_version: number;
  action: string;
  actor_kind: string;
  actor_user_id: string | null;
  diff_summary: Record<string, unknown>;
  client_ip: string | null;
  created_at: string;
}

export interface ModelRegistryAuditListResponse {
  items: ModelRegistryAuditItem[];
  total: number;
}

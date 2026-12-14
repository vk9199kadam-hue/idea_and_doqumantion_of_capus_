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

export interface PortalOverview {
  user: UserPublic;
  active_sessions_count: number;
  deployment_mode: string;
  allowed_models: string[];
  quota_engine_status: string;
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

export interface AdminSystemOverview {
  status: string;
  postgres: string;
  redis: string;
  litellm: string;
  deployment_mode: string;
  allowed_gateway_models: string[];
  total_users: number;
  active_users: number;
  active_refresh_sessions: number;
}

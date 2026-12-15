import React, { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  BarChart3,
  Gauge,
  RefreshCw,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import { apiFetch } from "../lib/apiClient";
import { listAdminApiKeys } from "../lib/apiKeysApi";
import {
  deleteApiKeyQuotaOverride,
  deleteUserQuotaOverride,
  getAdminUsageSummary,
  listAdminQuotaPolicies,
  reconcileRedisQuotas,
  upsertApiKeyQuotaOverride,
  upsertRoleQuotaPolicy,
  upsertUserQuotaOverride,
} from "../lib/quotasApi";
import type {
  AdminApiKeyItem,
  AdminUsageSummaryResponse,
  AdminUserItem,
  AdminUsersPage,
  QuotaLimitsSnapshot,
  QuotaPolicyItem,
  QuotaPolicyPage,
  QuotaPolicyUpsertPayload,
  QuotaReconcileResponse,
  UsageGroupBy,
  UserRole,
} from "../types/api";

type ActiveTab = "policies" | "usage" | "reconcile";

function formatError(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

export const AdminQuotasPage: React.FC = () => {
  const [tab, setTab] = useState<ActiveTab>("policies");
  const [error, setError] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  // Policies state
  const [policyPage, setPolicyPage] = useState<QuotaPolicyPage | null>(null);
  const [policyLoading, setPolicyLoading] = useState(true);
  const [scopeFilter, setScopeFilter] = useState("");
  const [pageNum, setPageNum] = useState(1);

  // Directory helpers for overrides
  const [usersList, setUsersList] = useState<AdminUserItem[]>([]);
  const [keysList, setKeysList] = useState<AdminApiKeyItem[]>([]);

  // Policy Editor Modal / Panel
  const [targetMode, setTargetMode] = useState<"role" | "user" | "api_key">("role");
  const [roleTarget, setRoleTarget] = useState<UserRole>("student");
  const [userTargetId, setUserTargetId] = useState("");
  const [keyTargetId, setKeyTargetId] = useState("");
  const [rpmInput, setRpmInput] = useState("");
  const [tpmInput, setTpmInput] = useState("");
  const [dailyInput, setDailyInput] = useState("");
  const [monthlyInput, setMonthlyInput] = useState("");
  const [maxOutInput, setMaxOutInput] = useState("");
  const [notesInput, setNotesInput] = useState("");
  const [savingPolicy, setSavingPolicy] = useState(false);

  // Usage analytics state
  const [usageData, setUsageData] = useState<AdminUsageSummaryResponse | null>(null);
  const [usageLoading, setUsageLoading] = useState(false);
  const [groupBy, setGroupBy] = useState<UsageGroupBy>("caller");
  const [monthFilter, setMonthFilter] = useState("");
  const [authFilter, setAuthFilter] = useState("");
  const [modelFilter, setModelFilter] = useState("");
  const [usagePage, setUsagePage] = useState(1);

  // Reconciliation state
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [reconcileReason, setReconcileReason] = useState("");
  const [reconciling, setReconciling] = useState(false);
  const [reconcileResult, setReconcileResult] = useState<QuotaReconcileResponse | null>(null);

  const seedFormFromSnapshot = useCallback((snap?: QuotaLimitsSnapshot | null, notes?: string | null) => {
    if (!snap) return;
    setRpmInput(String(snap.rpm_limit));
    setTpmInput(String(snap.tpm_limit));
    setDailyInput(String(snap.daily_token_limit));
    setMonthlyInput(String(snap.monthly_token_limit));
    setMaxOutInput(String(snap.max_output_tokens));
    setNotesInput(notes ?? "");
  }, []);

  const loadPolicies = useCallback(async () => {
    setPolicyLoading(true);
    setError(null);
    try {
      const res = await listAdminQuotaPolicies({
        scope_type: scopeFilter || undefined,
        page: pageNum,
        page_size: 20,
      });
      setPolicyPage(res);
      if (!rpmInput && res.configurable_defaults["role:student"]) {
        seedFormFromSnapshot(res.configurable_defaults["role:student"], null);
      }
    } catch (err) {
      setError(formatError(err, "Failed to load quota policies."));
    } finally {
      setPolicyLoading(false);
    }
  }, [scopeFilter, pageNum, rpmInput, seedFormFromSnapshot]);

  useEffect(() => {
    void loadPolicies();
  }, [loadPolicies]);

  useEffect(() => {
    let active = true;
    apiFetch<AdminUsersPage>("/api/v1/admin/users?page=1&page_size=50")
      .then((res) => {
        if (active) setUsersList(res.items);
      })
      .catch(() => {});
    listAdminApiKeys({ page: 1, page_size: 50 })
      .then((res) => {
        if (active) setKeysList(res.items);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  const loadUsageSummary = useCallback(async () => {
    setUsageLoading(true);
    setError(null);
    try {
      const res = await getAdminUsageSummary({
        group_by: groupBy,
        quota_month: monthFilter || undefined,
        auth_method: authFilter || undefined,
        model: modelFilter || undefined,
        page: usagePage,
        page_size: 20,
      });
      setUsageData(res);
    } catch (err) {
      setError(formatError(err, "Failed to load campus usage analytics."));
    } finally {
      setUsageLoading(false);
    }
  }, [groupBy, monthFilter, authFilter, modelFilter, usagePage]);

  useEffect(() => {
    if (tab === "usage") {
      void loadUsageSummary();
    }
  }, [tab, loadUsageSummary]);

  const handleSavePolicy = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setActionMsg(null);

    const payload: QuotaPolicyUpsertPayload = {
      rpm_limit: Number(rpmInput),
      tpm_limit: Number(tpmInput),
      daily_token_limit: Number(dailyInput),
      monthly_token_limit: Number(monthlyInput),
      max_output_tokens: Number(maxOutInput),
      is_enabled: true,
      notes: notesInput.trim() || null,
    };

    for (const [label, val] of Object.entries({
      RPM: payload.rpm_limit,
      TPM: payload.tpm_limit,
      "Daily token limit": payload.daily_token_limit,
      "Monthly token limit": payload.monthly_token_limit,
      "Max output tokens": payload.max_output_tokens,
    })) {
      if (!Number.isInteger(val) || val < 1) {
        setError(`${label} must be a positive integer.`);
        return;
      }
    }
    if (payload.monthly_token_limit < payload.daily_token_limit) {
      setError("Monthly token limit must be greater than or equal to daily token limit.");
      return;
    }

    setSavingPolicy(true);
    try {
      let saved: QuotaPolicyItem;
      if (targetMode === "role") {
        saved = await upsertRoleQuotaPolicy(roleTarget, payload);
      } else if (targetMode === "user") {
        if (!userTargetId.trim()) {
          setError("Select or enter a target user ID.");
          setSavingPolicy(false);
          return;
        }
        saved = await upsertUserQuotaOverride(userTargetId.trim(), payload);
      } else {
        if (!keyTargetId.trim()) {
          setError("Select or enter a target API key ID.");
          setSavingPolicy(false);
          return;
        }
        saved = await upsertApiKeyQuotaOverride(keyTargetId.trim(), payload);
      }
      setActionMsg(`Saved quota policy for ${saved.scope_key}.`);
      await loadPolicies();
    } catch (err) {
      setError(formatError(err, "Failed to update quota policy."));
    } finally {
      setSavingPolicy(false);
    }
  };

  const handleDeleteOverride = async (item: QuotaPolicyItem) => {
    setError(null);
    setActionMsg(null);
    try {
      if (item.scope_type === "user_override" && item.user_id) {
        await deleteUserQuotaOverride(item.user_id);
      } else if (item.scope_type === "api_key_override" && item.api_key_id) {
        await deleteApiKeyQuotaOverride(item.api_key_id);
      } else {
        return;
      }
      setActionMsg(`Removed override ${item.scope_key}; defaults will apply.`);
      await loadPolicies();
    } catch (err) {
      setError(formatError(err, "Failed to remove quota override."));
    }
  };

  const handleReconcileConfirm = async () => {
    setReconciling(true);
    setError(null);
    setActionMsg(null);
    try {
      const rep = await reconcileRedisQuotas(reconcileReason || null);
      setReconcileResult(rep);
      setConfirmOpen(false);
      setReconcileReason("");
      setActionMsg(`Redis rebuild completed at epoch ${rep.epoch} (${rep.scopes_rebuilt} scopes rebuilt).`);
    } catch (err) {
      setError(formatError(err, "Redis quota reconciliation failed."));
    } finally {
      setReconciling(false);
    }
  };

  const policyTotalPages = policyPage ? Math.max(1, Math.ceil(policyPage.total / policyPage.page_size)) : 1;
  const usageTotalPages = usageData ? Math.max(1, Math.ceil(usageData.total / usageData.page_size)) : 1;

  return (
    <div className="space-y-6">
      <section className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="space-y-1">
          <div className="inline-flex items-center gap-2 text-xs font-semibold text-vk-charcoal">
            <Gauge className="w-4 h-4" />
            <span>Administrator Quota Governance</span>
          </div>
          <h1 className="text-2xl font-bold text-vk-charcoal">Quota Policies &amp; Campus Usage</h1>
          <p className="text-sm text-vk-charcoalMuted">
            Manage role defaults, user/API key overrides within deployment safety ceilings, inspect usage analytics, and run Redis-from-PostgreSQL reconciliation.
          </p>
        </div>

        <div className="flex flex-wrap gap-2">
          {(
            [
              ["policies", "Policies & Overrides"],
              ["usage", "Campus Usage"],
              ["reconcile", "Reconcile Redis"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`px-3.5 py-2 rounded-xl text-xs font-bold transition ${
                tab === id
                  ? "bg-vk-yellow text-vk-charcoal shadow-sm"
                  : "bg-white border border-slate-200 text-vk-charcoalMuted hover:text-vk-charcoal"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </section>

      {error && (
        <div role="alert" className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800">
          {error}
        </div>
      )}
      {actionMsg && (
        <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-3 text-sm text-emerald-800">
          {actionMsg}
        </div>
      )}

      {tab === "policies" && (
        <div className="space-y-6">
          {policyPage && (
            <section className="bg-white border border-slate-200 rounded-card p-5 shadow-sm space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-bold uppercase tracking-wide text-vk-charcoalMuted">
                  Deployment Safety Ceilings (Hard Upper Bounds)
                </h2>
                <span className="text-xs text-vk-charcoalMuted">
                  Mutations exceeding ceilings are rejected server-side
                </span>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-5 gap-3 text-xs">
                <div>
                  <div className="text-vk-charcoalMuted">Max RPM</div>
                  <div className="font-mono font-bold text-vk-charcoal">
                    {policyPage.safety_ceilings.rpm_limit.toLocaleString()}
                  </div>
                </div>
                <div>
                  <div className="text-vk-charcoalMuted">Max TPM</div>
                  <div className="font-mono font-bold text-vk-charcoal">
                    {policyPage.safety_ceilings.tpm_limit.toLocaleString()}
                  </div>
                </div>
                <div>
                  <div className="text-vk-charcoalMuted">Max Daily</div>
                  <div className="font-mono font-bold text-vk-charcoal">
                    {policyPage.safety_ceilings.daily_token_limit.toLocaleString()}
                  </div>
                </div>
                <div>
                  <div className="text-vk-charcoalMuted">Max Monthly</div>
                  <div className="font-mono font-bold text-vk-charcoal">
                    {policyPage.safety_ceilings.monthly_token_limit.toLocaleString()}
                  </div>
                </div>
                <div>
                  <div className="text-vk-charcoalMuted">Max Output</div>
                  <div className="font-mono font-bold text-vk-charcoal">
                    {policyPage.safety_ceilings.max_output_tokens.toLocaleString()}
                  </div>
                </div>
              </div>
            </section>
          )}

          {/* Create / Update Policy Form */}
          <section className="bg-white border border-slate-200 rounded-card p-6 shadow-sm space-y-4">
            <h2 className="text-base font-bold text-vk-charcoal">
              Configure Role Policy or Override
            </h2>
            <form onSubmit={handleSavePolicy} className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label htmlFor="quota-target-type" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                    Policy Scope
                  </label>
                  <select
                    id="quota-target-type"
                    value={targetMode}
                    onChange={(e) => setTargetMode(e.target.value as "role" | "user" | "api_key")}
                    className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal"
                  >
                    <option value="role">Role Default</option>
                    <option value="user">User Override</option>
                    <option value="api_key">API Key Override</option>
                  </select>
                </div>

                {targetMode === "role" ? (
                  <div>
                    <label htmlFor="quota-role-select" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                      Target Role
                    </label>
                    <select
                      id="quota-role-select"
                      value={roleTarget}
                      onChange={(e) => {
                        const r = e.target.value as UserRole;
                        setRoleTarget(r);
                        if (policyPage?.configurable_defaults[`role:${r}`]) {
                          seedFormFromSnapshot(policyPage.configurable_defaults[`role:${r}`], null);
                        }
                      }}
                      className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal"
                    >
                      <option value="student">student</option>
                      <option value="teacher">teacher</option>
                      <option value="admin">admin</option>
                    </select>
                  </div>
                ) : targetMode === "user" ? (
                  <div>
                    <label htmlFor="quota-user-target" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                      Target User
                    </label>
                    {usersList.length > 0 ? (
                      <select
                        id="quota-user-target"
                        value={userTargetId}
                        onChange={(e) => setUserTargetId(e.target.value)}
                        className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal"
                      >
                        <option value="">Select user...</option>
                        {usersList.map((u) => (
                          <option key={u.id} value={u.id}>
                            {u.email} ({u.role})
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        id="quota-user-target"
                        type="text"
                        value={userTargetId}
                        onChange={(e) => setUserTargetId(e.target.value)}
                        placeholder="User UUID"
                        className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm font-mono"
                      />
                    )}
                  </div>
                ) : (
                  <div>
                    <label htmlFor="quota-key-target" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                      Target API Key
                    </label>
                    {keysList.length > 0 ? (
                      <select
                        id="quota-key-target"
                        value={keyTargetId}
                        onChange={(e) => setKeyTargetId(e.target.value)}
                        className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal"
                      >
                        <option value="">Select API key...</option>
                        {keysList.map((k) => (
                          <option key={k.id} value={k.id}>
                            {k.name} ({k.key_prefix}) [{k.tier}]
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        id="quota-key-target"
                        type="text"
                        value={keyTargetId}
                        onChange={(e) => setKeyTargetId(e.target.value)}
                        placeholder="API Key UUID"
                        className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm font-mono"
                      />
                    )}
                  </div>
                )}
              </div>

              <div className="grid grid-cols-2 sm:grid-cols-5 gap-3">
                {[
                  ["quota-rpm", "RPM Limit", rpmInput, setRpmInput],
                  ["quota-tpm", "TPM Limit", tpmInput, setTpmInput],
                  ["quota-daily", "Daily Tokens", dailyInput, setDailyInput],
                  ["quota-monthly", "Monthly Tokens", monthlyInput, setMonthlyInput],
                  ["quota-maxout", "Max Output", maxOutInput, setMaxOutInput],
                ].map(([id, label, val, setter]) => (
                  <div key={String(id)}>
                    <label htmlFor={String(id)} className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                      {String(label)}
                    </label>
                    <input
                      id={String(id)}
                      type="number"
                      min={1}
                      required
                      value={String(val)}
                      onChange={(e) => (setter as React.Dispatch<React.SetStateAction<string>>)(e.target.value)}
                      className="w-full px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm font-mono text-vk-charcoal"
                    />
                  </div>
                ))}
              </div>

              <div className="flex flex-col sm:flex-row gap-3 sm:items-end justify-between">
                <div className="flex-1">
                  <label htmlFor="quota-notes" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                    Notes (optional)
                  </label>
                  <input
                    id="quota-notes"
                    type="text"
                    maxLength={500}
                    value={notesInput}
                    onChange={(e) => setNotesInput(e.target.value)}
                    placeholder="Reason for limit adjustment"
                    className="w-full px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal"
                  />
                </div>
                <button
                  type="submit"
                  disabled={savingPolicy}
                  className="px-5 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover disabled:opacity-60 text-vk-charcoal text-sm font-bold shadow-sm transition shrink-0"
                >
                  {savingPolicy ? "Saving..." : "Save Policy"}
                </button>
              </div>
            </form>
          </section>

          {/* Persisted DB Policies Table */}
          <section className="bg-white border border-slate-200 rounded-card p-5 shadow-sm space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <h2 className="text-base font-bold text-vk-charcoal">
                Active Database Policies &amp; Overrides
              </h2>
              <select
                aria-label="Filter policy scope"
                value={scopeFilter}
                onChange={(e) => {
                  setScopeFilter(e.target.value);
                  setPageNum(1);
                }}
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-xs font-medium text-vk-charcoal"
              >
                <option value="">All Policy Scopes</option>
                <option value="role_default">Role Defaults</option>
                <option value="user_override">User Overrides</option>
                <option value="api_key_override">API Key Overrides</option>
              </select>
            </div>

            {policyLoading && !policyPage ? (
              <div className="text-sm text-vk-charcoalMuted">Loading policies...</div>
            ) : policyPage && policyPage.items.length === 0 ? (
              <div className="text-sm text-vk-charcoalMuted py-4 text-center">
                No persisted database overrides found; backend configured role &amp; tier defaults are active.
              </div>
            ) : policyPage ? (
              <>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="bg-vk-subtleGrey uppercase text-vk-charcoalMuted">
                      <tr>
                        <th className="px-3 py-2.5">Scope Key</th>
                        <th className="px-3 py-2.5">Type</th>
                        <th className="px-3 py-2.5">RPM</th>
                        <th className="px-3 py-2.5">TPM</th>
                        <th className="px-3 py-2.5">Daily</th>
                        <th className="px-3 py-2.5">Monthly</th>
                        <th className="px-3 py-2.5">Max Out</th>
                        <th className="px-3 py-2.5 text-right">Actions</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-200">
                      {policyPage.items.map((item) => (
                        <tr key={item.id} className="hover:bg-vk-canvas">
                          <td className="px-3 py-2.5 font-mono font-semibold text-vk-charcoal">
                            {item.scope_key}
                          </td>
                          <td className="px-3 py-2.5 text-vk-charcoalMuted">{item.scope_type}</td>
                          <td className="px-3 py-2.5 font-mono">{item.rpm_limit.toLocaleString()}</td>
                          <td className="px-3 py-2.5 font-mono">{item.tpm_limit.toLocaleString()}</td>
                          <td className="px-3 py-2.5 font-mono">{item.daily_token_limit.toLocaleString()}</td>
                          <td className="px-3 py-2.5 font-mono">{item.monthly_token_limit.toLocaleString()}</td>
                          <td className="px-3 py-2.5 font-mono">{item.max_output_tokens.toLocaleString()}</td>
                          <td className="px-3 py-2.5 text-right space-x-2 whitespace-nowrap">
                            {(item.scope_type === "user_override" || item.scope_type === "api_key_override") && (
                              <button
                                type="button"
                                onClick={() => void handleDeleteOverride(item)}
                                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-red-50 hover:bg-red-100 border border-red-200 text-red-800 font-semibold"
                              >
                                <Trash2 className="w-3 h-3" />
                                <span>Delete</span>
                              </button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                {policyTotalPages > 1 && (
                  <div className="flex justify-between items-center text-xs text-vk-charcoalMuted pt-2">
                    <span>
                      Page {policyPage.page} of {policyTotalPages}
                    </span>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        disabled={pageNum <= 1}
                        onClick={() => setPageNum((p) => Math.max(1, p - 1))}
                        className="px-3 py-1 rounded-lg border border-slate-200 disabled:opacity-50"
                      >
                        Previous
                      </button>
                      <button
                        type="button"
                        disabled={pageNum >= policyTotalPages}
                        onClick={() => setPageNum((p) => p + 1)}
                        className="px-3 py-1 rounded-lg border border-slate-200 disabled:opacity-50"
                      >
                        Next
                      </button>
                    </div>
                  </div>
                )}
              </>
            ) : null}
          </section>
        </div>
      )}

      {tab === "usage" && (
        <div className="space-y-4">
          <div className="bg-white border border-slate-200 rounded-card p-4 flex flex-wrap gap-3 items-end">
            <div>
              <label htmlFor="usage-group-by" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                Group By
              </label>
              <select
                id="usage-group-by"
                value={groupBy}
                onChange={(e) => {
                  setGroupBy(e.target.value as UsageGroupBy);
                  setUsagePage(1);
                }}
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-xs font-medium"
              >
                <option value="caller">Caller &amp; Model</option>
                <option value="service">Service (Tier 1)</option>
                <option value="user">User</option>
                <option value="model">Model</option>
              </select>
            </div>
            <div>
              <label htmlFor="usage-auth-filter" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                Auth Method
              </label>
              <select
                id="usage-auth-filter"
                value={authFilter}
                onChange={(e) => {
                  setAuthFilter(e.target.value);
                  setUsagePage(1);
                }}
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-xs font-medium"
              >
                <option value="">All</option>
                <option value="jwt">Portal JWT</option>
                <option value="api_key_tier2">Tier 2 API Key</option>
                <option value="api_key_tier1">Tier 1 Service Key</option>
              </select>
            </div>
            <div>
              <label htmlFor="usage-month-filter" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                Month (YYYY-MM)
              </label>
              <input
                id="usage-month-filter"
                type="text"
                value={monthFilter}
                onChange={(e) => {
                  setMonthFilter(e.target.value);
                  setUsagePage(1);
                }}
                placeholder="2026-12"
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-xs font-mono w-28"
              />
            </div>
            <div>
              <label htmlFor="usage-model-filter" className="block text-xs font-semibold text-vk-charcoalMuted mb-1">
                Model
              </label>
              <input
                id="usage-model-filter"
                type="text"
                value={modelFilter}
                onChange={(e) => {
                  setModelFilter(e.target.value);
                  setUsagePage(1);
                }}
                placeholder="vk-campus-default"
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-xs font-mono w-40"
              />
            </div>
            <button
              type="button"
              onClick={() => void loadUsageSummary()}
              className="px-4 py-2 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal text-xs font-bold"
            >
              Apply
            </button>
          </div>

          {usageLoading && !usageData ? (
            <div className="bg-white border border-slate-200 rounded-card p-6 text-sm text-vk-charcoalMuted">
              Loading usage summary...
            </div>
          ) : usageData ? (
            <div className="space-y-4">
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                {[
                  ["Total Requests", usageData.totals.request_count.toLocaleString()],
                  ["Completed", usageData.totals.completed_count.toLocaleString()],
                  ["Billed Tokens", usageData.totals.total_tokens.toLocaleString()],
                  ["Reasoning (Included)", usageData.totals.reasoning_tokens.toLocaleString()],
                ].map(([lbl, val]) => (
                  <div key={String(lbl)} className="bg-white border border-slate-200 rounded-card p-4 shadow-sm">
                    <div className="text-[11px] font-semibold uppercase text-vk-charcoalMuted">{lbl}</div>
                    <div className="text-xl font-bold text-vk-charcoal mt-1">{val}</div>
                  </div>
                ))}
              </div>

              <div className="bg-white border border-slate-200 rounded-card p-5 shadow-sm overflow-x-auto">
                {usageData.items.length === 0 ? (
                  <div className="text-sm text-vk-charcoalMuted text-center py-4 flex items-center justify-center gap-2">
                    <BarChart3 className="w-4 h-4" />
                    <span>No usage records matched the current filters.</span>
                  </div>
                ) : (
                  <table className="w-full text-left text-xs">
                    <thead className="bg-vk-subtleGrey uppercase text-vk-charcoalMuted">
                      <tr>
                        <th className="px-3 py-2.5">Bucket</th>
                        <th className="px-3 py-2.5">Auth Method</th>
                        <th className="px-3 py-2.5">Requests</th>
                        <th className="px-3 py-2.5">Input</th>
                        <th className="px-3 py-2.5">Output</th>
                        <th className="px-3 py-2.5">Total Tokens</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-200">
                      {usageData.items.map((item) => (
                        <tr key={item.group_key} className="hover:bg-vk-canvas">
                          <td className="px-3 py-2.5 font-mono text-vk-charcoal">
                            {item.service_name || item.user_email || item.model || item.group_key}
                          </td>
                          <td className="px-3 py-2.5 text-vk-charcoalMuted">{item.auth_method}</td>
                          <td className="px-3 py-2.5 font-mono">{item.request_count.toLocaleString()}</td>
                          <td className="px-3 py-2.5 font-mono">{item.input_tokens.toLocaleString()}</td>
                          <td className="px-3 py-2.5 font-mono">{item.output_tokens.toLocaleString()}</td>
                          <td className="px-3 py-2.5 font-mono font-bold text-vk-charcoal">
                            {item.total_tokens.toLocaleString()}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}

                {usageTotalPages > 1 && (
                  <div className="flex justify-between items-center text-xs text-vk-charcoalMuted pt-3">
                    <span>
                      Page {usageData.page} of {usageTotalPages}
                    </span>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        disabled={usagePage <= 1}
                        onClick={() => setUsagePage((p) => Math.max(1, p - 1))}
                        className="px-3 py-1 rounded-lg border border-slate-200 disabled:opacity-50"
                      >
                        Previous
                      </button>
                      <button
                        type="button"
                        disabled={usagePage >= usageTotalPages}
                        onClick={() => setUsagePage((p) => p + 1)}
                        className="px-3 py-1 rounded-lg border border-slate-200 disabled:opacity-50"
                      >
                        Next
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </div>
          ) : null}
        </div>
      )}

      {tab === "reconcile" && (
        <section className="bg-white border border-slate-200 rounded-card p-6 shadow-sm space-y-4">
          <div className="flex items-start gap-3">
            <div className="w-10 h-10 rounded-xl bg-vk-yellowSoft border border-vk-creamBorder flex items-center justify-center shrink-0">
              <RefreshCw className="w-5 h-5 text-vk-charcoal" />
            </div>
            <div className="space-y-1">
              <h2 className="text-base font-bold text-vk-charcoal">
                Concurrency-Safe Redis Rebuild from PostgreSQL Ledger
              </h2>
              <p className="text-sm text-vk-charcoalMuted">
                Rebuilds live daily and monthly Redis quota counters from PostgreSQL durable ledger and in-flight/UNKNOWN reservations while capturing concurrent mutations via the rebuild journal.
              </p>
            </div>
          </div>

          {!confirmOpen ? (
            <button
              type="button"
              onClick={() => setConfirmOpen(true)}
              className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal text-sm font-bold shadow-sm transition"
            >
              <ShieldCheck className="w-4 h-4" />
              <span>Rebuild Redis Quotas</span>
            </button>
          ) : (
            <div className="rounded-xl bg-amber-50 border border-amber-300 p-4 space-y-3">
              <div className="flex items-start gap-2 text-sm text-amber-950 font-semibold">
                <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5 text-amber-700" />
                <span>Confirm Administrator Redis Quota Reconciliation</span>
              </div>
              <input
                type="text"
                aria-label="Reconciliation reason"
                maxLength={160}
                value={reconcileReason}
                onChange={(e) => setReconcileReason(e.target.value)}
                placeholder="Optional audit reason (e.g. Post-restart Redis sync)"
                className="w-full px-3.5 py-2 rounded-xl bg-white border border-amber-300 text-sm text-vk-charcoal"
              />
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  disabled={reconciling}
                  onClick={() => void handleReconcileConfirm()}
                  className="px-4 py-2 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover disabled:opacity-60 text-vk-charcoal text-xs font-bold"
                >
                  {reconciling ? "Rebuilding..." : "Confirm Rebuild"}
                </button>
                <button
                  type="button"
                  disabled={reconciling}
                  onClick={() => setConfirmOpen(false)}
                  className="px-4 py-2 rounded-xl bg-white border border-slate-200 text-xs font-semibold text-vk-charcoal"
                >
                  Cancel
                </button>
              </div>
            </div>
          )}

          {reconcileResult && (
            <div className="rounded-xl bg-vk-canvas border border-slate-200 p-4 grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
              <div>
                <div className="text-vk-charcoalMuted">New Epoch</div>
                <div className="font-mono font-bold text-vk-charcoal">{reconcileResult.epoch}</div>
              </div>
              <div>
                <div className="text-vk-charcoalMuted">Scopes Rebuilt</div>
                <div className="font-mono font-bold text-vk-charcoal">{reconcileResult.scopes_rebuilt}</div>
              </div>
              <div>
                <div className="text-vk-charcoalMuted">Journal Replayed</div>
                <div className="font-mono font-bold text-vk-charcoal">
                  {reconcileResult.journal_entries_replayed}
                </div>
              </div>
              <div>
                <div className="text-vk-charcoalMuted">Outbox Superseded</div>
                <div className="font-mono font-bold text-vk-charcoal">
                  {reconcileResult.superseded_outbox_count}
                </div>
              </div>
            </div>
          )}
        </section>
      )}
    </div>
  );
};

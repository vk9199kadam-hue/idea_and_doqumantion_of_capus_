import React, { useCallback, useEffect, useState } from "react";
import { BarChart3, Eye, KeyRound, Plus, Search, ShieldOff, X } from "lucide-react";
import {
  ApiKeyDetailModal,
  ApiKeyStatusBadge,
  ApiKeyTierBadge,
  OneTimeSecretModal,
  RevokeConfirmModal,
  formatApiKeyError,
  formatTimestamp,
} from "../components/ApiKeyShared";
import { useAuth } from "../context/AuthContext";
import {
  createUserApiKey,
  getUserApiKeyDetail,
  listUserApiKeys,
  revokeUserApiKey,
} from "../lib/apiKeysApi";
import { getUserApiKeyUsage } from "../lib/quotasApi";
import type { UserApiKeyItem, UserApiKeyPage, UserApiKeyUsage } from "../types/api";

interface RevealedKeyState {
  secretKey: string;
  name: string;
  keyPrefix: string;
}

export const UserApiKeysPage: React.FC = () => {
  const { user } = useAuth();
  const [data, setData] = useState<UserApiKeyPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [statusFilter, setStatusFilter] = useState("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [error, setError] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [keyName, setKeyName] = useState("");
  const [description, setDescription] = useState("");
  const [expiresInDays, setExpiresInDays] = useState("90");
  const [restrictModels, setRestrictModels] = useState(false);
  const [selectedModels, setSelectedModels] = useState<string[]>([]);
  const [creating, setCreating] = useState(false);

  const [revealedKey, setRevealedKey] = useState<RevealedKeyState | null>(null);
  const [detailTargetId, setDetailTargetId] = useState<string | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailItem, setDetailItem] = useState<UserApiKeyItem | null>(null);

  const [revokeTarget, setRevokeTarget] = useState<UserApiKeyItem | null>(null);
  const [revoking, setRevoking] = useState(false);

  const [usageTarget, setUsageTarget] = useState<UserApiKeyItem | null>(null);
  const [usageLoading, setUsageLoading] = useState(false);
  const [usageError, setUsageError] = useState<string | null>(null);
  const [usageDetail, setUsageDetail] = useState<UserApiKeyUsage | null>(null);

  useEffect(() => {
    return () => {
      setRevealedKey(null);
    };
  }, []);

  const loadKeys = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await listUserApiKeys({
        page,
        page_size: 12,
        status: statusFilter || undefined,
        search: search || undefined,
      });
      setData(res);
    } catch (err) {
      setError(formatApiKeyError(err, "Failed to load personal API keys."));
    } finally {
      setLoading(false);
    }
  }, [page, statusFilter, search]);

  useEffect(() => {
    void loadKeys();
  }, [loadKeys]);

  const permittedModels = user?.allowed_models ?? [];

  const handleToggleModel = (model: string) => {
    setSelectedModels((prev) =>
      prev.includes(model) ? prev.filter((item) => item !== model) : [...prev, model]
    );
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setActionMsg(null);

    const trimmedName = keyName.trim();
    if (trimmedName.length < 2) {
      setError("Key name must contain at least 2 characters.");
      return;
    }

    const parsedDays = Number(expiresInDays);
    if (!Number.isInteger(parsedDays) || parsedDays < 1 || parsedDays > 365) {
      setError("Expiry must be between 1 and 365 days.");
      return;
    }

    if (restrictModels && selectedModels.length === 0) {
      setError("Select at least one permitted model or choose all role-permitted models.");
      return;
    }

    setCreating(true);
    try {
      const created = await createUserApiKey({
        name: trimmedName,
        description: description.trim() || null,
        expires_in_days: parsedDays,
        allowed_models: restrictModels ? selectedModels : null,
      });
      setCreateOpen(false);
      setKeyName("");
      setDescription("");
      setExpiresInDays("90");
      setRestrictModels(false);
      setSelectedModels([]);
      setRevealedKey({
        secretKey: created.api_key,
        name: created.name,
        keyPrefix: created.key_prefix,
      });
      setActionMsg(`Created personal API key "${created.name}".`);
      await loadKeys();
    } catch (err) {
      setError(formatApiKeyError(err, "Failed to create personal API key."));
    } finally {
      setCreating(false);
    }
  };

  const handleInspect = async (keyId: string) => {
    setDetailTargetId(keyId);
    setDetailLoading(true);
    setDetailError(null);
    setDetailItem(null);
    try {
      const item = await getUserApiKeyDetail(keyId);
      setDetailItem(item);
    } catch (err) {
      setDetailError(formatApiKeyError(err, "Failed to inspect API key metadata."));
    } finally {
      setDetailLoading(false);
    }
  };

  const handleInspectUsage = async (item: UserApiKeyItem) => {
    setUsageTarget(item);
    setUsageLoading(true);
    setUsageError(null);
    setUsageDetail(null);
    try {
      const res = await getUserApiKeyUsage(item.id);
      setUsageDetail(res);
    } catch (err) {
      setUsageError(formatApiKeyError(err, "Failed to load key usage."));
    } finally {
      setUsageLoading(false);
    }
  };

  const handleRevoke = async (reason: string) => {
    if (!revokeTarget) return;
    setRevoking(true);
    setError(null);
    setActionMsg(null);
    try {
      const updated = await revokeUserApiKey(revokeTarget.id, reason);
      setRevokeTarget(null);
      setActionMsg(`Revoked personal API key "${updated.name}".`);
      await loadKeys();
    } catch (err) {
      setError(formatApiKeyError(err, "Failed to revoke API key."));
      setRevokeTarget(null);
    } finally {
      setRevoking(false);
    }
  };

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <div className="space-y-6">
      {/* Header & Policy Summary */}
      <section className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="space-y-1">
          <div className="inline-flex items-center gap-2">
            <ApiKeyTierBadge tier="tier2" />
            <span className="text-xs font-semibold text-vk-charcoalMuted">
              X-API-Key Gateway Access
            </span>
          </div>
          <h1 className="text-xl font-bold text-vk-charcoal">Personal Developer API Keys</h1>
          <p className="text-sm text-vk-charcoalMuted">
            Create up to <strong>10 active personal keys</strong> (default 90 days, maximum 365 days
            expiry). Model permissions never exceed your account role policy.
          </p>
        </div>

        <button
          type="button"
          onClick={() => {
            setError(null);
            setCreateOpen(true);
          }}
          className="inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal font-bold text-sm shadow-sm transition shrink-0"
        >
          <Plus className="w-4 h-4" />
          <span>New Personal Key</span>
        </button>
      </section>

      {error && (
        <div
          role="alert"
          className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800"
        >
          {error}
        </div>
      )}
      {actionMsg && (
        <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-3 text-sm text-emerald-800">
          {actionMsg}
        </div>
      )}

      {/* Search & Status Filter */}
      <div className="bg-white border border-slate-200 rounded-card p-4 flex flex-col sm:flex-row gap-3">
        <div className="relative flex-1">
          <Search className="w-4 h-4 text-vk-charcoalMuted absolute left-3.5 top-3" />
          <input
            id="user-keys-search"
            name="search"
            type="text"
            value={search}
            onChange={(e) => {
              setPage(1);
              setSearch(e.target.value);
            }}
            placeholder="Search by key name or prefix..."
            className="w-full pl-10 pr-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
          />
        </div>
        <select
          aria-label="Filter personal keys by status"
          value={statusFilter}
          onChange={(e) => {
            setPage(1);
            setStatusFilter(e.target.value);
          }}
          className="px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
        >
          <option value="">All Statuses</option>
          <option value="active">Active</option>
          <option value="expired">Expired</option>
          <option value="revoked">Revoked</option>
          <option value="rotated">Rotated</option>
        </select>
      </div>

      {/* Loading / Empty / Key Listing */}
      {loading && !data ? (
        <div className="rounded-card bg-vk-cream border border-vk-creamBorder p-6 text-sm text-vk-charcoalMuted">
          Loading personal API keys...
        </div>
      ) : data && data.items.length === 0 ? (
        <div className="rounded-card bg-white border border-slate-200 p-8 text-center space-y-3 shadow-sm">
          <div className="w-11 h-11 rounded-xl bg-vk-yellowSoft border border-vk-creamBorder flex items-center justify-center mx-auto">
            <KeyRound className="w-5 h-5 text-vk-charcoal" />
          </div>
          <h2 className="text-base font-bold text-vk-charcoal">No personal API keys found</h2>
          <p className="text-sm text-vk-charcoalMuted max-w-md mx-auto">
            {search || statusFilter
              ? "No keys matched your current search or status filter."
              : "Create a personal Tier 2 key to invoke /api/v1/chat/completions from scripts or developer tools."}
          </p>
        </div>
      ) : data ? (
        <div className="space-y-4">
          {/* Desktop Table */}
          <div className="hidden md:block bg-white border border-slate-200 rounded-card shadow-sm overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="bg-vk-subtleGrey text-xs uppercase text-vk-charcoalMuted">
                <tr>
                  <th className="px-4 py-3">Key</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3">Allowed Models</th>
                  <th className="px-4 py-3">Expires</th>
                  <th className="px-4 py-3">Last Used</th>
                  <th className="px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200">
                {data.items.map((item) => (
                  <tr key={item.id} className="hover:bg-vk-canvas">
                    <td className="px-4 py-3">
                      <div className="font-semibold text-vk-charcoal">{item.name}</div>
                      <div className="font-mono text-xs text-vk-charcoalMuted">
                        {item.key_prefix}
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      <ApiKeyStatusBadge effectiveStatus={item.effective_status} />
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex flex-wrap gap-1">
                        {item.effective_allowed_models.map((m) => (
                          <span
                            key={m}
                            className="px-2 py-0.5 rounded bg-vk-subtleGrey font-mono text-[11px] text-vk-charcoal"
                          >
                            {m}
                          </span>
                        ))}
                      </div>
                    </td>
                    <td className="px-4 py-3 text-xs text-vk-charcoalMuted">
                      {formatTimestamp(item.expires_at)}
                    </td>
                    <td className="px-4 py-3 text-xs text-vk-charcoalMuted">
                      {formatTimestamp(item.last_used_at)}
                    </td>
                    <td className="px-4 py-3 text-right space-x-2 whitespace-nowrap">
                      <button
                        type="button"
                        onClick={() => void handleInspectUsage(item)}
                        className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-vk-yellowSoft hover:bg-vk-yellow border border-vk-creamBorder text-xs font-semibold text-vk-charcoal transition"
                      >
                        <BarChart3 className="w-3.5 h-3.5" />
                        <span>Usage</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleInspect(item.id)}
                        className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-vk-subtleGrey hover:bg-slate-200 text-xs font-semibold text-vk-charcoal transition"
                      >
                        <Eye className="w-3.5 h-3.5" />
                        <span>Inspect</span>
                      </button>
                      {item.status === "active" && (
                        <button
                          type="button"
                          onClick={() => setRevokeTarget(item)}
                          className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-red-50 hover:bg-red-100 border border-red-200 text-xs font-semibold text-red-800 transition"
                        >
                          <ShieldOff className="w-3.5 h-3.5" />
                          <span>Revoke</span>
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {/* Mobile Cards */}
          <div className="md:hidden space-y-3">
            {data.items.map((item) => (
              <div
                key={item.id}
                className="bg-white border border-slate-200 rounded-card p-4 shadow-sm space-y-3"
              >
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="font-bold text-vk-charcoal">{item.name}</div>
                    <div className="font-mono text-xs text-vk-charcoalMuted">{item.key_prefix}</div>
                  </div>
                  <ApiKeyStatusBadge effectiveStatus={item.effective_status} />
                </div>
                <div className="text-xs text-vk-charcoalMuted space-y-1">
                  <div>Expires: {formatTimestamp(item.expires_at)}</div>
                  <div>Last used: {formatTimestamp(item.last_used_at)}</div>
                </div>
                <div className="flex flex-wrap gap-1">
                  {item.effective_allowed_models.map((m) => (
                    <span
                      key={m}
                      className="px-2 py-0.5 rounded bg-vk-subtleGrey font-mono text-[11px] text-vk-charcoal"
                    >
                      {m}
                    </span>
                  ))}
                </div>
                <div className="flex gap-2 pt-1">
                  <button
                    type="button"
                    onClick={() => void handleInspectUsage(item)}
                    className="flex-1 py-2 rounded-xl bg-vk-yellowSoft border border-vk-creamBorder text-xs font-semibold text-vk-charcoal"
                  >
                    Usage
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleInspect(item.id)}
                    className="flex-1 py-2 rounded-xl bg-vk-subtleGrey text-xs font-semibold text-vk-charcoal"
                  >
                    Inspect
                  </button>
                  {item.status === "active" && (
                    <button
                      type="button"
                      onClick={() => setRevokeTarget(item)}
                      className="flex-1 py-2 rounded-xl bg-red-50 border border-red-200 text-xs font-semibold text-red-800"
                    >
                      Revoke
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>

          {/* Pagination */}
          {totalPages > 1 && (
            <div className="flex items-center justify-between text-xs text-vk-charcoalMuted">
              <span>
                Page {data.page} of {totalPages} ({data.total} keys)
              </span>
              <div className="flex gap-2">
                <button
                  type="button"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  className="px-3 py-1.5 rounded-lg bg-white border border-slate-200 disabled:opacity-50"
                >
                  Previous
                </button>
                <button
                  type="button"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => p + 1)}
                  className="px-3 py-1.5 rounded-lg bg-white border border-slate-200 disabled:opacity-50"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </div>
      ) : null}

      {/* Create Tier 2 Modal */}
      {createOpen && (
        <div
          className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="create-user-key-title"
        >
          <div className="bg-white border border-slate-200 rounded-card max-w-lg w-full p-6 shadow-xl space-y-4">
            <div className="flex items-center justify-between">
              <h2 id="create-user-key-title" className="text-lg font-bold text-vk-charcoal">
                Create Personal Tier 2 Key
              </h2>
              <button
                type="button"
                aria-label="Close create dialog"
                onClick={() => setCreateOpen(false)}
                className="p-1.5 rounded-lg hover:bg-vk-subtleGrey text-vk-charcoalMuted"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <form onSubmit={handleCreate} className="space-y-4">
              <div>
                <label
                  htmlFor="tier2-key-name"
                  className="block text-xs font-semibold text-vk-charcoalMuted mb-1"
                >
                  Key Name
                </label>
                <input
                  id="tier2-key-name"
                  name="name"
                  type="text"
                  required
                  minLength={2}
                  maxLength={120}
                  value={keyName}
                  onChange={(e) => setKeyName(e.target.value)}
                  placeholder="e.g. Lab Python Notebook"
                  className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
                />
              </div>

              <div>
                <label
                  htmlFor="tier2-key-desc"
                  className="block text-xs font-semibold text-vk-charcoalMuted mb-1"
                >
                  Description (optional)
                </label>
                <input
                  id="tier2-key-desc"
                  name="description"
                  type="text"
                  maxLength={500}
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Optional usage note"
                  className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
                />
              </div>

              <div>
                <label
                  htmlFor="tier2-key-expiry"
                  className="block text-xs font-semibold text-vk-charcoalMuted mb-1"
                >
                  Expiry (days, 1–365; default 90)
                </label>
                <input
                  id="tier2-key-expiry"
                  name="expires_in_days"
                  type="number"
                  min={1}
                  max={365}
                  required
                  value={expiresInDays}
                  onChange={(e) => setExpiresInDays(e.target.value)}
                  className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
                />
              </div>

              <div className="space-y-2">
                <label className="flex items-center gap-2 text-xs font-semibold text-vk-charcoal">
                  <input
                    type="checkbox"
                    checked={restrictModels}
                    onChange={(e) => setRestrictModels(e.target.checked)}
                  />
                  <span>Restrict this key to a specific subset of permitted models</span>
                </label>

                {restrictModels && (
                  <div className="rounded-xl bg-vk-canvas border border-slate-200 p-3 space-y-1.5">
                    {permittedModels.map((model) => (
                      <label
                        key={model}
                        className="flex items-center gap-2 text-xs font-mono text-vk-charcoal"
                      >
                        <input
                          type="checkbox"
                          checked={selectedModels.includes(model)}
                          onChange={() => handleToggleModel(model)}
                        />
                        <span>{model}</span>
                      </label>
                    ))}
                  </div>
                )}
              </div>

              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  disabled={creating}
                  onClick={() => setCreateOpen(false)}
                  className="px-4 py-2 rounded-xl bg-vk-subtleGrey hover:bg-slate-200 text-vk-charcoal text-sm font-semibold"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={creating}
                  className="px-5 py-2 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover disabled:opacity-60 text-vk-charcoal text-sm font-bold shadow-sm transition"
                >
                  {creating ? "Creating..." : "Create Key"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {revealedKey && (
        <OneTimeSecretModal
          secretKey={revealedKey.secretKey}
          keyName={revealedKey.name}
          keyPrefix={revealedKey.keyPrefix}
          tier="tier2"
          onClose={() => setRevealedKey(null)}
        />
      )}

      {detailTargetId && (
        <ApiKeyDetailModal
          loading={detailLoading}
          error={detailError}
          item={detailItem}
          onClose={() => {
            setDetailTargetId(null);
            setDetailItem(null);
            setDetailError(null);
          }}
        />
      )}

      {revokeTarget && (
        <RevokeConfirmModal
          keyName={revokeTarget.name}
          keyPrefix={revokeTarget.key_prefix}
          submitting={revoking}
          onCancel={() => setRevokeTarget(null)}
          onConfirm={(reason) => void handleRevoke(reason)}
        />
      )}

      {usageTarget && (
        <div
          className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="key-usage-modal-title"
        >
          <div className="bg-white border border-slate-200 rounded-card max-w-2xl w-full p-6 shadow-xl space-y-4 max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between gap-2">
              <div>
                <h2 id="key-usage-modal-title" className="text-lg font-bold text-vk-charcoal">
                  API Key Quota &amp; Usage: {usageTarget.name}
                </h2>
                <div className="font-mono text-xs text-vk-charcoalMuted">
                  {usageTarget.key_prefix}
                </div>
              </div>
              <button
                type="button"
                aria-label="Close key usage dialog"
                onClick={() => {
                  setUsageTarget(null);
                  setUsageDetail(null);
                  setUsageError(null);
                }}
                className="p-1.5 rounded-lg hover:bg-vk-subtleGrey text-vk-charcoalMuted"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {usageLoading ? (
              <div className="text-sm text-vk-charcoalMuted py-4">Loading key usage...</div>
            ) : usageError ? (
              <div className="rounded-xl bg-red-50 border border-red-200 p-4 text-sm text-red-800">
                {usageError}
              </div>
            ) : usageDetail ? (
              <div className="space-y-4 text-sm">
                <div className="rounded-xl bg-vk-cream border border-vk-creamBorder p-3.5 text-xs text-vk-charcoal">
                  {usageDetail.shared_user_budget_note}
                </div>

                {usageDetail.quota_engine_status !== "active" && (
                  <div className="rounded-xl bg-amber-50 border border-amber-200 p-3 text-xs text-amber-900">
                    Quota backend is currently degraded. Live remaining counters are unavailable and will not be shown as zero.
                  </div>
                )}

                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  <div className="rounded-xl border border-slate-200 p-4 space-y-2">
                    <div className="text-xs font-bold uppercase text-vk-charcoalMuted">
                      Key-Level Limits ({usageDetail.key_scope.policy_source})
                    </div>
                    <div className="space-y-1 text-xs">
                      <div>
                        RPM:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.key_scope.rpm_used} / ${usageDetail.key_scope.rpm_limit} (${usageDetail.key_scope.rpm_remaining} left)`
                          : `Unavailable / ${usageDetail.key_scope.rpm_limit}`}
                      </div>
                      <div>
                        TPM:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.key_scope.tpm_used.toLocaleString()} / ${usageDetail.key_scope.tpm_limit.toLocaleString()}`
                          : `Unavailable / ${usageDetail.key_scope.tpm_limit.toLocaleString()}`}
                      </div>
                      <div>
                        Daily:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.key_scope.daily_tokens_used.toLocaleString()} / ${usageDetail.key_scope.daily_token_limit.toLocaleString()} (${usageDetail.key_scope.daily_tokens_remaining.toLocaleString()} left)`
                          : `Unavailable / ${usageDetail.key_scope.daily_token_limit.toLocaleString()}`}
                      </div>
                      <div>
                        Monthly:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.key_scope.monthly_tokens_used.toLocaleString()} / ${usageDetail.key_scope.monthly_token_limit.toLocaleString()}`
                          : `Unavailable / ${usageDetail.key_scope.monthly_token_limit.toLocaleString()}`}
                      </div>
                      <div>
                        Max Output: <strong>{usageDetail.key_scope.max_output_tokens.toLocaleString()}</strong> tokens
                      </div>
                    </div>
                  </div>

                  <div className="rounded-xl border border-slate-200 p-4 space-y-2 bg-vk-canvas">
                    <div className="text-xs font-bold uppercase text-vk-charcoalMuted">
                      Shared Owner Budget ({usageDetail.owner_user_scope.policy_source})
                    </div>
                    <div className="space-y-1 text-xs">
                      <div>
                        RPM:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.owner_user_scope.rpm_used} / ${usageDetail.owner_user_scope.rpm_limit} (${usageDetail.owner_user_scope.rpm_remaining} left)`
                          : `Unavailable / ${usageDetail.owner_user_scope.rpm_limit}`}
                      </div>
                      <div>
                        TPM:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.owner_user_scope.tpm_used.toLocaleString()} / ${usageDetail.owner_user_scope.tpm_limit.toLocaleString()}`
                          : `Unavailable / ${usageDetail.owner_user_scope.tpm_limit.toLocaleString()}`}
                      </div>
                      <div>
                        Daily:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.owner_user_scope.daily_tokens_used.toLocaleString()} / ${usageDetail.owner_user_scope.daily_token_limit.toLocaleString()} (${usageDetail.owner_user_scope.daily_tokens_remaining.toLocaleString()} left)`
                          : `Unavailable / ${usageDetail.owner_user_scope.daily_token_limit.toLocaleString()}`}
                      </div>
                      <div>
                        Monthly:{" "}
                        {usageDetail.quota_engine_status === "active"
                          ? `${usageDetail.owner_user_scope.monthly_tokens_used.toLocaleString()} / ${usageDetail.owner_user_scope.monthly_token_limit.toLocaleString()}`
                          : `Unavailable / ${usageDetail.owner_user_scope.monthly_token_limit.toLocaleString()}`}
                      </div>
                      <div>
                        Max Output: <strong>{usageDetail.owner_user_scope.max_output_tokens.toLocaleString()}</strong> tokens
                      </div>
                    </div>
                  </div>
                </div>

                <div className="rounded-xl bg-vk-subtleGrey p-3.5 text-xs text-vk-charcoal flex flex-wrap gap-4 justify-between">
                  <span>
                    Key Today ({usageDetail.quota_day}):{" "}
                    <strong>{usageDetail.today_key_total_tokens.toLocaleString()} tokens</strong> (
                    {usageDetail.today_key_requests} req)
                  </span>
                  <span>
                    Key Month ({usageDetail.quota_month}):{" "}
                    <strong>{usageDetail.month_key_total_tokens.toLocaleString()} tokens</strong> (
                    {usageDetail.month_key_requests} req)
                  </span>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      )}
    </div>
  );
};

import React, { useCallback, useEffect, useState } from "react";
import { Eye, Plus, Search, Server, ShieldOff, X } from "lucide-react";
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
import { apiFetch } from "../lib/apiClient";
import {
  createTier1ApiKey,
  getAdminApiKeyDetail,
  listAdminApiKeys,
  revokeAdminApiKey,
} from "../lib/apiKeysApi";
import type { AdminApiKeyItem, AdminApiKeyPage, AdminSystemOverview } from "../types/api";

const SERVICE_PRESETS = [
  "college-chatbot",
  "rag-pipeline",
  "mcp-service",
  "teacher-ai-app",
  "student-ai-app",
];

interface RevealedAdminKeyState {
  secretKey: string;
  name: string;
  keyPrefix: string;
}

export const AdminApiKeysPage: React.FC = () => {
  const { user } = useAuth();
  const [data, setData] = useState<AdminApiKeyPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [deployedModels, setDeployedModels] = useState<string[]>(user?.allowed_models ?? []);

  const [tierFilter, setTierFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [serviceFilter, setServiceFilter] = useState("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);

  const [error, setError] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [serviceName, setServiceName] = useState("college-chatbot");
  const [keyName, setKeyName] = useState("");
  const [description, setDescription] = useState("");
  const [hasExpiry, setHasExpiry] = useState(false);
  const [expiresInDays, setExpiresInDays] = useState("365");
  const [restrictModels, setRestrictModels] = useState(false);
  const [selectedModels, setSelectedModels] = useState<string[]>([]);
  const [creating, setCreating] = useState(false);

  const [revealedKey, setRevealedKey] = useState<RevealedAdminKeyState | null>(null);
  const [detailTargetId, setDetailTargetId] = useState<string | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailItem, setDetailItem] = useState<AdminApiKeyItem | null>(null);

  const [revokeTarget, setRevokeTarget] = useState<AdminApiKeyItem | null>(null);
  const [revoking, setRevoking] = useState(false);

  useEffect(() => {
    return () => {
      setRevealedKey(null);
    };
  }, []);

  useEffect(() => {
    let active = true;
    apiFetch<AdminSystemOverview>("/api/v1/admin/system/overview")
      .then((overview) => {
        if (active && overview.allowed_gateway_models.length > 0) {
          setDeployedModels(overview.allowed_gateway_models);
        }
      })
      .catch(() => {
        // Fallback safely to user.allowed_models when overview cannot load
      });
    return () => {
      active = false;
    };
  }, []);

  const loadKeys = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await listAdminApiKeys({
        page,
        page_size: 12,
        tier: tierFilter || undefined,
        status: statusFilter || undefined,
        service_name: serviceFilter || undefined,
        search: search || undefined,
      });
      setData(res);
    } catch (err) {
      setError(formatApiKeyError(err, "Failed to load API key directory."));
    } finally {
      setLoading(false);
    }
  }, [page, tierFilter, statusFilter, serviceFilter, search]);

  useEffect(() => {
    void loadKeys();
  }, [loadKeys]);

  const handleToggleModel = (model: string) => {
    setSelectedModels((prev) =>
      prev.includes(model) ? prev.filter((item) => item !== model) : [...prev, model]
    );
  };

  const handleCreateTier1 = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setActionMsg(null);

    const cleanedService = serviceName.trim();
    if (!/^[a-z0-9][a-z0-9_-]{1,79}$/.test(cleanedService)) {
      setError(
        "Service name must be 2–80 lowercase letters, digits, hyphens, or underscores."
      );
      return;
    }

    const cleanedName = keyName.trim();
    if (cleanedName.length < 2) {
      setError("Key name must contain at least 2 characters.");
      return;
    }

    let expiryPayload: number | null = null;
    if (hasExpiry) {
      const parsedDays = Number(expiresInDays);
      if (!Number.isInteger(parsedDays) || parsedDays < 1 || parsedDays > 3650) {
        setError("Tier 1 expiry must be between 1 and 3650 days.");
        return;
      }
      expiryPayload = parsedDays;
    }

    if (restrictModels && selectedModels.length === 0) {
      setError("Select at least one deployment model or use the full deployment allowlist.");
      return;
    }

    setCreating(true);
    try {
      const created = await createTier1ApiKey({
        service_name: cleanedService,
        name: cleanedName,
        description: description.trim() || null,
        allowed_models: restrictModels ? selectedModels : null,
        expires_in_days: expiryPayload,
      });
      setCreateOpen(false);
      setKeyName("");
      setDescription("");
      setHasExpiry(false);
      setExpiresInDays("365");
      setRestrictModels(false);
      setSelectedModels([]);
      setRevealedKey({
        secretKey: created.api_key,
        name: created.name,
        keyPrefix: created.key_prefix,
      });
      setActionMsg(`Provisioned Tier 1 service key "${created.name}" (${created.service_name}).`);
      await loadKeys();
    } catch (err) {
      setError(formatApiKeyError(err, "Failed to create Tier 1 service key."));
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
      const item = await getAdminApiKeyDetail(keyId);
      setDetailItem(item);
    } catch (err) {
      setDetailError(formatApiKeyError(err, "Failed to load API key metadata."));
    } finally {
      setDetailLoading(false);
    }
  };

  const handleRevoke = async (reason: string) => {
    if (!revokeTarget) return;
    setRevoking(true);
    setError(null);
    setActionMsg(null);
    try {
      const updated = await revokeAdminApiKey(revokeTarget.id, reason);
      setRevokeTarget(null);
      setActionMsg(`Revoked ${updated.tier.toUpperCase()} key "${updated.name}".`);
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
      <section className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="space-y-1">
          <div className="inline-flex items-center gap-2">
            <ApiKeyTierBadge tier="tier1" />
            <span className="text-xs font-semibold text-vk-charcoalMuted">
              Administrator Control Plane
            </span>
          </div>
          <h1 className="text-xl font-bold text-vk-charcoal">
            Tier 1 Service & Campus API Keys
          </h1>
          <p className="text-sm text-vk-charcoalMuted">
            Provision internal <strong>Tier 1</strong> keys for trusted server-side college services
            and audit/revoke active Tier 1 or Tier 2 keys across campus.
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
          <span>New Tier 1 Service Key</span>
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

      {/* Search & Filters */}
      <div className="bg-white border border-slate-200 rounded-card p-4 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="relative">
          <Search className="w-4 h-4 text-vk-charcoalMuted absolute left-3.5 top-3" />
          <input
            id="admin-keys-search"
            name="search"
            type="text"
            value={search}
            onChange={(e) => {
              setPage(1);
              setSearch(e.target.value);
            }}
            placeholder="Search name, prefix, or service..."
            className="w-full pl-10 pr-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
          />
        </div>
        <select
          aria-label="Filter by API key tier"
          value={tierFilter}
          onChange={(e) => {
            setPage(1);
            setTierFilter(e.target.value);
          }}
          className="px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
        >
          <option value="">All Tiers</option>
          <option value="tier1">Tier 1 (Service)</option>
          <option value="tier2">Tier 2 (Personal)</option>
        </select>
        <select
          aria-label="Filter by API key status"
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
        <input
          aria-label="Filter by service name"
          type="text"
          value={serviceFilter}
          onChange={(e) => {
            setPage(1);
            setServiceFilter(e.target.value);
          }}
          placeholder="Service slug (exact)..."
          className="px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
        />
      </div>

      {/* Loading / Empty / Table */}
      {loading && !data ? (
        <div className="rounded-card bg-vk-cream border border-vk-creamBorder p-6 text-sm text-vk-charcoalMuted">
          Loading campus API keys...
        </div>
      ) : data && data.items.length === 0 ? (
        <div className="rounded-card bg-white border border-slate-200 p-8 text-center space-y-3 shadow-sm">
          <div className="w-11 h-11 rounded-xl bg-vk-yellowSoft border border-vk-creamBorder flex items-center justify-center mx-auto">
            <Server className="w-5 h-5 text-vk-charcoal" />
          </div>
          <h2 className="text-base font-bold text-vk-charcoal">No API keys found</h2>
          <p className="text-sm text-vk-charcoalMuted max-w-md mx-auto">
            {search || tierFilter || statusFilter || serviceFilter
              ? "No API keys matched the selected filters."
              : "Provision your first Tier 1 college service API key to connect backend apps."}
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
                  <th className="px-4 py-3">Tier / Identity</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3">Allowed Models</th>
                  <th className="px-4 py-3">Created / Expires</th>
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
                    <td className="px-4 py-3 space-y-1">
                      <div>
                        <ApiKeyTierBadge tier={item.tier} />
                      </div>
                      <div className="font-mono text-xs text-vk-charcoalMuted">
                        {item.service_name || `owner:${item.owner_user_id?.slice(0, 8)}`}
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
                    <td className="px-4 py-3 text-xs text-vk-charcoalMuted space-y-0.5">
                      <div>Created: {formatTimestamp(item.created_at)}</div>
                      <div>
                        Expires: {item.expires_at ? formatTimestamp(item.expires_at) : "No expiry"}
                      </div>
                    </td>
                    <td className="px-4 py-3 text-right space-x-2 whitespace-nowrap">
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
                <div className="flex flex-wrap items-center gap-2">
                  <ApiKeyTierBadge tier={item.tier} />
                  {item.service_name && (
                    <span className="font-mono text-xs text-vk-charcoalMuted">
                      {item.service_name}
                    </span>
                  )}
                </div>
                <div className="text-xs text-vk-charcoalMuted">
                  Expires: {item.expires_at ? formatTimestamp(item.expires_at) : "No expiry"}
                </div>
                <div className="flex gap-2 pt-1">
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

      {/* Create Tier 1 Modal */}
      {createOpen && (
        <div
          className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="create-tier1-key-title"
        >
          <div className="bg-white border border-slate-200 rounded-card max-w-lg w-full p-6 shadow-xl space-y-4 max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between">
              <h2 id="create-tier1-key-title" className="text-lg font-bold text-vk-charcoal">
                Provision Tier 1 Service Key
              </h2>
              <button
                type="button"
                aria-label="Close Tier 1 dialog"
                onClick={() => setCreateOpen(false)}
                className="p-1.5 rounded-lg hover:bg-vk-subtleGrey text-vk-charcoalMuted"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <form onSubmit={handleCreateTier1} className="space-y-4">
              <div>
                <label
                  htmlFor="tier1-service-name"
                  className="block text-xs font-semibold text-vk-charcoalMuted mb-1"
                >
                  Service Slug
                </label>
                <input
                  id="tier1-service-name"
                  name="service_name"
                  type="text"
                  required
                  minLength={2}
                  maxLength={80}
                  value={serviceName}
                  onChange={(e) => setServiceName(e.target.value)}
                  placeholder="e.g. college-chatbot"
                  className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 font-mono text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
                />
                <div className="flex flex-wrap gap-1.5 mt-2">
                  {SERVICE_PRESETS.map((preset) => (
                    <button
                      key={preset}
                      type="button"
                      onClick={() => setServiceName(preset)}
                      className={`px-2.5 py-1 rounded-lg text-[11px] font-mono border transition ${
                        serviceName === preset
                          ? "bg-vk-yellowSoft border-vk-creamBorder text-vk-charcoal font-semibold"
                          : "bg-vk-canvas border-slate-200 text-vk-charcoalMuted hover:text-vk-charcoal"
                      }`}
                    >
                      {preset}
                    </button>
                  ))}
                </div>
              </div>

              <div>
                <label
                  htmlFor="tier1-key-name"
                  className="block text-xs font-semibold text-vk-charcoalMuted mb-1"
                >
                  Key Label / Name
                </label>
                <input
                  id="tier1-key-name"
                  name="name"
                  type="text"
                  required
                  minLength={2}
                  maxLength={120}
                  value={keyName}
                  onChange={(e) => setKeyName(e.target.value)}
                  placeholder="e.g. Chatbot Backend Prod"
                  className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
                />
              </div>

              <div>
                <label
                  htmlFor="tier1-key-desc"
                  className="block text-xs font-semibold text-vk-charcoalMuted mb-1"
                >
                  Description (optional)
                </label>
                <input
                  id="tier1-key-desc"
                  name="description"
                  type="text"
                  maxLength={500}
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Server-side integration purpose"
                  className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
                />
              </div>

              <div className="space-y-2">
                <label className="flex items-center gap-2 text-xs font-semibold text-vk-charcoal">
                  <input
                    type="checkbox"
                    checked={hasExpiry}
                    onChange={(e) => setHasExpiry(e.target.checked)}
                  />
                  <span>Set explicit expiration window (optional for service keys)</span>
                </label>
                {hasExpiry && (
                  <input
                    aria-label="Tier 1 expiry in days"
                    type="number"
                    min={1}
                    max={3650}
                    value={expiresInDays}
                    onChange={(e) => setExpiresInDays(e.target.value)}
                    className="w-full px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal"
                  />
                )}
              </div>

              <div className="space-y-2">
                <label className="flex items-center gap-2 text-xs font-semibold text-vk-charcoal">
                  <input
                    type="checkbox"
                    checked={restrictModels}
                    onChange={(e) => setRestrictModels(e.target.checked)}
                  />
                  <span>Restrict this service key to selected deployment models</span>
                </label>
                {restrictModels && (
                  <div className="rounded-xl bg-vk-canvas border border-slate-200 p-3 space-y-1.5">
                    {deployedModels.map((model) => (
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
                  {creating ? "Provisioning..." : "Create Tier 1 Key"}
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
          tier="tier1"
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
    </div>
  );
};

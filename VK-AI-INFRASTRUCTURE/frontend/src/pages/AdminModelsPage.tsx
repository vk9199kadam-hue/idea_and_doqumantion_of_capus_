import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  History,
  Plus,
  Power,
  PowerOff,
  RefreshCw,
  ShieldCheck,
  Star,
} from "lucide-react";
import {
  activateAdminModel,
  checkAdminModelHealth,
  deactivateAdminModel,
  listAdminModelAudit,
  listAdminModels,
  registerAdminModel,
  setDefaultAdminModel,
  updateAdminModel,
} from "../lib/modelsApi";
import type {
  ModelProviderType,
  ModelRegistryAuditItem,
  ModelRegistryItem,
  ModelRegistryListResponse,
  ModelScope,
} from "../types/api";

function errText(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

const PROVIDER_LABELS: Record<ModelProviderType, string> = {
  mock_llm: "Mock LLM",
  ollama: "Ollama",
  docker_vllm: "Docker vLLM",
  external_vllm: "External vLLM",
};

const SYNC_BADGE_CLASSES: Record<string, string> = {
  synced: "bg-emerald-50 text-emerald-700 border-emerald-200",
  pending: "bg-amber-50 text-amber-800 border-amber-200",
  drifted: "bg-amber-50 text-amber-800 border-amber-200",
  failed: "bg-red-50 text-red-700 border-red-200",
  disabled: "bg-slate-100 text-slate-600 border-slate-200",
};

const HEALTH_BADGE_CLASSES: Record<string, string> = {
  healthy: "bg-emerald-50 text-emerald-700 border-emerald-200",
  degraded: "bg-amber-50 text-amber-800 border-amber-200",
  unavailable: "bg-red-50 text-red-700 border-red-200",
  unknown: "bg-slate-100 text-slate-600 border-slate-200",
};

export const AdminModelsPage: React.FC = () => {
  const [data, setData] = useState<ModelRegistryListResponse | null>(null);
  const [auditItems, setAuditItems] = useState<ModelRegistryAuditItem[]>([]);
  const [auditFilterId, setAuditFilterId] = useState<string | undefined>(undefined);
  const [providerFilter, setProviderFilter] = useState<ModelProviderType | "">("");
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Registration form
  const [showForm, setShowForm] = useState(false);
  const [alias, setAlias] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [providerType, setProviderType] = useState<ModelProviderType>("external_vllm");
  const [upstreamModelId, setUpstreamModelId] = useState("");
  const [apiBase, setApiBase] = useState("");
  const [secretRef, setSecretRef] = useState("");
  const [contextLength, setContextLength] = useState("4096");
  const [maxOutputTokens, setMaxOutputTokens] = useState("1024");
  const [scope, setScope] = useState<ModelScope>("campus");
  const [studentAllowed, setStudentAllowed] = useState(true);
  const [supportsStreaming, setSupportsStreaming] = useState(true);
  const [supportsReasoning, setSupportsReasoning] = useState(false);
  const [supportsTools, setSupportsTools] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  // Inline edit state
  const [editing, setEditing] = useState<ModelRegistryItem | null>(null);
  const [editDisplayName, setEditDisplayName] = useState("");
  const [editApiBase, setEditApiBase] = useState("");
  const [editSecretRef, setEditSecretRef] = useState("");
  const [editStudentAllowed, setEditStudentAllowed] = useState(true);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [modelsResp, auditResp] = await Promise.all([
        listAdminModels({
          provider_type: providerFilter || undefined,
        }),
        listAdminModelAudit(auditFilterId, 20),
      ]);
      setData(modelsResp);
      setAuditItems(auditResp.items);
    } catch (err) {
      setError(errText(err, "Failed to load model registry."));
    } finally {
      setLoading(false);
    }
  }, [providerFilter, auditFilterId]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const handleRegister = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      const created = await registerAdminModel({
        alias: alias.trim().toLowerCase(),
        display_name: displayName.trim(),
        provider_type: providerType,
        upstream_model_id: upstreamModelId.trim(),
        api_base: apiBase.trim(),
        secret_ref: secretRef.trim() ? secretRef.trim() : null,
        context_length: Number(contextLength) || 4096,
        max_output_tokens: Number(maxOutputTokens) || 1024,
        supports_streaming: supportsStreaming,
        supports_reasoning: supportsReasoning,
        supports_tools: supportsTools,
        student_allowed: studentAllowed,
        scope,
      });
      setNotice(
        `Registered '${created.alias}' (starts inactive until activated and synchronized by litellm_sync).`
      );
      setAlias("");
      setDisplayName("");
      setUpstreamModelId("");
      setApiBase("");
      setSecretRef("");
      setShowForm(false);
      await loadAll();
    } catch (err) {
      setError(errText(err, "Failed to register model."));
    } finally {
      setSubmitting(false);
    }
  };

  const handleSaveEdit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editing) return;
    setBusyId(editing.id);
    setError(null);
    setNotice(null);
    try {
      const trimmedRef = editSecretRef.trim();
      await updateAdminModel(editing.id, {
        display_name: editDisplayName.trim(),
        api_base: editApiBase.trim(),
        secret_ref: trimmedRef ? trimmedRef : null,
        clear_secret_ref: !trimmedRef && Boolean(editing.secret_ref),
        student_allowed: editStudentAllowed,
      });
      setNotice(`Updated '${editing.alias}' configuration (marked pending sync if active).`);
      setEditing(null);
      await loadAll();
    } catch (err) {
      setError(errText(err, "Failed to update model."));
    } finally {
      setBusyId(null);
    }
  };

  const runAction = async (model: ModelRegistryItem, action: "activate" | "deactivate" | "default" | "health") => {
    setBusyId(model.id);
    setError(null);
    setNotice(null);
    try {
      if (action === "activate") {
        await activateAdminModel(model.id);
        setNotice(`Activated '${model.alias}'. Isolated sync operator will apply it to LiteLLM.`);
      } else if (action === "deactivate") {
        await deactivateAdminModel(model.id);
        setNotice(`Deactivated '${model.alias}' for new inference traffic.`);
      } else if (action === "default") {
        await setDefaultAdminModel(model.id);
        setNotice(`Set '${model.alias}' as the default ${model.scope} model.`);
      } else {
        const probe = await checkAdminModelHealth(model.id, false);
        setNotice(
          probe.rate_limited
            ? `Health check cooldown active for '${model.alias}'.`
            : `Health probe for '${model.alias}': ${probe.model.health_status} (HTTP ${probe.probe_status_code ?? "n/a"}).`
        );
      }
      await loadAll();
    } catch (err) {
      setError(errText(err, `Failed action on '${model.alias}'.`));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-vk-yellowSoft border border-vk-creamBorder text-xs font-semibold text-vk-charcoal mb-2">
            <Cpu className="w-3.5 h-3.5" />
            Dynamic Model Registry (SSRF & Sync Governed)
          </div>
          <h1 className="text-2xl font-bold text-vk-charcoal">Model Registry</h1>
          <p className="text-sm text-vk-charcoalMuted mt-1">
            Register internal or allowlisted external vLLM endpoints using secret environment
            references only. Changes synchronize asynchronously via the isolated{" "}
            <code className="text-xs bg-vk-subtleGrey px-1.5 py-0.5 rounded">litellm_sync</code>{" "}
            operator.
          </p>
        </div>

        <div className="flex items-center gap-2.5">
          <button
            type="button"
            onClick={() => void loadAll()}
            disabled={loading}
            className="inline-flex items-center gap-2 px-3.5 py-2.5 rounded-xl bg-white border border-slate-200 hover:bg-vk-subtleGrey text-sm font-semibold text-vk-charcoal transition"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
          <button
            type="button"
            onClick={() => setShowForm((prev) => !prev)}
            className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-vk-yellow hover:bg-amber-400 text-sm font-semibold text-vk-charcoal shadow-sm transition"
          >
            <Plus className="w-4 h-4" />
            {showForm ? "Close Form" : "Register Model"}
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-2xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {notice && (
        <div className="rounded-2xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800 flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>{notice}</span>
        </div>
      )}

      {/* Summary Cards */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-4">
        <div className="bg-white rounded-2xl border border-slate-200 p-4">
          <div className="text-xs font-medium text-vk-charcoalMuted">Registered Models</div>
          <div className="text-2xl font-bold mt-1">{data?.total ?? 0}</div>
        </div>
        <div className="bg-white rounded-2xl border border-slate-200 p-4">
          <div className="text-xs font-medium text-vk-charcoalMuted">Active Models</div>
          <div className="text-2xl font-bold mt-1">{data?.active_count ?? 0}</div>
        </div>
        <div className="bg-white rounded-2xl border border-slate-200 p-4">
          <div className="text-xs font-medium text-vk-charcoalMuted">LiteLLM Synced</div>
          <div className="text-2xl font-bold mt-1 text-emerald-700">{data?.synced_count ?? 0}</div>
        </div>
        <div className="bg-white rounded-2xl border border-slate-200 p-4">
          <div className="text-xs font-medium text-vk-charcoalMuted">Drifted Configs</div>
          <div className="text-2xl font-bold mt-1 text-amber-700">{data?.drifted_count ?? 0}</div>
        </div>
        <div className="bg-white rounded-2xl border border-slate-200 p-4">
          <div className="text-xs font-medium text-vk-charcoalMuted">Sync Failures</div>
          <div className="text-2xl font-bold mt-1 text-red-700">{data?.failed_sync_count ?? 0}</div>
        </div>
      </div>

      {/* Registration Panel */}
      {showForm && (
        <form
          onSubmit={handleRegister}
          className="bg-white rounded-2xl border border-slate-200 p-6 space-y-4"
        >
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-bold text-vk-charcoal">Register New Model Entry</h2>
            <span className="inline-flex items-center gap-1.5 text-xs text-vk-charcoalMuted">
              <ShieldCheck className="w-4 h-4 text-emerald-600" />
              New models start inactive until reviewed and activated
            </span>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">Alias</label>
              <input
                type="text"
                required
                placeholder="vk-campus-qwen-ext"
                value={alias}
                onChange={(e) => setAlias(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">Display Name</label>
              <input
                type="text"
                required
                placeholder="Qwen 4 External College GPU"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">Provider Type</label>
              <select
                value={providerType}
                onChange={(e) => setProviderType(e.target.value as ModelProviderType)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm bg-white"
              >
                <option value="external_vllm">External vLLM (SSRF Allowlisted)</option>
                <option value="docker_vllm">Docker Internal vLLM</option>
                <option value="ollama">Internal Ollama</option>
                <option value="mock_llm">Mock LLM</option>
              </select>
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">
                Upstream Model ID
              </label>
              <input
                type="text"
                required
                placeholder="Qwen/Qwen4-35B-A3B"
                value={upstreamModelId}
                onChange={(e) => setUpstreamModelId(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">API Base URL</label>
              <input
                type="text"
                required
                placeholder="https://gpu.campus.internal:8443/v1"
                value={apiBase}
                onChange={(e) => setApiBase(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">
                Secret Env Reference (Never raw secret)
              </label>
              <input
                type="text"
                placeholder="VLLM_API_KEY"
                value={secretRef}
                onChange={(e) => setSecretRef(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">
                Context Length
              </label>
              <input
                type="number"
                min={256}
                value={contextLength}
                onChange={(e) => setContextLength(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">
                Max Output Tokens
              </label>
              <input
                type="number"
                min={1}
                value={maxOutputTokens}
                onChange={(e) => setMaxOutputTokens(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold text-vk-charcoal mb-1">Scope</label>
              <select
                value={scope}
                onChange={(e) => setScope(e.target.value as ModelScope)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm bg-white"
              >
                <option value="campus">Campus</option>
                <option value="demo">Demo</option>
                <option value="internal">Internal</option>
              </select>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-5 pt-1 text-sm text-vk-charcoal">
            <label className="inline-flex items-center gap-2">
              <input
                type="checkbox"
                checked={studentAllowed}
                onChange={(e) => setStudentAllowed(e.target.checked)}
              />
              Student Allowed
            </label>
            <label className="inline-flex items-center gap-2">
              <input
                type="checkbox"
                checked={supportsStreaming}
                onChange={(e) => setSupportsStreaming(e.target.checked)}
              />
              Streaming
            </label>
            <label className="inline-flex items-center gap-2">
              <input
                type="checkbox"
                checked={supportsReasoning}
                onChange={(e) => setSupportsReasoning(e.target.checked)}
              />
              Reasoning
            </label>
            <label className="inline-flex items-center gap-2">
              <input
                type="checkbox"
                checked={supportsTools}
                onChange={(e) => setSupportsTools(e.target.checked)}
              />
              Tools
            </label>
          </div>

          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowForm(false)}
              className="px-4 py-2 rounded-xl border border-slate-200 text-sm font-semibold text-vk-charcoal"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="px-4 py-2 rounded-xl bg-vk-yellow hover:bg-amber-400 text-sm font-semibold text-vk-charcoal"
            >
              {submitting ? "Registering..." : "Create Inactive Model"}
            </button>
          </div>
        </form>
      )}

      {/* Edit Modal */}
      {editing && (
        <form
          onSubmit={handleSaveEdit}
          className="bg-white rounded-2xl border border-amber-300 p-6 space-y-4"
        >
          <h2 className="text-base font-bold text-vk-charcoal">
            Edit Registry Entry: <code>{editing.alias}</code> (v{editing.config_version})
          </h2>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div>
              <label className="block text-xs font-semibold mb-1">Display Name</label>
              <input
                type="text"
                required
                value={editDisplayName}
                onChange={(e) => setEditDisplayName(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold mb-1">API Base URL</label>
              <input
                type="text"
                required
                value={editApiBase}
                onChange={(e) => setEditApiBase(e.target.value)}
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="block text-xs font-semibold mb-1">Secret Env Ref</label>
              <input
                type="text"
                value={editSecretRef}
                onChange={(e) => setEditSecretRef(e.target.value)}
                placeholder="Leave blank to clear"
                className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
          </div>
          <label className="inline-flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={editStudentAllowed}
              onChange={(e) => setEditStudentAllowed(e.target.checked)}
            />
            Student Allowed
          </label>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setEditing(null)}
              className="px-4 py-2 rounded-xl border border-slate-200 text-sm font-semibold"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={busyId === editing.id}
              className="px-4 py-2 rounded-xl bg-vk-yellow text-sm font-semibold text-vk-charcoal"
            >
              Save Changes
            </button>
          </div>
        </form>
      )}

      {/* Registry Table */}
      <div className="bg-white rounded-2xl border border-slate-200 overflow-hidden">
        <div className="px-5 py-4 border-b border-slate-200 flex flex-wrap items-center justify-between gap-3">
          <h2 className="font-bold text-base text-vk-charcoal">Registered Models</h2>
          <select
            aria-label="Filter by provider"
            value={providerFilter}
            onChange={(e) => setProviderFilter(e.target.value as ModelProviderType | "")}
            className="rounded-xl border border-slate-200 px-3 py-1.5 text-sm bg-white"
          >
            <option value="">All Providers</option>
            <option value="external_vllm">External vLLM</option>
            <option value="docker_vllm">Docker vLLM</option>
            <option value="ollama">Ollama</option>
            <option value="mock_llm">Mock LLM</option>
          </select>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-sm">
            <thead>
              <tr className="bg-vk-subtleGrey text-xs uppercase text-vk-charcoalMuted">
                <th className="py-3 px-4">Alias / Endpoint</th>
                <th className="py-3 px-4">Provider & Secret Ref</th>
                <th className="py-3 px-4">Lifecycle</th>
                <th className="py-3 px-4">LiteLLM Sync</th>
                <th className="py-3 px-4">Health</th>
                <th className="py-3 px-4 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {!data || data.items.length === 0 ? (
                <tr>
                  <td colSpan={6} className="py-8 text-center text-vk-charcoalMuted">
                    {loading
                      ? "Loading registered models..."
                      : "No dynamic models registered yet. Static deployment baseline aliases remain active."}
                  </td>
                </tr>
              ) : (
                data.items.map((item) => (
                  <tr key={item.id} className="hover:bg-slate-50/70">
                    <td className="py-3.5 px-4 align-top">
                      <div className="font-semibold text-vk-charcoal flex items-center gap-2">
                        <span>{item.alias}</span>
                        {item.is_default && (
                          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs bg-vk-yellowSoft border border-vk-creamBorder font-semibold">
                            <Star className="w-3 h-3" /> Default
                          </span>
                        )}
                      </div>
                      <div className="text-xs text-vk-charcoalMuted">{item.display_name}</div>
                      <div className="text-xs font-mono text-slate-500 mt-0.5 break-all">
                        {item.upstream_model_id} @ {item.api_base}
                      </div>
                    </td>
                    <td className="py-3.5 px-4 align-top">
                      <span className="inline-block px-2.5 py-0.5 rounded-full text-xs font-semibold bg-slate-100 text-vk-charcoal">
                        {PROVIDER_LABELS[item.provider_type] ?? item.provider_type}
                      </span>
                      <div className="text-xs text-vk-charcoalMuted mt-1">
                        Secret Ref:{" "}
                        <span className="font-mono">
                          {item.has_secret_ref ? item.secret_ref : "None"}
                        </span>
                      </div>
                      <div className="text-xs text-vk-charcoalMuted">
                        Scope: {item.scope} · Students: {item.student_allowed ? "Allowed" : "Restricted"}
                      </div>
                    </td>
                    <td className="py-3.5 px-4 align-top">
                      <span
                        className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold border ${
                          item.is_active
                            ? "bg-emerald-50 text-emerald-700 border-emerald-200"
                            : "bg-slate-100 text-slate-600 border-slate-200"
                        }`}
                      >
                        {item.is_active ? "Active" : "Inactive"}
                      </span>
                      <div className="text-xs text-vk-charcoalMuted mt-1">
                        Config v{item.config_version}
                      </div>
                    </td>
                    <td className="py-3.5 px-4 align-top">
                      <span
                        className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold border ${
                          SYNC_BADGE_CLASSES[item.sync_status] ?? SYNC_BADGE_CLASSES.pending
                        }`}
                      >
                        {item.sync_status}
                      </span>
                      {item.is_drifted && (
                        <div className="text-xs text-amber-700 font-semibold mt-1">
                          Drifted (v{item.synced_config_version ?? 0} -&gt; v{item.config_version})
                        </div>
                      )}
                      {item.last_sync_error && (
                        <div className="text-xs text-red-600 mt-1 max-w-xs break-words">
                          {item.last_sync_error}
                        </div>
                      )}
                    </td>
                    <td className="py-3.5 px-4 align-top">
                      <span
                        className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold border ${
                          HEALTH_BADGE_CLASSES[item.health_status] ?? HEALTH_BADGE_CLASSES.unknown
                        }`}
                      >
                        {item.health_status}
                      </span>
                      {item.last_health_error && (
                        <div className="text-xs text-red-600 mt-1 max-w-xs break-words">
                          {item.last_health_error}
                        </div>
                      )}
                    </td>
                    <td className="py-3.5 px-4 align-top text-right">
                      <div className="inline-flex flex-wrap justify-end gap-1.5">
                        <button
                          type="button"
                          onClick={() => {
                            setEditing(item);
                            setEditDisplayName(item.display_name);
                            setEditApiBase(item.api_base);
                            setEditSecretRef(item.secret_ref ?? "");
                            setEditStudentAllowed(item.student_allowed);
                          }}
                          className="px-2.5 py-1 rounded-lg border border-slate-200 text-xs font-semibold hover:bg-vk-subtleGrey"
                        >
                          Edit
                        </button>
                        {item.is_active ? (
                          <button
                            type="button"
                            disabled={busyId === item.id}
                            onClick={() => void runAction(item, "deactivate")}
                            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-red-200 text-red-700 text-xs font-semibold hover:bg-red-50"
                          >
                            <PowerOff className="w-3 h-3" />
                            Deactivate
                          </button>
                        ) : (
                          <button
                            type="button"
                            disabled={busyId === item.id}
                            onClick={() => void runAction(item, "activate")}
                            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-emerald-200 text-emerald-700 text-xs font-semibold hover:bg-emerald-50"
                          >
                            <Power className="w-3 h-3" />
                            Activate
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={!item.is_active || item.is_default || busyId === item.id}
                          onClick={() => void runAction(item, "default")}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 text-xs font-semibold disabled:opacity-40 hover:bg-vk-subtleGrey"
                        >
                          <Star className="w-3 h-3" />
                          Set Default
                        </button>
                        <button
                          type="button"
                          disabled={busyId === item.id}
                          onClick={() => void runAction(item, "health")}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 text-xs font-semibold hover:bg-vk-subtleGrey"
                        >
                          <Activity className="w-3 h-3" />
                          Health Check
                        </button>
                        <button
                          type="button"
                          onClick={() => setAuditFilterId(item.id)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 text-xs font-semibold hover:bg-vk-subtleGrey"
                        >
                          <History className="w-3 h-3" />
                          Audit
                        </button>
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Immutable Audit Trail */}
      <div className="bg-white rounded-2xl border border-slate-200 overflow-hidden">
        <div className="px-5 py-4 border-b border-slate-200 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <History className="w-4 h-4 text-vk-charcoalMuted" />
            <h2 className="font-bold text-base text-vk-charcoal">Model Registry Audit Trail</h2>
          </div>
          {auditFilterId && (
            <button
              type="button"
              onClick={() => setAuditFilterId(undefined)}
              className="text-xs font-semibold text-vk-charcoal underline"
            >
              Show All Models
            </button>
          )}
        </div>
        <div className="divide-y divide-slate-100">
          {auditItems.length === 0 ? (
            <div className="py-6 text-center text-sm text-vk-charcoalMuted">
              No model registry audit events recorded yet.
            </div>
          ) : (
            auditItems.map((evt) => (
              <div key={evt.id} className="px-5 py-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2 text-sm">
                <div>
                  <span className="font-mono text-xs font-semibold bg-slate-100 px-2 py-0.5 rounded mr-2">
                    {evt.action}
                  </span>
                  <span className="font-semibold text-vk-charcoal">{evt.model_alias}</span>{" "}
                  <span className="text-xs text-vk-charcoalMuted">
                    (v{evt.config_version} · {evt.actor_kind})
                  </span>
                </div>
                <div className="text-xs text-vk-charcoalMuted">
                  {new Date(evt.created_at).toLocaleString()}
                </div>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
};

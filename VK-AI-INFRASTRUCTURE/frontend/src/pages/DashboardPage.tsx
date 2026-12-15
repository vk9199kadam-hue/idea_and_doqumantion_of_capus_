import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ArrowRight, BarChart3, Cpu, KeyRound, Layers, Shield, Users } from "lucide-react";
import { apiFetch } from "../lib/apiClient";
import type { PortalOverview } from "../types/api";

export const DashboardPage: React.FC = () => {
  const navigate = useNavigate();
  const [overview, setOverview] = useState<PortalOverview | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    apiFetch<PortalOverview>("/api/v1/portal/overview")
      .then((data) => {
        if (active) setOverview(data);
      })
      .catch((err: Error) => {
        if (active) setError(err.message);
      });
    return () => {
      active = false;
    };
  }, []);

  if (error) {
    return (
      <div className="rounded-card bg-red-50 border border-red-200 p-6 text-sm text-red-800">
        {error}
      </div>
    );
  }

  if (!overview) {
    return (
      <div className="rounded-card bg-vk-cream border border-vk-creamBorder p-6 text-sm text-vk-charcoalMuted">
        Loading your campus workspace...
      </div>
    );
  }

  const { user } = overview;

  return (
    <div className="space-y-6">
      {/* Hero greeting card */}
      <section className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 sm:p-7 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-vk-yellowSoft border border-vk-creamBorder text-xs font-semibold text-vk-charcoal mb-3">
            <Shield className="w-3.5 h-3.5" />
            <span className="capitalize">{user.role} Workspace</span>
          </div>
          <h1 className="text-2xl font-bold text-vk-charcoal">
            Welcome, {user.full_name}
          </h1>
          <p className="text-sm text-vk-charcoalMuted mt-1">
            {user.department ? `${user.department} • ` : ""}
            {user.campus_id ? `ID: ${user.campus_id} • ` : ""}
            Deployment mode: <span className="font-mono font-medium">{overview.deployment_mode}</span>
          </p>
        </div>

        <button
          type="button"
          onClick={() => navigate("/playground")}
          className="inline-flex items-center justify-center gap-2 px-5 py-3 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal font-bold text-sm shadow-sm transition shrink-0"
        >
          <span>Open AI Playground</span>
          <ArrowRight className="w-4 h-4" />
        </button>
      </section>

      {/* Summary metrics */}
      <section className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <div className="bg-white border border-slate-200 rounded-card p-5 shadow-sm">
          <div className="flex items-center justify-between text-vk-charcoalMuted text-xs font-semibold uppercase tracking-wide">
            <span>Permitted Models</span>
            <Cpu className="w-4 h-4 text-vk-charcoal" />
          </div>
          <div className="mt-2 text-2xl font-bold text-vk-charcoal">
            {overview.allowed_models.length}
          </div>
          <div className="mt-1 text-xs text-vk-charcoalMuted">
            Enforced server-side for your role
          </div>
        </div>

        <div className="bg-white border border-slate-200 rounded-card p-5 shadow-sm">
          <div className="flex items-center justify-between text-vk-charcoalMuted text-xs font-semibold uppercase tracking-wide">
            <span>Active Sessions</span>
            <KeyRound className="w-4 h-4 text-vk-charcoal" />
          </div>
          <div className="mt-2 text-2xl font-bold text-vk-charcoal">
            {overview.active_sessions_count}
          </div>
          <div className="mt-1 text-xs text-vk-charcoalMuted">
            Manage devices in Profile & Security
          </div>
        </div>

        <div className="bg-white border border-slate-200 rounded-card p-5 shadow-sm flex flex-col justify-between">
          <div>
            <div className="flex items-center justify-between text-vk-charcoalMuted text-xs font-semibold uppercase tracking-wide">
              <span>API Keys</span>
              <Layers className="w-4 h-4 text-vk-charcoal" />
            </div>
            <div className="mt-2 text-sm font-bold text-vk-charcoal">
              Tier 2 Developer Access
            </div>
            <div className="mt-1 text-xs text-vk-charcoalMuted">
              Create &amp; revoke personal X-API-Key credentials
            </div>
          </div>
          <button
            type="button"
            onClick={() => navigate("/keys")}
            className="mt-3 inline-flex items-center gap-1 text-xs font-bold text-vk-charcoal hover:underline w-fit"
          >
            <span>Manage Personal Keys</span>
            <ArrowRight className="w-3.5 h-3.5" />
          </button>
        </div>
      </section>

      {overview.quota_engine_status === "degraded" ? (
        <section className="rounded-card bg-amber-50 border border-amber-300 p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-3 text-sm text-amber-950">
          <div>
            <div className="font-bold">Quota Engine Status: Degraded</div>
            <div className="text-xs text-amber-900 mt-0.5">
              Live Redis quota counters are currently unavailable. Inference enforcement fails closed until recovery.
            </div>
          </div>
          <button
            type="button"
            onClick={() => navigate("/usage")}
            className="px-4 py-2 rounded-xl bg-white border border-amber-300 text-xs font-bold text-amber-950 hover:bg-amber-100 shrink-0"
          >
            Inspect Usage &amp; Policy
          </button>
        </section>
      ) : overview.quota_summary ? (
        <section className="bg-white border border-slate-200 rounded-card p-5 shadow-sm flex flex-col md:flex-row md:items-center justify-between gap-4">
          <div className="space-y-1">
            <div className="inline-flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-vk-charcoalMuted">
              <BarChart3 className="w-4 h-4 text-vk-charcoal" />
              <span>Live Quota Headroom ({overview.quota_summary.quota_day})</span>
            </div>
            <div className="flex flex-wrap gap-4 text-sm text-vk-charcoal pt-1">
              <span>
                RPM: <strong>{overview.quota_summary.rpm_remaining}</strong> / {overview.quota_summary.rpm_limit}
              </span>
              <span>
                TPM: <strong>{overview.quota_summary.tpm_remaining.toLocaleString()}</strong> / {overview.quota_summary.tpm_limit.toLocaleString()}
              </span>
              <span>
                Daily Left: <strong>{overview.quota_summary.daily_tokens_remaining.toLocaleString()}</strong> / {overview.quota_summary.daily_token_limit.toLocaleString()}
              </span>
              <span>
                Max Output: <strong>{overview.quota_summary.max_output_tokens.toLocaleString()}</strong>
              </span>
            </div>
          </div>
          <button
            type="button"
            onClick={() => navigate("/usage")}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-vk-subtleGrey hover:bg-slate-200 text-xs font-bold text-vk-charcoal shrink-0"
          >
            <span>Detailed Usage</span>
            <ArrowRight className="w-3.5 h-3.5" />
          </button>
        </section>
      ) : null}

      {/* Permitted Models */}
      <section className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm">
        <h2 className="text-lg font-bold text-vk-charcoal mb-3">
          Authorized AI Gateway Aliases
        </h2>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {overview.allowed_models.map((model) => (
            <div
              key={model}
              className="bg-white border border-slate-200 rounded-xl p-4 flex items-center justify-between gap-3"
            >
              <div>
                <div className="font-mono text-sm font-semibold text-vk-charcoal">{model}</div>
                <div className="text-xs text-vk-charcoalMuted mt-0.5">
                  {model === "vk-campus-reasoning"
                    ? "Deep analytical reasoning (Faculty & Admin)"
                    : model === "vk-demo-qwen35"
                    ? "Local laptop Ollama Qwen3.5:2B demo"
                    : "Standard VK Campus gateway alias"}
                </div>
              </div>
              <button
                type="button"
                onClick={() => navigate(`/playground?model=${encodeURIComponent(model)}`)}
                className="px-3.5 py-2 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal text-xs font-bold transition shrink-0"
              >
                Use Model
              </button>
            </div>
          ))}
        </div>
      </section>

      {user.role === "admin" && (
        <section className="bg-white border border-slate-200 rounded-card p-6 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
          <div className="flex items-start gap-3">
            <div className="w-10 h-10 rounded-xl bg-vk-yellowSoft border border-vk-creamBorder flex items-center justify-center shrink-0">
              <Users className="w-5 h-5 text-vk-charcoal" />
            </div>
            <div>
              <h3 className="font-bold text-vk-charcoal">Administrator Controls</h3>
              <p className="text-sm text-vk-charcoalMuted">
                Create campus accounts, review immutable auth audit logs, and check gateway status.
              </p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => navigate("/admin/users")}
              className="px-4 py-2 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal text-sm font-bold transition"
            >
              Manage Users
            </button>
            <button
              type="button"
              onClick={() => navigate("/admin/api-keys")}
              className="px-4 py-2 rounded-xl bg-vk-yellowSoft hover:bg-vk-yellow text-vk-charcoal border border-vk-creamBorder text-sm font-bold transition"
            >
              Service Keys
            </button>
            <button
              type="button"
              onClick={() => navigate("/admin/quotas")}
              className="px-4 py-2 rounded-xl bg-vk-yellowSoft hover:bg-vk-yellow text-vk-charcoal border border-vk-creamBorder text-sm font-bold transition"
            >
              Quota Governance
            </button>
            <button
              type="button"
              onClick={() => navigate("/admin/system")}
              className="px-4 py-2 rounded-xl bg-vk-subtleGrey hover:bg-slate-200 text-vk-charcoal text-sm font-semibold transition"
            >
              System Health
            </button>
          </div>
        </section>
      )}
    </div>
  );
};

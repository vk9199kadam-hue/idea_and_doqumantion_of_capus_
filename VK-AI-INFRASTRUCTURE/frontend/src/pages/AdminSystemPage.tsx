import React, { useEffect, useState } from "react";
import { Activity, CheckCircle2, Database, Server, XCircle } from "lucide-react";
import { apiFetch } from "../lib/apiClient";
import type { AdminSystemOverview } from "../types/api";

export const AdminSystemPage: React.FC = () => {
  const [overview, setOverview] = useState<AdminSystemOverview | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    apiFetch<AdminSystemOverview>("/api/v1/admin/system/overview")
      .then(setOverview)
      .catch((err: Error) => setError(err.message));
  }, []);

  if (error) {
    return (
      <div className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800">
        {error}
      </div>
    );
  }
  if (!overview) {
    return (
      <div className="rounded-card bg-vk-cream border border-vk-creamBorder p-6 text-sm text-vk-charcoalMuted">
        Inspecting control-plane infrastructure health...
      </div>
    );
  }

  const services = [
    { name: "PostgreSQL", status: overview.postgres, icon: Database },
    { name: "Redis", status: overview.redis, icon: Activity },
    { name: "LiteLLM Gateway", status: overview.litellm, icon: Server },
  ];

  return (
    <div className="space-y-6">
      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold text-vk-charcoal">System Infrastructure Health</h1>
          <p className="text-sm text-vk-charcoalMuted">
            Mode: <span className="font-mono font-semibold">{overview.deployment_mode}</span>
          </p>
        </div>
        <span
          className={`px-3.5 py-1.5 rounded-full text-xs font-bold uppercase ${
            overview.status === "ready"
              ? "bg-vk-yellow text-vk-charcoal"
              : "bg-red-100 text-red-800"
          }`}
        >
          {overview.status}
        </span>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        {services.map((svc) => {
          const Icon = svc.icon;
          const up = svc.status === "up";
          return (
            <div key={svc.name} className="bg-white border border-slate-200 rounded-card p-5 shadow-sm">
              <div className="flex items-center justify-between mb-2">
                <span className="font-semibold text-sm">{svc.name}</span>
                <Icon className="w-4 h-4 text-vk-charcoalMuted" />
              </div>
              <div className="flex items-center gap-2 font-bold text-lg">
                {up ? (
                  <CheckCircle2 className="w-5 h-5 text-emerald-600" />
                ) : (
                  <XCircle className="w-5 h-5 text-red-600" />
                )}
                <span className="uppercase text-sm">{svc.status}</span>
              </div>
            </div>
          );
        })}
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <div className="bg-white border border-slate-200 rounded-card p-5">
          <div className="text-xs text-vk-charcoalMuted font-semibold uppercase">Total Users</div>
          <div className="text-2xl font-bold mt-1">{overview.total_users}</div>
        </div>
        <div className="bg-white border border-slate-200 rounded-card p-5">
          <div className="text-xs text-vk-charcoalMuted font-semibold uppercase">Active Users</div>
          <div className="text-2xl font-bold mt-1">{overview.active_users}</div>
        </div>
        <div className="bg-white border border-slate-200 rounded-card p-5">
          <div className="text-xs text-vk-charcoalMuted font-semibold uppercase">Active Refresh Sessions</div>
          <div className="text-2xl font-bold mt-1">{overview.active_refresh_sessions}</div>
        </div>
      </div>

      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6">
        <h2 className="font-bold text-sm uppercase tracking-wide text-vk-charcoalMuted mb-3">
          Deployment Gateway Aliases
        </h2>
        <div className="flex flex-wrap gap-2">
          {overview.allowed_gateway_models.map((alias) => (
            <span
              key={alias}
              className="px-3 py-1 rounded-full bg-white border border-slate-200 font-mono text-xs font-semibold"
            >
              {alias}
            </span>
          ))}
        </div>
      </div>
    </div>
  );
};

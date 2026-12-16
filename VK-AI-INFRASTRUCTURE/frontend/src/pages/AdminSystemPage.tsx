import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Database,
  ExternalLink,
  HelpCircle,
  RefreshCw,
  Server,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { apiFetch } from "../lib/apiClient";
import type {
  AdminSystemOverview,
  GrafanaSessionResponse,
  ServiceHealthStatus,
  ServiceStatusEntry,
} from "../types/api";

const STATUS_STYLE: Record<ServiceHealthStatus, { badge: string; label: string }> = {
  healthy: { badge: "bg-emerald-100 text-emerald-800 border-emerald-200", label: "healthy" },
  degraded: { badge: "bg-amber-100 text-amber-900 border-amber-200", label: "degraded" },
  unavailable: { badge: "bg-red-100 text-red-800 border-red-200", label: "unavailable" },
  disabled: { badge: "bg-slate-100 text-slate-700 border-slate-200", label: "disabled" },
  unknown: { badge: "bg-blue-50 text-blue-800 border-blue-200", label: "unknown" },
};

function StatusIcon({ status }: { status: ServiceHealthStatus }) {
  if (status === "healthy") {
    return <CheckCircle2 className="w-4 h-4 text-emerald-600 shrink-0" />;
  }
  if (status === "degraded") {
    return <AlertTriangle className="w-4 h-4 text-amber-600 shrink-0" />;
  }
  if (status === "unavailable") {
    return <XCircle className="w-4 h-4 text-red-600 shrink-0" />;
  }
  return <HelpCircle className="w-4 h-4 text-slate-500 shrink-0" />;
}

function StatusPill({ status }: { status: ServiceHealthStatus }) {
  const style = STATUS_STYLE[status] ?? STATUS_STYLE.unknown;
  return (
    <span
      className={`inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[11px] font-bold uppercase border ${style.badge}`}
    >
      <StatusIcon status={status} />
      {style.label}
    </span>
  );
}

function formatTs(value?: string | null): string {
  if (!value) return "—";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString();
}

export const AdminSystemPage: React.FC = () => {
  const { user } = useAuth();
  const [overview, setOverview] = useState<AdminSystemOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [grafanaBusy, setGrafanaBusy] = useState(false);
  const [grafanaMessage, setGrafanaMessage] = useState<string | null>(null);
  const [grafanaError, setGrafanaError] = useState<string | null>(null);
  const [grafanaReadyPath, setGrafanaReadyPath] = useState<string | null>(null);

  const loadOverview = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await apiFetch<AdminSystemOverview>("/api/v1/admin/system/overview");
      setOverview(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load system overview.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  const handleOpenGrafana = async () => {
    setGrafanaBusy(true);
    setGrafanaError(null);
    setGrafanaMessage(null);
    try {
      const res = await apiFetch<GrafanaSessionResponse>(
        "/api/v1/admin/monitoring/grafana-session",
        { method: "POST" }
      );
      const targetPath = res.grafana_path || "/grafana/";
      setGrafanaReadyPath(targetPath);
      setGrafanaMessage(
        `Grafana proxy session active (${Math.round(res.expires_in / 60)}m). Sign in with Grafana admin credentials on launch.`
      );
      const opened = window.open(targetPath, "_blank", "noopener,noreferrer");
      if (!opened) {
        setGrafanaMessage(
          `Grafana proxy session active (${Math.round(res.expires_in / 60)}m). Popup was blocked — click "Launch Grafana Tab" below.`
        );
      }
    } catch (err) {
      setGrafanaError(err instanceof Error ? err.message : "Unable to authorize Grafana session.");
    } finally {
      setGrafanaBusy(false);
    }
  };

  if (error && !overview) {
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

  const coreServices: ServiceStatusEntry[] =
    overview.core_services ?? [
      {
        name: "PostgreSQL",
        status: overview.postgres === "up" ? "healthy" : "unavailable",
        category: "core",
      },
      {
        name: "Redis",
        status: overview.redis === "up" ? "healthy" : "unavailable",
        category: "core",
      },
      {
        name: "LiteLLM Gateway",
        status: overview.litellm === "up" ? "healthy" : "unavailable",
        category: "core",
      },
    ];

  const inferenceBackends: ServiceStatusEntry[] = overview.inference_backends ?? [];
  const monitoringServices: ServiceStatusEntry[] = overview.monitoring_services ?? [];
  const quotaRecovery = overview.quota_recovery;
  const metricsInfo = overview.metrics_collection;
  const degradedReasons = overview.degraded_reasons ?? [];
  const overallBadge: ServiceHealthStatus =
    overview.health_status ?? (overview.status === "ready" ? "healthy" : "degraded");

  return (
    <div className="space-y-6">
      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold text-vk-charcoal">
            System Infrastructure &amp; Monitoring Health
          </h1>
          <p className="text-sm text-vk-charcoalMuted mt-0.5">
            Mode: <span className="font-mono font-semibold">{overview.deployment_mode}</span>
            {overview.last_checked_at ? (
              <span className="ml-3 text-xs">
                Last checked: {formatTs(overview.last_checked_at)}
              </span>
            ) : null}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          <StatusPill status={overallBadge} />
          <button
            type="button"
            onClick={() => void loadOverview()}
            disabled={loading}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-vk-creamBorder bg-white text-xs font-semibold text-vk-charcoal hover:bg-slate-50 disabled:opacity-60"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
          {user?.role === "admin" ? (
            <button
              type="button"
              onClick={() => void handleOpenGrafana()}
              disabled={grafanaBusy}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal text-xs font-bold shadow-sm disabled:opacity-60"
            >
              <ShieldCheck className="w-3.5 h-3.5" />
              {grafanaBusy ? "Authorizing Grafana..." : "Open Grafana"}
              <ExternalLink className="w-3 h-3" />
            </button>
          ) : null}
        </div>
      </div>

      {grafanaError ? (
        <div className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800">
          {grafanaError}
        </div>
      ) : null}
      {grafanaMessage ? (
        <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-3 text-sm text-emerald-900 flex flex-wrap items-center justify-between gap-3">
          <span>{grafanaMessage}</span>
          {grafanaReadyPath ? (
            <a
              href={grafanaReadyPath}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 font-semibold underline text-emerald-900"
            >
              Launch Grafana Tab <ExternalLink className="w-3.5 h-3.5" />
            </a>
          ) : null}
        </div>
      ) : null}

      {degradedReasons.length > 0 ? (
        <div className="rounded-xl bg-amber-50 border border-amber-200 px-4 py-3 text-sm text-amber-900">
          <div className="font-bold flex items-center gap-2 mb-1">
            <AlertTriangle className="w-4 h-4 text-amber-700" />
            Active Attention Signals
          </div>
          <div className="flex flex-wrap gap-2 mt-1">
            {degradedReasons.map((reason) => (
              <span
                key={reason}
                className="px-2.5 py-0.5 rounded-full bg-white border border-amber-300 font-mono text-xs"
              >
                {reason}
              </span>
            ))}
          </div>
        </div>
      ) : null}

      <section className="space-y-3">
        <h2 className="text-xs font-bold uppercase tracking-wide text-vk-charcoalMuted flex items-center gap-1.5">
          <Database className="w-3.5 h-3.5" /> Core Control-Plane Services
        </h2>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
          {coreServices.map((svc) => (
            <div
              key={svc.name}
              className="bg-white border border-slate-200 rounded-card p-5 shadow-sm flex flex-col justify-between gap-2"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-semibold text-sm text-vk-charcoal">{svc.name}</span>
                <StatusPill status={svc.status} />
              </div>
              <div className="text-xs text-vk-charcoalMuted flex items-center justify-between">
                <span>{svc.reason || "Reachable"}</span>
                {svc.latency_ms != null ? (
                  <span className="font-mono">{svc.latency_ms} ms</span>
                ) : null}
              </div>
            </div>
          ))}
        </div>
      </section>

      {inferenceBackends.length > 0 ? (
        <section className="space-y-3">
          <h2 className="text-xs font-bold uppercase tracking-wide text-vk-charcoalMuted flex items-center gap-1.5">
            <Cpu className="w-3.5 h-3.5" /> Inference Backends
          </h2>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
            {inferenceBackends.map((svc) => (
              <div
                key={svc.name}
                className="bg-white border border-slate-200 rounded-card p-5 shadow-sm flex flex-col justify-between gap-2"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-sm text-vk-charcoal">{svc.name}</span>
                  <StatusPill status={svc.status} />
                </div>
                <div className="text-xs text-vk-charcoalMuted flex items-center justify-between">
                  <span className="font-mono">{svc.reason || "Active"}</span>
                  {svc.latency_ms != null ? (
                    <span className="font-mono">{svc.latency_ms} ms</span>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        </section>
      ) : null}

      {quotaRecovery ? (
        <section className="space-y-3">
          <h2 className="text-xs font-bold uppercase tracking-wide text-vk-charcoalMuted flex items-center gap-1.5">
            <Activity className="w-3.5 h-3.5" /> Step 6 Quota Recovery &amp; Ledger Health
          </h2>
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
            <div className="bg-white border border-slate-200 rounded-card p-4">
              <div className="text-[11px] text-vk-charcoalMuted font-semibold uppercase">
                Outbox Pending
              </div>
              <div className="text-xl font-bold mt-1">{quotaRecovery.outbox_pending}</div>
            </div>
            <div className="bg-white border border-slate-200 rounded-card p-4">
              <div className="text-[11px] text-vk-charcoalMuted font-semibold uppercase">
                Dead-Letter
              </div>
              <div
                className={`text-xl font-bold mt-1 ${
                  quotaRecovery.outbox_dead_letter > 0 ? "text-red-700" : ""
                }`}
              >
                {quotaRecovery.outbox_dead_letter}
              </div>
            </div>
            <div className="bg-white border border-slate-200 rounded-card p-4">
              <div className="text-[11px] text-vk-charcoalMuted font-semibold uppercase">
                Oldest Outbox Age
              </div>
              <div className="text-xl font-bold mt-1">
                {quotaRecovery.outbox_oldest_pending_age_seconds}s
              </div>
            </div>
            <div className="bg-white border border-slate-200 rounded-card p-4">
              <div className="text-[11px] text-vk-charcoalMuted font-semibold uppercase">
                UNKNOWN Requests
              </div>
              <div
                className={`text-xl font-bold mt-1 ${
                  quotaRecovery.inference_unknown > 0 ? "text-amber-700" : ""
                }`}
              >
                {quotaRecovery.inference_unknown}
              </div>
            </div>
            <div className="bg-white border border-slate-200 rounded-card p-4">
              <div className="text-[11px] text-vk-charcoalMuted font-semibold uppercase">
                In-Flight Requests
              </div>
              <div className="text-xl font-bold mt-1">{quotaRecovery.inference_in_flight}</div>
            </div>
            <div className="bg-white border border-slate-200 rounded-card p-4">
              <div className="text-[11px] text-vk-charcoalMuted font-semibold uppercase">
                Stale Leases
              </div>
              <div className="text-xl font-bold mt-1">{quotaRecovery.inference_stale}</div>
            </div>
          </div>
          <div className="bg-vk-cream border border-vk-creamBorder rounded-card px-4 py-3 text-xs text-vk-charcoalMuted flex flex-wrap gap-6">
            <span>
              Recovery worker last run:{" "}
              <strong className="text-vk-charcoal">
                {formatTs(quotaRecovery.worker_last_iteration_at)}
              </strong>
            </span>
            <span>
              Last Redis reconciliation:{" "}
              <strong className="text-vk-charcoal">
                {formatTs(quotaRecovery.last_reconciliation_at)}
              </strong>
              {quotaRecovery.last_reconciliation_outcome
                ? ` (${quotaRecovery.last_reconciliation_outcome})`
                : ""}
            </span>
          </div>
        </section>
      ) : null}

      {monitoringServices.length > 0 || metricsInfo ? (
        <section className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-xs font-bold uppercase tracking-wide text-vk-charcoalMuted flex items-center gap-1.5">
              <Server className="w-3.5 h-3.5" /> Monitoring &amp; Telemetry Isolation Status
            </h2>
            {metricsInfo ? (
              <span className="text-xs text-vk-charcoalMuted font-mono">
                metrics.prom: {metricsInfo.file_exists ? "present" : "missing"}
                {metricsInfo.file_age_seconds != null
                  ? ` (${metricsInfo.file_age_seconds}s / ${metricsInfo.freshness_limit_seconds}s TTL)`
                  : ""}
                {metricsInfo.failure_count > 0 ? ` • failures=${metricsInfo.failure_count}` : ""}
              </span>
            ) : null}
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
            {monitoringServices.map((svc) => (
              <div
                key={svc.name}
                className="bg-white border border-slate-200 rounded-card p-4 shadow-sm flex flex-col justify-between gap-2"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-xs text-vk-charcoal">{svc.name}</span>
                  <StatusPill status={svc.status} />
                </div>
                <div className="text-[11px] font-mono text-vk-charcoalMuted">
                  {svc.reason || "Verified"}
                </div>
              </div>
            ))}
          </div>
          <p className="text-xs text-vk-charcoalMuted">
            Note: Under Alternative B isolation, FastAPI does not join{" "}
            <code className="font-mono">monitoring_net</code> or{" "}
            <code className="font-mono">grafana_net</code>; internal monitoring targets show{" "}
            <code className="font-mono">unknown</code> from FastAPI and are inspected inside Grafana
            via <span className="font-semibold">Open Grafana</span>.
          </p>
        </section>
      ) : null}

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
          <div className="text-xs text-vk-charcoalMuted font-semibold uppercase">
            Active Refresh Sessions
          </div>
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

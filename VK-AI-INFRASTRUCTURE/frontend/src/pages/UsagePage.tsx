import React, { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { AlertTriangle, BarChart3, Clock, Cpu, RefreshCw, ShieldCheck } from "lucide-react";
import { getUserUsage } from "../lib/quotasApi";
import type { ScopeQuotaStatus, UserUsageSummary } from "../types/api";

function formatNumber(n: number): string {
  return n.toLocaleString();
}

function formatIsoTime(ts: string): string {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return ts;
  return d.toLocaleString();
}

interface QuotaMeterCardProps {
  label: string;
  limit: number;
  used: number;
  remaining: number;
  degraded: boolean;
  resetAt: string;
  unit: string;
}

const QuotaMeterCard: React.FC<QuotaMeterCardProps> = ({
  label,
  limit,
  used,
  remaining,
  degraded,
  resetAt,
  unit,
}) => {
  const pct = !degraded && limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0;

  return (
    <div className="bg-white border border-slate-200 rounded-card p-5 shadow-sm space-y-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-semibold uppercase tracking-wide text-vk-charcoalMuted">
          {label}
        </span>
        <span className="text-xs font-mono text-vk-charcoalMuted">
          Limit: {formatNumber(limit)} {unit}
        </span>
      </div>

      {degraded ? (
        <div className="rounded-xl bg-amber-50 border border-amber-200 px-3 py-2.5 text-xs text-amber-900">
          <div className="font-semibold">Live counter unavailable</div>
          <div className="mt-0.5 text-amber-800">
            Quota backend is degraded; live remaining headroom cannot be confirmed.
          </div>
        </div>
      ) : (
        <>
          <div className="flex items-baseline justify-between gap-2">
            <div className="text-2xl font-bold text-vk-charcoal">
              {formatNumber(used)} <span className="text-xs font-normal text-vk-charcoalMuted">used</span>
            </div>
            <div className="text-xs font-semibold text-vk-charcoal">
              {formatNumber(remaining)} remaining
            </div>
          </div>
          <div className="w-full h-2 rounded-full bg-vk-subtleGrey overflow-hidden">
            <div
              className="h-full bg-vk-yellow transition-all"
              style={{ width: `${pct}%` }}
            />
          </div>
        </>
      )}

      <div className="flex items-center gap-1.5 text-[11px] text-vk-charcoalMuted">
        <Clock className="w-3.5 h-3.5 shrink-0" />
        <span>Resets: {formatIsoTime(resetAt)}</span>
      </div>
    </div>
  );
};

export const UsagePage: React.FC = () => {
  const [usage, setUsage] = useState<UserUsageSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadUsage = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await getUserUsage();
      setUsage(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load quota and usage details.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadUsage();
  }, [loadUsage]);

  const scope: ScopeQuotaStatus | null = usage?.user_scope ?? null;
  const degraded = usage?.quota_engine_status !== "active";

  return (
    <div className="space-y-6">
      <section className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="space-y-1">
          <div className="inline-flex items-center gap-2 text-xs font-semibold text-vk-charcoal">
            <BarChart3 className="w-4 h-4" />
            <span>Personal AI Quota &amp; Consumption</span>
          </div>
          <h1 className="text-2xl font-bold text-vk-charcoal">Quota &amp; Usage</h1>
          <p className="text-sm text-vk-charcoalMuted">
            Shared budget enforced atomically across AI Playground sessions and your personal Tier 2 API keys.
          </p>
        </div>

        <button
          type="button"
          onClick={() => void loadUsage()}
          disabled={loading}
          className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover disabled:opacity-60 text-vk-charcoal text-sm font-bold shadow-sm transition shrink-0"
        >
          <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
          <span>Refresh</span>
        </button>
      </section>

      {error && (
        <div className="rounded-card bg-red-50 border border-red-200 p-4 text-sm text-red-800">
          {error}
        </div>
      )}

      {loading && !usage ? (
        <div className="rounded-card bg-white border border-slate-200 p-6 text-sm text-vk-charcoalMuted">
          Loading quota status and usage history...
        </div>
      ) : usage && scope ? (
        <>
          {degraded ? (
            <div className="rounded-card bg-amber-50 border border-amber-300 p-4 flex items-start gap-3 text-sm text-amber-950">
              <AlertTriangle className="w-5 h-5 text-amber-700 shrink-0 mt-0.5" />
              <div>
                <div className="font-bold">Quota Engine Degraded / Unavailable</div>
                <p className="text-xs text-amber-900 mt-0.5">
                  Redis quota counters are currently unreachable. Configured limits and durable PostgreSQL totals remain visible below, while live remaining counters are withheld until connectivity recovers.
                </p>
              </div>
            </div>
          ) : (
            <div className="rounded-card bg-white border border-slate-200 px-4 py-3 flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="inline-flex items-center gap-2 font-semibold text-emerald-800">
                <ShieldCheck className="w-4 h-4 text-emerald-700" />
                <span>Quota Engine Active</span>
              </div>
              <div className="text-vk-charcoalMuted flex flex-wrap gap-3">
                <span>
                  Policy source: <span className="font-mono text-vk-charcoal">{scope.policy_source}</span>
                </span>
                <span>
                  Max output per request:{" "}
                  <span className="font-mono font-semibold text-vk-charcoal">
                    {formatNumber(scope.max_output_tokens)} tokens
                  </span>
                </span>
              </div>
            </div>
          )}

          {/* Live Window & Budget Meters */}
          <section className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <QuotaMeterCard
              label="Requests Per Minute (RPM)"
              limit={scope.rpm_limit}
              used={scope.rpm_used}
              remaining={scope.rpm_remaining}
              degraded={degraded}
              resetAt={scope.rpm_reset_at}
              unit="req/min"
            />
            <QuotaMeterCard
              label="Tokens Per Minute (TPM)"
              limit={scope.tpm_limit}
              used={scope.tpm_used}
              remaining={scope.tpm_remaining}
              degraded={degraded}
              resetAt={scope.tpm_reset_at}
              unit="tok/min"
            />
            <QuotaMeterCard
              label={`Daily Token Budget (${usage.quota_day})`}
              limit={scope.daily_token_limit}
              used={scope.daily_tokens_used}
              remaining={scope.daily_tokens_remaining}
              degraded={degraded}
              resetAt={scope.daily_reset_at}
              unit="tokens"
            />
            <QuotaMeterCard
              label={`Monthly Token Budget (${usage.quota_month})`}
              limit={scope.monthly_token_limit}
              used={scope.monthly_tokens_used}
              remaining={scope.monthly_tokens_remaining}
              degraded={degraded}
              resetAt={scope.monthly_reset_at}
              unit="tokens"
            />
          </section>

          {/* Durable PostgreSQL Ledger Summary */}
          <section className="bg-white border border-slate-200 rounded-card p-6 shadow-sm space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Cpu className="w-4 h-4 text-vk-charcoal" />
                <h2 className="text-base font-bold text-vk-charcoal">
                  Recorded Usage Ledger (PostgreSQL)
                </h2>
              </div>
              <Link
                to="/keys"
                className="text-xs font-bold text-vk-charcoal hover:underline"
              >
                Inspect per-key usage in API Keys &rarr;
              </Link>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-sm">
              <div className="rounded-xl bg-vk-canvas border border-slate-200 p-4 space-y-2">
                <div className="text-xs font-semibold uppercase tracking-wide text-vk-charcoalMuted">
                  Today ({usage.quota_day} UTC)
                </div>
                <div className="text-xl font-bold text-vk-charcoal">
                  {formatNumber(usage.today_total_tokens)} tokens
                </div>
                <div className="text-xs text-vk-charcoalMuted space-y-0.5">
                  <div>Completed/settled requests: {formatNumber(usage.today_requests)}</div>
                  <div>
                    Input: {formatNumber(usage.today_input_tokens)} &bull; Output:{" "}
                    {formatNumber(usage.today_output_tokens)} &bull; Reasoning (non-additive):{" "}
                    {formatNumber(usage.today_reasoning_tokens)}
                  </div>
                </div>
              </div>

              <div className="rounded-xl bg-vk-canvas border border-slate-200 p-4 space-y-2">
                <div className="text-xs font-semibold uppercase tracking-wide text-vk-charcoalMuted">
                  Month-to-Date ({usage.quota_month} UTC)
                </div>
                <div className="text-xl font-bold text-vk-charcoal">
                  {formatNumber(usage.month_total_tokens)} tokens
                </div>
                <div className="text-xs text-vk-charcoalMuted space-y-0.5">
                  <div>Total settled requests: {formatNumber(usage.month_requests)}</div>
                  <div>
                    Input: {formatNumber(usage.month_input_tokens)} &bull; Output:{" "}
                    {formatNumber(usage.month_output_tokens)} &bull; Reasoning (non-additive):{" "}
                    {formatNumber(usage.month_reasoning_tokens)}
                  </div>
                </div>
              </div>
            </div>
          </section>
        </>
      ) : null}
    </div>
  );
};

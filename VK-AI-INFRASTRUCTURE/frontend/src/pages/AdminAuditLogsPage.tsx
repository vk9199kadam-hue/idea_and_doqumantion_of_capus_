import React, { useCallback, useEffect, useState } from "react";
import { ScrollText } from "lucide-react";
import { apiFetch } from "../lib/apiClient";
import type { AuditLogsPage } from "../types/api";

export const AdminAuditLogsPage: React.FC = () => {
  const [data, setData] = useState<AuditLogsPage | null>(null);
  const [outcome, setOutcome] = useState("");
  const [eventType, setEventType] = useState("");
  const [page, setPage] = useState(1);
  const [error, setError] = useState<string | null>(null);

  const loadLogs = useCallback(async () => {
    setError(null);
    const params = new URLSearchParams({ page: String(page), page_size: "20" });
    if (outcome) params.set("outcome", outcome);
    if (eventType.trim()) params.set("event_type", eventType.trim());
    try {
      const res = await apiFetch<AuditLogsPage>(`/api/v1/admin/audit-logs?${params.toString()}`);
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load audit logs.");
    }
  }, [page, outcome, eventType]);

  useEffect(() => {
    void loadLogs();
  }, [loadLogs]);

  return (
    <div className="space-y-6">
      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex items-center gap-3">
        <ScrollText className="w-6 h-6 text-vk-charcoal" />
        <div>
          <h1 className="text-xl font-bold text-vk-charcoal">Append-Only Security Audit Logs</h1>
          <p className="text-sm text-vk-charcoalMuted">
            Sanitized PostgreSQL audit events for logins, refreshes, RBAC blocks, and admin changes.
          </p>
        </div>
      </div>

      {error && (
        <div role="alert" className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800">
          {error}
        </div>
      )}

      <div className="bg-white border border-slate-200 rounded-card p-4 flex flex-col sm:flex-row gap-3">
        <input
          type="text"
          placeholder="Filter by event_type (e.g. login_success)..."
          value={eventType}
          onChange={(e) => {
            setPage(1);
            setEventType(e.target.value);
          }}
          className="flex-1 px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm"
        />
        <select
          aria-label="Filter outcome"
          value={outcome}
          onChange={(e) => {
            setPage(1);
            setOutcome(e.target.value);
          }}
          className="px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm"
        >
          <option value="">All Outcomes</option>
          <option value="success">Success</option>
          <option value="failure">Failure</option>
          <option value="blocked">Blocked</option>
        </select>
      </div>

      <div className="bg-white border border-slate-200 rounded-card overflow-hidden shadow-sm">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-vk-subtleGrey uppercase text-vk-charcoalMuted border-b border-slate-200">
              <tr>
                <th className="px-4 py-3">Timestamp</th>
                <th className="px-4 py-3">Event</th>
                <th className="px-4 py-3">Outcome</th>
                <th className="px-4 py-3">IP Address</th>
                <th className="px-4 py-3">Sanitized Details</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {data?.items.map((item) => (
                <tr key={item.id}>
                  <td className="px-4 py-2.5 font-mono whitespace-nowrap">
                    {new Date(item.created_at).toLocaleString()}
                  </td>
                  <td className="px-4 py-2.5 font-mono font-semibold">{item.event_type}</td>
                  <td className="px-4 py-2.5">
                    <span
                      className={`px-2 py-0.5 rounded-full font-semibold ${
                        item.outcome === "success"
                          ? "bg-emerald-100 text-emerald-800"
                          : item.outcome === "blocked"
                          ? "bg-vk-yellowSoft text-vk-charcoal"
                          : "bg-red-100 text-red-800"
                      }`}
                    >
                      {item.outcome}
                    </span>
                  </td>
                  <td className="px-4 py-2.5 font-mono">{item.ip_address || "-"}</td>
                  <td className="px-4 py-2.5 font-mono text-vk-charcoalMuted max-w-md truncate">
                    {JSON.stringify(item.details_json)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};

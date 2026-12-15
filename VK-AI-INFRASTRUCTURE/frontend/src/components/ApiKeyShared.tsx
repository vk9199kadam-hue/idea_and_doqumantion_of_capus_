import React, { useState } from "react";
import {
  AlertTriangle,
  Check,
  Copy,
  KeyRound,
  ShieldAlert,
  X,
} from "lucide-react";
import { ApiClientError } from "../lib/apiClient";
import type { AdminApiKeyItem, ApiKeyTier, UserApiKeyItem } from "../types/api";

export function formatApiKeyError(err: unknown, fallback: string): string {
  if (err instanceof ApiClientError) {
    if (err.status === 401) {
      return "Your session has expired or is invalid. Please sign in again.";
    }
    if (err.status === 403) {
      return err.message || "You do not have permission to perform this API key action.";
    }
    if (err.status === 404) {
      return "The requested API key was not found or is no longer accessible.";
    }
    if (err.status === 409) {
      return err.message || "This API key action conflicts with its current state or active limit.";
    }
    if (err.status === 429) {
      return err.message || "Too many requests. Please wait before trying again.";
    }
    if (err.status >= 500) {
      return "The API key service encountered a temporary error. Please try again shortly.";
    }
    return err.message || fallback;
  }
  return err instanceof Error ? err.message : fallback;
}

export function formatTimestamp(ts: string | null): string {
  if (!ts) return "—";
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? ts : d.toLocaleString();
}

export const ApiKeyTierBadge: React.FC<{ tier: ApiKeyTier }> = ({ tier }) =>
  tier === "tier1" ? (
    <span className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-900 border border-amber-300">
      Tier 1 · Service
    </span>
  ) : (
    <span className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold bg-vk-subtleGrey text-vk-charcoal border border-slate-300">
      Tier 2 · Personal
    </span>
  );

export const ApiKeyStatusBadge: React.FC<{ effectiveStatus: string }> = ({
  effectiveStatus,
}) => {
  const normalized = effectiveStatus.toLowerCase();
  const styles: Record<string, string> = {
    active: "bg-emerald-50 text-emerald-800 border-emerald-200",
    revoked: "bg-red-50 text-red-800 border-red-200",
    expired: "bg-amber-50 text-amber-800 border-amber-200",
    rotated: "bg-slate-100 text-slate-700 border-slate-300",
  };
  return (
    <span
      className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold border capitalize ${
        styles[normalized] || "bg-slate-100 text-slate-700 border-slate-200"
      }`}
    >
      {normalized}
    </span>
  );
};

interface OneTimeSecretModalProps {
  secretKey: string;
  keyName: string;
  keyPrefix: string;
  tier: ApiKeyTier;
  onClose: () => void;
}

export const OneTimeSecretModal: React.FC<OneTimeSecretModalProps> = ({
  secretKey,
  keyName,
  keyPrefix,
  tier,
  onClose,
}) => {
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);

  const handleCopy = async () => {
    setCopyError(null);
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(secretKey);
        setCopied(true);
      } else {
        setCopyError("Clipboard API is unavailable in this browser. Copy the key manually above.");
      }
    } catch {
      setCopyError("Unable to copy automatically. Select and copy the key manually.");
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="one-time-key-title"
    >
      <div className="bg-white border border-vk-creamBorder rounded-card max-w-xl w-full p-6 shadow-xl space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="w-10 h-10 rounded-xl bg-vk-yellow flex items-center justify-center shrink-0">
              <KeyRound className="w-5 h-5 text-vk-charcoal" />
            </div>
            <div>
              <h2 id="one-time-key-title" className="text-lg font-bold text-vk-charcoal">
                Save Your New API Key Now
              </h2>
              <p className="text-xs text-vk-charcoalMuted">
                {keyName} ({keyPrefix})
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Close secret dialog"
            onClick={onClose}
            className="p-1.5 rounded-lg hover:bg-vk-subtleGrey text-vk-charcoalMuted"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="rounded-xl bg-vk-cream border border-vk-creamBorder p-3.5 flex items-start gap-2.5 text-xs text-vk-charcoal">
          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5 text-amber-700" />
          <div className="space-y-1">
            <p className="font-bold">
              This raw API key is displayed only once and cannot be retrieved again.
            </p>
            {tier === "tier1" ? (
              <p className="text-vk-charcoalMuted">
                Tier 1 service keys are exclusively for trusted server-side applications. Never embed
                this secret in browser bundles, client apps, or Git repositories.
              </p>
            ) : (
              <p className="text-vk-charcoalMuted">
                Send this key only via the <code className="font-mono">X-API-Key</code> header to the
                VK Campus AI gateway. Never commit it or store it in browser storage.
              </p>
            )}
          </div>
        </div>

        <div className="space-y-2">
          <label
            htmlFor="revealed-api-key-value"
            className="block text-xs font-semibold uppercase tracking-wide text-vk-charcoalMuted"
          >
            One-Time Raw API Key
          </label>
          <div className="flex flex-col sm:flex-row gap-2">
            <input
              id="revealed-api-key-value"
              name="revealed_api_key"
              type="text"
              readOnly
              value={secretKey}
              onFocus={(e) => e.target.select()}
              className="flex-1 px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-300 font-mono text-xs text-vk-charcoal select-all"
            />
            <button
              type="button"
              onClick={handleCopy}
              className="inline-flex items-center justify-center gap-1.5 px-4 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal font-bold text-sm transition shrink-0"
            >
              {copied ? <Check className="w-4 h-4" /> : <Copy className="w-4 h-4" />}
              <span>{copied ? "Copied" : "Copy Key"}</span>
            </button>
          </div>
          {copyError && (
            <p role="alert" className="text-xs text-red-700">
              {copyError}
            </p>
          )}
        </div>

        <div className="flex justify-end pt-2">
          <button
            type="button"
            onClick={onClose}
            className="px-5 py-2.5 rounded-xl bg-vk-charcoal text-white text-sm font-bold hover:bg-slate-800 transition"
          >
            I Have Saved This Key
          </button>
        </div>
      </div>
    </div>
  );
};

interface RevokeConfirmModalProps {
  keyName: string;
  keyPrefix: string;
  submitting: boolean;
  onCancel: () => void;
  onConfirm: (reason: string) => void;
}

export const RevokeConfirmModal: React.FC<RevokeConfirmModalProps> = ({
  keyName,
  keyPrefix,
  submitting,
  onCancel,
  onConfirm,
}) => {
  const [reason, setReason] = useState("");

  return (
    <div
      className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="revoke-key-title"
    >
      <div className="bg-white border border-slate-200 rounded-card max-w-md w-full p-6 shadow-xl space-y-4">
        <div className="flex items-start gap-3">
          <div className="w-10 h-10 rounded-xl bg-red-50 border border-red-200 flex items-center justify-center shrink-0">
            <ShieldAlert className="w-5 h-5 text-red-700" />
          </div>
          <div>
            <h2 id="revoke-key-title" className="text-lg font-bold text-vk-charcoal">
              Revoke API Key?
            </h2>
            <p className="text-sm text-vk-charcoalMuted mt-0.5">
              Immediately block <span className="font-semibold text-vk-charcoal">{keyName}</span> (
              <code className="font-mono text-xs">{keyPrefix}</code>). This cannot be undone, and any
              client using this key will immediately receive HTTP 401.
            </p>
          </div>
        </div>

        <div>
          <label
            htmlFor="revoke-reason-input"
            className="block text-xs font-semibold text-vk-charcoalMuted mb-1"
          >
            Revocation Reason (optional)
          </label>
          <input
            id="revoke-reason-input"
            name="revocation_reason"
            type="text"
            maxLength={120}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="e.g. rotated workstation or service retired"
            className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm text-vk-charcoal focus:outline-none focus:ring-2 focus:ring-vk-yellow"
          />
        </div>

        <div className="flex justify-end gap-2 pt-2">
          <button
            type="button"
            disabled={submitting}
            onClick={onCancel}
            className="px-4 py-2 rounded-xl bg-vk-subtleGrey hover:bg-slate-200 text-vk-charcoal text-sm font-semibold transition"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={submitting}
            onClick={() => onConfirm(reason)}
            className="px-4 py-2 rounded-xl bg-red-600 hover:bg-red-700 disabled:opacity-60 text-white text-sm font-bold transition"
          >
            {submitting ? "Revoking..." : "Confirm Revoke"}
          </button>
        </div>
      </div>
    </div>
  );
};

interface ApiKeyDetailModalProps {
  loading: boolean;
  error: string | null;
  item: UserApiKeyItem | AdminApiKeyItem | null;
  onClose: () => void;
}

export const ApiKeyDetailModal: React.FC<ApiKeyDetailModalProps> = ({
  loading,
  error,
  item,
  onClose,
}) => {
  const adminItem = item && "service_name" in item ? item : null;

  return (
    <div
      className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="detail-key-title"
    >
      <div className="bg-white border border-slate-200 rounded-card max-w-lg w-full p-6 shadow-xl space-y-4">
        <div className="flex items-center justify-between">
          <h2 id="detail-key-title" className="text-lg font-bold text-vk-charcoal">
            API Key Metadata
          </h2>
          <button
            type="button"
            aria-label="Close key details"
            onClick={onClose}
            className="p-1.5 rounded-lg hover:bg-vk-subtleGrey text-vk-charcoalMuted"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {loading && (
          <div className="rounded-xl bg-vk-cream border border-vk-creamBorder p-4 text-sm text-vk-charcoalMuted">
            Loading key metadata...
          </div>
        )}

        {error && (
          <div role="alert" className="rounded-xl bg-red-50 border border-red-200 p-4 text-sm text-red-800">
            {error}
          </div>
        )}

        {!loading && !error && item && (
          <div className="space-y-3 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <ApiKeyTierBadge tier={item.tier} />
              <ApiKeyStatusBadge effectiveStatus={item.effective_status} />
            </div>

            <dl className="grid grid-cols-1 sm:grid-cols-2 gap-3 bg-vk-canvas border border-slate-200 rounded-xl p-4 text-xs">
              <div>
                <dt className="font-semibold text-vk-charcoalMuted">Name</dt>
                <dd className="text-vk-charcoal font-medium mt-0.5">{item.name}</dd>
              </div>
              <div>
                <dt className="font-semibold text-vk-charcoalMuted">Key Prefix</dt>
                <dd className="font-mono text-vk-charcoal mt-0.5">{item.key_prefix}</dd>
              </div>
              {adminItem?.service_name && (
                <div>
                  <dt className="font-semibold text-vk-charcoalMuted">Service</dt>
                  <dd className="font-mono text-vk-charcoal mt-0.5">{adminItem.service_name}</dd>
                </div>
              )}
              <div>
                <dt className="font-semibold text-vk-charcoalMuted">Key ID</dt>
                <dd className="font-mono text-vk-charcoal break-all mt-0.5">{item.id}</dd>
              </div>
              <div>
                <dt className="font-semibold text-vk-charcoalMuted">HMAC Version</dt>
                <dd className="text-vk-charcoal mt-0.5">v{item.hmac_key_version}</dd>
              </div>
              <div>
                <dt className="font-semibold text-vk-charcoalMuted">Created</dt>
                <dd className="text-vk-charcoal mt-0.5">{formatTimestamp(item.created_at)}</dd>
              </div>
              <div>
                <dt className="font-semibold text-vk-charcoalMuted">Expires</dt>
                <dd className="text-vk-charcoal mt-0.5">
                  {item.expires_at ? formatTimestamp(item.expires_at) : "No expiry"}
                </dd>
              </div>
              <div>
                <dt className="font-semibold text-vk-charcoalMuted">Last Used</dt>
                <dd className="text-vk-charcoal mt-0.5">{formatTimestamp(item.last_used_at)}</dd>
              </div>
              {item.revoked_at && (
                <div>
                  <dt className="font-semibold text-vk-charcoalMuted">Revoked At</dt>
                  <dd className="text-vk-charcoal mt-0.5">{formatTimestamp(item.revoked_at)}</dd>
                </div>
              )}
              {item.revocation_reason && (
                <div className="sm:col-span-2">
                  <dt className="font-semibold text-vk-charcoalMuted">Revocation Reason</dt>
                  <dd className="text-vk-charcoal mt-0.5">{item.revocation_reason}</dd>
                </div>
              )}
              {item.description && (
                <div className="sm:col-span-2">
                  <dt className="font-semibold text-vk-charcoalMuted">Description</dt>
                  <dd className="text-vk-charcoal mt-0.5">{item.description}</dd>
                </div>
              )}
              <div className="sm:col-span-2">
                <dt className="font-semibold text-vk-charcoalMuted">Effective Permitted Models</dt>
                <dd className="flex flex-wrap gap-1.5 mt-1">
                  {item.effective_allowed_models.map((m) => (
                    <span
                      key={m}
                      className="px-2 py-0.5 rounded-md bg-white border border-slate-200 font-mono text-[11px] text-vk-charcoal"
                    >
                      {m}
                    </span>
                  ))}
                </dd>
              </div>
            </dl>
          </div>
        )}

        <div className="flex justify-end">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 rounded-xl bg-vk-subtleGrey hover:bg-slate-200 text-vk-charcoal text-sm font-semibold transition"
          >
            Close
          </button>
        </div>
      </div>
    </div>
  );
};

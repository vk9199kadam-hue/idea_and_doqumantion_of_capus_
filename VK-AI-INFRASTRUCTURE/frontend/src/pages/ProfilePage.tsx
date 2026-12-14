import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { KeyRound, LogOut, ShieldAlert } from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { ApiClientError, apiFetch } from "../lib/apiClient";

export const ProfilePage: React.FC = () => {
  const { user, logout, logoutAll } = useAuth();
  const navigate = useNavigate();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  if (!user) return null;

  const handlePasswordChange = async (e: React.FormEvent) => {
    e.preventDefault();
    setStatusMsg(null);
    setErrorMsg(null);
    setSaving(true);
    try {
      await apiFetch("/api/v1/auth/change-password", {
        method: "POST",
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
        }),
      });
      setStatusMsg("Password updated and active sessions revoked. Redirecting to sign in...");
      setTimeout(async () => {
        await logout();
        navigate("/login", { replace: true });
      }, 900);
    } catch (err) {
      if (err instanceof ApiClientError) {
        setErrorMsg(err.message);
      } else {
        setErrorMsg("Unable to update password.");
      }
    } finally {
      setSaving(false);
    }
  };

  const handleLogoutAll = async () => {
    await logoutAll();
    navigate("/login", { replace: true });
  };

  return (
    <div className="space-y-6">
      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm">
        <h1 className="text-xl font-bold text-vk-charcoal mb-4">Account Profile</h1>
        <dl className="grid grid-cols-1 sm:grid-cols-2 gap-4 text-sm">
          <div>
            <dt className="text-vk-charcoalMuted text-xs font-semibold uppercase">Full Name</dt>
            <dd className="font-semibold mt-0.5">{user.full_name}</dd>
          </div>
          <div>
            <dt className="text-vk-charcoalMuted text-xs font-semibold uppercase">Email</dt>
            <dd className="font-mono mt-0.5">{user.email}</dd>
          </div>
          <div>
            <dt className="text-vk-charcoalMuted text-xs font-semibold uppercase">Role</dt>
            <dd className="capitalize font-semibold mt-0.5">{user.role}</dd>
          </div>
          <div>
            <dt className="text-vk-charcoalMuted text-xs font-semibold uppercase">Department</dt>
            <dd className="mt-0.5">{user.department || "Unassigned"}</dd>
          </div>
        </dl>
      </div>

      <div className="bg-white border border-slate-200 rounded-card p-6 shadow-sm">
        <div className="flex items-center gap-2 mb-3">
          <KeyRound className="w-5 h-5 text-vk-charcoal" />
          <h2 className="text-lg font-bold text-vk-charcoal">Rotate Password</h2>
        </div>
        <p className="text-xs text-vk-charcoalMuted mb-4">
          Minimum 10 characters with uppercase, lowercase, and at least one digit. Updating your password revokes active sessions.
        </p>

        {statusMsg && (
          <div className="mb-4 rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-3 text-sm text-emerald-800">
            {statusMsg}
          </div>
        )}
        {errorMsg && (
          <div
            role="alert"
            className="mb-4 rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800"
          >
            {errorMsg}
          </div>
        )}

        <form onSubmit={handlePasswordChange} className="space-y-4 max-w-md">
          <div>
            <label htmlFor="current-pw" className="block text-sm font-semibold mb-1.5">
              Current Password
            </label>
            <input
              id="current-pw"
              type="password"
              required
              value={currentPassword}
              onChange={(e) => setCurrentPassword(e.target.value)}
              className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 focus:bg-white focus:outline-none focus:ring-2 focus:ring-vk-yellow"
            />
          </div>
          <div>
            <label htmlFor="new-pw" className="block text-sm font-semibold mb-1.5">
              New Password
            </label>
            <input
              id="new-pw"
              type="password"
              required
              minLength={10}
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
              className="w-full px-3.5 py-2.5 rounded-xl bg-vk-subtleGrey border border-slate-200 focus:bg-white focus:outline-none focus:ring-2 focus:ring-vk-yellow"
            />
          </div>
          <button
            type="submit"
            disabled={saving}
            className="px-5 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover disabled:opacity-60 text-vk-charcoal font-bold text-sm shadow-sm transition"
          >
            {saving ? "Updating..." : "Change Password"}
          </button>
        </form>
      </div>

      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="flex items-start gap-3">
          <ShieldAlert className="w-5 h-5 text-vk-charcoal shrink-0 mt-0.5" />
          <div>
            <h3 className="font-bold text-vk-charcoal">Session Termination Controls</h3>
            <p className="text-sm text-vk-charcoalMuted">
              Revoke all refresh sessions across every browser or device for your account.
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={handleLogoutAll}
          className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-vk-charcoal hover:bg-slate-800 text-white text-sm font-semibold transition shrink-0"
        >
          <LogOut className="w-4 h-4" />
          <span>Logout All Sessions</span>
        </button>
      </div>
    </div>
  );
};

import React, { useCallback, useEffect, useState } from "react";
import { KeyRound, Plus, Search, ShieldOff, UserCog, X } from "lucide-react";
import { ApiClientError, apiFetch } from "../lib/apiClient";
import type { AdminUserItem, AdminUsersPage as AdminUsersPageData, UserRole } from "../types/api";

export const AdminUsersPage: React.FC = () => {
  const [data, setData] = useState<AdminUsersPageData | null>(null);
  const [search, setSearch] = useState("");
  const [roleFilter, setRoleFilter] = useState<string>("");
  const [page, setPage] = useState(1);
  const [error, setError] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [newEmail, setNewEmail] = useState("");
  const [newName, setNewName] = useState("");
  const [newRole, setNewRole] = useState<UserRole>("student");
  const [newCampusId, setNewCampusId] = useState("");
  const [newDept, setNewDept] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [newMustChange, setNewMustChange] = useState(true);

  const [selectedUser, setSelectedUser] = useState<AdminUserItem | null>(null);
  const [tempPassword, setTempPassword] = useState("");

  const loadUsers = useCallback(async () => {
    setError(null);
    const params = new URLSearchParams({ page: String(page), page_size: "12" });
    if (search.trim()) params.set("search", search.trim());
    if (roleFilter) params.set("role", roleFilter);
    try {
      const res = await apiFetch<AdminUsersPageData>(`/api/v1/admin/users?${params.toString()}`);
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load user directory.");
    }
  }, [page, search, roleFilter]);

  useEffect(() => {
    void loadUsers();
  }, [loadUsers]);

  const handleCreateUser = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setActionMsg(null);
    try {
      await apiFetch<AdminUserItem>("/api/v1/admin/users", {
        method: "POST",
        body: JSON.stringify({
          email: newEmail,
          full_name: newName,
          role: newRole,
          campus_id: newCampusId.trim() || null,
          department: newDept.trim() || null,
          password: newPassword,
          must_change_password: newMustChange,
        }),
      });
      setCreateOpen(false);
      setNewEmail("");
      setNewName("");
      setNewCampusId("");
      setNewDept("");
      setNewPassword("");
      setActionMsg("User account provisioned successfully.");
      await loadUsers();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to create user.");
    }
  };

  const handleUpdateUser = async (
    target: AdminUserItem,
    patch: Partial<{ role: UserRole; is_active: boolean; is_locked: boolean }>
  ) => {
    setError(null);
    setActionMsg(null);
    try {
      const updated = await apiFetch<AdminUserItem>(`/api/v1/admin/users/${target.id}`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      });
      setSelectedUser(updated);
      setActionMsg(`Updated account settings for ${updated.email}.`);
      await loadUsers();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to update user.");
    }
  };

  const handleResetPassword = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedUser) return;
    setError(null);
    setActionMsg(null);
    try {
      await apiFetch(`/api/v1/admin/users/${selectedUser.id}/reset-password`, {
        method: "POST",
        body: JSON.stringify({ temporary_password: tempPassword, must_change_password: true }),
      });
      setTempPassword("");
      setActionMsg(`Temporary password set and sessions revoked for ${selectedUser.email}.`);
      await loadUsers();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to reset password.");
    }
  };

  const handleRevokeSessions = async (target: AdminUserItem) => {
    setError(null);
    setActionMsg(null);
    try {
      await apiFetch(`/api/v1/admin/users/${target.id}/revoke-sessions`, { method: "POST" });
      setActionMsg(`All sessions revoked for ${target.email}.`);
      await loadUsers();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to revoke sessions.");
    }
  };

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <div className="space-y-6">
      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold text-vk-charcoal">Campus User Directory</h1>
          <p className="text-sm text-vk-charcoalMuted">
            Provision accounts, manage roles, lock compromised users, and revoke sessions.
          </p>
        </div>
        <button
          type="button"
          onClick={() => setCreateOpen(true)}
          className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal font-bold text-sm shadow-sm transition shrink-0"
        >
          <Plus className="w-4 h-4" />
          <span>New User</span>
        </button>
      </div>

      {error && (
        <div role="alert" className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800">
          {error}
        </div>
      )}
      {actionMsg && (
        <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-3 text-sm text-emerald-800">
          {actionMsg}
        </div>
      )}

      {/* Search & Filters */}
      <div className="bg-white border border-slate-200 rounded-card p-4 flex flex-col sm:flex-row gap-3">
        <div className="relative flex-1">
          <Search className="w-4 h-4 text-vk-charcoalMuted absolute left-3.5 top-3" />
          <input
            type="text"
            placeholder="Search by email, name, campus ID, or department..."
            value={search}
            onChange={(e) => {
              setPage(1);
              setSearch(e.target.value);
            }}
            className="w-full pl-10 pr-4 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm focus:bg-white focus:outline-none focus:ring-2 focus:ring-vk-yellow"
          />
        </div>
        <select
          aria-label="Filter by role"
          value={roleFilter}
          onChange={(e) => {
            setPage(1);
            setRoleFilter(e.target.value);
          }}
          className="px-3.5 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm focus:bg-white focus:outline-none focus:ring-2 focus:ring-vk-yellow"
        >
          <option value="">All Roles</option>
          <option value="student">Student</option>
          <option value="teacher">Teacher</option>
          <option value="admin">Admin</option>
        </select>
      </div>

      {/* Table */}
      <div className="bg-white border border-slate-200 rounded-card overflow-hidden shadow-sm">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead className="bg-vk-subtleGrey text-xs uppercase text-vk-charcoalMuted border-b border-slate-200">
              <tr>
                <th className="px-4 py-3 font-semibold">User</th>
                <th className="px-4 py-3 font-semibold">Role</th>
                <th className="px-4 py-3 font-semibold">Status</th>
                <th className="px-4 py-3 font-semibold">Sessions</th>
                <th className="px-4 py-3 font-semibold text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {data?.items.map((u) => (
                <tr key={u.id} className="hover:bg-vk-creamAlt/50">
                  <td className="px-4 py-3">
                    <div className="font-semibold text-vk-charcoal">{u.full_name}</div>
                    <div className="font-mono text-xs text-vk-charcoalMuted">{u.email}</div>
                  </td>
                  <td className="px-4 py-3 capitalize font-medium">{u.role}</td>
                  <td className="px-4 py-3">
                    <span
                      className={`inline-flex px-2.5 py-0.5 rounded-full text-xs font-semibold ${
                        !u.is_active || u.is_locked
                          ? "bg-red-100 text-red-800"
                          : "bg-vk-yellowSoft text-vk-charcoal"
                      }`}
                    >
                      {!u.is_active ? "Disabled" : u.is_locked ? "Locked" : "Active"}
                    </span>
                  </td>
                  <td className="px-4 py-3 font-mono text-xs">{u.active_sessions_count}</td>
                  <td className="px-4 py-3 text-right">
                    <button
                      type="button"
                      onClick={() => setSelectedUser(u)}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-vk-subtleGrey hover:bg-vk-yellow text-vk-charcoal text-xs font-semibold transition"
                    >
                      <UserCog className="w-3.5 h-3.5" />
                      <span>Manage</span>
                    </button>
                  </td>
                </tr>
              ))}
              {data && data.items.length === 0 && (
                <tr>
                  <td colSpan={5} className="px-4 py-8 text-center text-vk-charcoalMuted">
                    No matching accounts found.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        <div className="px-4 py-3 border-t border-slate-100 flex items-center justify-between text-xs text-vk-charcoalMuted">
          <span>
            Page {page} of {totalPages} ({data?.total ?? 0} total)
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={page <= 1}
              onClick={() => setPage((p) => p - 1)}
              className="px-3 py-1 rounded-lg bg-vk-subtleGrey disabled:opacity-40 font-semibold text-vk-charcoal"
            >
              Prev
            </button>
            <button
              type="button"
              disabled={page >= totalPages}
              onClick={() => setPage((p) => p + 1)}
              className="px-3 py-1 rounded-lg bg-vk-subtleGrey disabled:opacity-40 font-semibold text-vk-charcoal"
            >
              Next
            </button>
          </div>
        </div>
      </div>

      {/* Create User Modal */}
      {createOpen && (
        <div className="fixed inset-0 z-50 bg-slate-900/40 flex items-center justify-center p-4">
          <div className="bg-vk-cream border border-vk-creamBorder rounded-card max-w-md w-full p-6 shadow-xl">
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-lg font-bold">Provision New User</h2>
              <button type="button" onClick={() => setCreateOpen(false)} aria-label="Close modal">
                <X className="w-5 h-5" />
              </button>
            </div>
            <form onSubmit={handleCreateUser} className="space-y-3">
              <input
                type="text"
                required
                placeholder="Full Name"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                className="w-full px-3.5 py-2 rounded-xl bg-white border border-slate-200 text-sm"
              />
              <input
                type="email"
                required
                placeholder="Email (name@vk.edu)"
                value={newEmail}
                onChange={(e) => setNewEmail(e.target.value)}
                className="w-full px-3.5 py-2 rounded-xl bg-white border border-slate-200 text-sm"
              />
              <div className="grid grid-cols-2 gap-3">
                <select
                  value={newRole}
                  onChange={(e) => setNewRole(e.target.value as UserRole)}
                  className="px-3 py-2 rounded-xl bg-white border border-slate-200 text-sm"
                >
                  <option value="student">Student</option>
                  <option value="teacher">Teacher</option>
                  <option value="admin">Admin</option>
                </select>
                <input
                  type="text"
                  placeholder="Campus ID (optional)"
                  value={newCampusId}
                  onChange={(e) => setNewCampusId(e.target.value)}
                  className="px-3 py-2 rounded-xl bg-white border border-slate-200 text-sm"
                />
              </div>
              <input
                type="text"
                placeholder="Department (optional)"
                value={newDept}
                onChange={(e) => setNewDept(e.target.value)}
                className="w-full px-3.5 py-2 rounded-xl bg-white border border-slate-200 text-sm"
              />
              <input
                type="password"
                required
                minLength={10}
                placeholder="Temporary password (min 10 chars)"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                className="w-full px-3.5 py-2 rounded-xl bg-white border border-slate-200 text-sm"
              />
              <label className="flex items-center gap-2 text-xs text-vk-charcoal">
                <input
                  type="checkbox"
                  checked={newMustChange}
                  onChange={(e) => setNewMustChange(e.target.checked)}
                />
                <span>Require password change on first login</span>
              </label>
              <button
                type="submit"
                className="w-full py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal font-bold text-sm transition"
              >
                Create Account
              </button>
            </form>
          </div>
        </div>
      )}

      {/* User Manage Modal */}
      {selectedUser && (
        <div className="fixed inset-0 z-50 bg-slate-900/40 flex items-center justify-center p-4">
          <div className="bg-white border border-slate-200 rounded-card max-w-lg w-full p-6 shadow-xl space-y-5">
            <div className="flex items-start justify-between">
              <div>
                <h2 className="text-lg font-bold">{selectedUser.full_name}</h2>
                <div className="font-mono text-xs text-vk-charcoalMuted">{selectedUser.email}</div>
              </div>
              <button type="button" onClick={() => setSelectedUser(null)} aria-label="Close detail">
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <select
                aria-label="Change user role"
                value={selectedUser.role}
                onChange={(e) =>
                  handleUpdateUser(selectedUser, { role: e.target.value as UserRole })
                }
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm font-semibold"
              >
                <option value="student">Student</option>
                <option value="teacher">Teacher</option>
                <option value="admin">Admin</option>
              </select>

              <button
                type="button"
                onClick={() =>
                  handleUpdateUser(selectedUser, { is_active: !selectedUser.is_active })
                }
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey hover:bg-slate-200 text-xs font-bold"
              >
                {selectedUser.is_active ? "Disable Account" : "Enable Account"}
              </button>

              <button
                type="button"
                onClick={() =>
                  handleUpdateUser(selectedUser, { is_locked: !selectedUser.is_locked })
                }
                className="px-3 py-2 rounded-xl bg-vk-subtleGrey hover:bg-slate-200 text-xs font-bold"
              >
                {selectedUser.is_locked ? "Unlock Account" : "Lock Account"}
              </button>
            </div>

            <form onSubmit={handleResetPassword} className="space-y-2 border-t pt-4">
              <div className="flex items-center gap-1.5 text-sm font-semibold">
                <KeyRound className="w-4 h-4" />
                <span>Reset Temporary Password</span>
              </div>
              <div className="flex gap-2">
                <input
                  type="password"
                  required
                  minLength={10}
                  placeholder="New temporary password..."
                  value={tempPassword}
                  onChange={(e) => setTempPassword(e.target.value)}
                  className="flex-1 px-3 py-2 rounded-xl bg-vk-subtleGrey border border-slate-200 text-sm"
                />
                <button
                  type="submit"
                  className="px-4 py-2 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal font-bold text-xs"
                >
                  Reset
                </button>
              </div>
            </form>

            <div className="border-t pt-4 flex justify-between items-center">
              <span className="text-xs text-vk-charcoalMuted">
                Active sessions: {selectedUser.active_sessions_count}
              </span>
              <button
                type="button"
                onClick={() => handleRevokeSessions(selectedUser)}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-vk-charcoal text-white text-xs font-semibold"
              >
                <ShieldOff className="w-3.5 h-3.5" />
                <span>Revoke Sessions</span>
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

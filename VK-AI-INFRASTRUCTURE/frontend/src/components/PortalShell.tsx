import React, { useState } from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Cpu,
  Gauge,
  KeyRound,
  LayoutDashboard,
  LogOut,
  Menu,
  MessageSquare,
  ScrollText,
  Server,
  ShieldCheck,
  UserCircle,
  Users,
  X,
} from "lucide-react";
import { useAuth } from "../context/AuthContext";

const ROLE_LABELS: Record<string, string> = {
  student: "Student",
  teacher: "Teacher",
  admin: "Administrator",
};

export const PortalShell: React.FC = () => {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const [mobileOpen, setMobileOpen] = useState(false);

  if (!user) return null;

  const navItems = [
    { to: "/", label: "Overview", icon: LayoutDashboard, show: true },
    { to: "/playground", label: "AI Playground", icon: MessageSquare, show: true },
    { to: "/usage", label: "Quota & Usage", icon: BarChart3, show: true },
    { to: "/keys", label: "API Keys", icon: KeyRound, show: true },
    { to: "/profile", label: "Profile & Security", icon: UserCircle, show: true },
    { to: "/admin/users", label: "User Directory", icon: Users, show: user.role === "admin" },
    { to: "/admin/api-keys", label: "Service Keys", icon: Server, show: user.role === "admin" },
    { to: "/admin/quotas", label: "Quota Governance", icon: Gauge, show: user.role === "admin" },
    { to: "/admin/models", label: "Model Registry", icon: Cpu, show: user.role === "admin" },
    { to: "/admin/audit-logs", label: "Audit Logs", icon: ScrollText, show: user.role === "admin" },
    { to: "/admin/system", label: "System Health", icon: Activity, show: user.role === "admin" },
  ].filter((item) => item.show);

  const handleLogout = async () => {
    await logout();
    navigate("/login");
  };

  return (
    <div className="min-h-screen bg-vk-canvas text-vk-charcoal flex flex-col">
      {/* Top Bar */}
      <header className="sticky top-0 z-30 bg-white border-b border-slate-200 px-4 sm:px-6 h-16 flex items-center justify-between">
        <div className="flex items-center gap-3">
          <button
            type="button"
            aria-label="Toggle navigation menu"
            onClick={() => setMobileOpen((prev) => !prev)}
            className="lg:hidden p-2 rounded-xl border border-slate-200 hover:bg-vk-subtleGrey"
          >
            {mobileOpen ? <X className="w-5 h-5" /> : <Menu className="w-5 h-5" />}
          </button>
          <div className="flex items-center gap-2.5">
            <div className="w-9 h-9 rounded-xl bg-vk-yellow flex items-center justify-center shadow-sm">
              <ShieldCheck className="w-5 h-5 text-vk-charcoal" />
            </div>
            <div>
              <div className="font-bold text-base leading-tight text-vk-charcoal">
                VK Campus AI
              </div>
              <div className="text-xs text-vk-charcoalMuted">Centralized Portal</div>
            </div>
          </div>
        </div>

        <div className="flex items-center gap-3">
          <span className="hidden sm:inline-flex items-center px-3 py-1 rounded-full text-xs font-semibold bg-vk-yellowSoft text-vk-charcoal border border-vk-creamBorder">
            {ROLE_LABELS[user.role] ?? user.role}
          </span>
          <div className="text-right hidden md:block">
            <div className="text-sm font-semibold leading-tight">{user.full_name}</div>
            <div className="text-xs text-vk-charcoalMuted">{user.email}</div>
          </div>
          <button
            type="button"
            onClick={handleLogout}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-sm font-semibold bg-vk-subtleGrey hover:bg-slate-200 text-vk-charcoal transition"
          >
            <LogOut className="w-4 h-4" />
            <span className="hidden sm:inline">Logout</span>
          </button>
        </div>
      </header>

      {user.must_change_password && (
        <div className="bg-vk-yellowSoft border-b border-vk-creamBorder px-4 sm:px-6 py-2.5 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-sm font-medium text-vk-charcoal">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>
              Your account uses a temporary password. Rotate it before accessing AI models.
            </span>
          </div>
          <button
            type="button"
            onClick={() => navigate("/profile")}
            className="px-3.5 py-1.5 rounded-lg bg-vk-yellow hover:bg-vk-yellowHover text-vk-charcoal text-xs font-bold transition"
          >
            Update Password Now
          </button>
        </div>
      )}

      <div className="flex-1 flex max-w-7xl w-full mx-auto px-4 sm:px-6 py-6 gap-6">
        {/* Desktop Sidebar */}
        <aside className="hidden lg:block w-60 shrink-0">
          <nav
            aria-label="Sidebar Navigation"
            className="bg-vk-cream border border-vk-creamBorder rounded-card p-3 space-y-1.5 sticky top-24 shadow-sm"
          >
            {navItems.map((item) => {
              const Icon = item.icon;
              return (
                <NavLink
                  key={item.to}
                  to={item.to}
                  end={item.to === "/"}
                  className={({ isActive }) =>
                    `flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium transition ${
                      isActive
                        ? "bg-vk-yellow text-vk-charcoal font-semibold shadow-sm"
                        : "text-vk-charcoalMuted hover:bg-white hover:text-vk-charcoal"
                    }`
                  }
                >
                  <Icon className="w-4 h-4 shrink-0" />
                  <span>{item.label}</span>
                </NavLink>
              );
            })}
          </nav>
        </aside>

        {/* Mobile Drawer */}
        {mobileOpen && (
          <div className="fixed inset-0 z-40 lg:hidden flex">
            <div
              className="fixed inset-0 bg-slate-900/30"
              onClick={() => setMobileOpen(false)}
            />
            <nav className="relative w-64 max-w-full bg-vk-cream border-r border-vk-creamBorder p-4 space-y-1.5 shadow-xl">
              <div className="pb-3 mb-2 border-b border-vk-creamBorder font-bold text-vk-charcoal">
                Navigation
              </div>
              {navItems.map((item) => {
                const Icon = item.icon;
                return (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    end={item.to === "/"}
                    onClick={() => setMobileOpen(false)}
                    className={({ isActive }) =>
                      `flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium transition ${
                        isActive
                          ? "bg-vk-yellow text-vk-charcoal font-semibold"
                          : "text-vk-charcoalMuted hover:bg-white"
                      }`
                    }
                  >
                    <Icon className="w-4 h-4 shrink-0" />
                    <span>{item.label}</span>
                  </NavLink>
                );
              })}
            </nav>
          </div>
        )}

        {/* Main Content */}
        <main className="flex-1 min-w-0">
          <Outlet />
        </main>
      </div>
    </div>
  );
};

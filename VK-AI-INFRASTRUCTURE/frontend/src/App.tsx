import React from "react";
import { Navigate, Route, Routes } from "react-router-dom";
import { PortalShell } from "./components/PortalShell";
import { AuthProvider, useAuth } from "./context/AuthContext";
import { AdminApiKeysPage } from "./pages/AdminApiKeysPage";
import { AdminAuditLogsPage } from "./pages/AdminAuditLogsPage";
import { AdminModelsPage } from "./pages/AdminModelsPage";
import { AdminQuotasPage } from "./pages/AdminQuotasPage";
import { AdminSystemPage } from "./pages/AdminSystemPage";
import { AdminUsersPage } from "./pages/AdminUsersPage";
import { DashboardPage } from "./pages/DashboardPage";
import { LoginPage } from "./pages/LoginPage";
import { PlaygroundPage } from "./pages/PlaygroundPage";
import { ProfilePage } from "./pages/ProfilePage";
import { UsagePage } from "./pages/UsagePage";
import { UserApiKeysPage } from "./pages/UserApiKeysPage";
import type { UserRole } from "./types/api";

const RequireAuth: React.FC<{ children: React.ReactElement }> = ({ children }) => {
  const { user, loading } = useAuth();
  if (loading) {
    return (
      <div className="min-h-screen bg-vk-canvas flex items-center justify-center text-sm text-vk-charcoalMuted">
        Restoring secure session...
      </div>
    );
  }
  if (!user) {
    return <Navigate to="/login" replace />;
  }
  return children;
};

const RequireRole: React.FC<{ role: UserRole; children: React.ReactElement }> = ({
  role,
  children,
}) => {
  const { user } = useAuth();
  if (!user || user.role !== role) {
    return <Navigate to="/" replace />;
  }
  return children;
};

export const AppRoutes: React.FC = () => (
  <Routes>
    <Route path="/login" element={<LoginPage />} />
    <Route
      element={
        <RequireAuth>
          <PortalShell />
        </RequireAuth>
      }
    >
      <Route path="/" element={<DashboardPage />} />
      <Route path="/playground" element={<PlaygroundPage />} />
      <Route path="/usage" element={<UsagePage />} />
      <Route path="/keys" element={<UserApiKeysPage />} />
      <Route path="/profile" element={<ProfilePage />} />
      <Route
        path="/admin/users"
        element={
          <RequireRole role="admin">
            <AdminUsersPage />
          </RequireRole>
        }
      />
      <Route
        path="/admin/api-keys"
        element={
          <RequireRole role="admin">
            <AdminApiKeysPage />
          </RequireRole>
        }
      />
      <Route
        path="/admin/quotas"
        element={
          <RequireRole role="admin">
            <AdminQuotasPage />
          </RequireRole>
        }
      />
      <Route
        path="/admin/models"
        element={
          <RequireRole role="admin">
            <AdminModelsPage />
          </RequireRole>
        }
      />
      <Route
        path="/admin/audit-logs"
        element={
          <RequireRole role="admin">
            <AdminAuditLogsPage />
          </RequireRole>
        }
      />
      <Route
        path="/admin/system"
        element={
          <RequireRole role="admin">
            <AdminSystemPage />
          </RequireRole>
        }
      />
    </Route>
    <Route path="*" element={<Navigate to="/" replace />} />
  </Routes>
);

export const App: React.FC = () => (
  <AuthProvider>
    <AppRoutes />
  </AuthProvider>
);

export default App;

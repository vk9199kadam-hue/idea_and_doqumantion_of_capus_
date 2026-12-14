import React, { useState } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import { Lock, Mail, ShieldCheck } from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { ApiClientError } from "../lib/apiClient";

export const LoginPage: React.FC = () => {
  const { user, login } = useAuth();
  const navigate = useNavigate();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (user) {
    return <Navigate to={user.must_change_password ? "/profile" : "/"} replace />;
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      const signedIn = await login(email, password);
      navigate(signedIn.must_change_password ? "/profile" : "/", { replace: true });
    } catch (err) {
      if (err instanceof ApiClientError) {
        setError(err.message);
      } else {
        setError("Unable to sign in. Please verify connectivity and try again.");
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-vk-canvas flex items-center justify-center px-4 py-10">
      <div className="w-full max-w-md bg-vk-cream border border-vk-creamBorder rounded-card p-7 sm:p-8 shadow-sm">
        <div className="flex items-center gap-3 mb-6">
          <div className="w-11 h-11 rounded-2xl bg-vk-yellow flex items-center justify-center shadow-sm">
            <ShieldCheck className="w-6 h-6 text-vk-charcoal" />
          </div>
          <div>
            <h1 className="text-xl font-bold text-vk-charcoal">VK Campus AI</h1>
            <p className="text-sm text-vk-charcoalMuted">
              Sign in with your campus account
            </p>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="mb-5 rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800"
          >
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4">
          <div>
            <label htmlFor="email" className="block text-sm font-semibold text-vk-charcoal mb-1.5">
              Campus Email
            </label>
            <div className="relative">
              <Mail className="w-4 h-4 text-vk-charcoalMuted absolute left-3.5 top-3.5" />
              <input
                id="email"
                type="email"
                autoComplete="username"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="name@vk.edu"
                className="w-full pl-10 pr-4 py-2.5 rounded-xl bg-white border border-slate-200 text-vk-charcoal placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-vk-yellow focus:border-vk-yellow"
              />
            </div>
          </div>

          <div>
            <label htmlFor="password" className="block text-sm font-semibold text-vk-charcoal mb-1.5">
              Password
            </label>
            <div className="relative">
              <Lock className="w-4 h-4 text-vk-charcoalMuted absolute left-3.5 top-3.5" />
              <input
                id="password"
                type="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Enter your password"
                className="w-full pl-10 pr-4 py-2.5 rounded-xl bg-white border border-slate-200 text-vk-charcoal placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-vk-yellow focus:border-vk-yellow"
              />
            </div>
          </div>

          <button
            type="submit"
            disabled={submitting}
            className="w-full py-3 px-4 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover disabled:opacity-60 text-vk-charcoal font-bold text-sm shadow-sm transition"
          >
            {submitting ? "Signing in..." : "Sign In"}
          </button>
        </form>

        <div className="mt-6 pt-4 border-t border-vk-creamBorder text-xs text-vk-charcoalMuted">
          Access tokens stay strictly in memory with HttpOnly refresh rotation and server-enforced RBAC.
        </div>
      </div>
    </div>
  );
};

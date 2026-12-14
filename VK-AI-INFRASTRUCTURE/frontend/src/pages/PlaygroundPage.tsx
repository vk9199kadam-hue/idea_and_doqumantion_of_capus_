import React, { useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Send, Sparkles } from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { ApiClientError, apiFetch } from "../lib/apiClient";
import type { ChatCompletionResponse } from "../types/api";

export const PlaygroundPage: React.FC = () => {
  const { user } = useAuth();
  const [searchParams] = useSearchParams();
  const allowedModels = useMemo(() => user?.allowed_models ?? [], [user]);
  const initialModel = searchParams.get("model");
  const [selectedModel, setSelectedModel] = useState<string>(
    initialModel && allowedModels.includes(initialModel)
      ? initialModel
      : allowedModels[0] ?? "vk-campus-default"
  );
  const [reasoningEffort, setReasoningEffort] = useState<"low" | "medium" | "high">("medium");
  const [prompt, setPrompt] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ChatCompletionResponse | null>(null);

  if (!user) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!prompt.trim()) return;
    setError(null);
    setLoading(true);
    try {
      const payload: Record<string, unknown> = {
        model: selectedModel,
        messages: [{ role: "user", content: prompt.trim() }],
      };
      if (selectedModel === "vk-campus-reasoning" || selectedModel === "vk-demo-qwen35") {
        payload.reasoning_effort = reasoningEffort;
      }
      const res = await apiFetch<ChatCompletionResponse>("/api/v1/chat/completions", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setResult(res);
    } catch (err) {
      if (err instanceof ApiClientError) {
        setError(`${err.errorType}: ${err.message}`);
      } else {
        setError("Failed to contact AI Gateway.");
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="bg-vk-cream border border-vk-creamBorder rounded-card p-6 shadow-sm">
        <div className="flex items-center gap-2.5 mb-2">
          <Sparkles className="w-5 h-5 text-vk-charcoal" />
          <h1 className="text-xl font-bold text-vk-charcoal">Protected AI Inference Console</h1>
        </div>
        <p className="text-sm text-vk-charcoalMuted mb-5">
          All completions route securely through FastAPI RBAC to LiteLLM without exposing gateway credentials.
        </p>

        {error && (
          <div
            role="alert"
            className="mb-4 rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-800"
          >
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label htmlFor="model-select" className="block text-sm font-semibold mb-1.5">
                Model Alias
              </label>
              <select
                id="model-select"
                value={selectedModel}
                onChange={(e) => setSelectedModel(e.target.value)}
                className="w-full px-3.5 py-2.5 rounded-xl bg-white border border-slate-200 text-vk-charcoal font-mono text-sm focus:outline-none focus:ring-2 focus:ring-vk-yellow"
              >
                {allowedModels.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            </div>

            {(selectedModel === "vk-campus-reasoning" || selectedModel === "vk-demo-qwen35") && (
              <div>
                <label htmlFor="effort-select" className="block text-sm font-semibold mb-1.5">
                  Reasoning Effort
                </label>
                <select
                  id="effort-select"
                  value={reasoningEffort}
                  onChange={(e) => setReasoningEffort(e.target.value as "low" | "medium" | "high")}
                  className="w-full px-3.5 py-2.5 rounded-xl bg-white border border-slate-200 text-vk-charcoal text-sm focus:outline-none focus:ring-2 focus:ring-vk-yellow"
                >
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                </select>
              </div>
            )}
          </div>

          <div>
            <label htmlFor="prompt-input" className="block text-sm font-semibold mb-1.5">
              Prompt
            </label>
            <textarea
              id="prompt-input"
              rows={4}
              required
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder="Ask a campus academic or technical question..."
              className="w-full p-3.5 rounded-xl bg-white border border-slate-200 text-vk-charcoal placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-vk-yellow"
            />
          </div>

          <button
            type="submit"
            disabled={loading || allowedModels.length === 0}
            className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-vk-yellow hover:bg-vk-yellowHover disabled:opacity-60 text-vk-charcoal font-bold text-sm shadow-sm transition"
          >
            <Send className="w-4 h-4" />
            <span>{loading ? "Generating..." : "Send Completion Request"}</span>
          </button>
        </form>
      </div>

      {result && (
        <div className="bg-white border border-slate-200 rounded-card p-6 shadow-sm space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-slate-100">
            <span className="font-mono text-xs font-semibold px-3 py-1 rounded-full bg-vk-yellowSoft text-vk-charcoal">
              {result.model}
            </span>
            <span className="font-mono text-xs text-vk-charcoalMuted">
              Request ID: {result.request_id}
            </span>
          </div>

          {result.reasoning_content && (
            <details className="bg-vk-subtleGrey rounded-xl p-3.5 text-sm">
              <summary className="cursor-pointer font-semibold text-vk-charcoal">
                Reasoning Trace ({result.usage.reasoning_tokens} tokens)
              </summary>
              <pre className="mt-2 whitespace-pre-wrap font-mono text-xs text-vk-charcoalMuted">
                {result.reasoning_content}
              </pre>
            </details>
          )}

          <div className="text-vk-charcoal whitespace-pre-wrap leading-relaxed text-sm">
            {result.content}
          </div>

          <div className="pt-3 border-t border-slate-100 flex flex-wrap gap-3 text-xs text-vk-charcoalMuted font-mono">
            <span>Prompt: {result.usage.prompt_tokens}</span>
            <span>Completion: {result.usage.completion_tokens}</span>
            <span>Reasoning: {result.usage.reasoning_tokens}</span>
            <span className="font-semibold text-vk-charcoal">Total: {result.usage.total_tokens}</span>
          </div>
        </div>
      )}
    </div>
  );
};

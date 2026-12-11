import React, { useEffect, useState } from "react";
import { CheckCircle2, Cpu, KeyRound, Loader2, Stethoscope, X } from "lucide-react";
import { studioApi } from "../api/client";
import { ExamplesPanel } from "./ExamplesPanel";
import type { ModelVendor } from "../types/studio";

interface SettingsModalProps {
  open: boolean;
  onClose: () => void;
  models: ModelVendor[];
  onRefreshModels: () => Promise<void>;
}

export const SettingsModal: React.FC<SettingsModalProps> = ({
  open,
  onClose,
  models,
  onRefreshModels,
}) => {
  const activeModel = models.find((m) => m.id !== "rules");
  const [apiKey, setApiKey] = useState("");
  const [modelName, setModelName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [statusMsg, setStatusMsg] = useState("");
  const [doctorText, setDoctorText] = useState("");
  const [loading, setLoading] = useState(false);

  const quickPresets = [
    { label: "Google Gemini", baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai/", model: "gemini-3.5-flash-lite" },
    { label: "DeepSeek", baseUrl: "https://api.deepseek.com/v1", model: "deepseek-chat" },
    { label: "OpenAI", baseUrl: "https://api.openai.com/v1", model: "gpt-4o-mini" },
    { label: "通义千问", baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-plus" },
    { label: "硅基流动", baseUrl: "https://api.siliconflow.cn/v1", model: "Qwen/Qwen2.5-72B-Instruct" },
    { label: "OpenRouter", baseUrl: "https://openrouter.ai/api/v1", model: "openai/gpt-4o-mini" },
    { label: "Ollama 本地", baseUrl: "http://127.0.0.1:11434/v1", model: "qwen2.5:14b" },
    { label: "vLLM 本地", baseUrl: "http://127.0.0.1:8000/v1", model: "Qwen/Qwen2.5-14B-Instruct" },
  ];

  useEffect(() => {
    if (!open || !activeModel) return;
    setModelName(activeModel.model || "");
    setBaseUrl(activeModel.base_url || "");
    setApiKey("");
    setStatusMsg("");
  }, [open, activeModel?.model, activeModel?.base_url]);

  const applyPreset = (preset: { baseUrl: string; model: string }) => {
    setBaseUrl(preset.baseUrl);
    setModelName(preset.model);
    setStatusMsg("");
  };

  if (!open) return null;

  const handleSave = async () => {
    setLoading(true);
    setStatusMsg("");
    try {
      const res = await studioApi.saveModelKey({
        vendor: "llm",
        ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
        model: modelName.trim(),
        base_url: baseUrl.trim(),
      });
      await onRefreshModels();
      setApiKey("");
      setStatusMsg(
        `已保存统一配置（${res.model}）：${res.configured ? "已就绪（未自动切换引擎，首次出境需确认清单）" : "待配 LLM_API_KEY"}`
      );
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  const handleTest = async () => {
    setLoading(true);
    setStatusMsg("");
    try {
      const res = await studioApi.testModel("llm");
      setStatusMsg(
        res.egress_rejected
          ? "已拒绝出境确认，未发送连通性测试请求"
          : res.ok
            ? `连通正常（${res.model || "LLM"}，${res.latency_ms ?? 0} ms）`
            : `测试未通过：${res.detail || "未知错误"}`
      );
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  const handleDoctor = async () => {
    setLoading(true);
    try {
      const res = await studioApi.runDoctor();
      setDoctorText(JSON.stringify(res.result, null, 2));
    } catch (err) {
      setDoctorText(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-sm">
      <div className="studio-glass w-full max-w-2xl rounded-2xl">
        <div className="flex items-center justify-between border-b border-zinc-100 px-5 py-3.5 dark:border-zinc-800">
          <div className="flex items-center gap-2">
            <Cpu className="h-4 w-4 text-zinc-600 dark:text-zinc-300" />
            <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
              大模型配置 & 嘉立创 EDA CLI 检测
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-800 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="max-h-[78vh] space-y-5 overflow-y-auto p-5">
          <div>
            <div className="mb-2 text-xs text-zinc-500 dark:text-zinc-400">
              常用 OpenAI 兼容服务快速填充（统一保存至本机 `.env` 的 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`）
            </div>
            <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-4">
              {quickPresets.map((p) => {
                const active = baseUrl.trim().replace(/\/+$/, "") === p.baseUrl.replace(/\/+$/, "");
                return (
                  <button
                    key={p.label}
                    type="button"
                    onClick={() => applyPreset(p)}
                    className={`flex items-center justify-between rounded-lg border px-2.5 py-1.5 text-left text-xs transition ${
                      active
                        ? "border-zinc-900 bg-zinc-900 text-white dark:border-zinc-200 dark:bg-zinc-100 dark:text-zinc-950"
                        : "border-zinc-200 bg-zinc-50 text-zinc-700 hover:border-zinc-300 dark:border-zinc-800 dark:bg-zinc-900/60 dark:text-zinc-300"
                    }`}
                  >
                    <span className="truncate font-medium">{p.label}</span>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="space-y-3 rounded-xl border border-zinc-200 bg-zinc-50/70 p-4 dark:border-zinc-800 dark:bg-zinc-900/50">
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold text-zinc-800 dark:text-zinc-100">
                {activeModel?.label || "OpenAI 兼容接口"}
              </span>
              <span className="text-zinc-500">
                LLM_API_KEY · {activeModel?.configured ? "已就绪" : "未配置"}
              </span>
            </div>

            <div className="grid gap-2.5 sm:grid-cols-2">
              <div className="sm:col-span-2">
                <label className="mb-1 block text-[11px] text-zinc-500">
                  LLM_API_KEY（留空保存可保留原密钥；本地 Ollama/vLLM 可不填）
                </label>
                <div className="flex items-center gap-2 rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 dark:border-zinc-800 dark:bg-zinc-950">
                  <KeyRound className="h-3.5 w-3.5 text-zinc-400" />
                  <input
                    type="password"
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                    placeholder="sk-... / AIza..."
                    className="w-full bg-transparent text-xs outline-none dark:text-zinc-100"
                  />
                </div>
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-zinc-500">LLM_MODEL</label>
                <input
                  type="text"
                  value={modelName}
                  onChange={(e) => setModelName(e.target.value)}
                  className="w-full rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs outline-none dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-zinc-500">LLM_BASE_URL</label>
                <input
                  type="text"
                  value={baseUrl}
                  onChange={(e) => setBaseUrl(e.target.value)}
                  className="w-full rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs outline-none dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2 pt-1">
              <button
                type="button"
                disabled={loading}
                onClick={handleSave}
                className="inline-flex items-center gap-1.5 rounded-lg bg-zinc-900 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-zinc-800 disabled:opacity-50 dark:bg-zinc-100 dark:text-zinc-950"
              >
                {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                保存到 .env
              </button>
              <button
                type="button"
                disabled={loading}
                onClick={handleTest}
                className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-300 bg-white px-3 py-1.5 text-xs font-medium text-zinc-700 transition hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
                测试连通性
              </button>
              {statusMsg && <span className="text-xs text-zinc-600 dark:text-zinc-300">{statusMsg}</span>}
            </div>
          </div>

          <ExamplesPanel open={open} />

          <div className="space-y-2 rounded-xl border border-zinc-200 bg-zinc-50/70 p-4 dark:border-zinc-800 dark:bg-zinc-900/50">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 text-xs font-semibold text-zinc-800 dark:text-zinc-100">
                <Stethoscope className="h-3.5 w-3.5 text-zinc-500" />
                嘉立创 EDA 专业版 CLI 检测（lceda-pro doctor）
              </div>
              <button
                type="button"
                disabled={loading}
                onClick={handleDoctor}
                className="rounded-lg border border-zinc-300 bg-white px-2.5 py-1 text-xs font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                运行检测
              </button>
            </div>
            {doctorText && (
              <pre className="max-h-40 overflow-auto rounded-lg bg-zinc-950 p-2.5 font-mono text-[11px] text-emerald-300">
                {doctorText}
              </pre>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};

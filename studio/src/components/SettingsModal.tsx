import React, { useEffect, useState } from "react";
import { CheckCircle2, Cpu, KeyRound, Loader2, Stethoscope, X } from "lucide-react";
import { studioApi } from "../api/client";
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
  const vendorList = models.filter((m) => m.id !== "rules");
  const [selectedVendor, setSelectedVendor] = useState("Google-Gemini");
  const [apiKey, setApiKey] = useState("");
  const [modelName, setModelName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [statusMsg, setStatusMsg] = useState("");
  const [doctorText, setDoctorText] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!open || vendorList.length === 0) return;
    const hit = vendorList.find((v) => v.id === selectedVendor) || vendorList[0];
    setSelectedVendor(hit.id);
    setModelName(hit.model || "");
    setBaseUrl(hit.base_url || "");
    setApiKey("");
    setStatusMsg("");
  }, [open]);

  const handleVendorChange = (vid: string) => {
    setSelectedVendor(vid);
    const hit = vendorList.find((v) => v.id === vid);
    if (hit) {
      setModelName(hit.model || "");
      setBaseUrl(hit.base_url || "");
    }
    setApiKey("");
    setStatusMsg("");
  };

  if (!open) return null;

  const currentVendor = vendorList.find((v) => v.id === selectedVendor);

  const handleSave = async () => {
    setLoading(true);
    setStatusMsg("");
    try {
      const res = await studioApi.saveModelKey({
        vendor: selectedVendor,
        ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
        model: modelName.trim(),
        base_url: baseUrl.trim(),
      });
      await onRefreshModels();
      setApiKey("");
      setStatusMsg(
        `已保存 ${selectedVendor}（${res.model}）：${res.configured ? "已就绪" : "待配 Key"}`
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
      const res = await studioApi.testModel(selectedVendor);
      setStatusMsg(
        res.ok
          ? `连通正常（${res.model || selectedVendor}，${res.latency_ms ?? 0} ms）`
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
      <div className="w-full max-w-2xl rounded-2xl border border-zinc-200 bg-white shadow-2xl dark:border-zinc-800 dark:bg-[#1C1C1F]">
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
              12 家 OpenAI 兼容厂商（密钥仅保存于本机 `.env`）
            </div>
            <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3">
              {vendorList.map((v) => {
                const active = v.id === selectedVendor;
                return (
                  <button
                    key={v.id}
                    type="button"
                    onClick={() => handleVendorChange(v.id)}
                    className={`flex items-center justify-between rounded-lg border px-2.5 py-1.5 text-left text-xs transition ${
                      active
                        ? "border-zinc-900 bg-zinc-900 text-white dark:border-zinc-200 dark:bg-zinc-100 dark:text-zinc-950"
                        : "border-zinc-200 bg-zinc-50 text-zinc-700 hover:border-zinc-300 dark:border-zinc-800 dark:bg-zinc-900/60 dark:text-zinc-300"
                    }`}
                  >
                    <span className="truncate font-medium">{v.label}</span>
                    <span
                      className={`ml-1.5 h-1.5 w-1.5 shrink-0 rounded-full ${
                        v.configured ? "bg-emerald-500" : "bg-zinc-400/50"
                      }`}
                    />
                  </button>
                );
              })}
            </div>
          </div>

          <div className="space-y-3 rounded-xl border border-zinc-200 bg-zinc-50/70 p-4 dark:border-zinc-800 dark:bg-zinc-900/50">
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold text-zinc-800 dark:text-zinc-100">
                {selectedVendor}
              </span>
              <span className="text-zinc-500">
                {currentVendor?.env || "-"} · {currentVendor?.configured ? "已配置" : "未配置"}
              </span>
            </div>

            <div className="grid gap-2.5 sm:grid-cols-2">
              <div className="sm:col-span-2">
                <label className="mb-1 block text-[11px] text-zinc-500">
                  API Key（留空保存可仅修改模型或接口地址）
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
                <label className="mb-1 block text-[11px] text-zinc-500">模型名称</label>
                <input
                  type="text"
                  value={modelName}
                  onChange={(e) => setModelName(e.target.value)}
                  className="w-full rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs outline-none dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-zinc-500">Base URL</label>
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

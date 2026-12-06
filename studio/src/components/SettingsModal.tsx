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
        `已保存 ${selectedVendor}（${res.model}），状态：${res.configured ? "已就绪" : "待配 Key"}`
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
          ? `连通性正常（${res.model || selectedVendor}，${res.latency_ms ?? 0} ms）`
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
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/70 p-4 backdrop-blur-sm">
      <div className="w-full max-w-2xl rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900">
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <div className="flex items-center gap-2">
            <Cpu className="h-4 w-4 text-amber-400" />
            <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              12 家大模型配置 & 嘉立创 EDA CLI 环境检测
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="max-h-[78vh] space-y-5 overflow-y-auto p-5">
          {/* 12 vendor readiness chips */}
          <div>
            <div className="mb-2 text-xs font-medium text-slate-500 dark:text-slate-400">
              OpenAI 兼容厂商接入状态（API Key 仅保存在本地 `.env`，绝不上传 Git）
            </div>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              {vendorList.map((v) => {
                const active = v.id === selectedVendor;
                return (
                  <button
                    key={v.id}
                    type="button"
                    onClick={() => handleVendorChange(v.id)}
                    className={`flex items-center justify-between rounded-lg border px-2.5 py-1.5 text-left text-xs transition ${
                      active
                        ? "border-amber-400 bg-amber-400/10 text-amber-700 dark:text-amber-300"
                        : "border-slate-200 bg-slate-50 text-slate-700 hover:border-slate-300 dark:border-slate-800 dark:bg-slate-950/60 dark:text-slate-300"
                    }`}
                  >
                    <span className="truncate font-medium">{v.label}</span>
                    <span
                      className={`ml-1.5 h-2 w-2 shrink-0 rounded-full ${
                        v.configured ? "bg-emerald-400" : "bg-slate-400/50"
                      }`}
                    />
                  </button>
                );
              })}
            </div>
          </div>

          {/* Vendor form */}
          <div className="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-4 dark:border-slate-800 dark:bg-slate-950/60">
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold text-slate-800 dark:text-slate-200">
                当前编辑：{selectedVendor}
              </span>
              <span className="text-slate-500">
                环境变量：{currentVendor?.env || "-"} ·{" "}
                {currentVendor?.configured ? "已配置" : "未配置"}
              </span>
            </div>

            <div className="grid gap-2.5 sm:grid-cols-2">
              <div className="sm:col-span-2">
                <label className="mb-1 block text-[11px] text-slate-500">
                  API Key（留空保存可仅修改模型名/接口地址）
                </label>
                <div className="flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 dark:border-slate-800 dark:bg-slate-900">
                  <KeyRound className="h-3.5 w-3.5 text-slate-400" />
                  <input
                    type="password"
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                    placeholder="sk-... / AIza..."
                    className="w-full bg-transparent text-xs outline-none dark:text-slate-100"
                  />
                </div>
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-slate-500">模型名称</label>
                <input
                  type="text"
                  value={modelName}
                  onChange={(e) => setModelName(e.target.value)}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs outline-none dark:border-slate-800 dark:bg-slate-900 dark:text-slate-100"
                />
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-slate-500">Base URL</label>
                <input
                  type="text"
                  value={baseUrl}
                  onChange={(e) => setBaseUrl(e.target.value)}
                  className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs outline-none dark:border-slate-800 dark:bg-slate-900 dark:text-slate-100"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2 pt-1">
              <button
                type="button"
                disabled={loading}
                onClick={handleSave}
                className="inline-flex items-center gap-1.5 rounded-lg bg-amber-400 px-3 py-1.5 text-xs font-semibold text-slate-950 transition hover:bg-amber-300 disabled:opacity-50"
              >
                {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                保存到 .env
              </button>
              <button
                type="button"
                disabled={loading}
                onClick={handleTest}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
              >
                <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
                测试连通性
              </button>
              {statusMsg && (
                <span className="text-xs text-amber-600 dark:text-amber-300">{statusMsg}</span>
              )}
            </div>
          </div>

          {/* JLCEDA CLI Doctor */}
          <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-4 dark:border-slate-800 dark:bg-slate-950/60">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 text-xs font-semibold text-slate-800 dark:text-slate-200">
                <Stethoscope className="h-3.5 w-3.5 text-sky-400" />
                嘉立创 EDA 专业版 CLI 检测（lceda-pro doctor）
              </div>
              <button
                type="button"
                disabled={loading}
                onClick={handleDoctor}
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
              >
                运行检测
              </button>
            </div>
            {doctorText && (
              <pre className="max-h-40 overflow-auto rounded-lg bg-slate-950 p-2.5 font-mono text-[11px] text-emerald-300">
                {doctorText}
              </pre>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};

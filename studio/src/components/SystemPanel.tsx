import React, { useCallback, useEffect, useRef, useState } from "react";
import { CheckCircle2, KeyRound, Loader2, Settings, Stethoscope, X } from "lucide-react";
import { studioApi } from "../api/client";
import { ExamplesPanel } from "./ExamplesPanel";
import { clamp01, useSpringDriver } from "../lib/motion";
import type { ModelVendor } from "../types/studio";

interface SystemPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  models: ModelVendor[];
  onRefreshModels: () => Promise<void>;
  bridgeOnline: boolean;
  onActivateExample?: (slug: string) => Promise<void>;
}

// The trigger is a rail button like the others: 36x36, same radius, no border.
const TRIGGER_W = 36;
const TRIGGER_H = 36;
const TRIGGER_R = 12;
const PANEL_W = 440;
const PANEL_H = 560;
const PANEL_R = 22;
// Underdamped fluid spring: zeta 0.72 overshoots the target size by
// about 4% and settles back, which is the visible damping feel. The
// enter takes about 0.65s to settle, the exit about 0.58s; both run the
// same curve, the exit just slightly faster. (The previous critically
// damped omega 9/14 finished 75-77% of the travel in 200-300ms, which
// read as a pop on open and as no animation at all on close.)
const OMEGA_OPEN = 11.2;
const OMEGA_CLOSE = 12.8;
const ZETA = 0.72;

const QUICK_PRESETS = [
  { label: "Google Gemini", baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai/", model: "gemini-3.5-flash-lite" },
  { label: "DeepSeek", baseUrl: "https://api.deepseek.com/v1", model: "deepseek-chat" },
  { label: "OpenAI", baseUrl: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  { label: "通义千问", baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-plus" },
  { label: "硅基流动", baseUrl: "https://api.siliconflow.cn/v1", model: "Qwen/Qwen2.5-72B-Instruct" },
  { label: "OpenRouter", baseUrl: "https://openrouter.ai/api/v1", model: "openai/gpt-4o-mini" },
  { label: "Ollama 本地", baseUrl: "http://127.0.0.1:11434/v1", model: "qwen2.5:14b" },
  { label: "vLLM 本地", baseUrl: "http://127.0.0.1:8000/v1", model: "Qwen/Qwen2.5-14B-Instruct" },
];

export const SystemPanel: React.FC<SystemPanelProps> = ({
  open,
  onOpenChange,
  models,
  onRefreshModels,
  bridgeOnline,
  onActivateExample,
}) => {
  const activeModel = models.find((m) => m.id !== "rules");
  const [apiKey, setApiKey] = useState("");
  const [modelName, setModelName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [statusMsg, setStatusMsg] = useState("");
  const [doctorText, setDoctorText] = useState("");
  const [loading, setLoading] = useState(false);

  const shellRef = useRef<HTMLDivElement>(null);
  const panelShadowRef = useRef<HTMLDivElement>(null);
  const materialRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const scrimRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const sizeRef = useRef({ w: PANEL_W, h: PANEL_H });
  const wasOpen = useRef(false);

  // One critically damped spring value drives width, height, radius,
  // material and content, so the shape never splits into separately
  // timed parts. The mappings are shaped, not linear: height leads
  // width and the corner radius leads both, which is what makes the
  // button read as flowing into the panel instead of scaling up.
  // Closing runs the same mappings in reverse.
  const apply = useCallback((t: number) => {
    const shell = shellRef.current;
    if (!shell) return;
    const { w, h } = sizeRef.current;
    // Sign-preserving shaping: the underdamped spring overshoots past
    // 1 on open and below 0 on close, and the size/radius must follow
    // it there and settle back instead of clamping flat.
    const shape = (p: number) => Math.sign(t) * Math.pow(Math.abs(t), p);
    const tw = shape(1.18);
    const th = shape(0.82);
    const tr = shape(0.55);
    shell.style.width = `${(TRIGGER_W + (w - TRIGGER_W) * tw).toFixed(2)}px`;
    shell.style.height = `${(TRIGGER_H + (h - TRIGGER_H) * th).toFixed(2)}px`;
    shell.style.borderRadius = `${(TRIGGER_R + (PANEL_R - TRIGGER_R) * tr).toFixed(2)}px`;
    if (materialRef.current) {
      materialRef.current.style.opacity = String(clamp01(t / 0.25));
      // Ramp the glass blur with the morph; a full 30px backdrop blur
      // repainting over the PCB canvas every frame is what made the
      // morph stutter on large boards.
      const blur = (30 * clamp01(t)).toFixed(1);
      const saturate = Math.round(100 + 80 * clamp01(t));
      materialRef.current.style.backdropFilter = `blur(${blur}px) saturate(${saturate}%)`;
      materialRef.current.style.setProperty("-webkit-backdrop-filter", `blur(${blur}px) saturate(${saturate}%)`);
    }
    if (panelShadowRef.current) panelShadowRef.current.style.opacity = String(clamp01(t));
    if (triggerRef.current) {
      triggerRef.current.style.opacity = String(1 - clamp01(t / 0.18));
      triggerRef.current.style.transform = `rotate(${(40 * clamp01(t / 0.4)).toFixed(1)}deg) scale(${(1 - 0.25 * clamp01(t / 0.4)).toFixed(3)})`;
    }
    if (bodyRef.current) {
      // Content stays visible deep into the close morph (until the
      // shell is most of the way back to button size) instead of
      // vanishing first and leaving an empty shrinking box.
      const bodyT = clamp01((t - 0.25) / 0.55);
      bodyRef.current.style.opacity = String(bodyT);
      // Do not paint the (heavy) panel content at all while it is
      // still invisible; visibility flips back as it fades in.
      bodyRef.current.style.visibility = bodyT > 0 ? "visible" : "hidden";
      bodyRef.current.style.transform = `translateY(${((1 - bodyT) * 10).toFixed(2)}px)`;
    }
    if (scrimRef.current) scrimRef.current.style.opacity = String(clamp01(t));
  }, []);

  const driver = useSpringDriver(0, OMEGA_OPEN, apply);

  const syncSize = useCallback(() => {
    const w = Math.max(280, Math.min(PANEL_W, window.innerWidth - 40));
    const h = Math.max(240, Math.min(PANEL_H, window.innerHeight - 96));
    sizeRef.current = { w, h };
    if (bodyRef.current) {
      bodyRef.current.style.width = `${w}px`;
      bodyRef.current.style.height = `${h}px`;
    }
    apply(driver.current?.read() ?? 0);
  }, [apply, driver]);

  useEffect(() => {
    syncSize();
    window.addEventListener("resize", syncSize);
    return () => window.removeEventListener("resize", syncSize);
  }, [syncSize]);

  useEffect(() => {
    driver.current?.setTarget(open ? 1 : 0, open ? OMEGA_OPEN : OMEGA_CLOSE, ZETA);
  }, [open, driver]);

  useEffect(() => {
    if (open === wasOpen.current) return;
    wasOpen.current = open;
    if (open) closeRef.current?.focus({ preventScroll: true });
    else triggerRef.current?.focus({ preventScroll: true });
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      onOpenChange(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onOpenChange]);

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

  const handleTrapFocus = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "Tab") return;
    const root = bodyRef.current;
    if (!root) return;
    const focusables = Array.from(
      root.querySelectorAll<HTMLElement>(
        'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => el.offsetParent !== null);
    if (focusables.length === 0) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };

  return (
    <>
      <div
        ref={scrimRef}
        aria-hidden="true"
        onClick={() => onOpenChange(false)}
        className="lp-scrim"
        style={{ pointerEvents: open ? "auto" : "none" }}
      />

      <div
        ref={shellRef}
        className="lp-shell lp-shell-press"
        data-state={open ? "open" : "closed"}
      >
        <div ref={panelShadowRef} aria-hidden="true" className="lp-shadow-panel" />

        <div className="lp-surface" onKeyDown={handleTrapFocus}>
          <div ref={materialRef} aria-hidden="true" className="lp-material" />

          <button
            ref={triggerRef}
            type="button"
            disabled={open}
            aria-expanded={open}
            aria-controls="lp-system-panel"
            aria-label="系统"
            title="系统：大模型配置与嘉立创 CLI 检测"
            onClick={() => onOpenChange(true)}
            className="lp-trigger text-zinc-600 hover:bg-black/[0.05] hover:text-zinc-950 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
          >
            <Settings className="h-[18px] w-[18px] stroke-[1.75]" />
            <span
              aria-hidden="true"
              className={`absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full ${
                bridgeOnline ? "bg-emerald-500" : "bg-rose-500"
              }`}
            />
          </button>

          <div
            id="lp-system-panel"
            ref={bodyRef}
            role="dialog"
            aria-modal="true"
            aria-label="系统设置"
            aria-hidden={!open}
            className="lp-body"
            style={{ pointerEvents: open ? "auto" : "none" }}
          >
            <div className="lp-panel-head">
              <div className="flex min-w-0 items-center gap-2">
                <Settings className="h-4 w-4 shrink-0 text-zinc-500 dark:text-zinc-400" />
                <h2 className="truncate text-[13px] font-semibold">系统 · 大模型与嘉立创 CLI</h2>
                <span className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-[color:var(--lp-inset-line)] bg-[color:var(--lp-inset-bg)] px-2 py-0.5 text-[11px] text-[color:var(--lp-text-2)]">
                  <span className={`lp-status-dot ${bridgeOnline ? "is-online" : "is-offline"}`} />
                  {bridgeOnline ? "引擎在线" : "引擎离线"}
                </span>
              </div>
              <button
                ref={closeRef}
                type="button"
                aria-label="关闭系统面板"
                onClick={() => onOpenChange(false)}
                className="lp-press rounded-lg p-1.5 text-zinc-500 hover:bg-black/[0.06] hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="lp-panel-scroll">
              <section className="space-y-2">
                <p className="text-[11px] leading-relaxed text-[color:var(--lp-text-3)]">
                  常用 OpenAI 兼容服务快速填充（统一保存至本机 `.env` 的 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`）
                </p>
                <div className="grid grid-cols-2 gap-1.5">
                  {QUICK_PRESETS.map((p) => {
                    const active =
                      baseUrl.trim().replace(/\/+$/, "") === p.baseUrl.replace(/\/+$/, "");
                    return (
                      <button
                        key={p.label}
                        type="button"
                        onClick={() => applyPreset(p)}
                        className={`lp-chip ${active ? "is-active" : ""}`}
                      >
                        <span className="block truncate">{p.label}</span>
                      </button>
                    );
                  })}
                </div>
              </section>

              <section className="lp-section space-y-3">
                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="font-semibold">{activeModel?.label || "OpenAI 兼容接口"}</span>
                  <span className="text-[color:var(--lp-text-3)]">
                    LLM_API_KEY · {activeModel?.configured ? "已就绪" : "未配置"}
                  </span>
                </div>

                <div className="grid gap-2.5">
                  <label className="block">
                    <span className="mb-1 block text-[11px] text-[color:var(--lp-text-3)]">
                      LLM_API_KEY（留空保存可保留原密钥；本地 Ollama/vLLM 可不填）
                    </span>
                    <span className="relative flex items-center">
                      <KeyRound className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-zinc-400" />
                      <input
                        type="password"
                        value={apiKey}
                        onChange={(e) => setApiKey(e.target.value)}
                        placeholder="sk-... / AIza..."
                        className="lp-field pl-8"
                      />
                    </span>
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[11px] text-[color:var(--lp-text-3)]">LLM_MODEL</span>
                    <input
                      type="text"
                      value={modelName}
                      onChange={(e) => setModelName(e.target.value)}
                      className="lp-field"
                    />
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-[11px] text-[color:var(--lp-text-3)]">LLM_BASE_URL</span>
                    <input
                      type="text"
                      value={baseUrl}
                      onChange={(e) => setBaseUrl(e.target.value)}
                      className="lp-field"
                    />
                  </label>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={loading}
                    onClick={handleSave}
                    className="lp-btn lp-btn-primary"
                  >
                    {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                    保存到 .env
                  </button>
                  <button
                    type="button"
                    disabled={loading}
                    onClick={handleTest}
                    className="lp-btn lp-btn-ghost"
                  >
                    <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
                    测试连通性
                  </button>
                </div>
                {statusMsg && (
                  <p className="text-xs leading-relaxed text-[color:var(--lp-text-2)]">{statusMsg}</p>
                )}
              </section>

              <ExamplesPanel open={open} onActivateExample={onActivateExample} />

              <section className="lp-section space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-xs font-semibold">
                    <Stethoscope className="h-3.5 w-3.5 shrink-0 text-zinc-500" />
                    嘉立创 EDA 专业版 CLI 检测（lceda-pro doctor）
                  </div>
                  <button
                    type="button"
                    disabled={loading}
                    onClick={handleDoctor}
                    className="lp-btn lp-btn-ghost shrink-0"
                  >
                    运行检测
                  </button>
                </div>
                {doctorText && (
                  <pre className="max-h-40 overflow-auto rounded-lg bg-zinc-950 p-2.5 font-mono text-[11px] text-emerald-300">
                    {doctorText}
                  </pre>
                )}
              </section>
            </div>
          </div>
        </div>
      </div>
    </>
  );
};

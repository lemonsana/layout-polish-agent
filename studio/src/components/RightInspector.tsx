import React, { useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Bot,
  Check,
  ChevronRight,
  Crosshair,
  Loader2,
  Play,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";
import type {
  ApplyResponse,
  BoardAudit,
  ChatMessage,
  ModelVendor,
  ModuleId,
  OverlayItem,
  PreviewResponse,
} from "../types/studio";

interface RightInspectorProps {
  audit: BoardAudit | null;
  overlays: OverlayItem[];
  activeModule: ModuleId;
  onChangeActiveModule: (mod: ModuleId) => void;
  selectedOverlay: OverlayItem | null;
  onSelectOverlay: (ov: OverlayItem) => void;
  models: ModelVendor[];
  selectedModel: string;
  onSelectModel: (id: string) => void;
  onRunPreview: (
    command: "silkscreen" | "pin-labels" | "chamfer",
    options: Record<string, unknown>
  ) => Promise<PreviewResponse | null>;
  onRunApply: (
    command: "silkscreen" | "pin-labels" | "chamfer",
    options: Record<string, unknown>
  ) => Promise<ApplyResponse | null>;
  lastPreview: PreviewResponse | null;
  lastApply: ApplyResponse | null;
  onRunAdvise: (focus: "M2" | "M3" | "M4" | "M5") => Promise<string>;
  onSendChat: (msg: string) => Promise<string>;
  busy: boolean;
  projectLoaded: boolean;
}

export const RightInspector: React.FC<RightInspectorProps> = ({
  audit,
  overlays,
  activeModule,
  onChangeActiveModule,
  selectedOverlay,
  onSelectOverlay,
  models,
  selectedModel,
  onSelectModel,
  onRunPreview,
  onRunApply,
  lastPreview,
  lastApply,
  onRunAdvise,
  onSendChat,
  busy,
  projectLoaded,
}) => {
  const [tab, setTab] = useState<"audit" | "tune" | "ai">("audit");
  const [severityFilter, setSeverityFilter] = useState<"ALL" | "ERROR" | "WARN">("ALL");

  // Optimize tuning parameters
  const [optCommand, setOptCommand] = useState<"silkscreen" | "pin-labels" | "chamfer">("silkscreen");
  const [padMarginMil, setPadMarginMil] = useState(2.0);
  const [silkMarginMil, setSilkMarginMil] = useState(2.0);
  const [boardMarginMil, setBoardMarginMil] = useState(8.0);
  const [minFontMil, setMinFontMil] = useState(31.5);
  const [minStrokeMil, setMinStrokeMil] = useState(5.5);
  const [repackAll, setRepackAll] = useState(false);
  const [allowFontShrink, setAllowFontShrink] = useState(true);

  const [pinFontMil, setPinFontMil] = useState(35.0);
  const [pinStrokeMil, setPinStrokeMil] = useState(6.0);
  const [pinDesignators, setPinDesignators] = useState("");

  const [minClearanceMil, setMinClearanceMil] = useState(6.0);
  const [minChamferMil, setMinChamferMil] = useState(4.0);
  const [rightAngleOnly, setRightAngleOnly] = useState(false);
  const [confirmApplyOpen, setConfirmApplyOpen] = useState(false);

  // AI tab state
  const [adviseFocus, setAdviseFocus] = useState<"M2" | "M3" | "M4" | "M5">("M3");
  const [chatInput, setChatInput] = useState("");
  const [chatHistory, setChatHistory] = useState<ChatMessage[]>([
    {
      id: "welcome",
      role: "assistant",
      content:
        "我是 LayoutPolish AI 副驾驶。可点击下方模块生成基于真实体检数据的逐脚改板方案，或直接输入自然语言/斜杠命令（如 `/audit`、`/silkscreen`）。",
    },
  ]);

  const filteredOverlays = useMemo(() => {
    return overlays.filter((o) => {
      if (activeModule !== "ALL" && o.module !== activeModule) return false;
      if (severityFilter !== "ALL" && o.severity !== severityFilter) return false;
      return true;
    });
  }, [overlays, activeModule, severityFilter]);

  const currentOptions = (): Record<string, unknown> => {
    if (optCommand === "silkscreen") {
      return {
        pad_margin_mil: padMarginMil,
        silk_margin_mil: silkMarginMil,
        board_margin_mil: boardMarginMil,
        min_font_size_mil: minFontMil,
        min_stroke_mil: minStrokeMil,
        repack_all: repackAll,
        allow_adaptive_font_shrink: allowFontShrink,
      };
    }
    if (optCommand === "pin-labels") {
      const des = pinDesignators
        .split(/[,\s]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      return {
        font_size_mil: pinFontMil,
        stroke_width_mil: pinStrokeMil,
        pad_margin_mil: padMarginMil,
        silk_margin_mil: silkMarginMil,
        board_margin_mil: boardMarginMil,
        ...(des.length > 0 ? { designators: des } : {}),
      };
    }
    return {
      min_clearance_mil: minClearanceMil,
      min_chamfer_mil: minChamferMil,
      right_angle_only: rightAngleOnly,
    };
  };

  const handleAdvise = async () => {
    if (!projectLoaded || busy) return;
    const text = await onRunAdvise(adviseFocus);
    setChatHistory((prev) => [
      ...prev,
      { id: `${Date.now()}-u`, role: "user", content: `请生成 ${adviseFocus} 逐脚整改方案` },
      { id: `${Date.now()}-a`, role: "assistant", content: text, meta: selectedModel },
    ]);
  };

  const handleChatSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const msg = chatInput.trim();
    if (!msg || busy) return;
    setChatInput("");
    setChatHistory((prev) => [...prev, { id: `${Date.now()}-u`, role: "user", content: msg }]);
    const reply = await onSendChat(msg);
    setChatHistory((prev) => [
      ...prev,
      { id: `${Date.now()}-a`, role: "assistant", content: reply, meta: selectedModel },
    ]);
  };

  const m1 = audit?.M1_silkscreen_audit;
  const m2 = audit?.M2_right_acute_angles;
  const m3 = audit?.M3_decoupling_audit;
  const m4 = audit?.M4_diff_pair_audit;
  const m5 = audit?.M5_ground_system;

  const cards: Array<{
    id: ModuleId;
    label: string;
    value: string;
    sub: string;
    tone: "good" | "warn" | "bad";
  }> = [
    {
      id: "M1",
      label: "M1 丝印",
      value: m1 ? `${m1.total_conflict_count}` : "-",
      sub: m1 ? `总问题 ${m1.total_issue_count}` : "未检测",
      tone: !m1 ? "good" : m1.total_conflict_count > 0 ? "bad" : "good",
    },
    {
      id: "M2",
      label: "M2 拐角",
      value: m2 ? `${m2.total}` : "-",
      sub: m2 ? `可倒角 ${m2.chamferable_count}` : "未检测",
      tone: !m2 ? "good" : m2.acute_count > 0 ? "bad" : m2.total > 0 ? "warn" : "good",
    },
    {
      id: "M3",
      label: "M3 去耦",
      value: m3 ? `${m3.issue_count}` : "-",
      sub: m3 ? `引脚 ${m3.checked_ic_pins}` : "未检测",
      tone: !m3 ? "good" : m3.issue_count > 0 ? "warn" : "good",
    },
    {
      id: "M4",
      label: "M4 差分",
      value: m4 ? `${m4.pair_count}` : "-",
      sub: m4 ? `超差 ${m4.warn_count}` : "未检测",
      tone: !m4 ? "good" : m4.warn_count > 0 ? "warn" : "good",
    },
    {
      id: "M5",
      label: "M5 地平面",
      value: m5 ? `${m5.issue_count}` : "-",
      sub: m5 ? `${m5.ground_topology}` : "未检测",
      tone: !m5 ? "good" : m5.error_count > 0 ? "bad" : m5.issue_count > 0 ? "warn" : "good",
    },
  ];

  return (
    <aside className="flex w-[360px] shrink-0 flex-col border-l border-slate-200 bg-white dark:border-slate-800/90 dark:bg-slate-950">
      {/* Tabs */}
      <div className="border-b border-slate-200 p-2 dark:border-slate-800">
        <div className="grid grid-cols-3 gap-1 rounded-xl bg-slate-100 p-1 dark:bg-slate-900">
          <button
            type="button"
            onClick={() => setTab("audit")}
            className={`flex items-center justify-center gap-1 rounded-lg py-1.5 text-xs font-medium transition ${
              tab === "audit"
                ? "bg-white text-slate-900 shadow-sm dark:bg-slate-800 dark:text-slate-100"
                : "text-slate-500 hover:text-slate-800 dark:hover:text-slate-200"
            }`}
          >
            <Activity className="h-3.5 w-3.5" />
            体检 M1–M5
          </button>
          <button
            type="button"
            onClick={() => setTab("tune")}
            className={`flex items-center justify-center gap-1 rounded-lg py-1.5 text-xs font-medium transition ${
              tab === "tune"
                ? "bg-white text-slate-900 shadow-sm dark:bg-slate-800 dark:text-slate-100"
                : "text-slate-500 hover:text-slate-800 dark:hover:text-slate-200"
            }`}
          >
            <SlidersHorizontal className="h-3.5 w-3.5" />
            调参与优化
          </button>
          <button
            type="button"
            onClick={() => setTab("ai")}
            className={`flex items-center justify-center gap-1 rounded-lg py-1.5 text-xs font-medium transition ${
              tab === "ai"
                ? "bg-white text-slate-900 shadow-sm dark:bg-slate-800 dark:text-slate-100"
                : "text-slate-500 hover:text-slate-800 dark:hover:text-slate-200"
            }`}
          >
            <Bot className="h-3.5 w-3.5" />
            AI 副驾驶
          </button>
        </div>
      </div>

      {/* Tab 1: Audit M1-M5 */}
      {tab === "audit" && (
        <div className="flex flex-1 flex-col overflow-hidden">
          {/* 5 metric cards */}
          <div className="grid grid-cols-5 gap-1.5 border-b border-slate-200 p-2.5 dark:border-slate-800">
            {cards.map((c) => {
              const active = activeModule === c.id;
              const toneCls =
                c.tone === "bad"
                  ? "text-rose-400"
                  : c.tone === "warn"
                    ? "text-amber-400"
                    : "text-emerald-400";
              return (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => onChangeActiveModule(active ? "ALL" : c.id)}
                  className={`rounded-xl border p-1.5 text-center transition ${
                    active
                      ? "border-amber-400 bg-amber-400/10"
                      : "border-slate-200 bg-slate-50 hover:border-slate-300 dark:border-slate-800 dark:bg-slate-900/70"
                  }`}
                >
                  <div className="text-[10px] font-medium text-slate-500">{c.label}</div>
                  <div className={`mt-0.5 font-mono text-sm font-bold ${toneCls}`}>{c.value}</div>
                  <div className="truncate text-[9px] text-slate-500">{c.sub}</div>
                </button>
              );
            })}
          </div>

          {/* Filter pills */}
          <div className="flex items-center justify-between border-b border-slate-200 px-3 py-2 dark:border-slate-800">
            <div className="flex items-center gap-1">
              {(["ALL", "ERROR", "WARN"] as const).map((sev) => (
                <button
                  key={sev}
                  type="button"
                  onClick={() => setSeverityFilter(sev)}
                  className={`rounded-md px-2 py-0.5 text-[11px] font-medium ${
                    severityFilter === sev
                      ? "bg-slate-800 text-white dark:bg-slate-700"
                      : "text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-900"
                  }`}
                >
                  {sev === "ALL" ? "全部" : sev}
                </button>
              ))}
              {activeModule !== "ALL" && (
                <button
                  type="button"
                  onClick={() => onChangeActiveModule("ALL")}
                  className="ml-1 text-[11px] text-amber-500 hover:underline"
                >
                  重置 {activeModule}
                </button>
              )}
            </div>
            <span className="text-[11px] text-slate-500">{filteredOverlays.length} 项</span>
          </div>

          {/* Issue list */}
          <div className="flex-1 space-y-1.5 overflow-y-auto p-2.5">
            {filteredOverlays.length === 0 ? (
              <div className="flex h-40 flex-col items-center justify-center gap-1.5 text-center text-xs text-slate-500">
                <ShieldCheck className="h-6 w-6 text-emerald-400" />
                <span>当前筛选范围内未发现异常红线</span>
              </div>
            ) : (
              filteredOverlays.map((ov) => {
                const selected = selectedOverlay?.id === ov.id;
                const badgeCls =
                  ov.severity === "ERROR"
                    ? "bg-rose-500/15 text-rose-400 border-rose-500/30"
                    : ov.severity === "WARN"
                      ? "bg-amber-500/15 text-amber-400 border-amber-500/30"
                      : "bg-sky-500/15 text-sky-400 border-sky-500/30";
                return (
                  <button
                    key={ov.id}
                    type="button"
                    onClick={() => onSelectOverlay(ov)}
                    className={`w-full rounded-xl border p-2.5 text-left transition ${
                      selected
                        ? "border-amber-400 bg-amber-400/10"
                        : "border-slate-200 bg-slate-50/70 hover:border-slate-300 dark:border-slate-800 dark:bg-slate-900/60 dark:hover:border-slate-700"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${badgeCls}`}
                      >
                        {ov.module} · {ov.severity}
                      </span>
                      {ov.x !== null && ov.y !== null && (
                        <span className="inline-flex items-center gap-1 font-mono text-[10px] text-slate-500">
                          <Crosshair className="h-3 w-3" />
                          {ov.x.toFixed(0)}, {ov.y.toFixed(0)}
                        </span>
                      )}
                    </div>
                    <div className="mt-1 text-xs font-semibold text-slate-800 dark:text-slate-100">
                      {ov.title}
                    </div>
                    <div className="mt-0.5 text-[11px] leading-relaxed text-slate-500 dark:text-slate-400">
                      {ov.detail}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Tab 2: Tune & Optimize */}
      {tab === "tune" && (
        <div className="flex-1 space-y-4 overflow-y-auto p-3.5">
          {/* Action selector */}
          <div className="grid grid-cols-3 gap-1 rounded-xl border border-slate-200 bg-slate-50 p-1 dark:border-slate-800 dark:bg-slate-900">
            {(
              [
                ["silkscreen", "M1 丝印重排"],
                ["pin-labels", "M1 排针标脚"],
                ["chamfer", "M2 45°倒角"],
              ] as const
            ).map(([cmd, label]) => (
              <button
                key={cmd}
                type="button"
                onClick={() => {
                  setOptCommand(cmd);
                  setConfirmApplyOpen(false);
                }}
                className={`rounded-lg py-1.5 text-[11px] font-medium transition ${
                  optCommand === cmd
                    ? "bg-amber-400 text-slate-950 shadow-sm"
                    : "text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          {/* Parameters */}
          <div className="space-y-3 rounded-xl border border-slate-200 bg-slate-50/70 p-3 dark:border-slate-800 dark:bg-slate-900/60">
            {optCommand === "silkscreen" && (
              <>
                <SliderField
                  label="焊盘安全间距 (mil)"
                  value={padMarginMil}
                  min={0.5}
                  max={8}
                  step={0.5}
                  onChange={setPadMarginMil}
                />
                <SliderField
                  label="丝印互距 (mil)"
                  value={silkMarginMil}
                  min={0.5}
                  max={8}
                  step={0.5}
                  onChange={setSilkMarginMil}
                />
                <SliderField
                  label="板框内缩 (mil)"
                  value={boardMarginMil}
                  min={2}
                  max={20}
                  step={1}
                  onChange={setBoardMarginMil}
                />
                <SliderField
                  label="最小可读字高 (mil)"
                  value={minFontMil}
                  min={24}
                  max={48}
                  step={0.5}
                  onChange={setMinFontMil}
                />
                <SliderField
                  label="最小线宽 (mil)"
                  value={minStrokeMil}
                  min={4}
                  max={10}
                  step={0.5}
                  onChange={setMinStrokeMil}
                />
                <label className="flex items-center justify-between text-xs text-slate-700 dark:text-slate-300">
                  <span>全局重排全部可动位号</span>
                  <input
                    type="checkbox"
                    checked={repackAll}
                    onChange={(e) => setRepackAll(e.target.checked)}
                    className="accent-amber-400"
                  />
                </label>
                <label className="flex items-center justify-between text-xs text-slate-700 dark:text-slate-300">
                  <span>拥挤区自适应微缩字号兜底</span>
                  <input
                    type="checkbox"
                    checked={allowFontShrink}
                    onChange={(e) => setAllowFontShrink(e.target.checked)}
                    className="accent-amber-400"
                  />
                </label>
              </>
            )}

            {optCommand === "pin-labels" && (
              <>
                <SliderField
                  label="标脚目标字高 (mil)"
                  value={pinFontMil}
                  min={24}
                  max={48}
                  step={0.5}
                  onChange={setPinFontMil}
                />
                <SliderField
                  label="标脚线宽 (mil)"
                  value={pinStrokeMil}
                  min={4}
                  max={10}
                  step={0.5}
                  onChange={setPinStrokeMil}
                />
                <SliderField
                  label="焊盘安全间距 (mil)"
                  value={padMarginMil}
                  min={0.5}
                  max={8}
                  step={0.5}
                  onChange={setPadMarginMil}
                />
                <SliderField
                  label="板框内缩 (mil)"
                  value={boardMarginMil}
                  min={2}
                  max={20}
                  step={1}
                  onChange={setBoardMarginMil}
                />
                <div>
                  <label className="mb-1 block text-[11px] text-slate-500">
                    限定位号（可选，逗号分隔，如 H1,J2）
                  </label>
                  <input
                    type="text"
                    value={pinDesignators}
                    onChange={(e) => setPinDesignators(e.target.value)}
                    placeholder="留空则自动扫描全部排针/接口"
                    className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs outline-none focus:border-amber-400 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-100"
                  />
                </div>
              </>
            )}

            {optCommand === "chamfer" && (
              <>
                <SliderField
                  label="异网安全间距门槛 (mil)"
                  value={minClearanceMil}
                  min={3}
                  max={15}
                  step={0.5}
                  onChange={setMinClearanceMil}
                />
                <SliderField
                  label="最小可接受切边 (mil)"
                  value={minChamferMil}
                  min={2}
                  max={15}
                  step={0.5}
                  onChange={setMinChamferMil}
                />
                <label className="flex items-center justify-between text-xs text-slate-700 dark:text-slate-300">
                  <span>仅修复直角 (82°–95°)，跳过锐角</span>
                  <input
                    type="checkbox"
                    checked={rightAngleOnly}
                    onChange={(e) => setRightAngleOnly(e.target.checked)}
                    className="accent-amber-400"
                  />
                </label>
              </>
            )}
          </div>

          {/* Preview & Apply buttons */}
          <div className="space-y-2">
            <button
              type="button"
              disabled={!projectLoaded || busy}
              onClick={() => onRunPreview(optCommand, currentOptions())}
              className="flex w-full items-center justify-center gap-2 rounded-xl bg-amber-400 px-3 py-2 text-xs font-semibold text-slate-950 shadow transition hover:bg-amber-300 disabled:opacity-45"
            >
              {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
              预演对比（Dry-Run · 0.1s 出拉杆对比）
            </button>

            {!confirmApplyOpen ? (
              <button
                type="button"
                disabled={!projectLoaded || busy}
                onClick={() => setConfirmApplyOpen(true)}
                className="flex w-full items-center justify-center gap-2 rounded-xl border border-emerald-500/50 bg-emerald-500/10 px-3 py-2 text-xs font-semibold text-emerald-500 transition hover:bg-emerald-500/20 disabled:opacity-45"
              >
                <ShieldCheck className="h-4 w-4" />
                安全写回磁盘（.epcb2 快照 + 校验门禁）
              </button>
            ) : (
              <div className="space-y-2 rounded-xl border border-emerald-500/40 bg-emerald-500/10 p-3 text-xs">
                <p className="text-slate-700 dark:text-slate-200">
                  写回前将自动保存 `.epcb2.bak` 快照，并在写后运行 `lceda-pro format validate` 校验（失败自动回滚）。确认写入？
                </p>
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={async () => {
                      setConfirmApplyOpen(false);
                      await onRunApply(optCommand, currentOptions());
                    }}
                    className="flex-1 rounded-lg bg-emerald-500 py-1.5 font-semibold text-slate-950 hover:bg-emerald-400"
                  >
                    确认写回
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirmApplyOpen(false)}
                    className="rounded-lg border border-slate-600 px-3 py-1.5 text-slate-300"
                  >
                    取消
                  </button>
                </div>
              </div>
            )}
          </div>

          {/* Preview summary card */}
          {lastPreview && (
            <div className="space-y-1.5 rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between font-semibold text-emerald-400">
                <span>预演完成 ({lastPreview.command})</span>
                <span className="font-mono text-[11px]">{lastPreview.elapsed_ms} ms</span>
              </div>
              <div className="grid grid-cols-2 gap-1.5 text-[11px] text-slate-400">
                <div>挪动位号：{lastPreview.diff_meta.summary.moved_count}</div>
                <div>新增标脚：{lastPreview.diff_meta.summary.added_strings_count}</div>
                <div>缩短走线：{lastPreview.diff_meta.summary.modified_tracks_count}</div>
                <div>新增倒角：{lastPreview.diff_meta.summary.added_tracks_count}</div>
              </div>
              {lastPreview.summary && "before_conflicts" in lastPreview.summary && (
                <div className="rounded-lg bg-slate-950/60 px-2.5 py-1.5 font-mono text-[11px] text-slate-200">
                  冲突：{String(lastPreview.summary.before_conflicts)} →{" "}
                  <span className="font-bold text-emerald-400">
                    {String(lastPreview.summary.after_conflicts)}
                  </span>{" "}
                  (下降 {String(lastPreview.summary.conflict_reduction_pct)}%)
                </div>
              )}
            </div>
          )}

          {/* Writeback warnings / result */}
          {lastApply && (
            <div className="space-y-2 rounded-xl border border-emerald-500/40 bg-emerald-500/5 p-3 text-xs">
              <div className="flex items-center gap-1.5 font-semibold text-emerald-400">
                <Check className="h-4 w-4" />
                磁盘写回成功 · 快照时间线已更新 ({lastApply.elapsed_ms} ms)
              </div>
              {lastApply.warnings.map((w, idx) => (
                <div
                  key={idx}
                  className="flex items-start gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 p-2 text-[11px] text-amber-300"
                >
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>{w}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Tab 3: AI Copilot */}
      {tab === "ai" && (
        <div className="flex flex-1 flex-col overflow-hidden">
          <div className="space-y-2 border-b border-slate-200 p-3 dark:border-slate-800">
            <div className="flex items-center gap-2">
              <select
                aria-label="选择大模型"
                value={selectedModel}
                onChange={(e) => onSelectModel(e.target.value)}
                className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 text-xs outline-none dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
              >
                {models.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.label} {m.configured ? "✓" : "(需Key)"}
                  </option>
                ))}
              </select>
              <select
                aria-label="改板建议模块"
                value={adviseFocus}
                onChange={(e) => setAdviseFocus(e.target.value as "M2" | "M3" | "M4" | "M5")}
                className="rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 text-xs outline-none dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
              >
                <option value="M2">M2 拐角</option>
                <option value="M3">M3 去耦</option>
                <option value="M4">M4 差分</option>
                <option value="M5">M5 地平面</option>
              </select>
            </div>
            <button
              type="button"
              disabled={!projectLoaded || busy}
              onClick={handleAdvise}
              className="flex w-full items-center justify-center gap-1.5 rounded-lg bg-sky-500/15 py-1.5 text-xs font-semibold text-sky-400 transition hover:bg-sky-500/25 disabled:opacity-45"
            >
              <Sparkles className="h-3.5 w-3.5" />
              基于真实体检数据生成 {adviseFocus} 改板方案
            </button>
          </div>

          <div className="flex-1 space-y-2.5 overflow-y-auto p-3">
            {chatHistory.map((m) => (
              <div
                key={m.id}
                className={`rounded-xl p-2.5 text-xs leading-relaxed ${
                  m.role === "user"
                    ? "ml-6 bg-amber-400/15 text-slate-900 dark:text-amber-100"
                    : "mr-3 border border-slate-200 bg-slate-50 text-slate-700 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
                }`}
              >
                {m.meta && (
                  <div className="mb-1 text-[10px] font-medium text-slate-500">{m.meta}</div>
                )}
                <div className="whitespace-pre-wrap">{m.content}</div>
              </div>
            ))}
          </div>

          <form
            onSubmit={handleChatSubmit}
            className="flex items-center gap-1.5 border-t border-slate-200 p-2.5 dark:border-slate-800"
          >
            <input
              type="text"
              value={chatInput}
              onChange={(e) => setChatInput(e.target.value)}
              placeholder="输入问题或 /audit /silkscreen ..."
              className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs outline-none focus:border-amber-400 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-100"
            />
            <button
              type="submit"
              disabled={busy || !chatInput.trim()}
              className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-amber-400 text-slate-950 transition hover:bg-amber-300 disabled:opacity-45"
            >
              <ChevronRight className="h-4 w-4" />
            </button>
          </form>
        </div>
      )}
    </aside>
  );
};

interface SliderFieldProps {
  label: string;
  value: number;
  min: number;
  max: number;
  step: number;
  onChange: (val: number) => void;
}

const SliderField: React.FC<SliderFieldProps> = ({
  label,
  value,
  min,
  max,
  step,
  onChange,
}) => (
  <div>
    <div className="mb-1 flex items-center justify-between text-[11px] text-slate-600 dark:text-slate-300">
      <span>{label}</span>
      <span className="font-mono font-semibold text-amber-500 dark:text-amber-300">{value}</span>
    </div>
    <input
      type="range"
      min={min}
      max={max}
      step={step}
      value={value}
      onChange={(e) => onChange(Number(e.target.value))}
      className="w-full accent-amber-400"
    />
  </div>
);

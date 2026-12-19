import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Check,
  ChevronRight,
  Clock,
  Crosshair,
  Eye,
  EyeOff,
  FileCode2,
  Folder,
  FolderOpen,
  Link2,
  Loader2,
  LocateFixed,
  Play,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Trash2,
  UploadCloud,
} from "lucide-react";
import { studioApi } from "../api/client";
import { AuditLogPanel } from "./AuditLogPanel";
import { LiveSyncPanel } from "./LiveSyncPanel";
import { RepairModeControls } from "./RepairModeControls";
import { buildSelectiveOptions } from "../lib/repairOptions";
import { T7ToolsPanel } from "./T7ToolsPanel";
import { evidenceFor, groupCrossings } from "../review";
import { copperLayerColor, copperLayerDisplayName } from "../lib/copperLayers";
import type {
  ApplyResponse,
  BoardAudit,
  ChatMessage,
  ChatPendingAction,
  DiffView,
  FindingCollectionResponse,
  FocusDiagnosis,
  LayerVisibility,
  LiveLinkState,
  LivePush,
  LiveSyncStatusResponse,
  ModelVendor,
  ModuleId,
  OptCommand,
  OverlayItem,
  PreviewResponse,
  ProjectEntry,
  RailTab,
  RepairSettings,
  RecommendationItem,
  SelectiveBatchItem,
  SnapshotItem,
  StudioCopperLayer,
} from "../types/studio";

interface ContextDrawerProps {
  open: boolean;
  activeTab: RailTab;
  projectName: string;
  pcbTitle: string;
  // Workspace
  projects: ProjectEntry[];
  selectedProject: string;
  onSelectProject: (path: string) => void;
  onOpenFolder: () => void;
  onAddProjectPath: (path: string) => Promise<void>;
  onImportFiles: (files: FileList | null) => void;
  snapshots: SnapshotItem[];
  selectedSnapshot: string | null;
  onSelectSnapshot: (id: string | null) => void;
  onRestoreSnapshot?: (id: string) => Promise<boolean>;
  pcbTitles: string[];
  pcbIndex: number;
  onSelectPcbIndex: (idx: number) => void;
  // Audit
  audit: BoardAudit | null;
  findings?: FindingCollectionResponse | null;
  selectedFindingIds?: string[];
  onToggleFindingId?: (findingId: string) => void;
  onSelectAllFixableFindings?: () => void;
  onClearFindingIds?: () => void;
  overlays: OverlayItem[];
  activeModule: ModuleId;
  onChangeActiveModule: (mod: ModuleId) => void;
  selectedOverlay: OverlayItem | null;
  onSelectOverlay: (ov: OverlayItem) => void;
  // Optimize
  optCommand: OptCommand;
  onChangeOptCommand: (cmd: OptCommand) => void;
  onRunPreview: (
    command: OptCommand,
    options: Record<string, unknown>
  ) => Promise<PreviewResponse | null>;
  onRunApply: (
    command: OptCommand,
    options: Record<string, unknown>
  ) => Promise<ApplyResponse | null>;
  lastPreview: PreviewResponse | null;
  lastApply: ApplyResponse | null;
  // Layers
  copperLayers?: StudioCopperLayer[];
  layers: LayerVisibility;
  onChangeLayers: (next: LayerVisibility) => void;
  // AI & Report
  models: ModelVendor[];
  selectedModel: string;
  onSelectModel: (id: string) => void;
  neverAutoSwitchCloud: boolean;
  onChangeNeverAutoSwitchCloud: (next: boolean) => void;
  adviseFocus: "M2" | "M3" | "M4" | "M5";
  onChangeAdviseFocus: (focus: "M2" | "M3" | "M4" | "M5") => void;
  chatHistory: ChatMessage[];
  diagnosis: FocusDiagnosis | null;
  onAdviseInChat: (focus: "M2" | "M3" | "M4" | "M5") => Promise<void>;
  onChatPrompt: (msg: string) => Promise<void>;
  onApplyChatAction: (messageId: string, action: ChatPendingAction) => Promise<void>;
  onShowChatPreview: (preview: PreviewResponse) => void;
  onGenerateReport: () => void;
  onQuickRecommendation: (rec: RecommendationItem) => void;
  validateNotice?: string | null;
  onStartDemo?: () => void;
  repairSettings: RepairSettings;
  onChangeRepairSettings: (next: RepairSettings) => void;
  permissionSessionId: string;
  busy: boolean;
  projectLoaded: boolean;
  liveSyncStatus?: LiveSyncStatusResponse | null;
  liveSyncBusy?: boolean;
  onRefreshLiveSync?: () => void;
  onLoadLiveCanvas?: (projectId: string) => void;
  onRequestLiveCapture?: () => void;
}

const LAYER_ITEMS: Array<{
  key: "board" | "tracksAndPours" | "pads" | "vias" | "footprintOutlines" | "silkscreen" | "overlays";
  label: string;
  color: string;
}> = [
  { key: "board", label: "板框与禁布区", color: "#94a3b8" },
  { key: "tracksAndPours", label: "走线与铺铜（全部铜层）", color: "#06b6d4" },
  { key: "pads", label: "焊盘 (SMD/THT)", color: "#f87171" },
  { key: "vias", label: "过孔 (Via)", color: "#34d399" },
  { key: "footprintOutlines", label: "封装外框", color: "#cbd5e1" },
  { key: "silkscreen", label: "丝印位号与标脚", color: "#FFCC00" },
  { key: "overlays", label: "M1–M5 红线标注", color: "#fb7185" },
];

const DIFF_STATUS_STYLE: Record<string, string> = {
  APPLIED_VERIFIED: "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400",
  APPLIED_UNVERIFIED: "bg-sky-500/15 text-sky-600 dark:text-sky-400",
  APPLIED: "bg-sky-500/15 text-sky-600 dark:text-sky-400",
  PREVIEW: "bg-black/[0.06] text-zinc-600 dark:bg-white/[0.08] dark:text-zinc-300",
  FAILED: "bg-red-500/15 text-red-600 dark:text-red-400",
  BLOCKED: "bg-amber-500/15 text-amber-600 dark:text-amber-300",
  SKIPPED: "bg-black/[0.06] text-zinc-500 dark:bg-white/[0.08] dark:text-zinc-400",
  MIXED: "bg-amber-500/15 text-amber-600 dark:text-amber-300",
  UNKNOWN: "bg-black/[0.06] text-zinc-500 dark:bg-white/[0.08] dark:text-zinc-400",
};

const DIFF_KIND_LABEL: Record<string, string> = {
  moved: "移动",
  modified: "修改",
  added: "新增",
};

/** Provenance diff view (ECO Diff 视图): renders exactly the ops the
 * repair pipeline logged. Before/after values come from the log itself;
 * nothing is inferred from two board states. The coverage note is
 * rendered from the view's own `coverage` field, not hard-coded here. */
function DiffViewPanel({ view }: { view: DiffView }) {
  const s = view.summary;
  return (
    <div className="space-y-2 rounded-xl border border-black/[0.08] bg-black/[0.03] p-3 text-xs dark:border-white/[0.08] dark:bg-white/[0.04]">
      <div className="flex items-center justify-between font-medium text-zinc-900 dark:text-zinc-100">
        <span>
          Diff 视图
          {view.mode === "preview" ? " · 预演" : view.mode === "applied" ? " · 已写回" : " · 选择性修复"}
        </span>
        <span className="font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
          {s.total_ops} 条操作
        </span>
      </div>
      <div className="grid grid-cols-4 gap-1 text-center text-[11px] text-zinc-600 dark:text-zinc-400">
        <div>移动 {s.moved}</div>
        <div>修改 {s.modified}</div>
        <div>新增 {s.added}</div>
        <div>删除 {s.removed}</div>
      </div>
      {view.groups.map((g, gi) => (
        <div key={gi} className="space-y-1 rounded-lg bg-black/[0.04] p-2 dark:bg-black/35">
          <div className="flex items-center justify-between gap-2">
            <span className="min-w-0 truncate font-medium text-zinc-800 dark:text-zinc-200">
              {g.kind === "finding"
                ? `${g.module ?? ""} ${g.rule ?? ""} · ${g.title ?? ""}`
                : g.kind === "command"
                  ? `${g.label ?? g.command ?? ""}（批次）`
                  : (g.title ?? "未知 finding")}
            </span>
            <span
              className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium ${
                DIFF_STATUS_STYLE[g.status] ?? DIFF_STATUS_STYLE.UNKNOWN
              }`}
            >
              {g.status}
            </span>
          </div>
          {g.finding_id && (
            <div className="truncate font-mono text-[10px] text-zinc-500 dark:text-zinc-400">
              {g.finding_id}
            </div>
          )}
          {g.entries.length === 0 ? (
            <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
              无操作记录{g.status_detail ? ` — ${g.status_detail}` : ""}
            </div>
          ) : (
            g.entries.map((e, ei) => (
              <div
                key={ei}
                className="flex items-start gap-1.5 text-[11px] text-zinc-700 dark:text-zinc-300"
              >
                <span className="shrink-0 rounded bg-black/[0.06] px-1 py-0.5 font-medium dark:bg-white/[0.08]">
                  {DIFF_KIND_LABEL[e.kind] ?? e.kind}
                </span>
                <span className="min-w-0 flex-1 break-words">{e.detail}</span>
                {e.status !== "PREVIEW" && e.status !== "APPLIED" && (
                  <span
                    className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium ${
                      DIFF_STATUS_STYLE[e.status] ?? DIFF_STATUS_STYLE.UNKNOWN
                    }`}
                  >
                    {e.status}
                  </span>
                )}
              </div>
            ))
          )}
        </div>
      ))}
      {view.unrendered_keys.length > 0 && (
        <div className="text-[11px] text-amber-700 dark:text-amber-300">
          日志中有未渲染的操作类型：{view.unrendered_keys.join(", ")}
        </div>
      )}
      {view.unrenderable.length > 0 && (
        <div className="text-[11px] text-amber-700 dark:text-amber-300">
          {view.unrenderable.length} 条操作无法解析，已保留在记录中
        </div>
      )}
      <p className="text-[11px] leading-relaxed text-zinc-500 dark:text-zinc-400">
        {view.coverage.covers}。{view.coverage.not_covered}
      </p>
    </div>
  );
}

export const ContextDrawer: React.FC<ContextDrawerProps> = ({
  open,
  activeTab,
  projectName,
  pcbTitle,
  projects,
  selectedProject,
  onSelectProject,
  onOpenFolder,
  onAddProjectPath,
  onImportFiles,
  snapshots,
  selectedSnapshot,
  onSelectSnapshot,
  onRestoreSnapshot,
  pcbTitles,
  pcbIndex,
  onSelectPcbIndex,
  audit,
  findings = null,
  selectedFindingIds = [],
  onToggleFindingId,
  onSelectAllFixableFindings,
  onClearFindingIds,
  overlays,
  activeModule,
  onChangeActiveModule,
  selectedOverlay,
  onSelectOverlay,
  optCommand,
  onChangeOptCommand,
  onRunPreview,
  onRunApply,
  lastPreview,
  lastApply,
  copperLayers = [],
  layers,
  onChangeLayers,
  models,
  selectedModel,
  onSelectModel,
  neverAutoSwitchCloud,
  onChangeNeverAutoSwitchCloud,
  adviseFocus,
  onChangeAdviseFocus,
  chatHistory,
  diagnosis,
  onAdviseInChat,
  onChatPrompt,
  onApplyChatAction,
  onShowChatPreview,
  onGenerateReport,
  onQuickRecommendation,
  validateNotice,
  onStartDemo,
  repairSettings,
  onChangeRepairSettings,
  permissionSessionId,
  busy,
  projectLoaded,
  liveSyncStatus = null,
  liveSyncBusy = false,
  onRefreshLiveSync,
  onLoadLiveCanvas,
  onRequestLiveCapture,
}) => {
  const [pathInput, setPathInput] = useState("");
  const [pathError, setPathError] = useState("");
  const [confirmRestoreSnapId, setConfirmRestoreSnapId] = useState<string | null>(null);
  const [restoringSnapId, setRestoringSnapId] = useState<string | null>(null);
  const [severityFilter, setSeverityFilter] = useState<"ALL" | "ERROR" | "WARN">("ALL");
  const [groupSplits, setGroupSplits] = useState(true);
  const [alertClassFilter, setAlertClassFilter] = useState<"ALL" | "A" | "B" | "C" | "D">("ALL");
  const [verdictFilter, setVerdictFilter] = useState<"ALL" | "FAIL" | "REVIEW" | "UNKNOWN">("ALL");

  // Optimize parameters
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

  const [maxGndViaMm, setMaxGndViaMm] = useState(3.0);
  const [maxViaOffsetMm, setMaxViaOffsetMm] = useState(1.6);
  const [viaBoardMarginMil, setViaBoardMarginMil] = useState(15.0);
  const [includePowerModules, setIncludePowerModules] = useState(true);

  const [confirmApplyOpen, setConfirmApplyOpen] = useState(false);
  const [confirmSelectiveApplyOpen, setConfirmSelectiveApplyOpen] = useState(false);

  const [chatInput, setChatInput] = useState("");
  const chatEnd = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (activeTab === "ai") chatEnd.current?.scrollIntoView({ block: "end" });
  }, [chatHistory, activeTab]);

  const filteredOverlays = useMemo(() => {
    return overlays.filter((o) => {
      if (activeModule !== "ALL" && o.module !== activeModule) return false;
      if (severityFilter !== "ALL" && o.severity !== severityFilter) return false;
      if (alertClassFilter !== "ALL" && o.alert_class !== alertClassFilter) return false;
      if (verdictFilter !== "ALL" && o.verdict !== verdictFilter) return false;
      return true;
    });
  }, [overlays, activeModule, severityFilter, alertClassFilter, verdictFilter]);
  const verdictCounts = useMemo(() => {
    const counts = { FAIL: 0, REVIEW: 0, UNKNOWN: 0 };
    for (const o of overlays) {
      if (o.verdict === "FAIL" || o.verdict === "REVIEW" || o.verdict === "UNKNOWN") {
        counts[o.verdict] += 1;
      }
    }
    return counts;
  }, [overlays]);
  const reviewGroups = useMemo(() => groupSplits ? groupCrossings(filteredOverlays)
    : filteredOverlays.map((item) => [item]), [groupSplits, filteredOverlays]);

  const locateEvidence = (item: OverlayItem) => {
    if (!layers.overlays) onChangeLayers({ ...layers, overlays: true });
    if (activeModule !== "ALL" && activeModule !== item.module) onChangeActiveModule(item.module);
    onSelectOverlay(item);
  };

  const handleAddPath = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pathInput.trim()) return;
    setPathError("");
    try {
      await onAddProjectPath(pathInput.trim());
      setPathInput("");
    } catch (err) {
      setPathError(err instanceof Error ? err.message : String(err));
    }
  };

  const fixableOverlayCount = useMemo(() => {
    const uniq = new Set<string>();
    for (const o of overlays) {
      if (o.fixable && o.finding_id) uniq.add(o.finding_id);
    }
    return findings?.fixable_total ?? uniq.size;
  }, [overlays, findings]);

  const { options: selectiveOpts, candidatePool: selectiveCandidatePool } =
    buildSelectiveOptions(repairSettings, permissionSessionId, selectedFindingIds);
  const selectiveCanPreview =
    projectLoaded && !busy &&
    (selectedFindingIds.length > 0 || selectiveCandidatePool);
  const selectivePreviewReady =
    projectLoaded &&
    !busy &&
    repairSettings.permissionMode !== "read_only" &&
    lastPreview?.command === "selective-fix" &&
    !selectedProject.startsWith("live:");
  const selectiveOptions = (): Record<string, unknown> => selectiveOpts;

  const currentOptions = (): Record<string, unknown> => {
    if (optCommand === "selective-fix") {
      return selectiveOptions();
    }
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
    if (optCommand === "gnd-vias") {
      return {
        max_gnd_via_mm: maxGndViaMm,
        max_offset_mm: maxViaOffsetMm,
        min_clearance_mil: minClearanceMil,
        board_margin_mil: viaBoardMarginMil,
        include_power_modules: includePowerModules,
      };
    }
    return {
      min_clearance_mil: minClearanceMil,
      min_chamfer_mil: minChamferMil,
      right_angle_only: rightAngleOnly,
    };
  };

  const handleChatSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const msg = chatInput.trim();
    if (!msg || busy) return;
    setChatInput("");
    await onChatPrompt(msg);
  };

  const m1 = audit?.M1_silkscreen_audit;
  const m2 = audit?.M2_right_acute_angles;
  const m3 = audit?.M3_decoupling_audit;
  const diffWarnings = audit?.M4_diff_pairs.filter((d) => d.status !== "OK" || d.coupling?.coupling_status === "WARN").length;
  const m5 = audit?.M5_ground_system;

  const cards: Array<{ id: ModuleId; label: string; value: string; warn: boolean }> = [
    { id: "M1", label: "丝印", value: m1 ? `${m1.total_conflict_count}` : "-", warn: Boolean(m1 && m1.total_conflict_count > 0) },
    { id: "M2", label: "拐角", value: m2 ? `${m2.total}` : "-", warn: Boolean(m2 && m2.total > 0) },
    { id: "M3", label: "去耦", value: m3 ? `${m3.issue_count}` : "-", warn: Boolean(m3 && m3.issue_count > 0) },
    { id: "M4", label: "差分", value: String(diffWarnings ?? "-"), warn: Boolean(diffWarnings) },
    { id: "M5", label: "地网", value: m5 ? `${m5.issue_count}` : "-", warn: Boolean(m5 && m5.issue_count > 0) },
  ];

  const recommendations = Array.isArray(audit?.recommendations) ? audit.recommendations : [];

  return (
    <div
      aria-hidden={!open}
      className={`flex h-full w-[308px] flex-col overflow-hidden rounded-r-2xl border-l border-black/[0.07] dark:border-white/[0.08] ${
        open ? "" : "pointer-events-none"
      }`}
    >
      {/* Compact drawer context strip (replaces removed TopBar breadcrumb) */}
      <div className="flex h-10 shrink-0 items-center justify-between border-b border-black/[0.06] px-3.5 dark:border-white/[0.07]">
        <div className="flex min-w-0 items-center gap-1.5 text-xs">
          <span className="font-semibold tracking-tight text-zinc-900 dark:text-zinc-100">
            LayoutPolish
          </span>
          {projectName && (
            <>
              <ChevronRight className="h-3 w-3 shrink-0 text-zinc-400" />
              <span className="truncate text-zinc-600 dark:text-zinc-300">{projectName}</span>
            </>
          )}
        </div>
        {pcbTitle && (
          <span className="ml-2 shrink-0 rounded-md bg-black/[0.06] px-1.5 py-0.5 font-mono text-[10px] text-zinc-700 dark:bg-white/[0.09] dark:text-zinc-300">
            {pcbTitle}
          </span>
        )}
      </div>

      {/* Tab 1: Workspace */}
      {activeTab === "workspace" && (
        <div className="flex-1 space-y-5 overflow-y-auto p-3.5">
          <div>
            <div className="mb-2 flex items-center justify-between px-1">
              <span className="text-[11px] font-medium text-zinc-500 dark:text-zinc-400">工作区</span>
              <button
                type="button"
                onClick={onOpenFolder}
                className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-zinc-600 transition hover:bg-black/[0.06] hover:text-zinc-950 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
              >
                <FolderOpen className="h-3 w-3" />
                打开目录
              </button>
            </div>

            <div className="space-y-0.5">
              {projects.map((p) => {
                const active = p.path === selectedProject;
                return (
                  <div key={p.path}>
                    <button
                      type="button"
                      onClick={() => onSelectProject(p.path)}
                      className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left text-[13px] transition ${
                        active
                          ? "bg-black/[0.08] font-medium text-zinc-950 dark:bg-white/[0.11] dark:text-zinc-50"
                          : "text-zinc-700 hover:bg-black/[0.045] hover:text-zinc-950 dark:text-zinc-300 dark:hover:bg-white/[0.06] dark:hover:text-zinc-100"
                      }`}
                    >
                      <span className="flex min-w-0 items-center gap-2">
                        <Folder className="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
                        <span className="truncate">{p.name}</span>
                      </span>
                      <span className="ml-2 shrink-0 text-[10px] text-zinc-500 dark:text-zinc-400">
                        {p.source}
                      </span>
                    </button>

                    {/* Multi-PCB sub-items */}
                    {active && pcbTitles.length > 1 && (
                      <div className="ml-6 mt-1 space-y-0.5 border-l border-black/[0.1] pl-2 dark:border-white/[0.1]">
                        {pcbTitles.map((title, idx) => (
                          <button
                            key={`${title}-${idx}`}
                            type="button"
                            onClick={() => onSelectPcbIndex(idx)}
                            className={`block w-full rounded-md px-2 py-1 text-left text-xs transition ${
                              idx === pcbIndex
                                ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-950"
                                : "text-zinc-600 hover:bg-black/[0.05] dark:text-zinc-400 dark:hover:bg-white/[0.07]"
                            }`}
                          >
                            {title}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          {/* Quiet dropzone + manual path */}
          <div className="space-y-2 border-t border-black/[0.06] pt-4 dark:border-white/[0.07]">
            <label className="flex cursor-pointer items-center gap-2.5 rounded-xl border border-dashed border-black/[0.18] bg-black/[0.03] px-3 py-2.5 transition hover:border-black/[0.35] dark:border-white/[0.16] dark:bg-white/[0.04] dark:hover:border-white/[0.3]">
              <UploadCloud className="h-4 w-4 shrink-0 text-zinc-500 dark:text-zinc-400" />
              <div className="min-w-0">
                <div className="text-xs font-medium text-zinc-800 dark:text-zinc-100">
                  导入或拖放 `.epro2`
                </div>
                <div className="text-[10px] text-zinc-500 dark:text-zinc-400">
                  自动解包并脱敏进入工作区
                </div>
              </div>
              <input
                type="file"
                accept=".epro2,.zip"
                className="hidden"
                onChange={(e) => onImportFiles(e.target.files)}
              />
            </label>

            <form onSubmit={handleAddPath} className="flex gap-1.5">
              <input
                type="text"
                value={pathInput}
                onChange={(e) => setPathInput(e.target.value)}
                placeholder="粘贴 .eprj3 路径回车挂载..."
                className="min-w-0 flex-1 rounded-lg border border-black/[0.1] bg-black/[0.035] px-2.5 py-1.5 text-xs outline-none focus:border-zinc-500 dark:border-white/[0.1] dark:bg-white/[0.05] dark:text-zinc-100"
              />
            </form>
            {pathError && <p className="text-[11px] text-rose-500">{pathError}</p>}
          </div>

          {/* Snapshot timeline */}
          <div className="border-t border-black/[0.06] pt-4 dark:border-white/[0.07]">
            <div className="mb-2 flex items-center justify-between px-1">
              <span className="text-[11px] font-medium text-zinc-500 dark:text-zinc-400">
                快照时间线 ({snapshots.length})
              </span>
              {selectedSnapshot && (
                <button
                  type="button"
                  onClick={() => onSelectSnapshot(null)}
                  className="text-[11px] font-medium text-zinc-700 underline dark:text-zinc-300"
                >
                  退出对比
                </button>
              )}
            </div>
            {snapshots.length === 0 ? (
              <p className="px-1 text-[11px] leading-relaxed text-zinc-500 dark:text-zinc-400">
                写回优化后将在此生成 `.epcb2.bak` 可对比快照。
              </p>
            ) : (
              <div className="space-y-1">
                {snapshots.map((snap) => {
                  const active = selectedSnapshot === snap.id;
                  const confirmingRestore = confirmRestoreSnapId === snap.id;
                  const restoring = restoringSnapId === snap.id;
                  return (
                    <div
                      key={snap.id}
                      className={`flex w-full items-center justify-between gap-1.5 rounded-lg px-2 py-1.5 text-xs transition ${
                        active
                          ? "bg-black/[0.08] font-medium text-zinc-950 dark:bg-white/[0.11] dark:text-zinc-50"
                          : "text-zinc-700 hover:bg-black/[0.045] dark:text-zinc-300 dark:hover:bg-white/[0.06]"
                      }`}
                    >
                      <button
                        type="button"
                        onClick={() => onSelectSnapshot(active ? null : snap.id)}
                        className="flex min-w-0 flex-1 items-center gap-2 text-left"
                      >
                        <Clock className="h-3.5 w-3.5 shrink-0 text-zinc-400" />
                        <span className="truncate">{snap.mtime_iso.replace("T", " ")}</span>
                        <span className="ml-auto shrink-0 font-mono text-[10px] text-zinc-500 dark:text-zinc-400">
                          {(snap.size_bytes / 1024).toFixed(0)}K
                        </span>
                      </button>
                      {onRestoreSnapshot && (
                        confirmingRestore ? (
                          <span className="flex shrink-0 items-center gap-1">
                            <button
                              type="button"
                              disabled={restoring || busy}
                              onClick={() => {
                                setRestoringSnapId(snap.id);
                                void onRestoreSnapshot(snap.id).finally(() => {
                                  setRestoringSnapId(null);
                                  setConfirmRestoreSnapId(null);
                                });
                              }}
                              className="rounded-md bg-amber-600 px-1.5 py-0.5 text-[10px] font-medium text-white transition hover:bg-amber-500 disabled:opacity-45"
                            >
                              {restoring ? "恢复中" : "确认恢复"}
                            </button>
                            <button
                              type="button"
                              disabled={restoring}
                              onClick={() => setConfirmRestoreSnapId(null)}
                              className="rounded-md px-1.5 py-0.5 text-[10px] text-zinc-500 hover:bg-black/[0.06] dark:text-zinc-400 dark:hover:bg-white/[0.08]"
                            >
                              取消
                            </button>
                          </span>
                        ) : (
                          <button
                            type="button"
                            disabled={busy}
                            title="从该快照安全恢复板卡（先建恢复前备份）"
                            onClick={() => setConfirmRestoreSnapId(snap.id)}
                            className="inline-flex shrink-0 items-center gap-0.5 rounded-md border border-black/[0.1] px-1.5 py-0.5 text-[10px] font-medium text-zinc-600 transition hover:bg-black/[0.06] disabled:opacity-45 dark:border-white/[0.12] dark:text-zinc-300 dark:hover:bg-white/[0.08]"
                          >
                            <RotateCcw className="h-2.5 w-2.5" />
                            恢复
                          </button>
                        )
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Live Sync 只读会话状态（加载/重抓）；写回在下方联动区走
              mailbox + 执行令牌 + 插件确认。 */}
          {onRefreshLiveSync && onLoadLiveCanvas && onRequestLiveCapture && (
            <LiveSyncPanel
              status={liveSyncStatus}
              busy={liveSyncBusy}
              activeProject={selectedProject}
              onRefresh={onRefreshLiveSync}
              onLoadLiveCanvas={onLoadLiveCanvas}
              onRequestCapture={onRequestLiveCapture}
            />
          )}

          {/* Live Canvas 联动（Studio Phase 2）：加载嘉立创推送的画布快照，
              并把预演结果应用回画布 / 在画布中定位告警。 */}
          <LiveCanvasLinkSection
            selectedProject={selectedProject}
            pcbTitle={pcbTitle}
            lastPreview={lastPreview}
            selectedOverlay={selectedOverlay}
            onSelectProject={onSelectProject}
          />
        </div>
      )}

      {/* Tab 2: Audit M1-M5 */}
      {activeTab === "audit" && (
        <div className="flex flex-1 flex-col overflow-hidden">
          <div className="border-b border-black/[0.06] p-3 dark:border-white/[0.07]">
            <div className="mb-2 flex items-center justify-between">
              <span className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                M1–M5 工程体检
              </span>
              <span className="text-[11px] text-zinc-500 dark:text-zinc-400">
                {groupSplits && `${reviewGroups.length} 组 · `}{filteredOverlays.length} 项
              </span>
            </div>
            <div className="grid grid-cols-5 gap-1">
              {cards.map((c) => {
                const active = activeModule === c.id;
                return (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => onChangeActiveModule(active ? "ALL" : c.id)}
                    className={`rounded-lg border py-1.5 text-center transition ${
                      active
                        ? "border-zinc-900 bg-zinc-900 text-white dark:border-zinc-100 dark:bg-zinc-100 dark:text-zinc-950"
                        : "border-black/[0.08] bg-black/[0.035] text-zinc-700 hover:border-black/[0.16] dark:border-white/[0.09] dark:bg-white/[0.05] dark:text-zinc-200"
                    }`}
                  >
                    <div className="text-[10px] opacity-75">{c.label}</div>
                    <div
                      className={`font-mono text-xs font-semibold ${
                        !active && c.warn ? "text-amber-500 dark:text-amber-400" : ""
                      }`}
                    >
                      {c.value}
                    </div>
                  </button>
                );
              })}
            </div>

            <div className="mt-2 flex items-center justify-between">
              <div className="flex gap-1">
                {(["ALL", "ERROR", "WARN"] as const).map((sev) => (
                  <button
                    key={sev}
                    type="button"
                    onClick={() => setSeverityFilter(sev)}
                    className={`rounded-md px-2 py-0.5 text-[11px] transition ${
                      severityFilter === sev
                        ? "bg-black/[0.09] font-medium text-zinc-950 dark:bg-white/[0.13] dark:text-white"
                        : "text-zinc-500 hover:bg-black/[0.05] dark:text-zinc-400 dark:hover:bg-white/[0.07]"
                    }`}
                  >
                    {sev === "ALL" ? "全部" : sev}
                  </button>
                ))}
              </div>
              <div className="flex gap-1">
                {(["ALL", "A", "B", "C", "D"] as const).map((cls) => (
                  <button key={cls} type="button" onClick={() => setAlertClassFilter(cls)}
                    className={`rounded-md px-2 py-0.5 text-[11px] transition ${alertClassFilter === cls ? "bg-black/[0.09] font-medium text-zinc-950 dark:bg-white/[0.13] dark:text-white" : "text-zinc-500 hover:bg-black/[0.05] dark:text-zinc-400 dark:hover:bg-white/[0.07]"}`}>
                    {cls === "ALL" ? "全类" : `${cls}类`}
                  </button>
                ))}
              </div>
              {activeModule !== "ALL" && (
                <button
                  type="button"
                  onClick={() => onChangeActiveModule("ALL")}
                  className="text-[11px] text-zinc-500 underline dark:text-zinc-400"
                >
                  显示全部
                </button>
              )}
            </div>

            <div className="mt-2 flex items-center justify-between">
              <div className="flex gap-1">
                {(["ALL", "FAIL", "REVIEW", "UNKNOWN"] as const).map((v) => (
                  <button key={v} type="button" onClick={() => setVerdictFilter(v)}
                    title={v === "FAIL" ? "已确认问题" : v === "REVIEW" ? "风险/建议，需人工判断" : v === "UNKNOWN" ? "信息不足，不可判定" : "全部判定"}
                    className={`rounded-md px-2 py-0.5 text-[11px] transition ${verdictFilter === v ? "bg-black/[0.09] font-medium text-zinc-950 dark:bg-white/[0.13] dark:text-white" : "text-zinc-500 hover:bg-black/[0.05] dark:text-zinc-400 dark:hover:bg-white/[0.07]"}`}>
                    {v === "ALL" ? "全判定" : `${v} ${verdictCounts[v]}`}
                  </button>
                ))}
              </div>
              <span className="text-[11px] text-zinc-500 dark:text-zinc-400">
                已确认 {verdictCounts.FAIL} · 待审 {verdictCounts.REVIEW} · 未知 {verdictCounts.UNKNOWN}
              </span>
            </div>

            <div className="mt-2.5">
              <RepairModeControls
                settings={repairSettings}
                onChange={onChangeRepairSettings}
                refreshKey={lastApply?.elapsed_ms ?? 0}
              />
            </div>
            <div className="mt-2.5 space-y-1.5 rounded-xl border border-black/[0.08] bg-black/[0.025] p-2 dark:border-white/[0.08] dark:bg-white/[0.03]">
              <div className="flex items-center justify-between text-[11px]">
                <span className="font-medium text-zinc-700 dark:text-zinc-200">
                  选择性修复 · 可修 {fixableOverlayCount} · 已选 {selectedFindingIds.length}
                  {selectiveCandidatePool ? " · 候选池=全部可修" : ""}
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={!projectLoaded || fixableOverlayCount === 0}
                    onClick={() => {
                      setConfirmSelectiveApplyOpen(false);
                      onSelectAllFixableFindings?.();
                    }}
                    className="text-zinc-600 underline disabled:opacity-40 dark:text-zinc-300"
                  >
                    全选可修
                  </button>
                  <button
                    type="button"
                    disabled={!projectLoaded || busy || fixableOverlayCount === 0}
                    onClick={() => onStartDemo?.()}
                    title="选中全部可修并 Dry-Run 预演；写回仍须在演示链中确认"
                    className="font-medium text-emerald-600 underline disabled:opacity-40 dark:text-emerald-400"
                  >
                    一键演示
                  </button>
                  {selectedFindingIds.length > 0 && (
                    <button
                      type="button"
                      onClick={() => {
                        setConfirmSelectiveApplyOpen(false);
                        onClearFindingIds?.();
                      }}
                      className="text-zinc-500 underline dark:text-zinc-400"
                    >
                      清空
                    </button>
                  )}
                </div>
              </div>
              <div className="flex gap-1.5">
                <button
                  type="button"
                  disabled={!selectiveCanPreview}
                  onClick={async () => {
                    setConfirmSelectiveApplyOpen(false);
                    await onRunPreview("selective-fix", selectiveOptions());
                  }}
                  className="flex flex-1 items-center justify-center gap-1 rounded-lg bg-zinc-900 px-2 py-1 text-[11px] font-medium text-white transition hover:bg-zinc-800 disabled:opacity-40 dark:bg-zinc-100 dark:text-zinc-950"
                >
                  <Play className="h-3 w-3" />
                  {selectiveCandidatePool
                    ? "预演候选池（全部可修）"
                    : `预演选中 (${selectedFindingIds.length})`}
                </button>
                {!confirmSelectiveApplyOpen ? (
                  <button
                    type="button"
                    disabled={!selectivePreviewReady}
                    onClick={() => setConfirmSelectiveApplyOpen(true)}
                    className="flex flex-1 items-center justify-center gap-1 rounded-lg border border-black/[0.12] bg-black/[0.03] px-2 py-1 text-[11px] font-medium text-zinc-800 transition hover:bg-black/[0.07] disabled:opacity-40 dark:border-white/[0.14] dark:bg-white/[0.05] dark:text-zinc-100"
                  >
                    <ShieldCheck className="h-3 w-3 text-emerald-500" />
                    应用选中
                  </button>
                ) : (
                  <div className="flex flex-1 gap-1">
                    <button
                      type="button"
                      disabled={busy}
                      onClick={async () => {
                        setConfirmSelectiveApplyOpen(false);
                        await onRunApply("selective-fix", selectiveOptions());
                      }}
                      className="flex-1 rounded-lg bg-emerald-600 px-2 py-1 text-[11px] font-medium text-white hover:bg-emerald-500"
                    >
                      确认写回
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmSelectiveApplyOpen(false)}
                      className="rounded-lg border border-black/[0.12] px-2 py-1 text-[11px] text-zinc-600 dark:border-white/[0.14] dark:text-zinc-300"
                    >
                      取消
                    </button>
                  </div>
                )}
              </div>
              {repairSettings.permissionMode === "read_only" && (
                <div className="text-[10px] text-amber-600 dark:text-amber-300">
                  只读模式：仅预演，零写；应用按钮已禁用（后端同样拒绝写回）。
                </div>
              )}
              {selectedProject.startsWith("live:") && lastPreview?.command === "selective-fix" && (
                <div className="text-[10px] text-amber-600 dark:text-amber-300">
                  当前为实时画布工程，请在「工作区 → 嘉立创画布联动」点击应用。
                </div>
              )}
            </div>
          </div>

          {(activeModule === "ALL" || activeModule === "M5") && Boolean(m5?.split_crossing_count) && (
            <label className="flex items-center gap-2 px-3 pt-2 text-[11px] text-zinc-600 dark:text-zinc-300">
              <input type="checkbox" checked={groupSplits} onChange={(e) => setGroupSplits(e.target.checked)} />
              合并同网络、同层的跨缝点
            </label>
          )}
          <div className="flex-1 space-y-1 overflow-y-auto p-2.5">
            {filteredOverlays.length === 0 ? (
              <div className="flex h-40 flex-col items-center justify-center gap-1.5 text-xs text-zinc-500 dark:text-zinc-400">
                <ShieldCheck className="h-5 w-5 text-emerald-500" />
                <span>当前范围无告警</span>
              </div>
            ) : (
              reviewGroups.map((group) => {
                const ov = group[0];
                if (group.length > 1) {
                  return (
                    <details key={ov.id} className="border-b border-black/10 py-1 dark:border-white/10">
                      <summary className="cursor-pointer break-words p-2 text-xs leading-relaxed">
                        <strong>{ov.net}</strong> · L{ov.layer_id} 参考 L{ov.ref_layer_id} · {group.length} 处跨缝
                        <div className="pl-3 text-[11px] text-zinc-500 dark:text-zinc-400">
                          {ov.from_ground} → {ov.to_ground || "空洞"} · 最大缝宽 {Math.max(...group.map((o) => o.gap_mm ?? 0))} mm
                        </div>
                      </summary>
                      {group.map((item) => (
                        <button key={item.id} type="button" onClick={() => locateEvidence(item)}
                          aria-pressed={selectedOverlay?.id === item.id}
                          className="w-full rounded-md p-2 text-left text-[11px] leading-relaxed hover:bg-black/5 aria-pressed:bg-amber-400/15 dark:hover:bg-white/10">
                          <Crosshair className="mr-1 inline h-3 w-3" />{item.x}, {item.y} mil · {item.gap_mm} mm · {item.alert_class} 类
                          <div className="break-words text-zinc-500 dark:text-zinc-400">{item.detail}</div>
                        </button>
                      ))}
                      <p className="px-2 pb-2 text-[10px] text-zinc-500">{ov.limitations?.join("；")}</p>
                    </details>
                  );
                }
                const selected = selectedOverlay?.id === ov.id;
                const fid = ov.finding_id ?? null;
                const canCheck = Boolean(ov.fixable && fid && onToggleFindingId);
                const checked = Boolean(fid && selectedFindingIds.includes(fid));
                return (
                  <div
                    key={ov.id}
                    className={`flex items-start gap-2 rounded-xl border p-2.5 transition ${
                      selected
                        ? "border-zinc-900 bg-black/[0.08] dark:border-zinc-300 dark:bg-white/[0.11]"
                        : "border-transparent bg-black/[0.03] hover:border-black/[0.1] dark:bg-white/[0.04] dark:hover:border-white/[0.1]"
                    }`}
                  >
                    {canCheck && fid && (
                      <input
                        type="checkbox"
                        checked={checked}
                        aria-label={`选择修复 ${ov.title}`}
                        onChange={() => {
                          setConfirmSelectiveApplyOpen(false);
                          onToggleFindingId?.(fid);
                        }}
                        className="mt-1 h-3.5 w-3.5 shrink-0 accent-zinc-900 dark:accent-zinc-100"
                      />
                    )}
                    <button
                      type="button"
                      onClick={() => locateEvidence(ov)}
                      className="min-w-0 flex-1 text-left"
                    >
                      <div className="flex items-center justify-between text-[10px] text-zinc-500 dark:text-zinc-400">
                        <span className="flex flex-wrap items-center gap-1.5 font-medium">
                          <span
                            className={`h-1.5 w-1.5 rounded-full ${
                              ov.severity === "ERROR"
                                ? "bg-rose-500"
                                : ov.severity === "WARN"
                                  ? "bg-amber-500"
                                  : "bg-sky-500"
                            }`}
                          />
                          {ov.module} · {ov.severity}{ov.alert_class ? ` · ${ov.alert_class}类` : ""}{ov.verdict ? ` · ${ov.verdict}` : ""}{ov.requires_human_review ? " · 人工复核" : ""}
                          {ov.fixable ? (
                            <span className="rounded bg-emerald-500/15 px-1 py-0.5 text-[9px] text-emerald-700 dark:text-emerald-300">
                              可修复{ov.fix_command ? `·${ov.fix_command}` : ""}
                            </span>
                          ) : fid ? (
                            <span
                              title={ov.unfixable_reason || "仅建议"}
                              className="rounded bg-black/[0.06] px-1 py-0.5 text-[9px] text-zinc-500 dark:bg-white/[0.08] dark:text-zinc-400"
                            >
                              仅建议
                            </span>
                          ) : null}
                        </span>
                        {ov.x !== null && ov.y !== null && (
                          <span className="inline-flex shrink-0 items-center gap-0.5 font-mono">
                            <Crosshair className="h-2.5 w-2.5" />
                            {ov.x.toFixed(0)},{ov.y.toFixed(0)}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 text-xs font-medium text-zinc-900 dark:text-zinc-100">
                        {ov.title}
                      </div>
                      <div className="mt-0.5 text-[11px] leading-relaxed text-zinc-600 dark:text-zinc-400">
                        {ov.detail}
                      </div>
                      {ov.confidence && (
                        <div className="mt-0.5 text-[10px] text-zinc-500 dark:text-zinc-500">
                          证据等级 {ov.confidence.level} · {ov.confidence.basis}
                          {ov.limitations?.length ? ` · 限制：${ov.limitations.join("；")}` : ""}
                        </div>
                      )}
                    </button>
                  </div>
                );
              })
            )}
            {lastPreview?.command === "selective-fix" && lastPreview.diff_view && (
              <div className="pt-2">
                <DiffViewPanel view={lastPreview.diff_view} />
              </div>
            )}
            {lastApply?.command === "selective-fix" && lastApply.diff_view && (
              <div className="pt-2">
                <DiffViewPanel view={lastApply.diff_view} />
              </div>
            )}
          </div>
        </div>
      )}

      {/* Tab 3: Optimize */}
      {activeTab === "optimize" && (
        <div className="flex-1 space-y-4 overflow-y-auto p-3.5">
          <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
            参数调优与安全写回
          </div>

          <div className="grid grid-cols-2 gap-1 rounded-xl bg-black/[0.05] p-1 dark:bg-white/[0.06]">
            {(
              [
                ["silkscreen", "丝印重排"],
                ["pin-labels", "排针标脚"],
                ["chamfer", "45° 倒角"],
                ["gnd-vias", "补地过孔"],
              ] as const
            ).map(([cmd, label]) => (
              <button
                key={cmd}
                type="button"
                onClick={() => {
                  onChangeOptCommand(cmd);
                  setConfirmApplyOpen(false);
                }}
                className={`rounded-lg py-1.5 text-[11px] font-medium transition ${
                  optCommand === cmd
                    ? "bg-white text-zinc-950 shadow-sm dark:bg-zinc-100 dark:text-zinc-950"
                    : "text-zinc-600 hover:text-zinc-950 dark:text-zinc-300 dark:hover:text-white"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="space-y-3 rounded-xl border border-black/[0.07] bg-black/[0.03] p-3 dark:border-white/[0.08] dark:bg-white/[0.04]">
            {optCommand === "silkscreen" && (
              <>
                <SliderField label="焊盘安全距 (mil)" value={padMarginMil} min={0.5} max={8} step={0.5} onChange={setPadMarginMil} />
                <SliderField label="丝印互距 (mil)" value={silkMarginMil} min={0.5} max={8} step={0.5} onChange={setSilkMarginMil} />
                <SliderField label="板框内缩 (mil)" value={boardMarginMil} min={2} max={20} step={1} onChange={setBoardMarginMil} />
                <SliderField label="最小字高 (mil)" value={minFontMil} min={24} max={48} step={0.5} onChange={setMinFontMil} />
                <SliderField label="最小线宽 (mil)" value={minStrokeMil} min={4} max={10} step={0.5} onChange={setMinStrokeMil} />
                <label className="flex items-center justify-between text-xs text-zinc-700 dark:text-zinc-300">
                  <span>重排全部可动位号</span>
                  <input type="checkbox" checked={repackAll} onChange={(e) => setRepackAll(e.target.checked)} className="accent-zinc-900 dark:accent-zinc-100" />
                </label>
                <label className="flex items-center justify-between text-xs text-zinc-700 dark:text-zinc-300">
                  <span>拥挤区微缩字号兜底</span>
                  <input type="checkbox" checked={allowFontShrink} onChange={(e) => setAllowFontShrink(e.target.checked)} className="accent-zinc-900 dark:accent-zinc-100" />
                </label>
              </>
            )}

            {optCommand === "pin-labels" && (
              <>
                <SliderField label="标脚字高 (mil)" value={pinFontMil} min={24} max={48} step={0.5} onChange={setPinFontMil} />
                <SliderField label="标脚线宽 (mil)" value={pinStrokeMil} min={4} max={10} step={0.5} onChange={setPinStrokeMil} />
                <SliderField label="焊盘间距 (mil)" value={padMarginMil} min={0.5} max={8} step={0.5} onChange={setPadMarginMil} />
                <SliderField label="板框内缩 (mil)" value={boardMarginMil} min={2} max={20} step={1} onChange={setBoardMarginMil} />
                <div>
                  <label className="mb-1 block text-[11px] text-zinc-500 dark:text-zinc-400">
                    限定位号（可选，逗号分隔）
                  </label>
                  <input
                    type="text"
                    value={pinDesignators}
                    onChange={(e) => setPinDesignators(e.target.value)}
                    placeholder="留空则扫描全部接口"
                    className="w-full rounded-lg border border-black/[0.1] bg-black/[0.03] px-2.5 py-1.5 text-xs outline-none dark:border-white/[0.1] dark:bg-black/30 dark:text-zinc-100"
                  />
                </div>
              </>
            )}

            {optCommand === "chamfer" && (
              <>
                <SliderField label="异网安全距 (mil)" value={minClearanceMil} min={3} max={15} step={0.5} onChange={setMinClearanceMil} />
                <SliderField label="最小切边 (mil)" value={minChamferMil} min={2} max={15} step={0.5} onChange={setMinChamferMil} />
                <label className="flex items-center justify-between text-xs text-zinc-700 dark:text-zinc-300">
                  <span>仅修复直角 (跳过锐角)</span>
                  <input type="checkbox" checked={rightAngleOnly} onChange={(e) => setRightAngleOnly(e.target.checked)} className="accent-zinc-900 dark:accent-zinc-100" />
                </label>
              </>
            )}

            {optCommand === "gnd-vias" && (
              <>
                <SliderField label="远孔触发阈值 (mm)" value={maxGndViaMm} min={1.5} max={6.0} step={0.5} onChange={setMaxGndViaMm} />
                <SliderField label="最大扇出距 (mm)" value={maxViaOffsetMm} min={1.0} max={3.0} step={0.1} onChange={setMaxViaOffsetMm} />
                <SliderField label="多层安全距 (mil)" value={minClearanceMil} min={4} max={12} step={0.5} onChange={setMinClearanceMil} />
                <SliderField label="板框内缩 (mil)" value={viaBoardMarginMil} min={8} max={25} step={1} onChange={setViaBoardMarginMil} />
                <label className="flex items-center justify-between text-xs text-zinc-700 dark:text-zinc-300">
                  <span>同时补打 M5 电源芯片地过孔</span>
                  <input type="checkbox" checked={includePowerModules} onChange={(e) => setIncludePowerModules(e.target.checked)} className="accent-zinc-900 dark:accent-zinc-100" />
                </label>
              </>
            )}
          </div>

          <div className="space-y-2">
            <button
              type="button"
              disabled={!projectLoaded || busy}
              onClick={() => onRunPreview(optCommand, currentOptions())}
              className="flex w-full items-center justify-center gap-2 rounded-xl bg-zinc-900 px-3 py-2 text-xs font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
            >
              {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
              预演拉杆对比 (Dry-Run)
            </button>

            {!confirmApplyOpen ? (
              <button
                type="button"
                disabled={!projectLoaded || busy || Boolean(lastPreview?.write_scope)}
                onClick={() => setConfirmApplyOpen(true)}
                className="flex w-full items-center justify-center gap-2 rounded-xl border border-black/[0.12] bg-black/[0.03] px-3 py-2 text-xs font-medium text-zinc-800 transition hover:bg-black/[0.07] disabled:opacity-45 dark:border-white/[0.14] dark:bg-white/[0.05] dark:text-zinc-100 dark:hover:bg-white/[0.1]"
              >
                <ShieldCheck className="h-3.5 w-3.5 text-emerald-500" />
                安全写回磁盘 (.epcb2)
              </button>
            ) : (
              <div className="space-y-2 rounded-xl border border-black/[0.12] bg-black/[0.04] p-3 text-xs dark:border-white/[0.12] dark:bg-white/[0.06]">
                <p className="text-zinc-700 dark:text-zinc-300">
                  写前自动创建 `.epcb2.bak` 快照，写后运行 `lceda-pro format validate` 校验。确认写入？
                </p>
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={busy || Boolean(lastPreview?.write_scope)}
                    onClick={async () => {
                      setConfirmApplyOpen(false);
                      await onRunApply(optCommand, currentOptions());
                    }}
                    className="flex-1 rounded-lg bg-zinc-900 py-1.5 font-medium text-white dark:bg-zinc-100 dark:text-zinc-950"
                  >
                    确认写回
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirmApplyOpen(false)}
                    className="rounded-lg border border-black/[0.12] px-3 py-1.5 text-zinc-700 dark:border-white/[0.14] dark:text-zinc-300"
                  >
                    取消
                  </button>
                </div>
              </div>
            )}
          </div>

          {lastPreview && (
            <div className="space-y-1.5 rounded-xl border border-black/[0.08] bg-black/[0.03] p-3 text-xs dark:border-white/[0.08] dark:bg-white/[0.04]">
              <div className="flex items-center justify-between font-medium text-zinc-900 dark:text-zinc-100">
                <span>预演结果 ({lastPreview.command})</span>
                <span className="font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
                  {lastPreview.elapsed_ms}ms
                </span>
              </div>
              <div className="grid grid-cols-2 gap-1 text-[11px] text-zinc-600 dark:text-zinc-400">
                <div>挪动位号：{lastPreview.diff_meta.summary.moved_count}</div>
                <div>新增标脚：{lastPreview.diff_meta.summary.added_strings_count}</div>
                <div>新增走线：{lastPreview.diff_meta.summary.added_tracks_count}</div>
                <div>新增地过孔：{lastPreview.diff_meta.summary.added_vias_count ?? 0}</div>
              </div>
              {lastPreview.summary && "before_conflicts" in lastPreview.summary && (
                <div className="rounded-lg bg-black/[0.04] px-2.5 py-1.5 font-mono text-[11px] text-zinc-800 dark:bg-black/35 dark:text-zinc-200">
                  冲突 {String(lastPreview.summary.before_conflicts)} →{" "}
                  <span className="font-bold text-emerald-500">
                    {String(lastPreview.summary.after_conflicts)}
                  </span>
                </div>
              )}
              {lastPreview.diff_view && <DiffViewPanel view={lastPreview.diff_view} />}
            </div>
          )}

          {lastApply && (
            <div className="space-y-2 rounded-xl border border-emerald-500/35 bg-emerald-500/10 p-3 text-xs">
              <div className="flex items-center gap-1.5 font-medium text-emerald-600 dark:text-emerald-400">
                <Check className="h-3.5 w-3.5" />
                写回完成 · 快照已保存 ({lastApply.elapsed_ms}ms)
              </div>
              {lastApply.warnings.map((w, idx) => (
                <div
                  key={idx}
                  className="flex items-start gap-1.5 rounded-lg bg-amber-500/15 p-2 text-[11px] text-amber-700 dark:text-amber-300"
                >
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>{w}</span>
                </div>
              ))}
              {lastApply.diff_view && <DiffViewPanel view={lastApply.diff_view} />}
            </div>
          )}
        </div>
      )}

      {/* Tab 4: Layers */}
      {activeTab === "layers" && (
        <div className="flex-1 space-y-4 overflow-y-auto p-3.5">
          <div className="flex items-center justify-between">
            <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">图层控制</div>
            {copperLayers.length > 0 && (
              <span className="rounded-md bg-black/[0.05] px-1.5 py-0.5 text-[10px] font-medium text-zinc-500 dark:bg-white/[0.07] dark:text-zinc-400">
                {copperLayers.length} 层板
              </span>
            )}
          </div>

          <div className="grid grid-cols-3 gap-1">
            <button
              type="button"
              onClick={() =>
                onChangeLayers({
                  board: true,
                  copper: {},
                  soloCopperLayer: null,
                  tracksAndPours: true,
                  pads: true,
                  vias: true,
                  footprintOutlines: true,
                  silkscreen: true,
                  overlays: true,
                  pourOpacity: 0.24,
                  stitchingHeat: layers.stitchingHeat,
                })
              }
              className="rounded-lg border border-black/[0.1] py-1 text-[11px] font-medium text-zinc-700 hover:bg-black/[0.06] dark:border-white/[0.1] dark:text-zinc-200 dark:hover:bg-white/[0.08]"
            >
              全层
            </button>
            <button
              type="button"
              onClick={() =>
                onChangeLayers({
                  ...layers,
                  board: true,
                  copper: {},
                  soloCopperLayer: null,
                  tracksAndPours: false,
                  pads: true,
                  vias: true,
                  footprintOutlines: true,
                  silkscreen: true,
                  overlays: true,
                })
              }
              className="rounded-lg border border-black/[0.1] py-1 text-[11px] font-medium text-zinc-700 hover:bg-black/[0.06] dark:border-white/[0.1] dark:text-zinc-200 dark:hover:bg-white/[0.08]"
            >
              丝印审视
            </button>
            <button
              type="button"
              onClick={() =>
                onChangeLayers({
                  ...layers,
                  board: true,
                  copper: {},
                  soloCopperLayer: null,
                  tracksAndPours: true,
                  pads: true,
                  vias: true,
                  footprintOutlines: false,
                  silkscreen: false,
                  overlays: true,
                  pourOpacity: 0.36,
                })
              }
              className="rounded-lg border border-black/[0.1] py-1 text-[11px] font-medium text-zinc-700 hover:bg-black/[0.06] dark:border-white/[0.1] dark:text-zinc-200 dark:hover:bg-white/[0.08]"
            >
              电源地网
            </button>
          </div>

          <SliderField
            label="铺铜透明度"
            value={Math.round(layers.pourOpacity * 100)}
            min={5}
            max={75}
            step={5}
            onChange={(v) => onChangeLayers({ ...layers, pourOpacity: v / 100 })}
          />

          <div className="rounded-xl border border-black/[0.07] bg-black/[0.03] p-2.5 dark:border-white/[0.08] dark:bg-white/[0.04]">
            <label className="flex items-center justify-between text-xs text-zinc-700 dark:text-zinc-300">
              <span className="font-medium">M6c 换层事件热力层</span>
              <input
                type="checkbox"
                checked={layers.stitchingHeat}
                onChange={(e) =>
                  onChangeLayers({ ...layers, stitchingHeat: e.target.checked })
                }
                className="accent-zinc-900 dark:accent-zinc-100"
              />
            </label>
            <div className="mt-1 text-[10px] leading-relaxed text-zinc-500 dark:text-zinc-400">
              {audit?.M6_multilayer?.stitching?.events?.length
                ? `当前板 ${audit.M6_multilayer.stitching.events.length} 个换层事件（A 完整 / B 潜在风险 / C 无法判定），密度聚合仅作显示，逐事件判定见体检 finding。`
                : "当前板无 M6 换层事件数据（2 层板或未跑多层分析时为空，不虚构热力）。"}
            </div>
          </div>

          {copperLayers.length > 0 && (
            <div className="space-y-1">
              <div className="flex items-center justify-between px-0.5 pt-1">
                <span className="text-[11px] font-medium text-zinc-500 dark:text-zinc-400">
                  铜层（走线 + 铺铜 + 焊盘/过孔按层）
                </span>
                {layers.soloCopperLayer !== null && (
                  <button
                    type="button"
                    onClick={() => onChangeLayers({ ...layers, soloCopperLayer: null })}
                    className="text-[11px] font-medium text-sky-600 hover:underline dark:text-sky-400"
                  >
                    退出单层
                  </button>
                )}
              </div>
              {copperLayers.map((layer) => {
                const solo = layers.soloCopperLayer === layer.id;
                const on = solo || (layers.soloCopperLayer === null && layers.copper[String(layer.id)] !== false);
                const color = copperLayerColor(layer, layer.id, copperLayers.length);
                return (
                  <div
                    key={layer.id}
                    className={`flex w-full items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs transition ${
                      on
                        ? "bg-black/[0.05] text-zinc-900 dark:bg-white/[0.07] dark:text-zinc-100"
                        : "text-zinc-400"
                    } ${solo ? "ring-1 ring-sky-400/60" : ""}`}
                  >
                    <button
                      type="button"
                      title={on ? "隐藏这一层" : "显示这一层"}
                      onClick={() =>
                        onChangeLayers({
                          ...layers,
                          soloCopperLayer: null,
                          copper: { ...layers.copper, [String(layer.id)]: !(layers.copper[String(layer.id)] !== false) },
                        })
                      }
                      className="flex min-w-0 flex-1 items-center gap-2 text-left"
                    >
                      <span className="h-2.5 w-2.5 shrink-0 rounded-sm" style={{ backgroundColor: color, opacity: on ? 1 : 0.3 }} />
                      <span className="truncate font-medium">{copperLayerDisplayName(layer)}</span>
                      {on ? <Eye className="ml-auto h-3.5 w-3.5 shrink-0 text-zinc-400" /> : <EyeOff className="ml-auto h-3.5 w-3.5 shrink-0 text-zinc-400" />}
                    </button>
                    <button
                      type="button"
                      title={solo ? "退出单层查看" : "只看这一层"}
                      onClick={() => onChangeLayers({ ...layers, soloCopperLayer: solo ? null : layer.id })}
                      className={`shrink-0 rounded-md px-1.5 py-0.5 text-[10px] font-medium transition ${
                        solo
                          ? "bg-sky-500 text-white"
                          : "bg-black/[0.05] text-zinc-500 hover:bg-black/[0.1] dark:bg-white/[0.07] dark:text-zinc-400 dark:hover:bg-white/[0.12]"
                      }`}
                    >
                      单层
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          <div className="space-y-1">
            {LAYER_ITEMS.map((item) => {
              const on = layers[item.key];
              return (
                <button
                  key={item.key}
                  type="button"
                  onClick={() => onChangeLayers({ ...layers, [item.key]: !on })}
                  className={`flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-xs transition ${
                    on
                      ? "bg-black/[0.05] text-zinc-900 dark:bg-white/[0.07] dark:text-zinc-100"
                      : "text-zinc-400 hover:bg-black/[0.03] dark:hover:bg-white/[0.04]"
                  }`}
                >
                  <span className="flex items-center gap-2">
                    <span
                      className="h-2.5 w-2.5 rounded-sm"
                      style={{ backgroundColor: item.color, opacity: on ? 1 : 0.3 }}
                    />
                    <span>{item.label}</span>
                  </span>
                  {on ? <Eye className="h-3.5 w-3.5 text-zinc-400" /> : <EyeOff className="h-3.5 w-3.5 text-zinc-400" />}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Tab 5: AI Copilot */}
      {activeTab === "ai" && (
        <div className="flex flex-1 flex-col overflow-hidden">
          <div className="space-y-2 border-b border-black/[0.06] p-3 dark:border-white/[0.07]">
            <div className="flex items-center gap-1.5">
              <select
                aria-label="选择模型"
                value={selectedModel}
                onChange={(e) => onSelectModel(e.target.value)}
                className="min-w-0 flex-1 rounded-lg border border-black/[0.1] bg-black/[0.04] px-2 py-1 text-xs outline-none dark:border-white/[0.1] dark:bg-zinc-900/90 dark:text-zinc-100"
              >
                {models.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.label} {m.configured ? "✓" : "(待配Key)"}
                  </option>
                ))}
              </select>
              <select
                aria-label="改板模块"
                value={adviseFocus}
                onChange={(e) => onChangeAdviseFocus(e.target.value as "M2" | "M3" | "M4" | "M5")}
                className="rounded-lg border border-black/[0.1] bg-black/[0.04] px-2 py-1 text-xs outline-none dark:border-white/[0.1] dark:bg-zinc-900/90 dark:text-zinc-100"
              >
                <option value="M2">M2 拐角</option>
                <option value="M3">M3 去耦</option>
                <option value="M4">M4 差分</option>
                <option value="M5">M5 地网</option>
              </select>
            </div>
            <label className="flex cursor-pointer items-center gap-1.5 text-[11px] text-zinc-500 dark:text-zinc-400">
              <input
                type="checkbox"
                checked={neverAutoSwitchCloud}
                onChange={(e) => onChangeNeverAutoSwitchCloud(e.target.checked)}
              />
              永不自动切换到云端模型（保存 Key 不切换；首次出境先确认清单）
            </label>
            <button
              type="button"
              disabled={!projectLoaded || busy}
              onClick={() => void onAdviseInChat(adviseFocus)}
              className="flex w-full items-center justify-center gap-1.5 rounded-lg bg-zinc-900 py-1.5 text-xs font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950"
            >
              <Sparkles className="h-3.5 w-3.5" />
              生成 {adviseFocus} 改板方案
            </button>
          </div>

          <div className="flex-1 space-y-2.5 overflow-y-auto p-3">
            {chatHistory.map((m) => {
              const pa = m.pendingAction;
              const diffSummary = pa?.preview?.diff_meta?.summary;
              const scope = pa?.preview?.write_scope;
              const current = pa?.preview && pa.preview === lastPreview &&
                pa.preview.project === selectedProject && pa.preview.pcb_index === pcbIndex;
              return (
                <div
                  key={m.id}
                  className={`rounded-xl p-2.5 text-xs leading-relaxed ${
                    m.role === "user"
                      ? "ml-6 bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-950"
                      : "mr-2 border border-black/[0.07] bg-black/[0.035] text-zinc-800 dark:border-white/[0.08] dark:bg-white/[0.05] dark:text-zinc-200"
                  }`}
                >
                  {m.meta && <div className="mb-1 text-[10px] opacity-60">{m.meta}</div>}
                  <div className="whitespace-pre-wrap break-words">{m.content}</div>
                  {diagnosis && m.diagnosis === diagnosis && diagnosis.pcb_index === pcbIndex && (
                    <div className="mt-2 space-y-2 border-t border-black/10 pt-2 dark:border-white/10">
                      <details open={diagnosis.connections.length <= 4}>
                        <summary className="cursor-pointer text-[11px]">连接焊盘 · {diagnosis.connections.length}</summary>
                        <div className="mt-1 max-h-24 overflow-y-auto break-words font-mono text-[11px] text-zinc-600 dark:text-zinc-300">
                          {diagnosis.connections.join("、") || "未解析到焊盘"}
                        </div>
                      </details>
                      {diagnosis.evidence.length > 0 && (
                        <div className="max-h-52 divide-y divide-black/10 overflow-y-auto dark:divide-white/10">
                          {diagnosis.evidence.map((item) => (
                            <button type="button" key={item.id} disabled={busy || item.x == null || item.y == null}
                              aria-pressed={item.id === selectedOverlay?.id} onClick={() => locateEvidence(item)}
                              className="block w-full break-words rounded px-1 py-1.5 text-left text-[11px] hover:bg-black/5 aria-pressed:bg-amber-400/15 dark:hover:bg-white/10">
                              {item.x == null || item.y == null ? "无坐标 · " : <LocateFixed className="mr-1 inline h-3 w-3" />}
                              {item.title}
                              <div className="mt-0.5 text-zinc-500 dark:text-zinc-400">{item.detail}</div>
                            </button>
                          ))}
                        </div>
                      )}
                      <div className="flex flex-wrap items-center gap-1 text-[11px]">
                        <span className="max-w-full break-words font-mono">{diagnosis.context.name}</span>
                        {["去耦", "差分", "回流", "全部"].filter((topic) => topic !== diagnosis.topic).map((topic) => (
                          <button key={topic} type="button" disabled={busy} onClick={() => void onChatPrompt(`那${topic}呢？`)}
                            className="rounded bg-black/5 px-1.5 py-1 hover:bg-black/10 dark:bg-white/10 dark:hover:bg-white/20">
                            {topic}<ArrowUpRight className="ml-0.5 inline h-3 w-3" />
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                  {pa && (
                    <div className="mt-2 space-y-1.5 rounded-lg border border-black/[0.08] bg-black/[0.03] p-2 dark:border-white/[0.1] dark:bg-black/25">
                      {scope && (
                        <div className="space-y-1 break-words text-[11px] leading-relaxed">
                          <div className="flex items-center gap-1 font-medium">
                            <ShieldCheck className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                            仅位号丝印 · {pa.preview?.before_geometry.pcb_title}
                          </div>
                          <details>
                            <summary className="cursor-pointer">允许 {scope.allowed.length} 个位号</summary>
                            <div className="max-h-24 overflow-y-auto font-mono">{scope.allowed.join("、")}</div>
                          </details>
                          <div className="max-h-24 overflow-y-auto font-medium">{pa.applied ? "已调整" : "拟调整"}：{scope.changed.join("、") || "无"}</div>
                          <div className="text-zinc-600 dark:text-zinc-400">不改：{scope.protected.join("、")}</div>
                          {pa.preview?.diff_view && pa.hasChanges && (
                            <details>
                              <summary className="cursor-pointer">逐项差异</summary>
                              <div className="max-h-52 overflow-y-auto"><DiffViewPanel view={pa.preview.diff_view} /></div>
                            </details>
                          )}
                        </div>
                      )}
                      {diffSummary && (
                        <div className="flex flex-wrap gap-x-2.5 gap-y-0.5 font-mono text-[10px] text-zinc-600 dark:text-zinc-400">
                          {diffSummary.moved_count > 0 && <span>挪动位号 {diffSummary.moved_count}</span>}
                          {diffSummary.added_strings_count > 0 && <span>新增标脚 {diffSummary.added_strings_count}</span>}
                          {(diffSummary.added_vias_count ?? 0) > 0 && (
                            <span className="text-emerald-600 dark:text-emerald-400">
                              新增地过孔 {diffSummary.added_vias_count}
                            </span>
                          )}
                          {diffSummary.added_tracks_count > 0 && (
                            <span>
                              {pa.command === "gnd-vias" ? "扇出短线" : "倒角"} {diffSummary.added_tracks_count}
                            </span>
                          )}
                          {!pa.hasChanges && <span>无可变更项</span>}
                        </div>
                      )}
                      {pa.applied ? (
                        <div className="flex items-center gap-1 text-[11px] font-medium text-emerald-600 dark:text-emerald-400">
                          <Check className="h-3.5 w-3.5" />
                          已安全写回磁盘 (.epcb2)
                        </div>
                      ) : pa.hasChanges && !current ? (
                        <p className="text-[11px] text-zinc-500 dark:text-zinc-400">预演已失效，请重新提交要求。</p>
                      ) : pa.hasChanges ? (
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            disabled={busy || !projectLoaded}
                            onClick={() => void onApplyChatAction(m.id, pa)}
                            className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg bg-emerald-600 px-2.5 py-1.5 text-[11px] font-medium text-white transition hover:bg-emerald-500 disabled:opacity-45"
                          >
                            <ShieldCheck className="h-3.5 w-3.5" />
                            {scope ? `确认写回 ${scope.changed.length} 项` : "确认安全写回"}
                          </button>
                          {pa.preview && (
                            <button
                              type="button"
                              onClick={() => onShowChatPreview(pa.preview!)}
                              className="rounded-lg border border-black/[0.12] px-2 py-1.5 text-[11px] text-zinc-700 hover:bg-black/[0.05] dark:border-white/[0.14] dark:text-zinc-300 dark:hover:bg-white/[0.08]"
                            >
                              看对比
                            </button>
                          )}
                        </div>
                      ) : null}
                    </div>
                  )}
                </div>
              );
            })}
            <div ref={chatEnd} />
          </div>

          <div className="flex flex-wrap gap-1 border-t border-black/[0.05] px-2.5 pt-2 dark:border-white/[0.06]">
            {(
              [
                ["仅改丝印", "只改丝印，不动走线"],
                ["排针标脚", "帮我给排针标脚"],
                ["45°倒角", "帮我做45度倒角"],
                ["补地过孔", "帮我给电容补打地过孔"],
              ] as const
            ).map(([label, prompt]) => (
              <button
                key={label}
                type="button"
                disabled={busy || !projectLoaded}
                onClick={() => void onChatPrompt(prompt)}
                className="rounded-md border border-black/[0.08] bg-black/[0.03] px-2 py-0.5 text-[10px] font-medium text-zinc-700 transition hover:bg-black/[0.08] disabled:opacity-40 dark:border-white/[0.1] dark:bg-white/[0.05] dark:text-zinc-300 dark:hover:bg-white/[0.12]"
              >
                {label}
              </button>
            ))}
          </div>

          <form
            onSubmit={handleChatSubmit}
            className="flex items-center gap-1.5 p-2.5"
          >
            <input
              type="text"
              value={chatInput}
              onChange={(e) => setChatInput(e.target.value)}
              placeholder="检查 U3 的去耦、DP2 有哪些问题？"
              className="min-w-0 flex-1 rounded-lg border border-black/[0.1] bg-black/[0.035] px-2.5 py-1.5 text-xs outline-none dark:border-white/[0.1] dark:bg-white/[0.05] dark:text-zinc-100"
            />
            <button
              type="submit"
              disabled={busy || !chatInput.trim()}
              className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-zinc-900 text-white disabled:opacity-40 dark:bg-zinc-100 dark:text-zinc-950"
            >
              <ChevronRight className="h-4 w-4" />
            </button>
          </form>
        </div>
      )}

      {/* Tab: SMT 降本与装配图 (display wiring only; engine via API) */}
      {activeTab === "t7" && (
        <T7ToolsPanel
          project={selectedProject}
          pcbIndex={pcbIndex}
          projectLoaded={projectLoaded}
        />
      )}

      {/* Tab 6: Report & Recommendations */}
      {activeTab === "report" && (
        <div className="flex-1 space-y-4 overflow-y-auto p-3.5">
          <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
            红线诊断报告与建议
          </div>
          <button
            type="button"
            disabled={!projectLoaded || busy}
            onClick={onGenerateReport}
            className="flex w-full items-center justify-center gap-2 rounded-xl bg-zinc-900 px-3 py-2.5 text-xs font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950"
          >
            <FileCode2 className="h-4 w-4" />
            {selectedSnapshot ? "导出快照前后对比 HTML 报告" : "生成并打开独立 SVG/HTML 报告"}
          </button>

          {validateNotice && (
            <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-2.5 text-[11px] leading-relaxed text-emerald-700 dark:text-emerald-300">
              {validateNotice}
            </div>
          )}

          <div className="space-y-2">
            <div className="text-[11px] font-medium text-zinc-500 dark:text-zinc-400">
              整改顺序 · {recommendations.length} 项建议
            </div>
            {recommendations.length === 0 ? (
              <p className="text-xs text-zinc-500 dark:text-zinc-400">
                请先加载工程以查看引擎建议。
              </p>
            ) : (
              recommendations.map((rec, i) => {
                const actionObj =
                  rec.action && typeof rec.action === "object" ? rec.action : null;
                const heading =
                  rec.title ||
                  (typeof rec.action === "string"
                    ? rec.action
                    : `${rec.module} 整改建议`);
                const buttonLabel = actionObj?.button_label;
                const evidence = evidenceFor(rec, overlays);

                return (
                  <div
                    key={rec.id || `${rec.module}-${i}`}
                    className="rounded-xl border border-black/[0.08] bg-black/[0.03] p-2.5 text-xs dark:border-white/[0.08] dark:bg-white/[0.04]"
                  >
                    <div className="flex items-center justify-between text-[10px] text-zinc-500 dark:text-zinc-400">
                      <span className="font-semibold">
                        {rec.priority} · {rec.priority === "P0" ? "优先核查" : rec.priority === "P1" ? "风险复核" : "后续处理"} · {rec.module}
                      </span>
                      {rec.mode && (
                        <span className="rounded bg-black/[0.06] px-1.5 py-0.5 text-[9px] uppercase dark:bg-white/[0.08]">
                          {rec.mode === "auto" ? "可自动" : "人工/AI"}
                        </span>
                      )}
                    </div>
                    <div className="mt-1 font-medium text-zinc-900 dark:text-zinc-100">
                      {heading}
                    </div>
                    <div className="mt-0.5 text-[11px] leading-relaxed text-zinc-600 dark:text-zinc-400">
                      {rec.reason}
                    </div>
                    {evidence.length > 0 && (
                      <details className="mt-1.5 border-t border-black/10 pt-1.5 dark:border-white/10">
                        <summary className="cursor-pointer text-[11px] font-medium">相关证据 · {evidence.length} 项</summary>
                        <div className="mt-1 max-h-48 overflow-y-auto">
                          {evidence.map((item) => (
                            <button key={item.id} type="button" disabled={item.x == null || item.y == null || busy}
                              onClick={() => locateEvidence(item)} aria-pressed={selectedOverlay?.id === item.id}
                              className="block w-full break-words rounded-md px-1 py-1.5 text-left text-[11px] hover:bg-black/5 aria-pressed:bg-amber-400/15 dark:hover:bg-white/10">
                              {item.x == null || item.y == null ? "无坐标 · " : <LocateFixed className="mr-1 inline h-3 w-3" />}
                              {item.title}
                              <div className="mt-0.5 text-zinc-500 dark:text-zinc-400">{item.detail}</div>
                            </button>
                          ))}
                        </div>
                      </details>
                    )}
                    {actionObj && buttonLabel && (
                      <button
                        type="button"
                        disabled={!projectLoaded || busy}
                        onClick={() => onQuickRecommendation(rec)}
                        className="mt-2 inline-flex items-center gap-1 rounded-lg bg-zinc-900 px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
                      >
                        {buttonLabel}
                        <ArrowUpRight className="h-3 w-3" />
                      </button>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Tab: 审计日志 (read-only viewer; engine via API) */}
      {activeTab === "auditlog" && (
        <AuditLogPanel project={selectedProject} projectLoaded={projectLoaded} findings={findings} />
      )}
    </div>
  );
};

const LIVE_PROJECT_PREFIX = "live:";
const LIVE_PUSH_POLL_MS = 5000;
const LIVE_LINK_TIMEOUT_MS = 90_000;

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

function formatPushedAt(value: string | number): string {
  try {
    const date =
      typeof value === "number"
        ? new Date(value < 1e12 ? value * 1000 : value)
        : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString("zh-CN", { hour12: false });
  } catch {
    return String(value);
  }
}

interface LiveCanvasLinkSectionProps {
  selectedProject: string;
  pcbTitle: string;
  lastPreview: PreviewResponse | null;
  selectedOverlay: OverlayItem | null;
  onSelectProject: (path: string) => void;
}

type LinkTone = "idle" | "waiting" | "success" | "warn" | "error";

/**
 * Live Canvas 联动（Studio Phase 2）。
 *
 * - 展开时每 5s 轮询 GET /api/live/link/pushes，收起 / 切走标签页即停。
 * - “加载”复用 App 已有的工程加载路径（onSelectProject → getGeometry，
 *   project ref 为 live:<snapshot_id>），不另写 loader。
 * - “应用到嘉立创画布”复用 App 已持有的 lastPreview.canvas_ops，不重算预演；
 *   回执按 APPLIED_VERIFIED / APPLIED_UNVERIFIED / STATE_UNKNOWN / FAILED
 *   如实展示，只有 APPLIED_VERIFIED 才算成功。
 */
const LiveCanvasLinkSection: React.FC<LiveCanvasLinkSectionProps> = ({
  selectedProject,
  pcbTitle,
  lastPreview,
  selectedOverlay,
  onSelectProject,
}) => {
  const [expanded, setExpanded] = useState(true);
  const [pushes, setPushes] = useState<LivePush[]>([]);
  const [pushesError, setPushesError] = useState<string | null>(null);
  const [linkBusy, setLinkBusy] = useState<"apply" | "locate" | "reconcile" | null>(null);
  const [frozenInfo, setFrozenInfo] = useState<Record<string, unknown> | null>(null);
  const [lastBatchResults, setLastBatchResults] = useState<Array<Record<string, unknown>>>([]);
  // Loading feedback for "加载": which snapshot is being loaded right
  // now (the load itself is async and silent, so without this the
  // user clicks again -- the 6-duplicate incident).
  const [loadingSnapshotId, setLoadingSnapshotId] = useState<string | null>(null);
  // Two-step delete: first click arms the confirm, second confirms.
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  // Last seen pushed_at per push, to notice a re-push of an already
  // pushed snapshot exactly once (server dedupe: already_exists).
  const seenPushAtRef = useRef<Record<string, number>>({});
  const linkBusyRef = useRef(linkBusy);
  useEffect(() => {
    linkBusyRef.current = linkBusy;
  }, [linkBusy]);

  const refreshPushes = useCallback(async () => {
    try {
      const res = await studioApi.getLivePushes();
      const next = res.pushes || [];
      const seen = seenPushAtRef.current;
      const firstPoll = Object.keys(seen).length === 0;
      let rePushed: LivePush | undefined;
      for (const p of next) {
        const at =
          typeof p.pushed_at === "number"
            ? p.pushed_at
            : Date.parse(String(p.pushed_at)) / 1000;
        if (
          p.already_exists &&
          !firstPoll &&
          seen[p.push_id] !== undefined &&
          Number.isFinite(at) &&
          at > seen[p.push_id]
        ) {
          rePushed = p;
        }
        if (Number.isFinite(at)) seen[p.push_id] = at;
      }
      setPushes(next);
      setPushesError(null);
      if (rePushed && linkBusyRef.current === null) {
        setLinkTone("success");
        setLinkMessage(
          `该画布已存在，未重复添加，已为你打开原快照（${rePushed.pcb_title || rePushed.project_name}）`
        );
      }
    } catch (err) {
      setPushesError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    if (!expanded) return;
    let cancelled = false;
    const ac = new AbortController();
    const loop = async () => {
      let ver = 0;
      await refreshPushes();
      while (!cancelled) {
        try {
          const next = await studioApi.waitLiveLinkEvent(ver, ac.signal);
          if (cancelled) return;
          if (next > ver) {
            ver = next;
            await refreshPushes();
          }
        } catch {
          if (cancelled) return;
          await sleep(LIVE_PUSH_POLL_MS);
          await refreshPushes();
        }
      }
    };
    void loop();
    return () => {
      cancelled = true;
      ac.abort();
    };
  }, [expanded, refreshPushes]);

  // Clear the loading state once the board actually loads.
  useEffect(() => {
    if (
      loadingSnapshotId &&
      selectedProject === `${LIVE_PROJECT_PREFIX}${loadingSnapshotId}`
    ) {
      setLoadingSnapshotId(null);
    }
  }, [selectedProject, loadingSnapshotId]);

  const handleLoadPush = (push: LivePush) => {
    if (loadingSnapshotId !== null || deletingId !== null) return;
    setLoadingSnapshotId(push.snapshot_id);
    onSelectProject(push.project_ref);
    // Backstop: never leave a row stuck on "加载中…" if the load
    // fails silently (onSelectProject reports errors in a banner).
    window.setTimeout(() => {
      setLoadingSnapshotId((cur) => (cur === push.snapshot_id ? null : cur));
    }, 30_000);
  };

  const handleDeletePush = async (push: LivePush) => {
    if (deletingId !== null) return;
    setDeletingId(push.snapshot_id);
    setConfirmDeleteId(null);
    try {
      const res = await studioApi.deleteLiveSnapshot(push.snapshot_id);
      await refreshPushes();
      const label = push.pcb_title || push.project_name;
      if (push.snapshot_id === snapshotId) {
        setLinkTone("success");
        setLinkMessage(
          `已删除快照「${label}」；当前画布仍保留在 Studio 中查看，如需再次预演请重新推送。`
        );
      } else {
        setLinkTone("success");
        setLinkMessage(
          `已删除快照「${label}」${
            res.voided_requests
              ? `，同时作废了 ${res.voided_requests} 个未执行的画布请求`
              : ""
          }。`
        );
      }
    } catch (err) {
      setLinkTone("error");
      setLinkMessage(
        `删除快照失败：${err instanceof Error ? err.message : String(err)}`
      );
    } finally {
      setDeletingId(null);
    }
  };
  const [linkTone, setLinkTone] = useState<LinkTone>("idle");
  const [linkMessage, setLinkMessage] = useState("");
  const [lastLinkState, setLastLinkState] = useState<LiveLinkState | null>(null);
  const aliveRef = useRef(true);
  const pollSeqRef = useRef(0);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const isLive = selectedProject.startsWith(LIVE_PROJECT_PREFIX);
  const snapshotId = isLive ? selectedProject.slice(LIVE_PROJECT_PREFIX.length) : "";
  const currentPush =
    pushes.find((p) => p.snapshot_id === snapshotId) ||
    pushes.find((p) => p.project_ref === selectedProject);

  const canvasOps =
    lastPreview && lastPreview.project === selectedProject
      ? lastPreview.canvas_ops
      : undefined;
  const rawPreviewBatches =
    lastPreview && lastPreview.project === selectedProject && Array.isArray(lastPreview.canvas_ops_batches)
      ? lastPreview.canvas_ops_batches
      : [];
  const totalOps = Number(
    (canvasOps as { total_ops?: unknown } | undefined)?.total_ops ?? 0
  );
  const hasPreviewOps =
    (Boolean(canvasOps) && Number.isFinite(totalOps) && totalOps > 0) ||
    rawPreviewBatches.some((b) => Number((b.canvas_ops as { total_ops?: unknown } | undefined)?.total_ops ?? 0) > 0);
  // pcb_uuid 以推送列表为准；预演 canvas_ops 里的只是后备（studio 预演
  // 不经过 _respond 的盖章路径时可能为空）。
  const previewPcbUuid =
    typeof canvasOps?.pcb_uuid === "string" && canvasOps.pcb_uuid
      ? String(canvasOps.pcb_uuid)
      : "";
  const pcbUuid = currentPush?.pcb_uuid || previewPcbUuid;

  const refreshLiveState = useCallback(async (uuid: string) => {
    if (!uuid) {
      setFrozenInfo(null);
      return;
    }
    try {
      const st = await studioApi.getLiveState(uuid);
      if (aliveRef.current) setFrozenInfo(st.frozen || null);
    } catch {
      // ignore transient poll failures
    }
  }, []);

  useEffect(() => {
    if (!isLive || !pcbUuid) {
      setFrozenInfo(null);
      return;
    }
    void refreshLiveState(pcbUuid);
  }, [isLive, pcbUuid, refreshLiveState]);

  const selectedHasCoords =
    selectedOverlay !== null && selectedOverlay.x !== null && selectedOverlay.y !== null;

  const applyDisabledReason = !isLive
    ? "请先加载一个 Live Canvas 快照"
    : frozenInfo !== null
      ? "当前板卡处于 STATE_UNKNOWN 冻结状态，请先执行「核对画布状态 (reconcile)」"
      : !hasPreviewOps
        ? "请先在「优化」页预演一次（Dry-Run），生成待应用的画布操作"
        : !pcbUuid
          ? "正在等待推送列表提供当前画布的 PCB 编号…"
          : linkBusy
            ? "正在等待嘉立创回执…"
            : "";

  const reportLinkState = (
    state: LiveLinkState | null,
    kind: "apply" | "locate" | "reconcile",
    errorText?: string,
    extra?: { batchResults?: Array<Record<string, unknown>>; reconciled?: boolean }
  ) => {
    setLastLinkState(state);
    if (extra?.batchResults) setLastBatchResults(extra.batchResults);
    const verb =
      kind === "apply" ? "应用到嘉立创画布" : kind === "reconcile" ? "对账核验" : "在嘉立创中定位";
    const suffix = errorText ? `：${errorText}` : "";
    if (state === "APPLIED_VERIFIED" || state === "ROLLBACK_VERIFIED") {
      setLinkTone("success");
      if (kind === "reconcile") {
        setLinkMessage(
          extra?.reconciled
            ? state === "ROLLBACK_VERIFIED"
              ? "对账完成：画布已回滚并解除冻结"
              : "对账完成：画布修改已核实并解除冻结"
            : `对账结果 ${state}（${errorText || "请核对服务端冻结状态"}）`
        );
      } else {
        setLinkMessage(
          kind === "apply"
            ? "已应用到嘉立创画布并通过本地校验（仅目标对象/几何；连通性、DRC、电气功能未验证）"
            : "已在嘉立创画布中定位"
        );
      }
    } else if (state === "APPLIED_UNVERIFIED") {
      setLinkTone("warn");
      setLinkMessage(`画布已应用，但未完成校验，请在嘉立创工作台核对画布状态${suffix}`);
    } else if (state === "STATE_UNKNOWN") {
      setLinkTone("warn");
      setLinkMessage(`画布状态未知（已冻结保护），请执行对账并在嘉立创工作台核对${suffix}`);
    } else if (state === "FAILED") {
      setLinkTone("error");
      setLinkMessage(`${verb}失败${suffix || "，请在嘉立创工作台确认画布状态"}`);
    } else {
      setLinkTone("warn");
      setLinkMessage(
        `收到未知回执状态${state ? `（${state}）` : ""}，请在嘉立创工作台确认画布状态${suffix}`
      );
    }
  };

  /** 长轮询（`wait_ms=10000`）即时接收回执，最长 90s；超时不宣称成功。调用方负责清 linkBusy。 */
  const pollLinkResult = async (requestId: string, kind: "apply" | "locate" | "reconcile") => {
    const seq = ++pollSeqRef.current;
    const deadline = Date.now() + LIVE_LINK_TIMEOUT_MS;
    while (Date.now() < deadline) {
      if (!aliveRef.current || pollSeqRef.current !== seq) return;
      let res;
      try {
        const rem = Math.max(500, Math.min(10000, deadline - Date.now()));
        res = await studioApi.getLiveLinkResult(requestId, rem);
      } catch (err) {
        if (!aliveRef.current || pollSeqRef.current !== seq) return;
        setLinkTone("error");
        setLinkMessage(
          `查询回执失败：${err instanceof Error ? err.message : String(err)}，请在嘉立创工作台确认画布状态`
        );
        setLinkBusy(null);
        return;
      }
      if (res.status === "done") {
        if (!aliveRef.current || pollSeqRef.current !== seq) return;
        reportLinkState(res.result?.state ?? null, kind, res.result?.error || res.result?.reason, {
          batchResults: Array.isArray(res.result?.batch_results) ? res.result.batch_results : undefined,
          reconciled: Boolean(res.result?.reconciled),
        });
        if (pcbUuid) void refreshLiveState(pcbUuid);
        setLinkBusy(null);
        return;
      }
      if ((res.status as string) === "void") {
        if (!aliveRef.current || pollSeqRef.current !== seq) return;
        setLinkTone("warn");
        setLinkMessage("请求已失效（快照可能已被删除或超时）");
        setLinkBusy(null);
        return;
      }
      // queued / delivered：短退避后继续长轮询。
      await sleep(100);
    }
    if (!aliveRef.current || pollSeqRef.current !== seq) return;
    setLinkTone("warn");
    setLinkMessage("等待回执超时（90s），请在嘉立创工作台确认画布状态");
    setLinkBusy(null);
  };

  const handleApplyToCanvas = async () => {
    if (!isLive || !hasPreviewOps || linkBusy || !lastPreview || !canvasOps || frozenInfo !== null) return;
    if (!pcbUuid) {
      setLinkTone("error");
      setLinkMessage("未获取到当前画布 PCB 编号，请等待推送列表刷新后重试");
      return;
    }
    const batchId = canvasOps.batch_id;
    if (typeof batchId !== "string" || !batchId) {
      setLinkTone("error");
      setLinkMessage("当前预演缺少 batch_id，无法保证幂等应用，请重新预演");
      return;
    }
    setLinkBusy("apply");
    setLastBatchResults([]);
    setLinkTone("waiting");
    setLinkMessage(
      rawPreviewBatches.length > 1
        ? `已发送 ${rawPreviewBatches.length} 批操作到画布（遇错即止），等待嘉立创回执…`
        : "已发送到画布，等待嘉立创回执…"
    );
    const stampedBatches: SelectiveBatchItem[] | undefined =
      rawPreviewBatches.length > 0
        ? rawPreviewBatches.map((b) => ({
            ...b,
            canvas_ops: { ...(b.canvas_ops || {}), pcb_uuid: (b.canvas_ops as { pcb_uuid?: string } | undefined)?.pcb_uuid || pcbUuid },
          }))
        : undefined;
    try {
      const res = await studioApi.submitLiveLinkApply({
        pcb_uuid: pcbUuid,
        snapshot_id: snapshotId,
        // studio 预演的 canvas_ops 可能未盖 pcb_uuid，这里用推送列表
        // 核实过的编号补齐；batch_id 保持预演原值以保证幂等。
        canvas_ops: { ...canvasOps, pcb_uuid: pcbUuid },
        ...(stampedBatches ? { canvas_ops_batches: stampedBatches } : {}),
        execution_token: lastPreview.execution_token ?? null,
        command: lastPreview.command,
      });
      await pollLinkResult(res.request_id, "apply");
    } catch (err) {
      if (!aliveRef.current) return;
      setLinkTone("error");
      setLinkMessage(
        `发送失败：${err instanceof Error ? err.message : String(err)}`
      );
      if (pcbUuid) void refreshLiveState(pcbUuid);
      setLinkBusy(null);
    }
  };

  const handleReconcileOnCanvas = async () => {
    if (!isLive || linkBusy || !pcbUuid) return;
    setLinkBusy("reconcile");
    setLinkTone("waiting");
    setLinkMessage("已向嘉立创插件派发对账指令，正在采集最新画布状态并比对…");
    try {
      const stampedBatches: SelectiveBatchItem[] | undefined =
        rawPreviewBatches.length > 0
          ? rawPreviewBatches.map((b) => ({
              ...b,
              canvas_ops: { ...(b.canvas_ops || {}), pcb_uuid: (b.canvas_ops as { pcb_uuid?: string } | undefined)?.pcb_uuid || pcbUuid },
            }))
          : undefined;
      const frozenBatch = typeof frozenInfo?.batch_id === "string" ? frozenInfo.batch_id : undefined;
      const res = await studioApi.submitLiveLinkReconcile({
        pcb_uuid: pcbUuid,
        snapshot_id: snapshotId,
        batch_id: frozenBatch,
        ...(canvasOps ? { canvas_ops: { ...canvasOps, pcb_uuid: pcbUuid } } : {}),
        ...(stampedBatches ? { canvas_ops_batches: stampedBatches } : {}),
        confirmed_by: "user",
      });
      await pollLinkResult(res.request_id, "reconcile");
    } catch (err) {
      if (!aliveRef.current) return;
      setLinkTone("error");
      setLinkMessage(
        `派发对账失败：${err instanceof Error ? err.message : String(err)}`
      );
      setLinkBusy(null);
    }
  };

  const handleLocateOnCanvas = async () => {
    if (!isLive || !selectedHasCoords || linkBusy || !selectedOverlay) return;
    if (!pcbUuid) {
      setLinkTone("error");
      setLinkMessage("未获取到当前画布 PCB 编号，请等待推送列表刷新后重试");
      return;
    }
    setLinkBusy("locate");
    setLinkTone("waiting");
    setLinkMessage("已发送定位请求，等待嘉立创回执…");
    try {
      const res = await studioApi.submitLiveLinkLocate({
        pcb_uuid: pcbUuid,
        snapshot_id: snapshotId,
        x: selectedOverlay.x as number,
        y: selectedOverlay.y as number,
        note: selectedOverlay.title,
      });
      await pollLinkResult(res.request_id, "locate");
    } catch (err) {
      if (!aliveRef.current) return;
      setLinkTone("error");
      setLinkMessage(
        `发送失败：${err instanceof Error ? err.message : String(err)}`
      );
      setLinkBusy(null);
    }
  };

  return (
    <div className="border-t border-black/[0.06] pt-4 dark:border-white/[0.07]">
      <button
        type="button"
        onClick={() => setExpanded((e) => !e)}
        className="mb-2 flex w-full items-center justify-between px-1 text-left"
      >
        <span className="flex items-center gap-1.5 text-[11px] font-medium text-zinc-500 dark:text-zinc-400">
          <Link2 className="h-3.5 w-3.5" />
          Live Canvas 联动
          {isLive && (
            <span className="inline-flex items-center gap-1 rounded-md bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-600 dark:text-emerald-400">
              <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
              已加载 Live 快照
            </span>
          )}
        </span>
        <ChevronRight
          className={`h-3.5 w-3.5 text-zinc-400 transition-transform ${expanded ? "rotate-90" : ""}`}
        />
      </button>

      {expanded && (
        <div className="space-y-2.5">
          {/* 当前联动状态 */}
          <div className="rounded-xl border border-black/[0.07] bg-black/[0.03] p-2.5 text-[11px] leading-relaxed text-zinc-600 dark:border-white/[0.08] dark:bg-white/[0.04] dark:text-zinc-400">
            {isLive ? (
              <>
                <div>
                  当前工程为 Live 快照
                  {pcbTitle ? ` · ${pcbTitle}` : ""}
                </div>
                <div className="mt-0.5 break-all font-mono text-[10px]">
                  PCB：{pcbUuid || "（等待推送列表提供编号…）"}
                </div>
                {lastLinkState && (
                  <div className="mt-0.5">
                    最近一次联动回执：{lastLinkState}
                  </div>
                )}
              </>
            ) : (
              <div>当前工程不是 Live Canvas 快照。加载下方推送的画布快照后，可把预演结果应用回嘉立创画布。</div>
            )}
          </div>

          {/* 推送的画布列表 */}
          {pushesError && (
            <p className="px-1 text-[11px] text-rose-500">
              推送列表刷新失败：{pushesError}
            </p>
          )}
          {pushes.length === 0 ? (
            <p className="px-1 text-[11px] leading-relaxed text-zinc-500 dark:text-zinc-400">
              暂无嘉立创推送的画布快照。在嘉立创插件中推送当前画布后，这里会出现对应快照。
            </p>
          ) : (
            <div className="space-y-1">
              {pushes.map((push) => {
                const loaded = push.project_ref === selectedProject;
                const loading = loadingSnapshotId === push.snapshot_id;
                const confirming = confirmDeleteId === push.snapshot_id;
                const deleting = deletingId === push.snapshot_id;
                const busy = loadingSnapshotId !== null || deletingId !== null;
                return (
                  <div
                    key={push.push_id}
                    className="flex items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-xs bg-black/[0.03] dark:bg-white/[0.04]"
                  >
                    <span className="min-w-0">
                      <span className="block truncate font-medium text-zinc-900 dark:text-zinc-100">
                        {push.project_name}
                      </span>
                      <span className="block truncate text-[11px] text-zinc-500 dark:text-zinc-400">
                        {push.pcb_title} · {formatPushedAt(push.pushed_at)}
                      </span>
                    </span>
                    {confirming ? (
                      <span className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          disabled={deleting}
                          onClick={() => void handleDeletePush(push)}
                          className="rounded-lg bg-rose-600 px-2 py-1 text-[11px] font-medium text-white transition hover:bg-rose-500 disabled:opacity-45"
                        >
                          {deleting ? "删除中…" : "确认删除"}
                        </button>
                        <button
                          type="button"
                          disabled={deleting}
                          onClick={() => setConfirmDeleteId(null)}
                          className="rounded-lg px-2 py-1 text-[11px] font-medium text-zinc-500 transition hover:bg-black/[0.06] dark:text-zinc-400 dark:hover:bg-white/[0.08]"
                        >
                          取消
                        </button>
                      </span>
                    ) : (
                      <span className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          disabled={busy}
                          title="删除该快照（只删 Studio 这边的记录，不动嘉立创里的板子）"
                          onClick={() => setConfirmDeleteId(push.snapshot_id)}
                          className="rounded-lg p-1.5 text-zinc-400 transition hover:bg-black/[0.06] hover:text-rose-500 disabled:opacity-45 dark:text-zinc-500 dark:hover:bg-white/[0.08]"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                        <button
                          type="button"
                          disabled={loaded || busy}
                          onClick={() => handleLoadPush(push)}
                          className="shrink-0 rounded-lg bg-zinc-900 px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
                        >
                          {loading ? (
                            <span className="inline-flex items-center gap-1">
                              <Loader2 className="h-3 w-3 animate-spin" />
                              加载中…
                            </span>
                          ) : loaded ? (
                            "已加载"
                          ) : (
                            "加载"
                          )}
                        </button>
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {/* 应用 / 定位 */}
          <div className="space-y-2">
            <button
              type="button"
              disabled={Boolean(applyDisabledReason)}
              title={applyDisabledReason || undefined}
              onClick={() => void handleApplyToCanvas()}
              className="flex w-full items-center justify-center gap-2 rounded-xl bg-zinc-900 px-3 py-2 text-xs font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
            >
              {linkBusy === "apply" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <ArrowUpRight className="h-3.5 w-3.5" />
              )}
              应用到嘉立创画布
            </button>
            <button
              type="button"
              disabled={!isLive || !selectedHasCoords || linkBusy !== null || frozenInfo !== null}
              title={
                !isLive
                  ? "请先加载一个 Live Canvas 快照"
                  : !selectedHasCoords
                    ? "请先选中一个带坐标的告警"
                    : undefined
              }
              onClick={() => void handleLocateOnCanvas()}
              className="flex w-full items-center justify-center gap-2 rounded-xl border border-black/[0.12] bg-black/[0.03] px-3 py-2 text-xs font-medium text-zinc-800 transition hover:bg-black/[0.07] disabled:opacity-45 dark:border-white/[0.14] dark:bg-white/[0.05] dark:text-zinc-100 dark:hover:bg-white/[0.1]"
            >
              {linkBusy === "locate" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <LocateFixed className="h-3.5 w-3.5" />
              )}
              在嘉立创中定位
            </button>
            {isLive && pcbUuid && (frozenInfo !== null || lastLinkState === "STATE_UNKNOWN") && (
              <button
                type="button"
                disabled={linkBusy !== null}
                onClick={() => void handleReconcileOnCanvas()}
                className="flex w-full items-center justify-center gap-2 rounded-xl bg-amber-600 px-3 py-2 text-xs font-medium text-white transition hover:bg-amber-500 disabled:opacity-45"
              >
                {linkBusy === "reconcile" ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <RotateCcw className="h-3.5 w-3.5" />
                )}
                发送对账指令 (reconcile)
              </button>
            )}
            {lastBatchResults.length > 0 && (
              <div className="space-y-1 rounded-xl border border-black/[0.07] bg-black/[0.02] p-2 text-[10px] dark:border-white/[0.08] dark:bg-white/[0.03]">
                <div className="font-medium text-zinc-700 dark:text-zinc-200">
                  逐批执行状态 ({lastBatchResults.length})
                </div>
                {lastBatchResults.map((br, bIdx) => (
                  <div key={String(br.batch_id || bIdx)} className="flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-zinc-600 dark:text-zinc-300">
                      #{Number(br.index ?? bIdx) + 1} {String(br.finding_id || br.batch_id || "")}
                    </span>
                    <span className="shrink-0 font-mono text-zinc-700 dark:text-zinc-200">
                      {String(br.state || "")}
                    </span>
                  </div>
                ))}
              </div>
            )}
            {applyDisabledReason && linkBusy === null && (
              <p className="px-1 text-[11px] leading-relaxed text-zinc-500 dark:text-zinc-400">
                {applyDisabledReason}
              </p>
            )}
            {selectedOverlay && !selectedHasCoords && isLive && (
              <p className="px-1 text-[11px] text-zinc-500 dark:text-zinc-400">
                当前选中的告警没有坐标，无法定位。
              </p>
            )}
          </div>

          {/* 联动回执（只认 APPLIED_VERIFIED 为成功） */}
          {linkTone !== "idle" && linkMessage && (
            <div
              className={`flex items-start gap-1.5 rounded-xl border p-2.5 text-[11px] leading-relaxed ${
                linkTone === "success"
                  ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                  : linkTone === "waiting"
                    ? "border-black/[0.08] bg-black/[0.03] text-zinc-700 dark:border-white/[0.08] dark:bg-white/[0.04] dark:text-zinc-300"
                    : linkTone === "error"
                      ? "border-rose-500/35 bg-rose-500/10 text-rose-700 dark:text-rose-300"
                      : "border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300"
              }`}
            >
              {linkTone === "waiting" ? (
                <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin" />
              ) : linkTone === "success" ? (
                <Check className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              ) : (
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              )}
              <span>{linkMessage}</span>
            </div>
          )}
        </div>
      )}
    </div>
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
    <div className="mb-1 flex items-center justify-between text-[11px] text-zinc-700 dark:text-zinc-300">
      <span>{label}</span>
      <span className="font-mono font-medium">{value}</span>
    </div>
    <input
      type="range"
      min={min}
      max={max}
      step={step}
      value={value}
      onChange={(e) => onChange(Number(e.target.value))}
      className="w-full accent-zinc-900 dark:accent-zinc-100"
    />
  </div>
);

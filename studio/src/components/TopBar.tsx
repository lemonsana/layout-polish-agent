import React from "react";
import {
  ChevronRight,
  Columns2,
  Eye,
  FileCode2,
  MoveHorizontal,
  PanelLeft,
  RefreshCw,
  Settings,
} from "lucide-react";
import type { ViewportMode } from "../types/studio";

interface TopBarProps {
  projectName: string;
  pcbTitle: string;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  hasCompare: boolean;
  viewportMode: ViewportMode;
  onChangeViewportMode: (mode: ViewportMode) => void;
  onExitCompare: () => void;
  onRefreshAudit: () => void;
  onGenerateReport: () => void;
  onOpenSettings: () => void;
  busy: boolean;
  hasProject: boolean;
}

export const TopBar: React.FC<TopBarProps> = ({
  projectName,
  pcbTitle,
  drawerOpen,
  onToggleDrawer,
  hasCompare,
  viewportMode,
  onChangeViewportMode,
  onExitCompare,
  onRefreshAudit,
  onGenerateReport,
  onOpenSettings,
  busy,
  hasProject,
}) => {
  const effectiveMode: ViewportMode = hasCompare ? viewportMode : "inspect";

  return (
    <header className="relative flex h-10 shrink-0 items-center justify-between border-b border-zinc-200/80 bg-[#F5F5F7] px-3 dark:border-zinc-800/80 dark:bg-[#141416]">
      {/* Left: Drawer toggle + Obsidian/VS Code breadcrumb */}
      <div className="flex min-w-0 items-center gap-1.5 text-xs">
        <button
          type="button"
          onClick={onToggleDrawer}
          title={drawerOpen ? "折叠侧边工作区" : "展开侧边工作区"}
          className="flex h-7 w-7 items-center justify-center rounded-lg text-zinc-500 transition hover:bg-zinc-200/70 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
        >
          <PanelLeft className="h-4 w-4 stroke-[1.75]" />
        </button>

        <span className="font-medium text-zinc-500 dark:text-zinc-400">LayoutPolish</span>
        {projectName && (
          <>
            <ChevronRight className="h-3.5 w-3.5 text-zinc-400" />
            <span className="max-w-[180px] truncate font-medium text-zinc-800 dark:text-zinc-200">
              {projectName}
            </span>
          </>
        )}
        {pcbTitle && (
          <>
            <ChevronRight className="h-3.5 w-3.5 text-zinc-400" />
            <span className="max-w-[140px] truncate rounded-md bg-zinc-200/70 px-1.5 py-0.5 font-mono text-[11px] text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300">
              {pcbTitle}
            </span>
          </>
        )}
      </div>

      {/* Center: Quiet viewport mode pill */}
      <div className="hidden items-center gap-1 rounded-xl border border-zinc-200/90 bg-white p-0.5 shadow-sm sm:flex dark:border-zinc-800 dark:bg-[#1C1C1F]">
        <button
          type="button"
          onClick={() => onChangeViewportMode("inspect")}
          className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
            effectiveMode === "inspect"
              ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-950"
              : "text-zinc-500 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-100"
          }`}
        >
          <Eye className="h-3 w-3" />
          红线体检
        </button>
        <button
          type="button"
          disabled={!hasCompare}
          onClick={() => onChangeViewportMode("split")}
          className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[11px] font-medium transition disabled:opacity-35 ${
            effectiveMode === "split"
              ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-950"
              : "text-zinc-500 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-100"
          }`}
        >
          <MoveHorizontal className="h-3 w-3" />
          拉杆对比
        </button>
        <button
          type="button"
          disabled={!hasCompare}
          onClick={() => onChangeViewportMode("side-by-side")}
          className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[11px] font-medium transition disabled:opacity-35 ${
            effectiveMode === "side-by-side"
              ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-950"
              : "text-zinc-500 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-100"
          }`}
        >
          <Columns2 className="h-3 w-3" />
          双栏对比
        </button>
        {hasCompare && (
          <button
            type="button"
            onClick={onExitCompare}
            className="rounded-lg px-2 py-1 text-[11px] text-zinc-500 hover:text-rose-500"
          >
            退出
          </button>
        )}
      </div>

      {/* Right: Whisper-quiet actions */}
      <div className="flex items-center gap-1">
        <button
          type="button"
          disabled={!hasProject || busy}
          onClick={onRefreshAudit}
          title="重新扫描 M1–M5"
          className="inline-flex h-7 items-center gap-1.5 rounded-lg px-2 text-xs text-zinc-600 transition hover:bg-zinc-200/70 hover:text-zinc-900 disabled:opacity-40 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${busy ? "animate-spin" : ""}`} />
          <span className="hidden md:inline">刷新</span>
        </button>
        <button
          type="button"
          disabled={!hasProject || busy}
          onClick={onGenerateReport}
          title="导出独立 HTML 红线诊断报告"
          className="inline-flex h-7 items-center gap-1.5 rounded-lg px-2 text-xs text-zinc-600 transition hover:bg-zinc-200/70 hover:text-zinc-900 disabled:opacity-40 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
        >
          <FileCode2 className="h-3.5 w-3.5" />
          <span className="hidden md:inline">报告</span>
        </button>
        <button
          type="button"
          onClick={onOpenSettings}
          title="大模型与 CLI 设置"
          className="inline-flex h-7 w-7 items-center justify-center rounded-lg text-zinc-500 transition hover:bg-zinc-200/70 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
        >
          <Settings className="h-3.5 w-3.5" />
        </button>
      </div>

      {busy && (
        <div className="pointer-events-none absolute inset-x-0 bottom-0 h-[2px] overflow-hidden bg-zinc-300/40 dark:bg-zinc-800">
          <div className="h-full w-1/3 animate-pulse bg-zinc-900 dark:bg-zinc-200" />
        </div>
      )}
    </header>
  );
};

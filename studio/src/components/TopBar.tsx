import React from "react";
import {
  FileCode2,
  FolderOpen,
  Moon,
  RefreshCw,
  Settings,
  Sun,
  Upload,
} from "lucide-react";
import type { ProjectEntry, ThemeMode } from "../types/studio";

interface TopBarProps {
  projects: ProjectEntry[];
  selectedProject: string;
  onSelectProject: (path: string) => void;
  pcbTitles: string[];
  pcbIndex: number;
  onSelectPcbIndex: (idx: number) => void;
  onImportClick: () => void;
  onRefreshAudit: () => void;
  onGenerateReport: () => void;
  onOpenSettings: () => void;
  theme: ThemeMode;
  onToggleTheme: () => void;
  bridgeOnline: boolean;
  bridgeVersion: string;
  busy: boolean;
}

export const TopBar: React.FC<TopBarProps> = ({
  projects,
  selectedProject,
  onSelectProject,
  pcbTitles,
  pcbIndex,
  onSelectPcbIndex,
  onImportClick,
  onRefreshAudit,
  onGenerateReport,
  onOpenSettings,
  theme,
  onToggleTheme,
  bridgeOnline,
  bridgeVersion,
  busy,
}) => {
  return (
    <header className="relative flex h-12 shrink-0 items-center justify-between border-b border-slate-200 bg-white/90 px-3 backdrop-blur dark:border-slate-800/90 dark:bg-slate-950/95">
      <div className="flex items-center gap-2.5 overflow-x-auto">
        {/* Authentic #FFCC00 R1/C1 silkscreen mark */}
        <div className="flex items-center gap-2 pr-1">
          <div className="flex h-7 w-7 items-center justify-center rounded-lg border border-amber-400/30 bg-slate-900 shadow-inner">
            <svg className="h-5 w-5" viewBox="0 0 24 24" aria-hidden="true">
              <g
                fill="none"
                stroke="#FFCC00"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M4.45 3.96L4.45 12.84M4.45 3.96L8.26 3.96M8.26 3.96L9.53 4.38M9.53 4.38L9.95 4.81M9.95 4.81L10.37 5.65M10.37 5.65L10.37 6.5M10.37 6.5L9.95 7.34M9.95 7.34L9.53 7.77M9.53 7.77L8.26 8.19M8.26 8.19L4.45 8.19M7.41 8.19L10.37 12.84M13.33 5.65L14.18 5.23M14.18 5.23L15.45 3.96M15.45 3.96L15.45 12.84" />
                <path
                  d="M14.21 12.55L13.79 11.71M13.79 11.71L12.94 10.86M12.94 10.86L12.1 10.44M12.1 10.44L10.41 10.44M10.41 10.44L9.56 10.86M9.56 10.86L8.71 11.71M8.71 11.71L8.29 12.55M8.29 12.55L7.87 13.82M7.87 13.82L7.87 15.94M7.87 15.94L8.29 17.21M8.29 17.21L8.71 18.05M8.71 18.05L9.56 18.9M9.56 18.9L10.41 19.32M10.41 19.32L12.1 19.32M12.1 19.32L12.94 18.9M12.94 18.9L13.79 18.05M13.79 18.05L14.21 17.21M16.96 12.13L17.81 11.71M17.81 11.71L19.07 10.44M19.07 10.44L19.07 19.32"
                  opacity="0.72"
                />
              </g>
            </svg>
          </div>
          <div className="flex items-baseline gap-1.5">
            <span className="text-sm font-semibold tracking-tight text-slate-900 dark:text-slate-100">
              LayoutPolish
            </span>
            <span className="rounded bg-amber-400/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-amber-600 dark:text-amber-300">
              Studio
            </span>
          </div>
        </div>

        <div className="h-5 w-px bg-slate-200 dark:bg-slate-800" />

        {/* Project selector */}
        <div className="flex items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 dark:border-slate-800 dark:bg-slate-900">
          <FolderOpen className="h-3.5 w-3.5 text-amber-500" />
          <select
            aria-label="选择工程"
            value={selectedProject}
            onChange={(e) => onSelectProject(e.target.value)}
            className="max-w-[230px] bg-transparent text-xs font-medium text-slate-800 outline-none dark:text-slate-200"
          >
            {projects.length === 0 && <option value="">暂无工程，请拖入 .epro2</option>}
            {projects.map((p) => (
              <option key={p.path} value={p.path} className="bg-white dark:bg-slate-900">
                {p.name} ({p.source})
              </option>
            ))}
          </select>
        </div>

        {/* Multi-PCB board switcher */}
        {pcbTitles.length > 1 && (
          <div className="flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 p-0.5 dark:border-slate-800 dark:bg-slate-900">
            {pcbTitles.map((title, idx) => (
              <button
                key={`${title}-${idx}`}
                type="button"
                onClick={() => onSelectPcbIndex(idx)}
                className={`rounded-md px-2 py-0.5 text-[11px] font-medium transition ${
                  idx === pcbIndex
                    ? "bg-amber-400 text-slate-950 shadow-sm"
                    : "text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100"
                }`}
              >
                {title}
              </button>
            ))}
          </div>
        )}

        <button
          type="button"
          onClick={onImportClick}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:border-amber-400/60 hover:text-amber-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300 dark:hover:border-amber-400/50 dark:hover:text-amber-300"
        >
          <Upload className="h-3.5 w-3.5" />
          导入 .epro2
        </button>
      </div>

      <div className="flex items-center gap-1.5">
        <div
          className="hidden items-center gap-1.5 rounded-full border border-slate-200 bg-slate-50 px-2.5 py-1 text-[11px] text-slate-600 sm:flex dark:border-slate-800 dark:bg-slate-900 dark:text-slate-400"
          title="本地确定性引擎状态"
        >
          <span
            className={`h-2 w-2 rounded-full ${
              bridgeOnline ? "bg-emerald-400 shadow-[0_0_8px_#34d399]" : "bg-rose-400"
            }`}
          />
          <span>{bridgeOnline ? `引擎在线 v${bridgeVersion}` : "引擎离线"}</span>
        </div>

        <button
          type="button"
          onClick={onRefreshAudit}
          disabled={!selectedProject || busy}
          className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-45 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
          title="重新加载几何与 M1–M5 体检"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${busy ? "animate-spin text-amber-400" : ""}`} />
          <span className="hidden md:inline">刷新体检</span>
        </button>

        <button
          type="button"
          onClick={onGenerateReport}
          disabled={!selectedProject || busy}
          className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-45 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
          title="生成并打开独立 SVG/HTML 红线诊断报告"
        >
          <FileCode2 className="h-3.5 w-3.5 text-sky-400" />
          <span className="hidden md:inline">HTML 报告</span>
        </button>

        <button
          type="button"
          onClick={onOpenSettings}
          className="inline-flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 transition hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
          title="12 家大模型配置与嘉立创 CLI 检测"
        >
          <Settings className="h-3.5 w-3.5" />
        </button>

        <button
          type="button"
          onClick={onToggleTheme}
          className="inline-flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 transition hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800"
          title="切换深色 / 浅色主题"
        >
          {theme === "dark" ? <Sun className="h-3.5 w-3.5 text-amber-300" /> : <Moon className="h-3.5 w-3.5" />}
        </button>
      </div>

      {busy && (
        <div className="pointer-events-none absolute inset-x-0 bottom-0 h-[2px] overflow-hidden bg-amber-500/20">
          <div className="h-full w-1/3 animate-pulse bg-amber-400" />
        </div>
      )}
    </header>
  );
};

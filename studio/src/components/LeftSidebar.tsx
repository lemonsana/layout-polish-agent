import React, { useState } from "react";
import {
  ChevronLeft,
  ChevronRight,
  Clock,
  Eye,
  EyeOff,
  FolderPlus,
  History,
  Layers,
  UploadCloud,
} from "lucide-react";
import type { LayerVisibility, ProjectEntry, SnapshotItem } from "../types/studio";

interface LeftSidebarProps {
  collapsed: boolean;
  onToggleCollapse: () => void;
  projects: ProjectEntry[];
  selectedProject: string;
  onSelectProject: (path: string) => void;
  onAddProjectPath: (path: string) => Promise<void>;
  onImportFiles: (files: FileList | null) => void;
  snapshots: SnapshotItem[];
  selectedSnapshot: string | null;
  onSelectSnapshot: (snapId: string | null) => void;
  layers: LayerVisibility;
  onChangeLayers: (next: LayerVisibility) => void;
}

const LAYER_ITEMS: Array<{
  key: keyof Omit<LayerVisibility, "pourOpacity">;
  label: string;
  color: string;
}> = [
  { key: "board", label: "板框与禁布区", color: "#94a3b8" },
  { key: "poursL1", label: "顶层铺铜 (L1)", color: "#b91c1c" },
  { key: "poursL2", label: "底层铺铜 (L2)", color: "#1d4ed8" },
  { key: "poursInner", label: "内层铺铜", color: "#10b981" },
  { key: "tracksL1", label: "顶层走线 (L1)", color: "#ef4444" },
  { key: "tracksL2", label: "底层走线 (L2)", color: "#3b82f6" },
  { key: "tracksInner", label: "内层走线", color: "#06b6d4" },
  { key: "pads", label: "焊盘 (SMD/THT)", color: "#f87171" },
  { key: "vias", label: "过孔 (Via)", color: "#34d399" },
  { key: "footprintOutlines", label: "封装外框", color: "#cbd5e1" },
  { key: "silkscreen", label: "丝印位号与标脚", color: "#FFCC00" },
  { key: "overlays", label: "M1–M5 红线标注", color: "#fb7185" },
];

export const LeftSidebar: React.FC<LeftSidebarProps> = ({
  collapsed,
  onToggleCollapse,
  projects,
  selectedProject,
  onSelectProject,
  onAddProjectPath,
  onImportFiles,
  snapshots,
  selectedSnapshot,
  onSelectSnapshot,
  layers,
  onChangeLayers,
}) => {
  const [tab, setTab] = useState<"project" | "layers">("project");
  const [pathInput, setPathInput] = useState("");
  const [pathError, setPathError] = useState("");

  if (collapsed) {
    return (
      <aside className="flex w-10 shrink-0 flex-col items-center border-r border-slate-200 bg-white py-2 dark:border-slate-800/90 dark:bg-slate-950">
        <button
          type="button"
          onClick={onToggleCollapse}
          className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-900 dark:hover:bg-slate-800 dark:hover:text-slate-100"
          title="展开左侧栏"
        >
          <ChevronRight className="h-4 w-4" />
        </button>
        <div className="mt-4 flex flex-col gap-3">
          <button
            type="button"
            onClick={() => {
              setTab("project");
              onToggleCollapse();
            }}
            className="rounded-lg p-1.5 text-slate-500 hover:text-amber-400"
            title="工程与快照"
          >
            <History className="h-4 w-4" />
          </button>
          <button
            type="button"
            onClick={() => {
              setTab("layers");
              onToggleCollapse();
            }}
            className="rounded-lg p-1.5 text-slate-500 hover:text-amber-400"
            title="图层控制"
          >
            <Layers className="h-4 w-4" />
          </button>
        </div>
      </aside>
    );
  }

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

  const applyPreset = (preset: "all" | "silkscreen" | "power") => {
    if (preset === "all") {
      onChangeLayers({
        board: true,
        poursL2: true,
        poursInner: true,
        poursL1: true,
        tracksL2: true,
        tracksInner: true,
        tracksL1: true,
        pads: true,
        vias: true,
        footprintOutlines: true,
        silkscreen: true,
        overlays: true,
        pourOpacity: 0.24,
      });
    } else if (preset === "silkscreen") {
      onChangeLayers({
        ...layers,
        board: true,
        poursL2: false,
        poursInner: false,
        poursL1: false,
        tracksL2: false,
        tracksInner: false,
        tracksL1: false,
        pads: true,
        vias: true,
        footprintOutlines: true,
        silkscreen: true,
        overlays: true,
      });
    } else {
      onChangeLayers({
        ...layers,
        board: true,
        poursL2: true,
        poursInner: true,
        poursL1: true,
        tracksL2: true,
        tracksInner: true,
        tracksL1: true,
        pads: true,
        vias: true,
        footprintOutlines: false,
        silkscreen: false,
        overlays: true,
        pourOpacity: 0.36,
      });
    }
  };

  return (
    <aside className="flex w-64 shrink-0 flex-col border-r border-slate-200 bg-white dark:border-slate-800/90 dark:bg-slate-950">
      <div className="flex items-center justify-between border-b border-slate-200 px-2.5 py-2 dark:border-slate-800">
        <div className="grid flex-1 grid-cols-2 gap-1 rounded-lg bg-slate-100 p-0.5 dark:bg-slate-900">
          <button
            type="button"
            onClick={() => setTab("project")}
            className={`flex items-center justify-center gap-1 rounded-md py-1 text-[11px] font-medium transition ${
              tab === "project"
                ? "bg-white text-slate-900 shadow-sm dark:bg-slate-800 dark:text-slate-100"
                : "text-slate-500 hover:text-slate-800 dark:hover:text-slate-200"
            }`}
          >
            <History className="h-3.5 w-3.5" />
            工程/快照
          </button>
          <button
            type="button"
            onClick={() => setTab("layers")}
            className={`flex items-center justify-center gap-1 rounded-md py-1 text-[11px] font-medium transition ${
              tab === "layers"
                ? "bg-white text-slate-900 shadow-sm dark:bg-slate-800 dark:text-slate-100"
                : "text-slate-500 hover:text-slate-800 dark:hover:text-slate-200"
            }`}
          >
            <Layers className="h-3.5 w-3.5" />
            图层控制
          </button>
        </div>
        <button
          type="button"
          onClick={onToggleCollapse}
          className="ml-1.5 rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800"
          title="收起左侧栏"
        >
          <ChevronLeft className="h-4 w-4" />
        </button>
      </div>

      {tab === "project" ? (
        <div className="flex-1 space-y-4 overflow-y-auto p-3">
          {/* Dropzone */}
          <label className="flex cursor-pointer flex-col items-center justify-center gap-1.5 rounded-xl border border-dashed border-slate-300 bg-slate-50/70 px-3 py-3 text-center transition hover:border-amber-400 hover:bg-amber-400/5 dark:border-slate-700 dark:bg-slate-900/60">
            <UploadCloud className="h-5 w-5 text-amber-400" />
            <span className="text-xs font-medium text-slate-700 dark:text-slate-200">
              拖放或选择 `.epro2` 工程
            </span>
            <span className="text-[10px] text-slate-500">
              自动按嘉立创规范解包为 `.eprj3`
            </span>
            <input
              type="file"
              accept=".epro2,.zip"
              className="hidden"
              onChange={(e) => onImportFiles(e.target.files)}
            />
          </label>

          {/* Local .eprj3 path add */}
          <form onSubmit={handleAddPath} className="space-y-1.5">
            <label className="block text-[11px] font-medium text-slate-500 dark:text-slate-400">
              挂载本地 `.eprj3` 路径
            </label>
            <div className="flex gap-1">
              <input
                type="text"
                value={pathInput}
                onChange={(e) => setPathInput(e.target.value)}
                placeholder="C:\path\to\board.eprj3"
                className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] outline-none focus:border-amber-400 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
              />
              <button
                type="submit"
                className="inline-flex items-center justify-center rounded-lg border border-slate-200 bg-slate-100 px-2 text-slate-700 hover:bg-slate-200 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
                title="添加工程"
              >
                <FolderPlus className="h-3.5 w-3.5" />
              </button>
            </div>
            {pathError && <p className="text-[10px] text-rose-400">{pathError}</p>}
          </form>

          {/* Project list */}
          <div>
            <div className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
              可用工程 ({projects.length})
            </div>
            <div className="space-y-1">
              {projects.map((p) => {
                const active = p.path === selectedProject;
                return (
                  <button
                    key={p.path}
                    type="button"
                    onClick={() => onSelectProject(p.path)}
                    className={`w-full rounded-lg border px-2.5 py-2 text-left transition ${
                      active
                        ? "border-amber-400/70 bg-amber-400/10 text-slate-900 dark:text-amber-200"
                        : "border-transparent bg-slate-50 text-slate-700 hover:border-slate-200 dark:bg-slate-900/70 dark:text-slate-300 dark:hover:border-slate-800"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="truncate text-xs font-medium">{p.name}</span>
                      <span className="shrink-0 rounded bg-slate-200/80 px-1.5 py-0.5 text-[9px] font-medium uppercase text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                        {p.source}
                      </span>
                    </div>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Snapshot history timeline */}
          <div>
            <div className="mb-1.5 flex items-center justify-between">
              <span className="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                写回快照时间线 ({snapshots.length})
              </span>
              {selectedSnapshot && (
                <button
                  type="button"
                  onClick={() => onSelectSnapshot(null)}
                  className="text-[10px] font-medium text-amber-500 hover:underline"
                >
                  退出对比
                </button>
              )}
            </div>
            {snapshots.length === 0 ? (
              <p className="rounded-lg border border-slate-200/70 bg-slate-50/70 p-2.5 text-[11px] text-slate-500 dark:border-slate-800 dark:bg-slate-900/40">
                暂无 `.epcb2.bak` 快照。执行「安全写回」后会自动生成可回溯对比快照。
              </p>
            ) : (
              <div className="space-y-1.5">
                {snapshots.map((snap) => {
                  const active = selectedSnapshot === snap.id;
                  return (
                    <button
                      key={snap.id}
                      type="button"
                      onClick={() => onSelectSnapshot(active ? null : snap.id)}
                      className={`w-full rounded-lg border p-2 text-left transition ${
                        active
                          ? "border-emerald-400/70 bg-emerald-500/10"
                          : "border-slate-200 bg-slate-50/60 hover:border-slate-300 dark:border-slate-800 dark:bg-slate-900/60"
                      }`}
                    >
                      <div className="flex items-center gap-1.5 text-[11px] font-medium text-slate-800 dark:text-slate-200">
                        <Clock className="h-3 w-3 shrink-0 text-emerald-400" />
                        <span className="truncate">{snap.pcb_name}</span>
                      </div>
                      <div className="mt-0.5 flex items-center justify-between text-[10px] text-slate-500">
                        <span>{snap.mtime_iso.replace("T", " ")}</span>
                        <span>{(snap.size_bytes / 1024).toFixed(0)} KB</span>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      ) : (
        <div className="flex-1 space-y-4 overflow-y-auto p-3">
          {/* Quick presets */}
          <div>
            <div className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
              视图预设
            </div>
            <div className="grid grid-cols-3 gap-1">
              <button
                type="button"
                onClick={() => applyPreset("all")}
                className="rounded-lg border border-slate-200 bg-slate-50 py-1 text-[11px] font-medium text-slate-700 hover:border-amber-400 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300"
              >
                全层
              </button>
              <button
                type="button"
                onClick={() => applyPreset("silkscreen")}
                className="rounded-lg border border-slate-200 bg-slate-50 py-1 text-[11px] font-medium text-slate-700 hover:border-amber-400 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300"
              >
                丝印审视
              </button>
              <button
                type="button"
                onClick={() => applyPreset("power")}
                className="rounded-lg border border-slate-200 bg-slate-50 py-1 text-[11px] font-medium text-slate-700 hover:border-amber-400 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300"
              >
                电源地平面
              </button>
            </div>
          </div>

          {/* Pour opacity */}
          <div>
            <div className="mb-1 flex items-center justify-between text-[11px] text-slate-500">
              <span>铺铜透明度</span>
              <span className="font-mono">{Math.round(layers.pourOpacity * 100)}%</span>
            </div>
            <input
              type="range"
              min={0.05}
              max={0.75}
              step={0.05}
              value={layers.pourOpacity}
              onChange={(e) =>
                onChangeLayers({ ...layers, pourOpacity: Number(e.target.value) })
              }
              className="w-full accent-amber-400"
            />
          </div>

          {/* Layer checkboxes */}
          <div className="space-y-1">
            {LAYER_ITEMS.map((item) => {
              const on = layers[item.key];
              return (
                <button
                  key={item.key}
                  type="button"
                  onClick={() => onChangeLayers({ ...layers, [item.key]: !on })}
                  className={`flex w-full items-center justify-between rounded-lg border px-2.5 py-1.5 text-xs transition ${
                    on
                      ? "border-slate-200 bg-slate-50 text-slate-800 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200"
                      : "border-transparent bg-transparent text-slate-400 hover:bg-slate-100/60 dark:hover:bg-slate-900/40"
                  }`}
                >
                  <span className="flex items-center gap-2">
                    <span
                      className="h-2.5 w-2.5 rounded-sm"
                      style={{ backgroundColor: item.color, opacity: on ? 1 : 0.35 }}
                    />
                    <span>{item.label}</span>
                  </span>
                  {on ? (
                    <Eye className="h-3.5 w-3.5 text-slate-400" />
                  ) : (
                    <EyeOff className="h-3.5 w-3.5 text-slate-500" />
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </aside>
  );
};

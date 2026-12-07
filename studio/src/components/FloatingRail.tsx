import React, { useEffect, useRef, useState } from "react";
import {
  Coins,
  FileText,
  FolderOpen,
  Gauge,
  Home,
  Layers,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Sun,
  Upload,
} from "lucide-react";
import type { RailTab, ThemeMode } from "../types/studio";

interface FloatingRailProps {
  activeTab: RailTab;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  onSelectTab: (tab: RailTab) => void;
  onOpenFolder: () => void;
  onImportEpro2: () => void;
  onOpenSettings: () => void;
  theme: ThemeMode;
  onToggleTheme: () => void;
  bridgeOnline: boolean;
  issueCount: number;
}

const RAIL_ITEMS: Array<{
  id: RailTab;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}> = [
  { id: "workspace", label: "工作区与快照", icon: Home },
  { id: "audit", label: "体检红线 M1–M5", icon: ShieldCheck },
  { id: "optimize", label: "丝印与倒角调优", icon: SlidersHorizontal },
  { id: "layers", label: "图层控制", icon: Layers },
  { id: "ai", label: "AI 副驾驶", icon: Sparkles },
  { id: "t7", label: "SMT 降本与装配图", icon: Coins },
  { id: "report", label: "诊断报告", icon: FileText },
];

export const FloatingRail: React.FC<FloatingRailProps> = ({
  activeTab,
  drawerOpen,
  onToggleDrawer,
  onSelectTab,
  onOpenFolder,
  onImportEpro2,
  onOpenSettings,
  theme,
  onToggleTheme,
  bridgeOnline,
  issueCount,
}) => {
  const [plusOpen, setPlusOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!plusOpen) return;
    const onDocClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setPlusOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, [plusOpen]);

  return (
    <nav
      aria-label="主导航"
      className="relative z-40 flex h-full w-[52px] shrink-0 flex-col items-center justify-between py-2.5 select-none"
    >
      {/* Top group: Sidebar collapse button + Primary + action + nav icons inside the same glass module */}
      <div className="flex flex-col items-center gap-1.5">
        <button
          type="button"
          onClick={onToggleDrawer}
          title={drawerOpen ? "收起侧边抽屉" : "展开侧边抽屉"}
          className="flex h-9 w-9 items-center justify-center rounded-xl text-zinc-600 transition hover:bg-black/[0.06] hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
        >
          {drawerOpen ? (
            <PanelLeftClose className="h-[18px] w-[18px] stroke-[1.75]" />
          ) : (
            <PanelLeftOpen className="h-[18px] w-[18px] stroke-[1.75]" />
          )}
        </button>

        {/* Primary + button */}
        <div ref={menuRef} className="relative my-0.5">
          <button
            type="button"
            onClick={() => setPlusOpen((v) => !v)}
            title="导入 .epro2 或打开本地 .eprj3 工程"
            className="flex h-9 w-9 items-center justify-center rounded-xl bg-zinc-900 text-white shadow-sm transition hover:bg-zinc-800 active:scale-95 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
          >
            <Plus className="h-4 w-4 stroke-[2.2]" />
          </button>

          {plusOpen && (
            <div className="studio-glass absolute left-12 top-0 z-50 w-52 rounded-xl p-1.5">
              <button
                type="button"
                onClick={() => {
                  setPlusOpen(false);
                  onImportEpro2();
                }}
                className="flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-xs font-medium text-zinc-800 transition hover:bg-black/[0.06] dark:text-zinc-100 dark:hover:bg-white/[0.08]"
              >
                <Upload className="h-3.5 w-3.5 text-zinc-500 dark:text-zinc-400" />
                导入 .epro2 工程归档
              </button>
              <button
                type="button"
                onClick={() => {
                  setPlusOpen(false);
                  onOpenFolder();
                }}
                className="flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-xs font-medium text-zinc-800 transition hover:bg-black/[0.06] dark:text-zinc-100 dark:hover:bg-white/[0.08]"
              >
                <FolderOpen className="h-3.5 w-3.5 text-zinc-500 dark:text-zinc-400" />
                打开本地 .eprj3 文件夹
              </button>
            </div>
          )}
        </div>

        <div className="my-0.5 h-px w-6 bg-black/[0.08] dark:bg-white/[0.09]" />

        {RAIL_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = drawerOpen && activeTab === item.id;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => onSelectTab(item.id)}
              title={item.label}
              className={`group relative flex h-9 w-9 items-center justify-center rounded-xl transition ${
                active
                  ? "bg-black/[0.09] text-zinc-950 shadow-sm dark:bg-white/[0.14] dark:text-white"
                  : "text-zinc-600 hover:bg-black/[0.05] hover:text-zinc-950 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
              }`}
            >
              <Icon className="h-[18px] w-[18px] stroke-[1.75]" />
              {item.id === "audit" && issueCount > 0 && (
                <span className="absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full bg-amber-500" />
              )}
            </button>
          );
        })}
      </div>

      {/* Bottom utility group */}
      <div className="flex flex-col items-center gap-1.5">
        <div className="my-1 h-px w-6 bg-black/[0.08] dark:bg-white/[0.09]" />

        <button
          type="button"
          onClick={onOpenSettings}
          title="12 家大模型配置与嘉立创 CLI 检测"
          className="flex h-9 w-9 items-center justify-center rounded-xl text-zinc-600 transition hover:bg-black/[0.05] hover:text-zinc-950 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
        >
          <Gauge className="h-[18px] w-[18px] stroke-[1.75]" />
        </button>

        <button
          type="button"
          onClick={onToggleTheme}
          title={theme === "dark" ? "切换浅色毛玻璃" : "切换深色毛玻璃"}
          className="flex h-9 w-9 items-center justify-center rounded-xl text-zinc-600 transition hover:bg-black/[0.05] hover:text-zinc-950 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
        >
          {theme === "dark" ? (
            <Sun className="h-[18px] w-[18px] stroke-[1.75]" />
          ) : (
            <Moon className="h-[18px] w-[18px] stroke-[1.75]" />
          )}
        </button>

        {/* Brand R1/C1 Mini Badge with green online indicator */}
        <button
          type="button"
          onClick={onOpenSettings}
          title={bridgeOnline ? "本地引擎在线" : "本地引擎离线"}
          className="relative mt-0.5 flex h-9 w-9 items-center justify-center rounded-xl bg-zinc-900 shadow-sm transition hover:opacity-90 dark:bg-zinc-950"
        >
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
          <span
            className={`absolute -right-0.5 -top-0.5 h-2.5 w-2.5 rounded-full ring-2 ring-white/80 dark:ring-[#14161C] ${
              bridgeOnline ? "bg-emerald-500" : "bg-rose-500"
            }`}
          />
        </button>
      </div>
    </nav>
  );
};

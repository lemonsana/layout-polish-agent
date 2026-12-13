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
  ScrollText,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Sun,
  Upload,
} from "lucide-react";
import { useSpringDriver } from "../lib/motion";
import type { RailTab, ThemeMode } from "../types/studio";

interface FloatingRailProps {
  activeTab: RailTab;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  onSelectTab: (tab: RailTab) => void;
  onOpenFolder: () => void;
  onImportEpro2: () => void;
  theme: ThemeMode;
  onToggleTheme: () => void;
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
  { id: "auditlog", label: "审计日志", icon: ScrollText },
];

const INDICATOR_OMEGA = 16;

export const FloatingRail: React.FC<FloatingRailProps> = ({
  activeTab,
  drawerOpen,
  onToggleDrawer,
  onSelectTab,
  onOpenFolder,
  onImportEpro2,
  theme,
  onToggleTheme,
  issueCount,
}) => {
  const [plusOpen, setPlusOpen] = useState(false);
  const [placed, setPlaced] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  const itemRefs = useRef<Partial<Record<RailTab, HTMLButtonElement | null>>>({});
  const indicatorRef = useRef<HTMLDivElement>(null);
  const placedOnce = useRef(false);

  const indicator = useSpringDriver(0, INDICATOR_OMEGA, (value) => {
    if (indicatorRef.current) {
      indicatorRef.current.style.transform = `translateY(${value.toFixed(2)}px)`;
    }
  });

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

  // The indicator travels to the active tab. It stays hidden until the first
  // placement, so it never flashes at the top of the rail on page load.
  useEffect(() => {
    const el = drawerOpen ? itemRefs.current[activeTab] : null;
    if (!el) {
      setPlaced(false);
      return;
    }
    if (!placedOnce.current) {
      placedOnce.current = true;
      indicator.current?.jump(el.offsetTop);
    } else {
      indicator.current?.setTarget(el.offsetTop);
    }
    setPlaced(true);
  }, [activeTab, drawerOpen, indicator]);

  return (
    <nav
      aria-label="主导航"
      className="relative z-40 flex h-full w-[52px] shrink-0 flex-col items-center justify-between pt-2.5 pb-[52px] select-none"
    >
      {/* Top group: Sidebar collapse button + Primary + action + nav icons inside the same glass module */}
      <div className="flex flex-col items-center gap-1.5">
        <button
          type="button"
          onClick={onToggleDrawer}
          title={drawerOpen ? "收起侧边抽屉" : "展开侧边抽屉"}
          className="lp-rail-btn flex h-9 w-9 items-center justify-center rounded-xl text-zinc-600 hover:bg-black/[0.06] hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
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
            className="lp-rail-btn flex h-9 w-9 items-center justify-center rounded-xl bg-zinc-900 text-white shadow-sm hover:bg-zinc-800 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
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
                className="lp-rail-btn flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-xs font-medium text-zinc-800 hover:bg-black/[0.06] dark:text-zinc-100 dark:hover:bg-white/[0.08]"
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
                className="lp-rail-btn flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-xs font-medium text-zinc-800 hover:bg-black/[0.06] dark:text-zinc-100 dark:hover:bg-white/[0.08]"
              >
                <FolderOpen className="h-3.5 w-3.5 text-zinc-500 dark:text-zinc-400" />
                打开本地 .eprj3 文件夹
              </button>
            </div>
          )}
        </div>

        <div className="my-0.5 h-px w-6 bg-black/[0.08] dark:bg-white/[0.09]" />

        <div className="relative flex flex-col items-center gap-1.5">
          <div
            ref={indicatorRef}
            aria-hidden="true"
            className={`lp-indicator pointer-events-none ${
              placed && drawerOpen ? "opacity-100" : "opacity-0"
            }`}
          />

          {RAIL_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = drawerOpen && activeTab === item.id;
            return (
              <button
                key={item.id}
                ref={(el) => {
                  itemRefs.current[item.id] = el;
                }}
                type="button"
                onClick={() => onSelectTab(item.id)}
                title={item.label}
                aria-current={active ? "page" : undefined}
                className={`lp-rail-btn group relative flex h-9 w-9 items-center justify-center rounded-xl ${
                  active
                    ? "text-zinc-950 dark:text-white"
                    : "text-zinc-600 hover:bg-black/[0.05] hover:text-zinc-950 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
                }`}
              >
                <Icon className="relative h-[18px] w-[18px] stroke-[1.75]" />
                {item.id === "audit" && issueCount > 0 && (
                  <span className="absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full bg-amber-500" />
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* Bottom utility group; the 系统 trigger sits below it in the last rail slot */}
      <div className="flex flex-col items-center gap-1.5">
        <div className="my-1 h-px w-6 bg-black/[0.08] dark:bg-white/[0.09]" />

        <button
          type="button"
          onClick={onToggleTheme}
          title={theme === "dark" ? "切换浅色毛玻璃" : "切换深色毛玻璃"}
          className="lp-rail-btn flex h-9 w-9 items-center justify-center rounded-xl text-zinc-600 hover:bg-black/[0.05] hover:text-zinc-950 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
        >
          {theme === "dark" ? (
            <Sun className="h-[18px] w-[18px] stroke-[1.75]" />
          ) : (
            <Moon className="h-[18px] w-[18px] stroke-[1.75]" />
          )}
        </button>

        {/* Reserved for the model-usage entry; no behaviour yet. */}
        <button
          type="button"
          disabled
          title="接入模型剩余用量（尚未开放）"
          aria-label="接入模型剩余用量"
          className="lp-rail-btn flex h-9 w-9 items-center justify-center rounded-xl text-zinc-600 dark:text-zinc-400"
        >
          <Gauge className="h-[18px] w-[18px] stroke-[1.75]" />
        </button>
      </div>
    </nav>
  );
};

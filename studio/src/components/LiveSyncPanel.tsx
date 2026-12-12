import React from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  Loader2,
  Radio,
  RefreshCw,
} from "lucide-react";
import type { LiveSyncStatusResponse } from "../types/studio";

interface LiveSyncPanelProps {
  status: LiveSyncStatusResponse | null;
  busy: boolean;
  activeProject: string;
  onRefresh: () => void;
  onLoadLiveCanvas: (projectId: string) => void;
  onRequestCapture: () => void;
}

export const LiveSyncPanel: React.FC<LiveSyncPanelProps> = ({
  status,
  busy,
  activeProject,
  onRefresh,
  onLoadLiveCanvas,
  onRequestCapture,
}) => {
  const connected = Boolean(status?.connected && status?.active_session);
  const sess = status?.active_session || null;
  const projectId = sess?.project_id || "";
  const isLoaded = Boolean(projectId && activeProject === projectId);
  const canRebuildPours = sess?.capabilities?.rebuildAllCopperRegions;
  const lastCmd = status?.recent_commands?.[0] || null;

  return (
    <div className="space-y-2 rounded-xl border border-black/[0.08] bg-black/[0.03] p-2.5 text-xs dark:border-white/[0.09] dark:bg-white/[0.04]">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-medium text-zinc-900 dark:text-zinc-100">
          <span
            className={`h-2 w-2 rounded-full ${
              connected
                ? "animate-pulse bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.8)]"
                : "bg-zinc-400 dark:bg-zinc-600"
            }`}
          />
          <span>{connected ? "嘉立创在线画布已连接" : "嘉立创在线画布未连接"}</span>
        </div>
        <button
          type="button"
          onClick={onRefresh}
          disabled={busy}
          title="刷新在线画布连接状态"
          className="rounded-md p-1 text-zinc-500 transition hover:bg-black/[0.06] hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-white/[0.08] dark:hover:text-zinc-100"
        >
          <RefreshCw className={`h-3 w-3 ${busy ? "animate-spin" : ""}`} />
        </button>
      </div>

      {sess ? (
        <div className="space-y-1.5 text-[11px] text-zinc-600 dark:text-zinc-300">
          <div className="flex items-center justify-between gap-2">
            <span className="truncate font-medium text-zinc-800 dark:text-zinc-100">
              {sess.pcb_title || sess.title}
            </span>
            <span className="shrink-0 font-mono text-[10px] text-zinc-500 dark:text-zinc-400">
              v{sess.client_version || "0.9"} · 快照 {sess.snapshot_count}
            </span>
          </div>

          {canRebuildPours === false && (
            <div className="flex items-start gap-1 rounded-lg bg-amber-500/15 px-2 py-1 text-[10px] text-amber-700 dark:text-amber-300">
              <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
              <span>当前 EDA API 不支持自动重铺铜，倒角后请按 Shift+B 手动重建。</span>
            </div>
          )}

          <div className="flex gap-1.5 pt-0.5">
            {projectId ? (
              <button
                type="button"
                disabled={busy}
                onClick={() => onLoadLiveCanvas(projectId)}
                className={`flex flex-1 items-center justify-center gap-1 rounded-lg px-2 py-1.5 text-[11px] font-medium transition ${
                  isLoaded
                    ? "bg-emerald-600 text-white"
                    : "bg-zinc-900 text-white hover:bg-zinc-800 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
                } disabled:opacity-45`}
              >
                {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <Download className="h-3 w-3" />}
                {isLoaded ? "已加载在线画布" : "加载在线画布"}
              </button>
            ) : null}
            <button
              type="button"
              disabled={busy || !connected}
              onClick={onRequestCapture}
              className="inline-flex items-center justify-center gap-1 rounded-lg border border-black/[0.12] px-2 py-1.5 text-[11px] font-medium text-zinc-700 transition hover:bg-black/[0.06] disabled:opacity-45 dark:border-white/[0.14] dark:text-zinc-200 dark:hover:bg-white/[0.08]"
            >
              <Radio className="h-3 w-3" />
              {projectId ? "重抓" : "抓取在线画布"}
            </button>
          </div>
        </div>
      ) : (
        <p className="text-[11px] leading-relaxed text-zinc-500 dark:text-zinc-400">
          在嘉立创 EDA 安装启用 `.eext` 后，点击顶部菜单「推送到 Studio」即可在此加载/重抓画布。写回仍走下方联动区的预演 + 执行令牌 + 插件确认，Live Sync 本身只读。
        </p>
      )}

      <p className="text-[10px] leading-relaxed text-zinc-500 dark:text-zinc-400">
        Live Sync 为只读通道（加载/重抓/定位）；画布写回只走 mailbox + 执行令牌 + 插件端确认。
      </p>

      {lastCmd && (
        <div className="flex items-center justify-between gap-2 border-t border-black/[0.06] pt-1.5 text-[10px] text-zinc-500 dark:border-white/[0.07] dark:text-zinc-400">
          <span className="flex items-center gap-1 truncate">
            <CheckCircle2
              className={`h-3 w-3 shrink-0 ${
                lastCmd.status === "succeeded"
                  ? "text-emerald-500"
                  : lastCmd.status === "failed"
                    ? "text-rose-500"
                    : "text-amber-500"
              }`}
            />
            最近同步：{lastCmd.kind} ({lastCmd.status})
          </span>
        </div>
      )}
    </div>
  );
};

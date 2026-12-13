import React, { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";
import { studioApi } from "../api/client";
import type { AuditLogEvent, AuditLogResponse } from "../types/studio";

interface AuditLogPanelProps {
  project: string;
  projectLoaded: boolean;
}

const PAGE = 100;

function formatTime(at?: number): string {
  if (!at) return "—";
  const d = new Date(at * 1000);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString("zh-CN", { hour12: false });
}

export const AuditLogPanel: React.FC<AuditLogPanelProps> = ({
  project,
  projectLoaded,
}) => {
  const [data, setData] = useState<AuditLogResponse | null>(null);
  const [events, setEvents] = useState<AuditLogEvent[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    async (offset: number) => {
      if (!project) return;
      setLoading(true);
      setError(null);
      try {
        const res = await studioApi.getAuditLog(project, PAGE, offset);
        setData(res);
        setEvents((prev) => (offset === 0 ? res.events : [...prev, ...res.events]));
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setLoading(false);
      }
    },
    [project]
  );

  useEffect(() => {
    setData(null);
    setEvents([]);
    setError(null);
    if (project) void load(0);
  }, [project, load]);

  const broken = data?.chains.filter((c) => !c.ok) ?? [];

  return (
    <div className="flex-1 space-y-3 overflow-y-auto p-3.5">
      <div className="flex items-center justify-between">
        <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
          审计日志
        </div>
        <button
          type="button"
          disabled={!project || loading}
          onClick={() => void load(0)}
          className="lp-rail-btn flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] text-zinc-600 hover:bg-black/[0.05] disabled:opacity-45 dark:text-zinc-400 dark:hover:bg-white/[0.08]"
        >
          {loading ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <RefreshCw className="h-3.5 w-3.5" />
          )}
          刷新
        </button>
      </div>
      <p className="text-[11px] leading-relaxed text-zinc-500 dark:text-zinc-400">
        本工程的授权、执行、验证与回滚记录（只读）。每条事件带 SHA-256
        哈希链，篡改或截断会被检出；日志不保存令牌与工程内容。
      </p>

      {!projectLoaded || !project ? (
        <div className="rounded-xl border border-black/[0.06] p-3 text-xs text-zinc-500 dark:border-white/[0.08] dark:text-zinc-400">
          先选择或导入一个工程，再查看它的审计日志。
        </div>
      ) : error ? (
        <div className="flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/[0.06] p-3 text-xs text-red-700 dark:text-red-300">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <span>读取审计日志失败：{error}</span>
        </div>
      ) : data && data.total === 0 ? (
        <div className="rounded-xl border border-black/[0.06] p-3 text-xs text-zinc-500 dark:border-white/[0.08] dark:text-zinc-400">
          本工程尚无审计记录。执行一次写回或选择性修复后，记录会出现在这里。
        </div>
      ) : data ? (
        <>
          {data.chain_ok ? (
            <div className="flex items-center gap-2 rounded-xl border border-emerald-500/30 bg-emerald-500/[0.06] px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300">
              <CheckCircle2 className="h-4 w-4 shrink-0" />
              哈希链完整 · 共 {data.total} 条事件
              {data.chains.length > 1 ? `（跨 ${data.chains.length} 个日志文件）` : ""}
            </div>
          ) : (
            <div className="flex items-start gap-2 rounded-xl border border-red-500/40 bg-red-500/[0.08] px-3 py-2 text-xs text-red-700 dark:text-red-300">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
              <span>
                哈希链校验失败：
                {broken
                  .map((c) => `${c.file} 第 ${(c.broken_at ?? 0) + 1} 条（${c.reason}）`)
                  .join("；")}
                。日志可能被篡改或截断，请勿据此信任后续记录。
              </span>
            </div>
          )}

          <ul className="space-y-1.5">
            {events.map((ev, i) => (
              <li
                key={`${ev.event_hash ?? "corrupt"}-${i}`}
                className="rounded-xl border border-black/[0.06] px-3 py-2 dark:border-white/[0.08]"
              >
                <div className="flex items-baseline justify-between gap-2">
                  <span className="text-xs font-medium text-zinc-800 dark:text-zinc-100">
                    {ev.corrupt_line ? "损坏的日志行" : ev.summary}
                  </span>
                  <span className="shrink-0 text-[10px] tabular-nums text-zinc-400">
                    {formatTime(ev.at)}
                  </span>
                </div>
                {ev.event_hash ? (
                  <div className="mt-0.5 truncate font-mono text-[10px] text-zinc-400">
                    #{String(ev.event_hash).slice(0, 12)} · {ev.log_file}
                  </div>
                ) : null}
              </li>
            ))}
          </ul>

          {events.length < data.total && (
            <button
              type="button"
              disabled={loading}
              onClick={() => void load(events.length)}
              className="flex w-full items-center justify-center gap-2 rounded-xl border border-black/[0.08] px-3 py-2 text-xs font-medium text-zinc-700 transition hover:bg-black/[0.04] disabled:opacity-45 dark:border-white/[0.1] dark:text-zinc-200 dark:hover:bg-white/[0.06]"
            >
              {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              加载更多（已显示 {events.length} / {data.total}）
            </button>
          )}
        </>
      ) : (
        <div className="flex items-center gap-2 text-xs text-zinc-500 dark:text-zinc-400">
          <Loader2 className="h-4 w-4 animate-spin" /> 正在读取审计日志…
        </div>
      )}
    </div>
  );
};

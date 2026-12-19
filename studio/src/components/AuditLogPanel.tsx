import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";
import { studioApi } from "../api/client";
import type {
  AuditLogEvent,
  AuditLogResponse,
  FindingCollectionResponse,
} from "../types/studio";

interface AuditLogPanelProps {
  project: string;
  projectLoaded: boolean;
  findings?: FindingCollectionResponse | null;
}

const PAGE = 100;

function formatTime(at?: number): string {
  if (!at) return "—";
  const d = new Date(at * 1000);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString("zh-CN", { hour12: false });
}

function nodeColor(ev: AuditLogEvent): string {
  if (ev.corrupt_line) return "bg-red-500";
  const status = String(ev.status || "");
  if (status.startsWith("APPLIED_VERIFIED") || status === "COMPLETED")
    return "bg-emerald-500";
  if (status.includes("UNVERIFIED") || status === "PARTIAL") return "bg-sky-500";
  if (status === "FAILED" || status === "STATE_UNKNOWN" || status === "ROLLED_BACK")
    return "bg-rose-500";
  if (ev.event_type === "authorization_issued") return "bg-amber-500";
  return "bg-zinc-400";
}

function asRecord(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v)
    ? (v as Record<string, unknown>)
    : null;
}

function eventDetails(ev: AuditLogEvent): string[] {
  const lines: string[] = [];
  const findingIds = ev.finding_ids;
  if (Array.isArray(findingIds) && findingIds.length > 0) {
    lines.push(`finding ${findingIds.length} 项`);
  }
  const boards = Array.isArray(ev.boards) ? ev.boards : [];
  for (const raw of boards) {
    const board = asRecord(raw);
    if (!board) continue;
    const results = Array.isArray(board.results) ? board.results : [];
    const byStatus = new Map<string, number>();
    for (const r of results) {
      const rec = asRecord(r);
      const st = String(rec?.status || "?");
      byStatus.set(st, (byStatus.get(st) || 0) + 1);
    }
    if (byStatus.size > 0) {
      lines.push(
        `${String(board.pcb_title || "板")}：` +
          Array.from(byStatus.entries())
            .map(([st, n]) => `${st}×${n}`)
            .join(" · ")
      );
    }
    const perm = board.permission_decisions;
    if (Array.isArray(perm) && perm.length > 0) {
      const modes = new Set(
        perm.map((d) => String(asRecord(d)?.effective_mode || asRecord(d)?.mode || ""))
      );
      lines.push(`权限判定 ${perm.length} 项（${Array.from(modes).filter(Boolean).join("/")}）`);
    }
    if (board.repair_authorization) {
      const auth = asRecord(board.repair_authorization);
      lines.push(
        `修复授权 ${String(auth?.mode || "")}` +
          (auth?.level ? `/${String(auth.level)}` : "") +
          (Array.isArray(auth?.switches) && auth.switches.length
            ? ` 开关 ${auth.switches.join(",")}`
            : "")
      );
    }
  }
  const gate = asRecord(ev.drc_gate);
  if (gate) {
    lines.push(
      `DRC 门禁 ${String(gate.status || "")}` +
        (gate.before_count !== undefined
          ? ` ${String(gate.before_count)}→${String(gate.after_count)} 新增 ${String(gate.new_count ?? "?")}`
          : "") +
        (gate.passed === true ? "（通过）" : gate.passed === false ? "（未通过）" : "（未验证）")
    );
  }
  const scope = asRecord(ev.verification_scope);
  if (scope) {
    const levels = asRecord(scope.levels) || scope;
    const parts = Object.entries(levels)
      .filter(([, v]) => typeof v === "string")
      .map(([k, v]) => `${k}=${String(v)}`);
    if (parts.length > 0) lines.push(`验证范围 ${parts.join(" · ")}`);
  }
  const notVerified = ev.not_verified;
  if (Array.isArray(notVerified) && notVerified.length > 0) {
    lines.push(`未验证：${notVerified.map(String).join("；")}`);
  }
  return lines;
}

/** Evidence-chain timeline (stage 6c): current board four-state
 * verdict + evidence-grade summary on top, then the hash-chained
 * audit events as a timeline (prev_hash -> event_hash per node,
 * expandable basis details).  Data is the existing audit-log API;
 * nothing is inferred beyond counting what the events carry. */
export const AuditLogPanel: React.FC<AuditLogPanelProps> = ({
  project,
  projectLoaded,
  findings = null,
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

  const evidenceSummary = useMemo(() => {
    const list = findings?.findings || [];
    const grades = new Map<string, number>();
    for (const f of list) {
      const level = f.confidence?.level || "未标注";
      grades.set(level, (grades.get(level) || 0) + 1);
    }
    return {
      total: findings?.total ?? list.length,
      verdict: findings?.verdict_counts ?? null,
      grades: Array.from(grades.entries()).sort((a, b) => b[1] - a[1]),
    };
  }, [findings]);

  return (
    <div className="flex-1 space-y-3 overflow-y-auto p-3.5">
      <div className="flex items-center justify-between">
        <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
          证据链时间线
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
        哈希链（prev → event），篡改或截断会被检出；日志不保存令牌与工程内容。
      </p>

      {evidenceSummary.verdict && (
        <div
          data-evidence-summary="true"
          className="space-y-1.5 rounded-xl border border-black/[0.06] p-3 dark:border-white/[0.08]"
        >
          <div className="text-[11px] font-medium text-zinc-700 dark:text-zinc-200">
            当前板判定（共 {evidenceSummary.total} 项 finding）
          </div>
          <div className="flex flex-wrap gap-1.5 text-[11px]">
            <span className="rounded-full bg-rose-500/15 px-2 py-0.5 text-rose-600 dark:text-rose-300">
              FAIL 已确认 {evidenceSummary.verdict.FAIL}
            </span>
            <span className="rounded-full bg-amber-500/15 px-2 py-0.5 text-amber-700 dark:text-amber-300">
              REVIEW 待审 {evidenceSummary.verdict.REVIEW}
            </span>
            <span className="rounded-full bg-sky-500/15 px-2 py-0.5 text-sky-700 dark:text-sky-300">
              UNKNOWN 未知 {evidenceSummary.verdict.UNKNOWN}
            </span>
            <span className="rounded-full bg-black/[0.06] px-2 py-0.5 text-zinc-600 dark:bg-white/[0.08] dark:text-zinc-300">
              PASS 不产生 finding（完整性评估才有）
            </span>
          </div>
          {evidenceSummary.grades.length > 0 && (
            <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
              证据等级：
              {evidenceSummary.grades.map(([g, n]) => `${g}×${n}`).join(" · ")}
            </div>
          )}
        </div>
      )}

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

          <ol className="relative ml-1.5 space-y-2 border-l border-black/[0.1] pl-4 dark:border-white/[0.12]">
            {events.map((ev, i) => {
              const details = eventDetails(ev);
              const prevHash = String(ev.prev_hash || "");
              return (
                <li key={`${ev.event_hash ?? "corrupt"}-${i}`} className="relative">
                  <span
                    className={`absolute -left-[21px] top-2 h-2.5 w-2.5 rounded-full ring-2 ring-white dark:ring-zinc-900 ${nodeColor(ev)}`}
                  />
                  <div className="rounded-xl border border-black/[0.06] px-3 py-2 dark:border-white/[0.08]">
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
                        {prevHash ? `${prevHash.slice(0, 8)} → ` : "genesis → "}#
                        {String(ev.event_hash).slice(0, 12)} · {ev.log_file}
                        {ev.stream_seq ? ` · seq ${String(ev.stream_seq)}` : ""}
                      </div>
                    ) : null}
                    {details.length > 0 && (
                      <details className="mt-1">
                        <summary className="cursor-pointer text-[11px] text-zinc-500 dark:text-zinc-400">
                          依据详情（{details.length}）
                        </summary>
                        <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[11px] leading-relaxed text-zinc-600 dark:text-zinc-300">
                          {details.map((d, di) => (
                            <li key={di} className="break-words">{d}</li>
                          ))}
                        </ul>
                      </details>
                    )}
                  </div>
                </li>
              );
            })}
          </ol>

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

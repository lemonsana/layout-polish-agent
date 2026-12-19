import React from "react";
import { Check, Loader2, Play, X } from "lucide-react";
import type { DrcGate } from "../types/studio";

export interface DemoStepState {
  selectedCount: number;
  candidatePool: boolean;
  previewReady: boolean;
  previewOps: number | null;
  applied: boolean;
  appliedSummary: string | null;
  drcGate: DrcGate | null;
  verifyDrc: boolean;
  readOnly: boolean;
  isLiveOrExample: boolean;
  busy: boolean;
}

interface RepairDemoBarProps {
  state: DemoStepState;
  onPreview: () => void;
  onApply: () => void;
  onOpenAuditLog: () => void;
  onClose: () => void;
}

function drcLabel(state: DemoStepState): string {
  const gate = state.drcGate;
  if (!state.applied) return "写回后对比";
  if (!gate) {
    return state.verifyDrc
      ? "DRC 结果未返回（未验证）"
      : "未启用 DRC 对比（未验证）";
  }
  const counts =
    gate.before_count !== undefined && gate.after_count !== undefined
      ? ` ${gate.before_count}→${gate.after_count}，新增 ${gate.new_count ?? "?"}`
      : "";
  if (gate.passed === true) return `DRC 通过${counts}`;
  if (gate.passed === false) return `DRC 未通过${counts}（${gate.status}）`;
  return `DRC ${gate.status}${counts}（未验证）`;
}

/** Guided repair demo chain (stage 6a):
 * select -> preview -> apply -> DRC compare -> audit log.
 * One-click entry only selects + previews (dry-run); the write-back
 * step always needs its own explicit click here. */
export const RepairDemoBar: React.FC<RepairDemoBarProps> = ({
  state,
  onPreview,
  onApply,
  onOpenAuditLog,
  onClose,
}) => {
  const steps: Array<{ label: string; detail: string; done: boolean; active: boolean }> = [
    {
      label: "1 选中",
      detail: state.candidatePool
        ? "候选池=全部可修"
        : state.selectedCount > 0
          ? `已选 ${state.selectedCount} 项`
          : "勾选可修 finding",
      done: state.selectedCount > 0 || state.candidatePool,
      active: state.selectedCount === 0 && !state.candidatePool,
    },
    {
      label: "2 预演",
      detail: state.previewReady
        ? `Dry-Run 完成${state.previewOps !== null ? ` · ${state.previewOps} 条操作` : ""}，拉杆对比`
        : "Dry-Run 预演，不落盘",
      done: state.previewReady || state.applied,
      active: !state.previewReady && !state.applied,
    },
    {
      label: "3 修复写回",
      detail: state.applied
        ? state.appliedSummary || "已写回"
        : state.readOnly
          ? "只读模式零写"
          : state.isLiveOrExample
            ? "实时画布/示例板不落盘"
            : "确认后安全写回（快照+令牌）",
      done: state.applied,
      active: state.previewReady && !state.applied,
    },
    {
      label: "4 DRC 对比",
      detail: drcLabel(state),
      done: state.applied && state.drcGate?.passed === true,
      active: state.applied && state.drcGate?.passed !== true,
    },
    {
      label: "5 审计日志",
      detail: "哈希链记录授权/执行/验证",
      done: false,
      active: state.applied,
    },
  ];

  return (
    <div
      data-repair-demo="true"
      className="studio-glass pointer-events-auto absolute bottom-3 left-1/2 z-30 w-[min(860px,94vw)] -translate-x-1/2 rounded-2xl px-3.5 py-2.5"
    >
      <div className="flex items-center gap-2">
        <span className="shrink-0 text-xs font-semibold text-zinc-900 dark:text-zinc-100">
          修复演示链
        </span>
        <div className="flex min-w-0 flex-1 items-stretch gap-1.5">
          {steps.map((s) => (
            <div
              key={s.label}
              className={`min-w-0 flex-1 rounded-xl px-2 py-1.5 text-[11px] ${
                s.done
                  ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                  : s.active
                    ? "bg-amber-500/15 text-amber-800 dark:text-amber-200"
                    : "bg-black/[0.04] text-zinc-500 dark:bg-white/[0.05] dark:text-zinc-400"
              }`}
            >
              <div className="flex items-center gap-1 font-medium">
                {s.done && <Check className="h-3 w-3 shrink-0" />}
                <span className="truncate">{s.label}</span>
              </div>
              <div className="truncate text-[10px] opacity-80" title={s.detail}>
                {s.detail}
              </div>
            </div>
          ))}
        </div>
        {!state.previewReady && !state.applied ? (
          <button
            type="button"
            disabled={state.busy || (state.selectedCount === 0 && !state.candidatePool)}
            onClick={onPreview}
            className="flex shrink-0 items-center gap-1 rounded-lg bg-zinc-900 px-2.5 py-1.5 text-[11px] font-medium text-white disabled:opacity-40 dark:bg-zinc-100 dark:text-zinc-950"
          >
            {state.busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <Play className="h-3 w-3" />}
            预演
          </button>
        ) : state.previewReady && !state.applied ? (
          <button
            type="button"
            disabled={state.busy || state.readOnly || state.isLiveOrExample}
            onClick={onApply}
            title={
              state.readOnly
                ? "只读模式零写"
                : state.isLiveOrExample
                  ? "实时画布请走画布联动应用；示例板只读"
                  : "确认写回（执行令牌绑定本次预演）"
            }
            className="shrink-0 rounded-lg bg-emerald-600 px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-emerald-500 disabled:opacity-40"
          >
            确认修复写回
          </button>
        ) : (
          <button
            type="button"
            onClick={onOpenAuditLog}
            className="shrink-0 rounded-lg bg-zinc-900 px-2.5 py-1.5 text-[11px] font-medium text-white dark:bg-zinc-100 dark:text-zinc-950"
          >
            看审计日志
          </button>
        )}
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭修复演示链"
          className="shrink-0 rounded-lg p-1 text-zinc-500 hover:bg-black/[0.05] dark:text-zinc-400 dark:hover:bg-white/[0.08]"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
    </div>
  );
};

import React, { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, ShieldAlert, Sparkles, X } from "lucide-react";
import { studioApi } from "../api/client";
import type {
  EvidenceQaResponse,
  EvidenceQuestionKind,
  FindingItem,
} from "../types/studio";

interface EvidenceSidebarProps {
  finding: FindingItem | null;
  project: string;
  pcbIndex: number;
  model: string;
  repairContext: Record<string, unknown> | null;
  onClose: () => void;
}

const QUESTIONS: Array<[EvidenceQuestionKind, string]> = [
  ["why_reported", "为什么报"],
  ["why_fix", "为什么这么修"],
  ["if_not_fixed", "不修会怎样"],
];

const MODE_LABEL: Record<EvidenceQaResponse["mode"], string> = {
  structured: "结构化证据（无模型推断）",
  model: "模型回答（引用已校验）",
  model_unknown: "模型表示证据不足",
  citation_rejected: "模型回答引用校验失败，已拒绝",
  structured_fallback: "模型调用失败，降级结构化证据",
};

function verdictStyle(verdict: string): string {
  if (verdict === "FAIL") return "bg-rose-500/15 text-rose-600 dark:text-rose-300";
  if (verdict === "REVIEW") return "bg-amber-500/15 text-amber-700 dark:text-amber-300";
  return "bg-sky-500/15 text-sky-700 dark:text-sky-300";
}

/** Right sidebar: evidence Q&A for the clicked finding (stage 5).
 * Answers come from POST /api/studio/evidence-qa; the packet is
 * assembled server-side from the re-collected finding.  Without a
 * configured/selected model the backend returns structured evidence
 * only -- this panel never invents an explanation locally. */
export const EvidenceSidebar: React.FC<EvidenceSidebarProps> = ({
  finding,
  project,
  pcbIndex,
  model,
  repairContext,
  onClose,
}) => {
  const [question, setQuestion] = useState<EvidenceQuestionKind>("why_reported");
  const [result, setResult] = useState<EvidenceQaResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const ask = useCallback(
    async (kind: EvidenceQuestionKind) => {
      if (!finding || !project) return;
      const seq = ++seqRef.current;
      setQuestion(kind);
      setLoading(true);
      setError(null);
      try {
        const res = await studioApi.evidenceQa({
          project,
          finding_id: finding.finding_id,
          question_kind: kind,
          model,
          pcb_index: pcbIndex,
          repair_context: repairContext,
        });
        if (seq !== seqRef.current) return;
        setResult(res);
      } catch (err) {
        if (seq !== seqRef.current) return;
        setError(err instanceof Error ? err.message : String(err));
        setResult(null);
      } finally {
        if (seq === seqRef.current) setLoading(false);
      }
    },
    [finding, project, model, pcbIndex, repairContext]
  );

  useEffect(() => {
    setResult(null);
    setError(null);
    if (finding) void ask("why_reported");
    // Re-ask only when the clicked finding / board / model changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [finding?.finding_id, project, pcbIndex, model]);

  if (!finding) return null;
  const packet = result?.packet;

  return (
    <aside
      data-evidence-sidebar="true"
      className="studio-glass pointer-events-auto absolute bottom-3 right-3 top-3 z-30 flex w-[340px] max-w-[86vw] flex-col rounded-2xl"
    >
      <div className="flex items-start justify-between gap-2 border-b border-black/[0.07] px-3.5 py-3 dark:border-white/[0.08]">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5 text-[10px] font-medium text-zinc-500 dark:text-zinc-400">
            <Sparkles className="h-3.5 w-3.5 text-amber-500" />
            <span>
              {finding.module} · {finding.rule}
            </span>
            <span className={`rounded-full px-1.5 py-0.5 ${verdictStyle(finding.verdict)}`}>
              {finding.verdict}
              {finding.verdict === "REVIEW"
                ? " 待审"
                : finding.verdict === "UNKNOWN"
                  ? " 未知"
                  : " 已确认"}
            </span>
            <span>证据等级 {finding.confidence?.level || "未标注"}</span>
            {finding.fixable ? (
              <span className="rounded bg-emerald-500/15 px-1 py-0.5 text-emerald-700 dark:text-emerald-300">
                可修复·{finding.fix_command}
              </span>
            ) : (
              <span className="rounded bg-black/[0.06] px-1 py-0.5 dark:bg-white/[0.08]">
                仅建议
              </span>
            )}
          </div>
          <div className="mt-1 text-xs font-semibold leading-snug text-zinc-900 dark:text-zinc-100">
            {finding.title}
          </div>
          <div className="mt-0.5 break-all font-mono text-[10px] text-zinc-400">
            {finding.finding_id}
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭证据侧边栏"
          className="shrink-0 rounded-lg p-1 text-zinc-500 hover:bg-black/[0.05] dark:text-zinc-400 dark:hover:bg-white/[0.08]"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="flex gap-1.5 px-3.5 pt-3">
        {QUESTIONS.map(([kind, label]) => (
          <button
            key={kind}
            type="button"
            disabled={loading}
            onClick={() => void ask(kind)}
            className={`flex-1 rounded-lg px-2 py-1.5 text-[11px] font-medium transition disabled:opacity-50 ${
              question === kind
                ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-950"
                : "border border-black/[0.1] text-zinc-700 hover:bg-black/[0.04] dark:border-white/[0.12] dark:text-zinc-200 dark:hover:bg-white/[0.06]"
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="flex-1 space-y-3 overflow-y-auto px-3.5 py-3 text-xs leading-relaxed">
        {loading && (
          <div className="flex items-center gap-2 text-zinc-500 dark:text-zinc-400">
            <Loader2 className="h-4 w-4 animate-spin" /> 正在组装证据包…
          </div>
        )}
        {error && (
          <div className="flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/[0.06] p-3 text-red-700 dark:text-red-300">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
            <span>证据问答失败：{error}</span>
          </div>
        )}
        {result && !loading && (
          <>
            <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-zinc-500 dark:text-zinc-400">
              <span className="rounded-full bg-black/[0.06] px-1.5 py-0.5 font-medium dark:bg-white/[0.08]">
                {MODE_LABEL[result.mode]}
              </span>
              {result.model && <span>模型 {result.model}</span>}
              {result.citation_check && (
                <span>
                  引用 {result.citation_check.cited.join(" ") || "无"}
                  {result.citation_check.has_rule_id ? " · 含规则 ID" : " · 缺规则 ID"}
                </span>
              )}
            </div>
            <div className="whitespace-pre-wrap break-words text-zinc-800 dark:text-zinc-100">
              {result.answer}
            </div>
            {result.notice && (
              <div className="text-[11px] text-zinc-500 dark:text-zinc-400">
                {result.notice}
              </div>
            )}
            {packet && packet.unverified.length > 0 && (
              <div className="rounded-xl border border-amber-500/30 bg-amber-500/[0.06] p-2.5">
                <div className="mb-1 font-medium text-amber-700 dark:text-amber-300">
                  未验证 / 限制
                </div>
                <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-zinc-700 dark:text-zinc-300">
                  {packet.unverified.map((u, i) => (
                    <li key={i}>{u}</li>
                  ))}
                </ul>
              </div>
            )}
            {packet && (
              <details className="rounded-xl border border-black/[0.07] p-2.5 dark:border-white/[0.08]">
                <summary className="cursor-pointer text-[11px] font-medium text-zinc-700 dark:text-zinc-200">
                  证据包引用（{packet.citations.length} 条）
                  {packet.rule_registered ? "" : " · 规则未注册"}
                </summary>
                <div className="mt-2 space-y-2">
                  {packet.citations.map((c) => (
                    <div key={c.id}>
                      <div className="text-[11px] font-medium text-zinc-600 dark:text-zinc-300">
                        [{c.id}] {c.label}
                      </div>
                      <pre className="mt-0.5 max-h-40 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-black/[0.04] p-2 font-mono text-[10px] text-zinc-600 dark:bg-black/35 dark:text-zinc-400">
                        {typeof c.value === "string"
                          ? c.value
                          : JSON.stringify(c.value, null, 1)}
                      </pre>
                    </div>
                  ))}
                </div>
              </details>
            )}
          </>
        )}
        {!result && !loading && !error && (
          <div className="text-zinc-500 dark:text-zinc-400">
            选择上方问题，基于该 finding 的证据包回答；引用不到的内容会明示不知道。
          </div>
        )}
      </div>
    </aside>
  );
};

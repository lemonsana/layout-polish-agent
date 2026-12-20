import React, { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, SendHorizonal, ShieldAlert, Sparkles, X } from "lucide-react";
import { studioApi } from "../api/client";
import type {
  EvidenceQaResponse,
  EvidenceQuestionKind,
  FindingItem,
} from "../types/studio";

interface EvidenceSidebarProps {
  open: boolean;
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
interface ChatTurn {
  role: "user" | "assistant";
  content: string;
  mode?: EvidenceQaResponse["mode"];
  notice?: string | null;
}

export const EvidenceSidebar: React.FC<EvidenceSidebarProps> = ({
  open,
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
  // Chat history is keyed by finding_id: switching findings shows that
  // finding's own conversation; closing/reopening keeps everything
  // because this component stays mounted (open only toggles visibility).
  const [chats, setChats] = useState<Record<string, ChatTurn[]>>({});
  const [draft, setDraft] = useState("");
  const [chatLoading, setChatLoading] = useState(false);
  const chatSeqRef = useRef(0);
  const scrollRef = useRef<HTMLDivElement>(null);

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

  const sendFollowup = useCallback(async () => {
    const text = draft.trim();
    if (!text || !finding || !project || chatLoading) return;
    const fid = finding.finding_id;
    const history = (chats[fid] || []).map((t) => ({
      role: t.role,
      content: t.content,
    }));
    const seq = ++chatSeqRef.current;
    setDraft("");
    setChatLoading(true);
    setChats((prev) => ({
      ...prev,
      [fid]: [...(prev[fid] || []), { role: "user", content: text }],
    }));
    try {
      const res = await studioApi.evidenceQa({
        project,
        finding_id: fid,
        question_kind: "followup",
        model,
        pcb_index: pcbIndex,
        repair_context: repairContext,
        user_question: text,
        history,
      });
      if (seq !== chatSeqRef.current) return;
      setChats((prev) => ({
        ...prev,
        [fid]: [
          ...(prev[fid] || []),
          { role: "assistant", content: res.answer, mode: res.mode, notice: res.notice },
        ],
      }));
    } catch (err) {
      if (seq !== chatSeqRef.current) return;
      setChats((prev) => ({
        ...prev,
        [fid]: [
          ...(prev[fid] || []),
          {
            role: "assistant",
            content: `追问失败：${err instanceof Error ? err.message : String(err)}`,
          },
        ],
      }));
    } finally {
      if (seq === chatSeqRef.current) setChatLoading(false);
    }
  }, [draft, finding, project, model, pcbIndex, repairContext, chats, chatLoading]);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [chats, finding?.finding_id, open]);

  // Stay mounted while closed (hidden) so evidence + chat history
  // survive close/reopen; only visibility toggles.
  const hiddenCls = open ? "" : "hidden ";
  if (!finding) {
    return (
      <aside
        data-evidence-sidebar="true"
        className={`${hiddenCls}studio-glass pointer-events-auto absolute bottom-3 right-3 top-3 z-30 flex w-[340px] max-w-[86vw] flex-col rounded-2xl`}
      >
        <div className="flex items-start justify-between gap-2 border-b border-black/[0.07] px-3.5 py-3 dark:border-white/[0.08]">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-zinc-900 dark:text-zinc-100">
            <Sparkles className="h-3.5 w-3.5 text-amber-500" /> 证据侧边栏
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
        <div className="flex-1 px-3.5 py-4 text-xs leading-relaxed text-zinc-500 dark:text-zinc-400">
          还没有选中问题。在体检列表或画布上点击任意 finding，这里会显示它的
          结构化证据、未验证限制与证据包引用，并可继续追问；关闭再打开会
          保留上次点击的问题与对话。
        </div>
      </aside>
    );
  }
  const packet = result?.packet;

  return (
    <aside
      data-evidence-sidebar="true"
      className={`${hiddenCls}studio-glass pointer-events-auto absolute bottom-3 right-3 top-3 z-30 flex w-[340px] max-w-[86vw] flex-col rounded-2xl`}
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

      <div ref={scrollRef} className="flex-1 space-y-3 overflow-y-auto px-3.5 py-3 text-xs leading-relaxed">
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
        {(chats[finding.finding_id] || []).length > 0 && (
          <div className="space-y-2 border-t border-black/[0.07] pt-3 dark:border-white/[0.08]">
            <div className="text-[10px] font-medium text-zinc-500 dark:text-zinc-400">
              追问记录（仅本 finding）
            </div>
            {(chats[finding.finding_id] || []).map((turn, i) => (
              <div
                key={i}
                className={`rounded-xl px-2.5 py-2 ${
                  turn.role === "user"
                    ? "ml-6 bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-950"
                    : "mr-2 border border-black/[0.07] text-zinc-800 dark:border-white/[0.08] dark:text-zinc-100"
                }`}
              >
                <div className="whitespace-pre-wrap break-words">{turn.content}</div>
                {turn.mode && (
                  <div className="mt-1 text-[10px] opacity-70">
                    {MODE_LABEL[turn.mode]}
                    {turn.notice ? ` · ${turn.notice}` : ""}
                  </div>
                )}
              </div>
            ))}
            {chatLoading && (
              <div className="flex items-center gap-2 text-zinc-500 dark:text-zinc-400">
                <Loader2 className="h-4 w-4 animate-spin" /> 正在基于证据包回答…
              </div>
            )}
          </div>
        )}
      </div>

      <div className="border-t border-black/[0.07] px-3.5 py-3 dark:border-white/[0.08]">
        <div className="flex items-end gap-1.5">
          <textarea
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void sendFollowup();
              }
            }}
            rows={2}
            maxLength={500}
            placeholder="继续追问这个 finding…（回答须引用证据，引用不到会明示不知道）"
            aria-label="追问输入框"
            className="flex-1 resize-none rounded-xl border border-black/[0.1] bg-transparent px-2.5 py-2 text-xs leading-relaxed text-zinc-800 outline-none placeholder:text-zinc-400 focus:border-amber-400/60 dark:border-white/[0.12] dark:text-zinc-100"
          />
          <button
            type="button"
            disabled={!draft.trim() || chatLoading}
            onClick={() => void sendFollowup()}
            aria-label="发送追问"
            className="shrink-0 rounded-xl bg-zinc-900 p-2 text-white transition disabled:opacity-40 dark:bg-zinc-100 dark:text-zinc-950"
          >
            <SendHorizonal className="h-4 w-4" />
          </button>
        </div>
        <div className="mt-1.5 text-[10px] text-zinc-400">
          Enter 发送 · Shift+Enter 换行 · 无模型时追问降级为结构化证据，不虚构回答
        </div>
      </div>
    </aside>
  );
};

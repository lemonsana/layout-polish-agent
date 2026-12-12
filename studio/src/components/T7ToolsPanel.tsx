import React, { useEffect, useState } from "react";
import {
  AlertTriangle,
  Banknote,
  CheckCircle2,
  Download,
  ExternalLink,
  Loader2,
  Printer,
  ShieldAlert,
} from "lucide-react";
import { studioApi } from "../api/client";
import type { AssemblyExportResponse, SmtCostResponse } from "../types/studio";

interface T7ToolsPanelProps {
  project: string;
  pcbIndex: number;
  projectLoaded: boolean;
}

export const T7ToolsPanel: React.FC<T7ToolsPanelProps> = ({
  project,
  pcbIndex,
  projectLoaded,
}) => {
  const [smtLoading, setSmtLoading] = useState(false);
  const [smtData, setSmtData] = useState<SmtCostResponse | null>(null);
  const [smtError, setSmtError] = useState<string | null>(null);

  const [asmSide, setAsmSide] = useState<"both" | "top" | "bottom">("both");
  const [asmFormat, setAsmFormat] = useState<"html" | "svg">("html");
  const [asmLoading, setAsmLoading] = useState(false);
  const [asmData, setAsmData] = useState<AssemblyExportResponse | null>(null);
  const [asmError, setAsmError] = useState<string | null>(null);

  useEffect(() => {
    setSmtData(null);
    setSmtError(null);
    setAsmData(null);
    setAsmError(null);
  }, [project, pcbIndex]);

  const handleAnalyzeSmt = async () => {
    if (!project) return;
    setSmtLoading(true);
    setSmtError(null);
    try {
      const res = await studioApi.getSmtCost(project, pcbIndex);
      setSmtData(res);
    } catch (err) {
      setSmtError(err instanceof Error ? err.message : String(err));
    } finally {
      setSmtLoading(false);
    }
  };

  const handleExportAssembly = async () => {
    if (!project) return;
    setAsmLoading(true);
    setAsmError(null);
    try {
      const effectiveFmt = asmSide === "both" ? "html" : asmFormat;
      const res = await studioApi.exportAssembly({
        project,
        side: asmSide,
        format: effectiveFmt,
        pcb_index: pcbIndex,
      });
      setAsmData(res);
    } catch (err) {
      setAsmError(err instanceof Error ? err.message : String(err));
    } finally {
      setAsmLoading(false);
    }
  };

  const openReport = async () => {
    if (asmData) await studioApi.openReportInBrowser(asmData.report_id);
  };

  const downloadReport = async () => {
    if (!asmData) return;
    const full = await studioApi.reportUrlWithToken(asmData.download_url);
    window.open(full, "_blank", "noopener,noreferrer");
  };

  return (
    <div className="flex-1 space-y-5 overflow-y-auto p-3.5 text-xs">
      {/* T7-A: SMT Basic Part Cost Advisor */}
      <section className="space-y-2.5">
        <div className="flex items-center justify-between">
          <div className="font-semibold text-zinc-900 dark:text-zinc-100">
            SMT 扩展库基础库平替清单
          </div>
          <span className="rounded-md bg-emerald-500/15 px-1.5 py-0.5 font-mono text-[10px] font-medium text-emerald-600 dark:text-emerald-400">
            ¥20/组
          </span>
        </div>

        <button
          type="button"
          disabled={!projectLoaded || smtLoading}
          onClick={() => void handleAnalyzeSmt()}
          className="flex w-full items-center justify-center gap-1.5 rounded-xl bg-zinc-900 px-3 py-2 font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
        >
          {smtLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Banknote className="h-3.5 w-3.5" />}
          扫描扩展库阻容平替方案
        </button>

        {smtError && (
          <div className="rounded-xl border border-rose-500/35 bg-rose-500/10 p-2.5 text-[11px] text-rose-600 dark:text-rose-300">
            {smtError}
          </div>
        )}

        {smtData && (
          <div className="space-y-2.5">
            <div className="grid grid-cols-2 gap-1.5">
              <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-2">
                <div className="text-[10px] text-zinc-500 dark:text-zinc-400">估算可省换料费</div>
                <div className="mt-0.5 font-mono text-base font-bold text-emerald-600 dark:text-emerald-400">
                  ¥{smtData.estimated_savings_cny}
                </div>
              </div>
              <div className="rounded-xl border border-black/[0.08] bg-black/[0.03] p-2 dark:border-white/[0.09] dark:bg-white/[0.04]">
                <div className="text-[10px] text-zinc-500 dark:text-zinc-400">可替换扩展库组</div>
                <div className="mt-0.5 font-mono text-base font-bold text-zinc-900 dark:text-zinc-100">
                  {smtData.replaceable_group_count} 组 ({smtData.replaceable_component_count} pcs)
                </div>
              </div>
            </div>

            <div className="text-[10px] text-zinc-500 dark:text-zinc-400">
              已跳过 0 焊盘标记/二维码 {smtData.skipped_zero_pad_count} 处 · 基础库阻容组 {smtData.basic_passive_groups} ·
              扩展库阻容组 {smtData.extended_passive_groups}
            </div>
            <div className="rounded-lg bg-amber-500/10 px-2 py-1 text-[10px] leading-relaxed text-amber-700 dark:text-amber-300">
              目录为 {smtData.catalog_snapshot_date} 静态快照（非实时立创数据），节省为估算；
              换料前请人工核实库别、封装与引脚。条件匹配组不计入节省。
            </div>

            {smtData.replaceable_groups.length === 0 ? (
              <div className="flex items-center gap-1.5 rounded-xl border border-black/[0.08] bg-black/[0.03] p-2.5 text-[11px] text-zinc-600 dark:border-white/[0.09] dark:bg-white/[0.04] dark:text-zinc-300">
                <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
                <span>未发现可直接平替的 0402/0603/0805 扩展库阻容。</span>
              </div>
            ) : (
              <div className="space-y-1.5">
                {smtData.replaceable_groups.map((g) => (
                  <div
                    key={g.group_key}
                    className="rounded-xl border border-emerald-500/30 bg-emerald-500/[0.07] p-2.5 text-[11px]"
                  >
                    <div className="flex items-center justify-between gap-2 font-medium text-zinc-900 dark:text-zinc-100">
                      <span>
                        {g.value_label} · 英制 {g.package} ({g.quantity} pcs)
                      </span>
                      <span className="font-mono font-bold text-emerald-600 dark:text-emerald-400">
                        省 ¥{g.savings_cny}
                      </span>
                    </div>
                    <div className="mt-1 font-mono text-[10px] text-zinc-600 dark:text-zinc-300">
                      原 {g.current_lcsc} → 基础库{" "}
                      <span className="font-bold text-emerald-600 dark:text-emerald-300">
                        {g.recommended_basic.lcsc_part}
                      </span>{" "}
                      ({g.recommended_basic.mpn})
                    </div>
                    <div className="mt-0.5 text-[10px] text-zinc-500 dark:text-zinc-400">
                      位号：{g.designators.join(", ")}
                    </div>
                  </div>
                ))}
              </div>
            )}

            {smtData.conditional_groups.length > 0 && (
              <div className="space-y-1.5">
                <div className="text-[11px] font-medium text-amber-600 dark:text-amber-300">
                  需人工复核后替换 ({smtData.conditional_groups.length} 组)
                </div>
                {smtData.conditional_groups.map((g) => (
                  <div
                    key={g.group_key}
                    className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-2 text-[10px] text-zinc-700 dark:text-zinc-200"
                  >
                    <div className="flex items-center gap-1 font-medium">
                      <AlertTriangle className="h-3 w-3 shrink-0 text-amber-500" />
                      <span>
                        {g.value_label} {g.package} ({g.current_lcsc} → {g.recommended_basic.lcsc_part})
                      </span>
                    </div>
                    {g.warning && <div className="mt-0.5 text-amber-700 dark:text-amber-200">{g.warning}</div>}
                    <div className="mt-0.5 text-zinc-500 dark:text-zinc-400">
                      位号：{g.designators.join(", ")}
                    </div>
                  </div>
                ))}
              </div>
            )}

            {smtData.package_mismatch_skips.length > 0 && (
              <div className="rounded-xl border border-black/[0.08] bg-black/[0.03] p-2 text-[10px] text-zinc-500 dark:border-white/[0.08] dark:bg-white/[0.04] dark:text-zinc-400">
                <div className="flex items-center gap-1 font-medium text-zinc-700 dark:text-zinc-300">
                  <ShieldAlert className="h-3 w-3" />
                  已拦截非目标/错封装 ({smtData.package_mismatch_skips.length})
                </div>
                <div className="mt-1 space-y-0.5">
                  {smtData.package_mismatch_skips.slice(0, 4).map((s, idx) => (
                    <div key={`${s.designator}-${idx}`}>
                      {s.designator}: {s.reason}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}
      </section>

      <div className="h-px bg-black/[0.08] dark:bg-white/[0.08]" />

      {/* T7-B: Assembly Drawing Export */}
      <section className="space-y-2.5">
        <div className="font-semibold text-zinc-900 dark:text-zinc-100">
          交互式焊接装配位号图导出
        </div>
        <p className="text-[11px] leading-relaxed text-zinc-500 dark:text-zinc-400">
          生成离线零外链 SVG/HTML 装配图：含器件外框、1 脚极性点、按阻容值/封装分组高亮焊接清单，底面自动水平镜像并保持位号正向可读，可直接浏览器打印保存高清 PDF。可视化辅助，非生产签核，焊接前请与原理图/BOM 核对极性与数值。
        </p>

        <div className="grid grid-cols-3 gap-1 rounded-xl bg-black/[0.05] p-1 dark:bg-white/[0.06]">
          {(
            [
              ["both", "双面 HTML"],
              ["top", "顶面视图"],
              ["bottom", "底面镜像"],
            ] as const
          ).map(([s, label]) => (
            <button
              key={s}
              type="button"
              onClick={() => {
                setAsmSide(s);
                if (s === "both") setAsmFormat("html");
              }}
              className={`rounded-lg py-1 text-[11px] font-medium transition ${
                asmSide === s
                  ? "bg-white text-zinc-950 shadow-sm dark:bg-zinc-100 dark:text-zinc-950"
                  : "text-zinc-600 hover:text-zinc-950 dark:text-zinc-300 dark:hover:text-white"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        {asmSide !== "both" && (
          <div className="grid grid-cols-2 gap-1 rounded-xl bg-black/[0.05] p-1 dark:bg-white/[0.06]">
            {(
              [
                ["html", "交互 HTML (含PDF打印)"],
                ["svg", "纯矢量 SVG 文件"],
              ] as const
            ).map(([f, label]) => (
              <button
                key={f}
                type="button"
                onClick={() => setAsmFormat(f)}
                className={`rounded-lg py-1 text-[11px] font-medium transition ${
                  asmFormat === f
                    ? "bg-white text-zinc-950 shadow-sm dark:bg-zinc-100 dark:text-zinc-950"
                    : "text-zinc-600 hover:text-zinc-950 dark:text-zinc-300 dark:hover:text-white"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        )}

        <button
          type="button"
          disabled={!projectLoaded || asmLoading}
          onClick={() => void handleExportAssembly()}
          className="flex w-full items-center justify-center gap-1.5 rounded-xl bg-zinc-900 px-3 py-2 font-medium text-white transition hover:bg-zinc-800 disabled:opacity-45 dark:bg-zinc-100 dark:text-zinc-950 dark:hover:bg-white"
        >
          {asmLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Printer className="h-3.5 w-3.5" />}
          一键导出焊接装配位号图
        </button>

        {asmError && (
          <div className="rounded-xl border border-rose-500/35 bg-rose-500/10 p-2.5 text-[11px] text-rose-600 dark:text-rose-300">
            {asmError}
          </div>
        )}

        {asmData && (
          <div className="space-y-2 rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-2.5 text-[11px]">
            <div className="flex items-center justify-between font-medium text-emerald-700 dark:text-emerald-300">
              <span>导出就绪 ({asmData.format.toUpperCase()})</span>
              <span className="font-mono text-[10px]">
                {asmData.group_count} 组 · T:{asmData.top_components} B:{asmData.bottom_components}
              </span>
            </div>
            <div className="flex gap-1.5">
              <button
                type="button"
                onClick={() => void openReport()}
                className="flex flex-1 items-center justify-center gap-1 rounded-lg bg-zinc-900 px-2 py-1.5 text-[11px] font-medium text-white transition hover:bg-zinc-800 dark:bg-zinc-100 dark:text-zinc-950"
              >
                <ExternalLink className="h-3 w-3" />
                预览 / 打印 PDF
              </button>
              <button
                type="button"
                onClick={() => void downloadReport()}
                className="inline-flex items-center justify-center gap-1 rounded-lg border border-black/[0.14] px-2.5 py-1.5 text-[11px] font-medium text-zinc-800 transition hover:bg-black/[0.06] dark:border-white/[0.16] dark:text-zinc-100 dark:hover:bg-white/[0.08]"
              >
                <Download className="h-3 w-3" />
                下载
              </button>
            </div>
          </div>
        )}
      </section>
    </div>
  );
};

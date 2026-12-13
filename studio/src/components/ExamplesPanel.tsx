import React, { useCallback, useEffect, useState } from "react";
import { Download, FolderOpen, Loader2, PackageCheck, Power } from "lucide-react";
import { studioApi } from "../api/client";
import type { DownloadableExample, ExamplesListResponse } from "../types/studio";

interface ExamplesPanelProps {
  open: boolean;
  onActivateExample?: (slug: string) => Promise<void>;
}

/** 示例板面板：自绘三块随软件打包；第三方板可选下载，默认不下载。
 * 下载前弹窗展示许可/署名/体积；已下载板可一键启用到 Studio 画布（只读）。
 * 存放位置始终可见，并可由用户自选文件夹（已有板复制迁移，旧目录保留）。 */
export const ExamplesPanel: React.FC<ExamplesPanelProps> = ({ open, onActivateExample }) => {
  const [data, setData] = useState<ExamplesListResponse | null>(null);
  const [error, setError] = useState("");
  const [busySlug, setBusySlug] = useState<string | null>(null);
  const [busyAction, setBusyAction] = useState<"download" | "activate" | "storage" | null>(null);
  const [notice, setNotice] = useState("");

  const refresh = useCallback(async () => {
    try {
      setData(await studioApi.getExamples());
      setError("");
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setError(
        msg.toLowerCase().includes("not found")
          ? "当前连接的本地桥接版本过旧，缺少示例板接口（/api/studio/examples 返回 not found）；请重启 Studio 后重试。"
          : msg
      );
    }
  }, []);

  useEffect(() => {
    if (open) void refresh();
  }, [open, refresh]);

  const handleFetch = async (board: DownloadableExample) => {
    const sizeMb = (board.archive_bytes / (1024 * 1024)).toFixed(1);
    const storageDir = data?.cache_dir || "默认示例板文件夹";
    const text =
      `下载第三方示例板「${board.name}」（${board.layers} 层）\n\n` +
      `许可：${board.license}（第三方板保留自身许可，不受本软件 MIT 覆盖）\n` +
      `署名：${board.attribution}\n` +
      `来源：${board.source_url} @ ${board.pinned_commit.slice(0, 12)}\n` +
      `下载体积：${sizeMb} MB，SHA-256 校验后解压到：\n${storageDir}\n` +
      `永不执行下载内容。下载完成后点「启用」即可放到 Studio 画布上只读查看。\n\n` +
      `确认下载？`;
    if (typeof window.confirm !== "function" || !window.confirm(text)) {
      setNotice("已取消，未下载任何内容。");
      return;
    }
    setBusySlug(board.slug);
    setBusyAction("download");
    setNotice("");
    try {
      const res = await studioApi.fetchExample(board.slug);
      setNotice(
        res.status === "already_downloaded"
          ? `${board.name} 已在存放位置：${res.path}。点「启用」放到画布上。`
          : `${board.name} 下载完成并通过校验：${res.path}。点「启用」放到画布上。`
      );
      await refresh();
    } catch (err) {
      setNotice(
        `下载失败（未安装任何文件）：${err instanceof Error ? err.message : String(err)}`
      );
    } finally {
      setBusySlug(null);
      setBusyAction(null);
    }
  };

  const handleActivate = async (board: DownloadableExample) => {
    if (!onActivateExample) {
      setNotice("当前界面没有接入启用动作，请重启 Studio 后重试。");
      return;
    }
    setBusySlug(board.slug);
    setBusyAction("activate");
    setNotice("");
    try {
      await onActivateExample(board.slug);
    } catch (err) {
      setNotice(
        `启用失败：${err instanceof Error ? err.message : String(err)}`
      );
    } finally {
      setBusySlug(null);
      setBusyAction(null);
    }
  };

  const handleChooseStorage = async () => {
    const current = data?.cache_dir || "";
    let pickedPath = "";
    const nativePick = window.pywebview?.api?.pick_project_folder;
    if (nativePick) {
      try {
        const picked = await nativePick();
        if (picked.ok && picked.path) {
          pickedPath = picked.path;
        } else if (picked.error) {
          setNotice(`选择文件夹失败：${picked.error}`);
          return;
        } else {
          return;
        }
      } catch (err) {
        setNotice(`选择文件夹失败：${err instanceof Error ? err.message : String(err)}`);
        return;
      }
    } else if (typeof window.prompt === "function") {
      pickedPath =
        window.prompt(
          "输入示例板存放文件夹的绝对路径（已有下载板会复制过去，旧文件夹保留）：",
          current
        ) || "";
      if (!pickedPath.trim()) return;
    } else {
      setNotice("当前环境不支持选择文件夹，请在 Studio 桌面版中操作。");
      return;
    }

    if (pickedPath.trim() === current) {
      setNotice(`存放位置未变化：${current}`);
      return;
    }
    const confirmText =
      `把示例板存放位置改为：\n${pickedPath}\n\n` +
      `已下载的示例板会复制到新文件夹，旧文件夹不会删除。之后新下载也存到这里。\n\n确认更改？`;
    if (typeof window.confirm === "function" && !window.confirm(confirmText)) {
      setNotice("已取消，存放位置未更改。");
      return;
    }

    setBusyAction("storage");
    setNotice("");
    try {
      const res = await studioApi.setExamplesStorage(pickedPath.trim(), true);
      if (!res.ok) {
        setNotice(`更改存放位置失败：${res.error || "未知错误"}`);
        return;
      }
      if (res.examples) setData(res.examples);
      else await refresh();
      const migrated = res.migrated?.length || 0;
      const skipped = res.skipped?.length || 0;
      setNotice(
        `存放位置已改为：${res.cache_dir}` +
          (migrated ? `；已复制 ${migrated} 块已下载示例板` : "") +
          (skipped ? `；${skipped} 块因新文件夹已有同名目录而保留原样` : "") +
          "。旧文件夹未删除。"
      );
    } catch (err) {
      setNotice(
        `更改存放位置失败：${err instanceof Error ? err.message : String(err)}`
      );
    } finally {
      setBusyAction(null);
    }
  };

  const busy = busyAction !== null;

  return (
    <div className="space-y-2 rounded-xl border border-zinc-200 bg-zinc-50/70 p-4 dark:border-zinc-800 dark:bg-zinc-900/50">
      <div className="flex items-center gap-2 text-xs font-semibold text-zinc-800 dark:text-zinc-100">
        <PackageCheck className="h-3.5 w-3.5 text-zinc-500" />
        示例板（自绘三块随软件打包；第三方可选下载，默认不下载）
      </div>
      {error && <div className="text-xs text-red-600 dark:text-red-400">{error}</div>}
      {data && (
        <>
          <div className="rounded-lg border border-zinc-200 bg-white px-2.5 py-2 text-xs dark:border-zinc-800 dark:bg-zinc-950">
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="font-medium text-zinc-800 dark:text-zinc-100">
                  示例板存放位置
                  {data.storage?.configured ? (
                    <span className="ml-2 text-[11px] font-normal text-emerald-600 dark:text-emerald-400">
                      已自选
                    </span>
                  ) : (
                    <span className="ml-2 text-[11px] font-normal text-zinc-500">默认位置</span>
                  )}
                </div>
                <div className="mt-0.5 break-all font-mono text-[11px] leading-relaxed text-zinc-500">
                  {data.cache_dir}
                </div>
                <div className="mt-1 text-[11px] leading-relaxed text-zinc-500">
                  下载的第三方板都放在这里；更改位置时会复制已下载板，旧文件夹保留。
                </div>
              </div>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleChooseStorage()}
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-zinc-300 bg-white px-2 py-1 font-medium text-zinc-700 transition hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
              >
                {busyAction === "storage" ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <FolderOpen className="h-3.5 w-3.5" />
                )}
                {busyAction === "storage" ? "更改中…" : "更改文件夹"}
              </button>
            </div>
          </div>

          <div className="space-y-1">
            {data.bundled.map((b) => (
              <div
                key={b.slug}
                className="flex items-center justify-between rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-800 dark:bg-zinc-950"
              >
                <span className="text-zinc-800 dark:text-zinc-100">
                  {b.name}
                  <span className="ml-2 text-zinc-500">{b.path}</span>
                </span>
                <span className="text-emerald-600 dark:text-emerald-400">已打包</span>
              </div>
            ))}
          </div>

          <div className="space-y-1">
            {data.downloadable.map((b) => {
              const parseFailed = b.engine_parse === "failed";
              return (
                <div
                  key={b.slug}
                  className="overflow-hidden rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-800 dark:bg-zinc-950"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="min-w-0 text-zinc-800 dark:text-zinc-100">
                      {b.name}
                      <span className="ml-2 text-zinc-500">
                        {b.layers} 层 · {b.license} ·{" "}
                        {(b.archive_bytes / (1024 * 1024)).toFixed(1)} MB
                      </span>
                    </span>
                    {b.status === "downloaded" ? (
                      <button
                        type="button"
                        disabled={busy || parseFailed}
                        title={
                          parseFailed
                            ? "这块板当前引擎解析失败，已如实标注，不能启用到画布"
                            : "把这块已下载示例板放到 Studio 画布上只读查看与体检"
                        }
                        onClick={() => void handleActivate(b)}
                        className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-emerald-600 bg-emerald-600 px-2.5 py-1 font-medium text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:border-zinc-300 disabled:bg-zinc-200 disabled:text-zinc-500 dark:disabled:border-zinc-700 dark:disabled:bg-zinc-800"
                      >
                        {busySlug === b.slug && busyAction === "activate" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Power className="h-3.5 w-3.5" />
                        )}
                        {busySlug === b.slug && busyAction === "activate"
                          ? "启用中…"
                          : parseFailed
                            ? "无法启用"
                            : "启用"}
                      </button>
                    ) : (
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleFetch(b)}
                        className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-zinc-300 bg-white px-2 py-1 font-medium text-zinc-700 transition hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                      >
                        {busySlug === b.slug && busyAction === "download" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Download className="h-3.5 w-3.5" />
                        )}
                        {busySlug === b.slug && busyAction === "download"
                          ? "下载中…"
                          : b.status === "stale" || b.status === "partial"
                            ? "重新下载"
                            : "下载"}
                      </button>
                    )}
                  </div>
                  <div className="mt-0.5 break-words text-[11px] leading-relaxed text-zinc-500 [overflow-wrap:anywhere]">
                    {b.attribution} · {b.engine_headline}
                  </div>
                  {b.status === "downloaded" && (
                    <div className="mt-0.5 break-all font-mono text-[10px] leading-relaxed text-zinc-400">
                      {b.design_file || b.path}
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="text-[11px] leading-relaxed text-zinc-500">
            第三方板保留各自许可；下载为显式动作，SHA-256 校验失败或网络失败不会安装任何文件。
            启用后只在 Studio 画布上只读查看与离线体检，不会修改示例文件。
          </div>
        </>
      )}
      {notice && <div className="text-xs leading-relaxed text-zinc-600 dark:text-zinc-300">{notice}</div>}
    </div>
  );
};

import React, { useCallback, useEffect, useState } from "react";
import { Download, Loader2, PackageCheck } from "lucide-react";
import { studioApi } from "../api/client";
import type { DownloadableExample, ExamplesListResponse } from "../types/studio";

/** 示例板面板：自绘三块随软件打包；第三方板可选下载，默认不下载。
 * 下载前弹窗展示许可/署名/体积；失败（哈希不匹配/网络）如实报错。 */
export const ExamplesPanel: React.FC<{ open: boolean }> = ({ open }) => {
  const [data, setData] = useState<ExamplesListResponse | null>(null);
  const [error, setError] = useState("");
  const [busySlug, setBusySlug] = useState<string | null>(null);
  const [notice, setNotice] = useState("");

  const refresh = useCallback(async () => {
    try {
      setData(await studioApi.getExamples());
      setError("");
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setError(
        msg.toLowerCase().includes("not found")
          ? "当前连接的本地桥接版本过旧，缺少示例板接口（/api/studio/examples 返回 not found）；请执行 layout-polish bridge restart 或重启 Studio 后重试。"
          : msg
      );
    }
  }, []);

  useEffect(() => {
    if (open) void refresh();
  }, [open, refresh]);

  const handleFetch = async (board: DownloadableExample) => {
    const sizeMb = (board.archive_bytes / (1024 * 1024)).toFixed(1);
    const text =
      `下载第三方示例板「${board.name}」（${board.layers} 层）\n\n` +
      `许可：${board.license}（第三方板保留自身许可，不受本软件 MIT 覆盖）\n` +
      `署名：${board.attribution}\n` +
      `来源：${board.source_url} @ ${board.pinned_commit.slice(0, 12)}\n` +
      `下载体积：${sizeMb} MB，SHA-256 校验后解压到本机缓存，永不执行下载内容。\n\n` +
      `确认下载？`;
    if (typeof window.confirm !== "function" || !window.confirm(text)) {
      setNotice("已取消，未下载任何内容。");
      return;
    }
    setBusySlug(board.slug);
    setNotice("");
    try {
      const res = await studioApi.fetchExample(board.slug);
      setNotice(
        res.status === "already_downloaded"
          ? `${board.name} 已下载：${res.path}`
          : `${board.name} 下载完成并通过校验：${res.path}`
      );
      await refresh();
    } catch (err) {
      setNotice(
        `下载失败（未安装任何文件）：${err instanceof Error ? err.message : String(err)}`
      );
    } finally {
      setBusySlug(null);
    }
  };

  return (
    <div className="space-y-2 rounded-xl border border-zinc-200 bg-zinc-50/70 p-4 dark:border-zinc-800 dark:bg-zinc-900/50">
      <div className="flex items-center gap-2 text-xs font-semibold text-zinc-800 dark:text-zinc-100">
        <PackageCheck className="h-3.5 w-3.5 text-zinc-500" />
        示例板（自绘三块随软件打包；第三方可选下载，默认不下载）
      </div>
      {error && <div className="text-xs text-red-600 dark:text-red-400">{error}</div>}
      {data && (
        <>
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
            {data.downloadable.map((b) => (
              <div
                key={b.slug}
                className="rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs dark:border-zinc-800 dark:bg-zinc-950"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-zinc-800 dark:text-zinc-100">
                    {b.name}
                    <span className="ml-2 text-zinc-500">
                      {b.layers} 层 · {b.license} ·{" "}
                      {(b.archive_bytes / (1024 * 1024)).toFixed(1)} MB
                    </span>
                  </span>
                  {b.status === "downloaded" ? (
                    <span className="shrink-0 text-emerald-600 dark:text-emerald-400">
                      已下载
                    </span>
                  ) : (
                    <button
                      type="button"
                      disabled={busySlug !== null}
                      onClick={() => void handleFetch(b)}
                      className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-zinc-300 bg-white px-2 py-1 font-medium text-zinc-700 transition hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                    >
                      {busySlug === b.slug ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <Download className="h-3.5 w-3.5" />
                      )}
                      {busySlug === b.slug ? "下载中…" : "下载"}
                    </button>
                  )}
                </div>
                <div className="mt-0.5 text-[11px] text-zinc-500">
                  {b.attribution} · {b.engine_headline}
                </div>
              </div>
            ))}
          </div>
          <div className="text-[11px] text-zinc-500">
            下载缓存：{data.cache_dir}。第三方板保留各自许可；下载为显式动作，
            SHA-256 校验失败或网络失败不会安装任何文件。
          </div>
        </>
      )}
      {notice && <div className="text-xs text-zinc-600 dark:text-zinc-300">{notice}</div>}
    </div>
  );
};

import { useEffect, useState } from "react";
import { Minus, Square, Copy, X } from "lucide-react";

interface NativeWindowApi {
  window_minimize?: () => Promise<unknown>;
  window_toggle_maximize?: () => Promise<unknown>;
  window_close?: () => Promise<unknown>;
}

function nativeApi(): NativeWindowApi | null {
  return (window.pywebview?.api as NativeWindowApi | undefined) ?? null;
}

export function useNativeShell(): boolean {
  const [ready, setReady] = useState(() => nativeApi() !== null);

  useEffect(() => {
    if (nativeApi() !== null) {
      setReady(true);
      return;
    }
    const onReady = () => setReady(nativeApi() !== null);
    window.addEventListener("pywebviewready", onReady);
    return () => window.removeEventListener("pywebviewready", onReady);
  }, []);

  return ready;
}

export function TitleBar() {
  const [maximized, setMaximized] = useState(false);

  useEffect(() => {
    const onResize = () => {
      // No reliable maximized flag from the bridge, so derive it from the screen fill.
      setMaximized(window.outerWidth >= window.screen.availWidth - 8);
    };
    onResize();
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const toggleMaximize = async () => {
    const api = nativeApi();
    if (!api?.window_toggle_maximize) return;
    await api.window_toggle_maximize();
    setMaximized((m) => !m);
  };

  return (
    <header className="flex h-8 shrink-0 select-none items-center">
      <div className="pywebview-drag-region h-full flex-1" />
      <div className="flex h-full items-stretch">
        <button
          type="button"
          title="最小化"
          onClick={() => void nativeApi()?.window_minimize?.()}
          className="flex w-11 items-center justify-center text-zinc-500 transition-colors hover:bg-white/[0.08] hover:text-zinc-200"
        >
          <Minus className="h-3.5 w-3.5 stroke-[1.75]" />
        </button>
        <button
          type="button"
          title={maximized ? "还原" : "最大化"}
          onClick={() => void toggleMaximize()}
          className="flex w-11 items-center justify-center text-zinc-500 transition-colors hover:bg-white/[0.08] hover:text-zinc-200"
        >
          {maximized ? (
            <Copy className="h-3 w-3 stroke-[1.75]" />
          ) : (
            <Square className="h-3 w-3 stroke-[1.75]" />
          )}
        </button>
        <button
          type="button"
          title="关闭"
          onClick={() => void nativeApi()?.window_close?.()}
          className="flex w-11 items-center justify-center text-zinc-500 transition-colors hover:bg-rose-600 hover:text-white"
        >
          <X className="h-4 w-4 stroke-[1.75]" />
        </button>
      </div>
    </header>
  );
}

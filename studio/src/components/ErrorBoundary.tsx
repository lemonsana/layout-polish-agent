import React from "react";
import { AlertTriangle, RotateCcw } from "lucide-react";

interface ErrorBoundaryState {
  hasError: boolean;
  message: string;
}

export class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  ErrorBoundaryState
> {
  constructor(props: { children: React.ReactNode }) {
    super(props);
    this.state = { hasError: false, message: "" };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return {
      hasError: true,
      message: error?.message || "界面渲染出现异常",
    };
  }

  override componentDidCatch(error: Error, info: React.ErrorInfo): void {
    console.error("[LayoutPolish Studio] Render error:", error, info);
  }

  private handleReset = () => {
    this.setState({ hasError: false, message: "" });
  };

  override render() {
    if (this.state.hasError) {
      return (
        <div className="flex h-full w-full items-center justify-center bg-[#0C1017] p-6 text-zinc-100">
          <div className="w-full max-w-md rounded-2xl border border-rose-500/30 bg-zinc-900/90 p-5 shadow-2xl backdrop-blur-xl">
            <div className="flex items-center gap-2.5 text-rose-400">
              <AlertTriangle className="h-5 w-5 shrink-0" />
              <h2 className="text-sm font-semibold">界面视图遇到渲染异常</h2>
            </div>
            <p className="mt-2 break-words rounded-xl bg-black/30 px-3 py-2 font-mono text-xs text-zinc-300">
              {this.state.message}
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={this.handleReset}
                className="inline-flex items-center gap-1.5 rounded-xl bg-zinc-100 px-3 py-1.5 text-xs font-medium text-zinc-950 transition hover:bg-white"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                恢复视图
              </button>
            </div>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}

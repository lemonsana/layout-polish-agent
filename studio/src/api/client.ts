import type {
  ApplyResponse,
  AssemblyExportResponse,
  GeometryBundleResponse,
  LiveSyncCommand,
  LiveSyncStatusResponse,
  ModelVendor,
  PreviewResponse,
  ProjectEntry,
  SmtCostResponse,
  SnapshotItem,
} from "../types/studio";

declare global {
  interface Window {
    __LP_SESSION_TOKEN__?: string;
    pywebview?: {
      api?: {
        pick_project_folder?: () => Promise<{ ok: boolean; path?: string; cancelled?: boolean; error?: string }>;
        pick_epro2_file?: () => Promise<{
          ok: boolean;
          filename?: string;
          content_base64?: string;
          cancelled?: boolean;
          error?: string;
        }>;
      };
    };
  }
}

const TOKEN_HEADER = "X-LayoutPolish-Token";
const CLIENT_HEADER = "X-LayoutPolish-Client";

class StudioApiClient {
  private baseUrl = "";
  private token = "";

  constructor() {
    const params = new URLSearchParams(window.location.search);
    const paramBackend = params.get("backend");
    const paramToken = params.get("token");
    if (paramBackend) {
      this.baseUrl = paramBackend.replace(/\/+$/, "");
    }
    if (paramToken) {
      this.token = paramToken;
    } else if (typeof window.__LP_SESSION_TOKEN__ === "string" && window.__LP_SESSION_TOKEN__) {
      this.token = window.__LP_SESSION_TOKEN__;
    }
  }

  private url(path: string): string {
    return `${this.baseUrl}${path}`;
  }

  async ensureToken(): Promise<string> {
    if (this.token) {
      return this.token;
    }
    if (typeof window.__LP_SESSION_TOKEN__ === "string" && window.__LP_SESSION_TOKEN__) {
      this.token = window.__LP_SESSION_TOKEN__;
      return this.token;
    }
    const resp = await fetch(this.url("/api/auth/handshake"), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        [CLIENT_HEADER]: "layout-polish-studio",
      },
      body: "{}",
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok || !data.token) {
      throw new Error(data.error || "本地引擎鉴权握手失败");
    }
    this.token = String(data.token);
    return this.token;
  }

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const tok = await this.ensureToken();
    const headers: Record<string, string> = {
      [TOKEN_HEADER]: tok,
      ...(init.headers as Record<string, string> | undefined),
    };
    if (init.body && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(this.url(path), { ...init, headers });
    const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    if (!resp.ok || data.ok === false) {
      if (resp.status === 401) {
        this.token = "";
      }
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data as T;
  }

  async getHealth(): Promise<{ ok: boolean; version: string; pid: number }> {
    const resp = await fetch(this.url("/api/health"));
    return resp.json();
  }

  async getProjects(): Promise<{ projects: ProjectEntry[] }> {
    return this.request("/api/projects");
  }

  async addProject(path: string): Promise<{ project: ProjectEntry }> {
    return this.request("/api/projects/add", {
      method: "POST",
      body: JSON.stringify({ path }),
    });
  }

  async importEpro2(filename: string, contentBase64: string, sanitize = false): Promise<{
    project: ProjectEntry;
    unpack: Record<string, unknown>;
  }> {
    return this.request("/api/studio/import-epro2", {
      method: "POST",
      body: JSON.stringify({ filename, content_base64: contentBase64, sanitize }),
    });
  }

  async getGeometry(
    project: string,
    opts?: { pcbIndex?: number; compareSnapshot?: string | null; vendor?: string }
  ): Promise<GeometryBundleResponse> {
    const qs = new URLSearchParams({ project });
    if (opts?.pcbIndex !== undefined) {
      qs.set("pcb_index", String(opts.pcbIndex));
    }
    if (opts?.compareSnapshot) {
      qs.set("compare_snapshot", opts.compareSnapshot);
    }
    if (opts?.vendor) {
      qs.set("vendor", opts.vendor);
    }
    return this.request(`/api/studio/geometry?${qs.toString()}`);
  }

  async getSnapshots(project: string): Promise<{ snapshots: SnapshotItem[] }> {
    const qs = new URLSearchParams({ project });
    return this.request(`/api/studio/snapshots?${qs.toString()}`);
  }

  async previewAction(payload: {
    project: string;
    command: "silkscreen" | "pin-labels" | "chamfer";
    options: Record<string, unknown>;
    model?: string;
    pcb_index?: number;
  }): Promise<PreviewResponse> {
    return this.request("/api/studio/preview", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async applyAction(payload: {
    project: string;
    command: "silkscreen" | "pin-labels" | "chamfer";
    options: Record<string, unknown>;
    model?: string;
    pcb_index?: number;
  }): Promise<ApplyResponse> {
    return this.request("/api/studio/apply", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async runAdvise(payload: {
    project: string;
    focus: "M2" | "M3" | "M4" | "M5";
    model: string;
  }): Promise<{
    reply: string;
    result: {
      title: string;
      source: string;
      steps: Array<string | { target?: string; action?: string; detail?: string }>;
    };
    notices: string[];
  }> {
    return this.request("/api/advise", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async runChat(payload: { project: string | null; message: string; model: string }): Promise<{
    reply: string;
    command: string | null;
    notices: string[];
  }> {
    return this.request("/api/chat", {
      method: "POST",
      body: JSON.stringify({ ...payload, yolo: false }),
    });
  }

  async generateReport(project: string, compareAfter?: string | null, openBrowser = true): Promise<{
    result: { report_url?: string; report_id?: string };
  }> {
    return this.request("/api/run", {
      method: "POST",
      body: JSON.stringify({
        command: "report",
        project,
        options: {
          ...(compareAfter ? { compare_after: compareAfter } : {}),
          open_browser: openBrowser,
        },
      }),
    });
  }

  async openReportInBrowser(reportId: string): Promise<void> {
    await this.request("/api/reports/open", {
      method: "POST",
      body: JSON.stringify({ report_id: reportId }),
    });
  }

  async getModels(): Promise<{ recommended_vendor: string; models: ModelVendor[] }> {
    return this.request("/api/models");
  }

  async saveModelKey(payload: {
    vendor: string;
    api_key?: string;
    model?: string;
    base_url?: string;
  }): Promise<{ ok: boolean; configured: boolean; model: string }> {
    return this.request("/api/models/key", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async testModel(vendor: string): Promise<{ ok: boolean; latency_ms?: number; detail?: string; model?: string }> {
    return this.request("/api/models/test", {
      method: "POST",
      body: JSON.stringify({ vendor }),
    });
  }

  async runDoctor(): Promise<{ result: Record<string, unknown> }> {
    return this.request("/api/run", {
      method: "POST",
      body: JSON.stringify({ command: "doctor", options: {} }),
    });
  }

  async runValidate(project: string): Promise<{ result: Record<string, unknown> }> {
    return this.request("/api/run", {
      method: "POST",
      body: JSON.stringify({ command: "validate", project, options: {} }),
    });
  }

  async reportUrlWithToken(reportPath: string): Promise<string> {
    const token = await this.ensureToken();
    const sep = reportPath.includes("?") ? "&" : "?";
    return `${this.url(reportPath)}${sep}token=${encodeURIComponent(token)}`;
  }

  async getSmtCost(project: string, pcbIndex?: number | null): Promise<SmtCostResponse> {
    return this.request("/api/studio/smt-cost", {
      method: "POST",
      body: JSON.stringify({
        project,
        ...(pcbIndex != null ? { pcb_index: pcbIndex } : {}),
      }),
    });
  }

  async exportAssembly(payload: {
    project: string;
    side?: "top" | "bottom" | "both";
    format?: "html" | "svg";
    pcb_index?: number | null;
  }): Promise<AssemblyExportResponse> {
    return this.request("/api/studio/assembly-export", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async getLiveSyncStatus(sessionId?: string | null): Promise<LiveSyncStatusResponse> {
    const qs = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
    return this.request(`/api/live/sync/status${qs}`);
  }

  async liveSyncNavigate(payload: {
    x: number;
    y: number;
    width?: number;
    height?: number;
    designator?: string;
    label?: string;
    session_id?: string | null;
    wait_ms?: number;
  }): Promise<{ ok: boolean; command: LiveSyncCommand }> {
    return this.request("/api/live/sync/navigate", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async liveSyncApply(payload: {
    project?: string | null;
    command?: "silkscreen" | "pin-labels" | "chamfer";
    options?: Record<string, unknown>;
    canvas_ops?: Record<string, unknown>;
    group_name?: string;
    auto_rebuild_pours?: boolean;
    capture_after?: boolean;
    session_id?: string | null;
    pcb_index?: number | null;
    model?: string;
    wait_ms?: number;
  }): Promise<{
    ok: boolean;
    command: LiveSyncCommand;
    before_project?: string | null;
    total_ops: number;
  }> {
    return this.request("/api/live/sync/apply", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async liveSyncRequestCapture(sessionId?: string | null, waitMs = 6000): Promise<{ ok: boolean; command: LiveSyncCommand }> {
    return this.request("/api/live/sync/request-capture", {
      method: "POST",
      body: JSON.stringify({
        ...(sessionId ? { session_id: sessionId } : {}),
        wait_ms: waitMs,
      }),
    });
  }

  async getLiveSyncCommand(commandId: string, waitMs = 0): Promise<{ ok: boolean; command: LiveSyncCommand }> {
    const qs = new URLSearchParams({ command_id: commandId });
    if (waitMs > 0) qs.set("wait_ms", String(waitMs));
    return this.request(`/api/live/sync/command?${qs.toString()}`);
  }
}

export const studioApi = new StudioApiClient();

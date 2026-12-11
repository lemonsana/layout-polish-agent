import type {
  ApplyResponse,
  GeometryBundleResponse,
  LiveLinkApplyPayload,
  LiveLinkLocatePayload,
  LiveLinkResult,
  LiveLinkSubmitResponse,
  LivePush,
  ModelVendor,
  OptCommand,
  PreviewResponse,
  ProjectEntry,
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
    command: OptCommand;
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
    command: OptCommand;
    options: Record<string, unknown>;
    model?: string;
    pcb_index?: number;
    execution_token?: string | null;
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

  async runChat(payload: {
    project: string | null;
    message: string;
    model: string;
    include_studio_preview?: boolean;
    pcb_index?: number;
  }): Promise<{
    reply: string;
    command: string | null;
    options?: Record<string, unknown>;
    pending_write?: boolean;
    studio_preview?: PreviewResponse;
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

  // ---- Live Canvas 联动 (Studio Phase 2) ----

  async getLivePushes(): Promise<{ pushes: LivePush[] }> {
    return this.request("/api/live/link/pushes");
  }

  /** Delete one live snapshot record (server-side only: the registry
   * entry, its directory, its push record and its queued requests.
   * The board in EDA is untouched). */
  async deleteLiveSnapshot(
    snapshotId: string
  ): Promise<{ removed: number; snapshot_id: string; voided_requests: number }> {
    return this.request(`/api/live/snapshots/${encodeURIComponent(snapshotId)}`, {
      method: "DELETE",
    });
  }

  async submitLiveLinkApply(
    payload: LiveLinkApplyPayload
  ): Promise<LiveLinkSubmitResponse> {
    return this.request("/api/live/link/apply", {
      method: "POST",
      body: JSON.stringify({
        request_id: payload.request_id ?? newLiveLinkRequestId(),
        ...payload,
        kind: "apply",
      }),
    });
  }

  async submitLiveLinkLocate(
    payload: LiveLinkLocatePayload
  ): Promise<LiveLinkSubmitResponse> {
    return this.request("/api/live/link/apply", {
      method: "POST",
      body: JSON.stringify({
        request_id: payload.request_id ?? newLiveLinkRequestId(),
        ...payload,
        kind: "locate",
      }),
    });
  }

  async getLiveLinkResult(requestId: string): Promise<LiveLinkResult> {
    const qs = new URLSearchParams({ request_id: requestId });
    return this.request(`/api/live/link/result?${qs.toString()}`);
  }
}

/** 32 lowercase hex chars, as required by POST /api/live/link/apply. */
export function newLiveLinkRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID().replace(/-/g, "");
  }
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export const studioApi = new StudioApiClient();

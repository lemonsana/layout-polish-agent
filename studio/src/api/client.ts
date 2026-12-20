import { decodeGeometryBundleBin } from "../viewport/geometryDecode";
import type {
  ApplyResponse,
  AuditLogResponse,
  AssemblyExportResponse,
  DiffView,
  EvidenceQaResponse,
  EvidenceQuestionKind,
  PermissionExperienceResponse,
  EgressManifest,
  FocusDiagnosis,
  GeometryBundleResponse,
  LiveLinkApplyPayload,
  LiveLinkLocatePayload,
  LiveLinkReconcilePayload,
  LiveLinkResult,
  LiveLinkSubmitResponse,
  LivePush,
  LiveSyncCommand,
  LiveSyncStatusResponse,
  ModelVendor,
  OptCommand,
  PreviewResponse,
  ActivateExampleResponse,
  ExamplesListResponse,
  ExamplesStorageResponse,
  ProjectEntry,
  RestoreSnapshotResponse,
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
    const fragment = new URLSearchParams(window.location.hash.replace(/^#/, ""));
    const paramBackend = params.get("backend");
    const paramToken = fragment.get("token") || params.get("token");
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

  // ---- P1-12 egress confirmation ----
  private formatEgressManifest(m: EgressManifest): string {
    const counts = Object.entries(m.counts || {}).map(([k, v]) => `${k}=${v}`).join(", ");
    const lines = [
      `用途：${m.purpose_label || m.purpose}`,
      `目标 endpoint：${(m.destinations || [m.destination_origin]).join(", ")}`,
      `厂商/模型：${m.vendor || ""} / ${m.model || ""}`,
      `数据类别：${(m.categories || []).join(", ")}`,
      `字段：${(m.fields || []).join(", ")}`,
    ];
    if (counts) lines.push(`估计数量：${counts}`);
    if (m.items?.length) lines.push(`条目：${m.items.join(", ")}`);
    lines.push(`脱敏状态：${m.sanitization || ""}`);
    if (m.transport === "plaintext_http") lines.push("警告：非本地明文 HTTP，内容与 API Key 将明文传输！");
    return lines.join("\n");
  }

  private egressManifestsOf(data: Record<string, unknown>): EgressManifest[] {
    const result = (data.result || {}) as Record<string, unknown>;
    const list = (data.egress_manifests || result.egress_manifests) as EgressManifest[] | undefined;
    if (list?.length) return list;
    const single = (data.egress_manifest || result.egress_manifest) as EgressManifest | undefined;
    return single ? [single] : [];
  }

  private confirmEgress(manifests: EgressManifest[]): boolean {
    const text = "云端数据出境确认（尚未发送任何数据）\n\n"
      + manifests.map((m) => this.formatEgressManifest(m)).join("\n\n---\n\n")
      + "\n\n确认后将按上述清单发送；拒绝则改用离线 rules（无 rules 模式的操作将取消）。";
    return typeof window.confirm === "function" ? window.confirm(text) : false;
  }

  /** POST with first-egress manifest confirmation.  Rejection retries
   * with offline rules when the payload carries a model, otherwise
   * returns an honest egress_rejected marker (zero requests sent). */
  private async postWithEgress<T>(path: string, payload: Record<string, unknown>): Promise<T> {
    let body: Record<string, unknown> = { ...payload };
    for (let attempt = 0; attempt < 4; attempt++) {
      const data = await this.request<Record<string, unknown>>(path, {
        method: "POST",
        body: JSON.stringify(body),
      });
      const result = (data.result || {}) as Record<string, unknown>;
      const required = Boolean(data.egress_confirmation_required || result.egress_confirmation_required);
      const manifests = this.egressManifestsOf(data);
      if (!required || !manifests.length) return data as T;
      if (this.confirmEgress(manifests)) {
        const ids = new Set<string>((body.egress_confirmation_ids as string[] | undefined) || []);
        manifests.forEach((m) => { if (m.manifest_id) ids.add(m.manifest_id); });
        body = { ...body, egress_confirmation_ids: Array.from(ids) };
        continue;
      }
      if (body.model && body.model !== "rules") {
        const retry: Record<string, unknown> = { ...body, model: "rules" };
        delete retry.egress_confirmation_ids;
        const opts = retry.options as Record<string, unknown> | undefined;
        if (opts?.vendor) retry.options = { ...opts, vendor: "rules" };
        return this.request<T>(path, { method: "POST", body: JSON.stringify(retry) });
      }
      return {
        ...data,
        egress_rejected: true,
        reply: "已拒绝云端数据出境：未发送任何数据，操作已取消。",
      } as T;
    }
    throw new Error("egress 确认重试次数超限，未发送数据");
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

  async importEpro2(filename: string, contentBase64: string, sanitize = true): Promise<{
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
    const tok = await this.ensureToken();
    let bundle: GeometryBundleResponse | null = null;
    try {
      const binResp = await fetch(this.url(`/api/studio/geometry.bin?${qs.toString()}`), {
        headers: { [TOKEN_HEADER]: tok },
      });
      if (binResp.ok && (binResp.headers.get("Content-Type") || "").includes("octet-stream")) {
        bundle = decodeGeometryBundleBin(await binResp.arrayBuffer());
      }
    } catch (e) {
      // Network failure, truncated payload, or LPGB version skew between the
      // embedded web_dist and the backend: degrade to the JSON endpoint
      // instead of failing geometry load outright (stage-4 audit P1).
      console.warn("LPGB 几何拉取/解码失败，回退 JSON 端点:", e);
      bundle = null;
    }
    if (!bundle) {
      bundle = await this.request<GeometryBundleResponse>(
        `/api/studio/geometry?${qs.toString()}`);
    }
    if (bundle.egress_confirmation_required && bundle.egress_manifest) {
      // Rules geometry already loaded; confirm to reload with cloud
      // semantics, reject keeps the offline bundle untouched.
      if (this.confirmEgress([bundle.egress_manifest])) {
        qs.set("egress_confirmation_ids", bundle.egress_manifest.manifest_id);
        return this.request(`/api/studio/geometry?${qs.toString()}`);
      }
      return { ...bundle, egress_rejected: true };
    }
    return bundle;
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
    return this.postWithEgress("/api/studio/preview", payload as Record<string, unknown>);
  }

  async applyAction(payload: {
    project: string;
    command: OptCommand;
    options: Record<string, unknown>;
    model?: string;
    pcb_index?: number;
    execution_token?: string | null;
  }): Promise<ApplyResponse> {
    return this.postWithEgress("/api/studio/apply", payload as Record<string, unknown>);
  }

  async diffAction(payload: Record<string, unknown>): Promise<{ ok: boolean; diff_view: DiffView }> {
    return this.request("/api/studio/diff", {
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
    return this.postWithEgress("/api/advise", payload as unknown as Record<string, unknown>);
  }

  async runChat(payload: {
    project: string | null;
    message: string;
    model: string;
    diagnosis_context?: FocusDiagnosis["context"];
    include_studio_preview?: boolean;
    pcb_index?: number;
  }): Promise<{
    reply: string;
    command: string | null;
    options?: Record<string, unknown>;
    pending_write?: boolean;
    studio_preview?: PreviewResponse;
    diagnosis?: FocusDiagnosis;
    notices: string[];
  }> {
    return this.postWithEgress("/api/chat", { ...payload, yolo: false });
  }

  async generateReport(
    project: string,
    compareAfter?: string | null,
    openBrowser = true,
    model = "rules"
  ): Promise<{ result: { report_url?: string; report_id?: string } }> {
    return this.postWithEgress("/api/run", {
      command: "report",
      project,
      model,
      options: {
        ...(compareAfter ? { compare_after: compareAfter } : {}),
        open_browser: openBrowser,
      },
    });
  }

  async openReportInBrowser(reportId: string): Promise<void> {
    await this.request("/api/reports/open", {
      method: "POST",
      body: JSON.stringify({ report_id: reportId }),
    });
  }

  async getModels(): Promise<{
    recommended_vendor: string;
    default_model_id?: string;
    never_auto_switch?: boolean;
    models: ModelVendor[];
  }> {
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

  async testModel(vendor: string): Promise<{
    ok: boolean;
    latency_ms?: number;
    detail?: string;
    model?: string;
    egress_rejected?: boolean;
  }> {
    return this.postWithEgress("/api/models/test", { vendor });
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

  async submitLiveLinkReconcile(
    payload: LiveLinkReconcilePayload
  ): Promise<LiveLinkSubmitResponse> {
    return this.request("/api/live/link/apply", {
      method: "POST",
      body: JSON.stringify({
        request_id: payload.request_id ?? newLiveLinkRequestId(),
        confirmed_by: payload.confirmed_by ?? "user",
        ...payload,
        kind: "reconcile",
      }),
    });
  }

  async getLiveState(
    pcbUuid: string
  ): Promise<{ ok: boolean; pcb_uuid: string; frozen: Record<string, unknown> | null }> {
    return this.request(`/api/live/state?pcb_uuid=${encodeURIComponent(pcbUuid)}`);
  }

  async restoreSnapshot(
    project: string,
    snapshotId: string,
    pcbIndex?: number | null,
    allowActiveSession = false
  ): Promise<RestoreSnapshotResponse> {
    return this.request("/api/studio/snapshots/restore", {
      method: "POST",
      body: JSON.stringify({
        project,
        snapshot_id: snapshotId,
        ...(pcbIndex != null ? { pcb_index: pcbIndex } : {}),
        ...(allowActiveSession ? { allow_active_session: true } : {}),
      }),
    });
  }

  // ---- 示例板：自绘三块打包，29 块第三方可选下载（默认不下载） ----

  async getExamples(): Promise<ExamplesListResponse> {
    return this.request("/api/studio/examples");
  }

  async fetchExample(slug: string): Promise<{ ok: boolean; status: string; path: string }> {
    return this.request("/api/studio/examples/fetch", {
      method: "POST",
      body: JSON.stringify({ slug, confirm: true }),
    });
  }

  async activateExample(slug: string): Promise<ActivateExampleResponse> {
    return this.request("/api/studio/examples/activate", {
      method: "POST",
      body: JSON.stringify({ slug }),
    });
  }

  async setExamplesStorage(
    path: string,
    migrateExisting = true
  ): Promise<ExamplesStorageResponse> {
    return this.request("/api/studio/examples/storage", {
      method: "POST",
      body: JSON.stringify({ path, migrate_existing: migrateExisting }),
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

  async evidenceQa(payload: {
    project: string;
    finding_id: string;
    question_kind: EvidenceQuestionKind;
    model: string;
    pcb_index?: number;
    repair_context?: Record<string, unknown> | null;
    user_question?: string;
    history?: Array<{ role: "user" | "assistant"; content: string }>;
  }): Promise<EvidenceQaResponse> {
    return this.postWithEgress(
      "/api/studio/evidence-qa",
      payload as unknown as Record<string, unknown>
    );
  }

  async getPermissionExperience(): Promise<PermissionExperienceResponse> {
    return this.request("/api/studio/permission-experience");
  }

  async getAuditLog(project: string, limit = 100, offset = 0): Promise<AuditLogResponse> {
    const qs = new URLSearchParams({
      project,
      limit: String(limit),
      offset: String(offset),
    });
    return this.request(`/api/studio/audit-log?${qs.toString()}`);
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

  // ---- Live Sync (read-only queue; writes stay on the mailbox) ----

  async getLiveSyncStatus(sessionId?: string | null): Promise<LiveSyncStatusResponse> {
    const qs = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
    return this.request(`/api/live/sync/status${qs}`);
  }

  async liveSyncRequestCapture(
    sessionId?: string | null,
    waitMs = 6000
  ): Promise<{ ok: boolean; command: LiveSyncCommand }> {
    return this.request("/api/live/sync/request-capture", {
      method: "POST",
      body: JSON.stringify({
        ...(sessionId ? { session_id: sessionId } : {}),
        wait_ms: waitMs,
      }),
    });
  }

  async getLiveSyncCommand(
    commandId: string,
    waitMs = 0
  ): Promise<{ ok: boolean; command: LiveSyncCommand }> {
    const qs = new URLSearchParams({ command_id: commandId });
    if (waitMs > 0) qs.set("wait_ms", String(waitMs));
    return this.request(`/api/live/sync/command?${qs.toString()}`);
  }

  async getLiveLinkResult(requestId: string, waitMs = 0): Promise<LiveLinkResult> {
    const qs = new URLSearchParams({ request_id: requestId });
    if (waitMs > 0) qs.set("wait_ms", String(waitMs));
    return this.request(`/api/live/link/result?${qs.toString()}`);
  }

  async waitLiveLinkEvent(sinceVersion: number, signal?: AbortSignal): Promise<number> {
    const tok = await this.ensureToken();
    const resp = await fetch(
      this.url(`/api/live/link/events?since=${encodeURIComponent(String(sinceVersion))}`),
      {
        headers: { [TOKEN_HEADER]: tok, Accept: "text/event-stream" },
        signal,
      }
    );
    if (!resp.ok || !resp.body) return sinceVersion;
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    let latest = sinceVersion;
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        for (const line of buf.split("\n")) {
          if (!line.startsWith("data:")) continue;
          try {
            const evt = JSON.parse(line.slice(5).trim()) as { version?: number; type?: string };
            if (typeof evt.version === "number" && evt.version > latest) {
              latest = evt.version;
              if (evt.type === "change") return latest;
            }
          } catch {
            // ignore malformed event chunk
          }
        }
      }
    } finally {
      reader.releaseLock();
    }
    return latest;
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

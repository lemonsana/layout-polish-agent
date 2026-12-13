/* LayoutPolish Agent v0.9 — Live Canvas + Claudian Interactive Bridge Controller */
(function () {
  "use strict";

  const STORAGE_KEY = "layout_polish_bridge_v08";
  const DEFAULT_PORT = Number(window.__LP_DEFAULT_PORT__ || 8765);
  const TOKEN_HEADER = "X-LayoutPolish-Token";
  const CLIENT_HEADER = "X-LayoutPolish-Client";
  const TOKEN_STORAGE_KEY = "lp_v08_session_token";
  const LIVE_CANVAS_SENTINEL = "__LIVE_CANVAS__";
  const LIVE_PROJECT_PREFIX = "live:";
  const RPC_LIVE_CONTEXT = "lp_live_context";
  const RPC_LIVE_CAPTURE = "lp_live_capture";
  const RPC_LIVE_APPLY = "lp_live_apply";
  const RPC_LIVE_NAVIGATE = "lp_live_navigate";
  const PUBLIC_API_PATHS = new Set(["/api/health", "/api/auth/handshake"]);
  const DEFAULT_PARAMS = {
    max_decouple_mm: 5.0,
    max_gnd_via_mm: 3.0,
    max_skew_mm: null,
    max_skew_explicit: false,
    pad_margin_mil: 2.0,
    board_margin_mil: 8.0,
    pin_font_size_mil: 35.0,
    repack_all: false,
    right_angle_only: false,
    advise_focus: "M3",
  };

  const COMMAND_TITLES = {
    audit: "一键体检",
    silkscreen: "丝印重排",
    "pin-labels": "排针标脚",
    chamfer: "45° 倒角",
    report: "红线报告",
    advise: "改板建议",
    "eval-models": "模型横评",
    validate: "格式校验",
    doctor: "连接诊断",
    projects: "工程列表",
    help: "使用帮助",
  };
  const SOURCE_LABELS = {
    button: "快捷操作",
    slash: "命令触发",
    rules: "规则引擎",
    llm: "大模型识别",
    confirm: "确认写回",
  };
  const PROJECT_SOURCE_LABELS = {
    "live-canvas": "实时直连",
    "eda-session": "当前打开",
    recent: "最近添加",
    samples: "内置示例",
  };

  function isLiveProject(proj) {
    return Boolean(
      proj &&
        (proj.isLive || proj.source === "live-canvas" || proj.path === LIVE_CANVAS_SENTINEL)
    );
  }

  function makeLiveCanvasProject(ctx) {
    return {
      name: "当前画布（实时直连）",
      path: LIVE_CANVAS_SENTINEL,
      source: "live-canvas",
      isLive: true,
      activeProjectName: (ctx && ctx.projectName) || "",
      activePcbName: (ctx && ctx.pcbName) || "",
    };
  }

  function commandTitle(cmd) {
    const found = commandsCache.find((c) => c.name === cmd);
    return (found && found.title) || COMMAND_TITLES[cmd] || cmd;
  }

  function formatDuration(ms) {
    return ms < 1000 ? ms + " 毫秒" : (ms / 1000).toFixed(1) + " 秒";
  }

  function getEda() {
    try { if (typeof eda !== "undefined" && eda) return eda; } catch (_) {}
    try { if (window.eda) return window.eda; } catch (_) {}
    try { if (window.parent && window.parent !== window && window.parent.eda) return window.parent.eda; } catch (_) {}
    return null;
  }

  function defaultServerUrl() {
    const loc = window.location;
    if ((loc.protocol === "http:" || loc.protocol === "https:") && /^(127\.0\.0\.1|localhost|\[::1\])$/i.test(loc.hostname)) {
      return loc.origin;
    }
    return "http://127.0.0.1:" + DEFAULT_PORT;
  }

  function loadState() {
    const base = {
      serverUrl: defaultServerUrl(),
      theme: "dark",
      model: "rules",
      neverAutoSwitchCloud: true,
      yolo: false,
      project: null,
      params: { ...DEFAULT_PARAMS },
      tabs: [{ id: 1, title: "对话 1", messages: [] }],
      activeTabId: 1,
      nextTabId: 2,
      history: [],
    };
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
      if (!saved || typeof saved !== "object") return base;
      const merged = { ...base, ...saved, params: { ...DEFAULT_PARAMS, ...(saved.params || {}) } };
      // P0-2 migration: pre-fix saved state has no explicit marker and the old
      // default 2.0 must not masquerade as a user override -> per-protocol.
      if (!merged.params.max_skew_explicit) merged.params.max_skew_mm = null;
      // P1-12 migration: a cloud model selected by the old auto-switch
      // (not manually chosen) reverts to offline rules.  A saved key is
      // configuration, not consent to send project data.
      if (merged.neverAutoSwitchCloud === undefined) merged.neverAutoSwitchCloud = true;
      if (merged.model !== "rules" && !merged.modelManuallyChosen) merged.model = "rules";
      if (!Array.isArray(merged.tabs) || !merged.tabs.length) merged.tabs = base.tabs;
      if (!merged.tabs.some((t) => t.id === merged.activeTabId)) merged.activeTabId = merged.tabs[0].id;
      return merged;
    } catch (_) {
      return base;
    }
  }

  const state = loadState();
  let connected = false;
  let bridgeVersion = "";
  let bridgeLiveSupported = true;
  let startingBridge = false;
  let busy = false;
  let liveApplyAbortController = null;
  // LC-08: batch_id -> first apply result, for exact-retry replay.
  const appliedLiveBatches = new Map();
  // R2-05: batch_id -> in-flight apply Promise (concurrency guard).
  const liveApplyInFlight = new Map();
  // R2-01: pcb_uuid set frozen in STATE_UNKNOWN until reconciled.
  const liveFrozenPcbs = new Set();
  // R3-02: apply-report / freeze-report failures that were swallowed.
  // Kept visible (capped) so a lost report is diagnosable instead of
  // silently leaving the server registry empty after a real apply.
  const liveReportFailures = [];
  let sessionToken = typeof window.__LP_SESSION_TOKEN__ === "string" ? window.__LP_SESSION_TOKEN__.trim() : "";
  let manualToken = "";
  let handshakePromise = null;
  let commandsCache = [];
  let modelsCache = [{ id: "rules", label: "规则引擎", model: "offline", configured: true, is_local: true }];
  let projectsCache = [];
  let popoverMode = null; // null | "slash" | "mention" | "model" | "params" | "projects" | "history"
  let acItems = [];
  let acIndex = 0;

  const $ = (id) => document.getElementById(id);
  const dom = {
    statusPill: $("btn-status"),
    statusDot: $("status-dot"),
    statusLabel: $("status-label"),
    projectPill: $("btn-project-pill"),
    projectPillName: $("project-pill-name"),
    settingsDrawer: $("settings-drawer"),
    serverInput: $("input-server-url"),
    sessionTokenInput: $("input-session-token"),
    vendorSelect: $("select-vendor"),
    apiKeyInput: $("input-api-key"),
    modelNameInput: $("input-model-name"),
    baseUrlInput: $("input-base-url"),
    keyStatusMsg: $("key-status-msg"),
    staleBridgeBanner: $("stale-bridge-banner"),
    staleBridgeText: $("stale-bridge-text"),
    offlineGuide: $("offline-guide"),
    canvas: $("canvas"),
    welcome: $("welcome"),
    welcomeTip: $("welcome-tip"),
    messages: $("messages"),
    quickBar: $("quick-bar"),
    tabs: $("tabs"),
    popover: $("popover"),
    input: $("input"),
    modelLabel: $("model-label"),
    paramsLabel: $("params-label"),
    btnFolder: $("btn-folder"),
    toggleYolo: $("toggle-yolo"),
    yoloWrap: $("yolo-wrap"),
    yoloLabel: $("yolo-label"),
    btnSend: $("btn-send"),
    btnPushStudio: $("btn-push-studio"),
    toasts: $("toasts"),
  };

  // ---- Live Canvas Bridge (direct window/parent `eda.*` + `sys_MessageBus.rpcCall` fallback) ----
  function readEdaState(obj, getterName, propKey) {
    if (!obj) return undefined;
    try {
      if (typeof obj[getterName] === "function") return obj[getterName]();
    } catch (_) {}
    return obj[propKey];
  }

  // R3-06: complexPolygon gate for any future pour-border modify.
  // Real EDA (2026-12-09) silently ignores a bare array (e.g. ["R", x, y,
  // w, h, ...]) or a plain object passed as `complexPolygon` to
  // pcb_PrimitivePour.modify: modify() returns ok and the polygon is
  // unchanged. Only a real IPCB_Polygon instance (from
  // pcb_MathPolygon.createComplexPolygon) takes effect. Live Canvas
  // never modifies pour borders today, so there is no call site yet —
  // this validator exists so the first future pour-modify path cannot
  // reintroduce the silent no-op. It accepts an object produced by a
  // polygon factory (duck-typed by its marker + polygon accessor) and
  // rejects arrays, plain objects, strings and null/undefined.
  function validateComplexPolygonInput(poly) {
    if (!poly || typeof poly !== "object" || Array.isArray(poly)) {
      throw new Error("complexPolygon 必须是 pcb_MathPolygon.createComplexPolygon 返回的 IPCB_Polygon 实例，裸数组/普通对象会被 EDA 静默忽略，已拒绝。");
    }
    const isReal = poly.__lpRealPolygon === true
      || typeof poly.getPolygon === "function"
      || typeof poly.getState_Polygon === "function"
      || (typeof poly.polygon === "function");
    if (!isReal) {
      throw new Error("complexPolygon 不是有效的 IPCB_Polygon 实例（缺少多边形访问器），裸对象会被 EDA 静默忽略，已拒绝。");
    }
    return poly;
  }

  function uint8ToBase64(bytes) {
    const chunkSize = 0x8000;
    const parts = [];
    for (let i = 0; i < bytes.length; i += chunkSize) {
      const sub = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
      parts.push(String.fromCharCode.apply(null, sub));
    }
    return btoa(parts.join(""));
  }

  async function fileToBase64(fileObj) {
    if (!fileObj) return "";
    if (typeof fileObj.arrayBuffer === "function") {
      const ab = await fileObj.arrayBuffer();
      return uint8ToBase64(new Uint8Array(ab));
    }
    if (typeof FileReader !== "undefined") {
      return await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => {
          const res = String(reader.result || "");
          const comma = res.indexOf(",");
          resolve(comma >= 0 ? res.slice(comma + 1) : res);
        };
        reader.onerror = () => reject(new Error("读取工程二进制数据失败"));
        reader.readAsDataURL(fileObj);
      });
    }
    throw new Error("当前环境不支持读取 File 二进制数据");
  }

  function ptDist2d(x1, y1, x2, y2) {
    return Math.hypot(Number(x1) - Number(x2), Number(y1) - Number(y2));
  }

  // R2-24 / CONTRACT_R2 §2: deep copy for the batch registry. Results are
  // plain JSON, so JSON round-trip is the copy. `undefined` passes through.
  function liveDeepCopy(o) {
    if (o === undefined) return undefined;
    return JSON.parse(JSON.stringify(o));
  }

  // R2-03 / CONTRACT_R2 §1: canonical JSON — recursive key sort, excluding
  // batch_id / payload_hash at every level. Only used for the JS FNV
  // fingerprint; never compared against Python's sha256.
  function canonicalJson(value) {
    if (value === null || typeof value !== "object") return JSON.stringify(value);
    if (Array.isArray(value)) return "[" + value.map(canonicalJson).join(",") + "]";
    const keys = Object.keys(value)
      .filter(function (k) { return k !== "batch_id" && k !== "payload_hash"; })
      .sort();
    return "{" + keys.map(function (k) { return JSON.stringify(k) + ":" + canonicalJson(value[k]); }).join(",") + "}";
  }

  // R2-03 / R2-15 / CONTRACT_R2 §1: FNV-1a 32-bit over canonical JSON.
  // Returns "fnv1a-" + 8 hex digits.
  function liveCanvasPayloadHash(ops) {
    const canon = canonicalJson(ops);
    let h = 0x811c9dc5;
    for (let i = 0; i < canon.length; i++) {
      h ^= canon.charCodeAt(i);
      h = Math.imul(h, 0x01000193) >>> 0;
    }
    return "fnv1a-" + ("0000000" + h.toString(16)).slice(-8);
  }

  // R2-01 / CONTRACT_R2 §5: frozen check. Injected opts.liveState wins;
  // otherwise Bridge GET /api/live/state; any failure falls back to the
  // local in-session frozen set. Returns the frozen record or null.
  async function checkLiveFrozen(pcbUuid, liveState) {
    if (!pcbUuid) return null;
    // R2-02 fix: a consulted authority that positively answers
    // "not frozen" evicts a stale local entry. The Bridge (or, in
    // tests, the injected liveState store) is the persistent
    // authority: a fresh "not frozen" means the board was
    // reconciled, or was never frozen server-side. Any authority
    // reporting frozen wins immediately; any failed lookup keeps
    // the local entry — clearing only ever follows a positive
    // answer, never a failed lookup. Without this, a board stays
    // blocked in this session forever after a successful server
    // reconcile, until the extension reloads.
    let serverSaidClear = false;
    if (liveState && typeof liveState.checkFrozen === "function") {
      try {
        const rec = await liveState.checkFrozen(pcbUuid);
        if (rec) return rec;
        serverSaidClear = true;
      } catch (_) {}
    }
    try {
      const st = await apiRequest("/api/live/state?pcb_uuid=" + encodeURIComponent(pcbUuid), "GET");
      if (st && st.frozen) return st.frozen;
      if (st && st.state === "STATE_UNKNOWN") return st;
      if (st && st.ok !== false) serverSaidClear = true;
    } catch (_) {}
    if (serverSaidClear) liveFrozenPcbs.delete(pcbUuid);
    if (liveFrozenPcbs.has(pcbUuid)) {
      return { state: "STATE_UNKNOWN", pcb_uuid: pcbUuid, batch_id: null, reason: "本地冻结记录" };
    }
    return null;
  }

  function parsePadDims(rawPad) {
    if (Array.isArray(rawPad)) {
      const w = Number(rawPad[1] || 20);
      const h = Number(rawPad[2] !== undefined ? rawPad[2] : w);
      return { width: Number.isFinite(w) && w > 0 ? w : 20, height: Number.isFinite(h) && h > 0 ? h : 20 };
    }
    if (rawPad && typeof rawPad === "object") {
      const w = Number(rawPad.width || 20);
      const h = Number(rawPad.height || w);
      return { width: Number.isFinite(w) && w > 0 ? w : 20, height: Number.isFinite(h) && h > 0 ? h : 20 };
    }
    return { width: 20, height: 20 };
  }

  function parseHoleDims(rawHole) {
    if (Array.isArray(rawHole)) {
      const w = Number(rawHole[1] || 0);
      const h = Number(rawHole[2] !== undefined ? rawHole[2] : w);
      return { width: Number.isFinite(w) && w > 0 ? w : 0, height: Number.isFinite(h) && h > 0 ? h : 0 };
    }
    if (rawHole && typeof rawHole === "object") {
      const w = Number(rawHole.width || 0);
      const h = Number(rawHole.height || w);
      return { width: Number.isFinite(w) && w > 0 ? w : 0, height: Number.isFinite(h) && h > 0 ? h : 0 };
    }
    return { width: 0, height: 0 };
  }

  // R2-11 / CONTRACT_R2 §6: client-side timeout. Races the RPC against a
  // timer (timeoutMs + 5000) and an AbortSignal. A timeout throws
  // liveState STATE_UNKNOWN: the call may have committed server-side.
  async function tryRpcCall(edaApi, topic, payload, timeoutMs, signal) {
    if (!edaApi || !edaApi.sys_MessageBus || typeof edaApi.sys_MessageBus.rpcCall !== "function") {
      return { used: false, result: null };
    }
    const budgetMs = timeoutMs || 35000;
    const clientTimeoutMs = budgetMs + 5000;
    let timer = null;
    let onAbort = null;
    let abortPromise = null;
    if (signal) {
      abortPromise = new Promise(function (_, reject) {
        if (signal.aborted) {
          const abortErr = new Error("已取消画布应用");
          abortErr.liveState = "CANCELLED";
          reject(abortErr);
          return;
        }
        if (typeof signal.addEventListener === "function") {
          onAbort = function () {
            const abortErr = new Error("已取消画布应用");
            abortErr.liveState = "CANCELLED";
            reject(abortErr);
          };
          signal.addEventListener("abort", onAbort, { once: true });
        }
      });
    }
    const timeoutPromise = new Promise(function (_, reject) {
      timer = setTimeout(function () {
        const timeoutErr = new Error("请求超时未收到响应，提交结果未知（STATE_UNKNOWN）：RPC 调用超过 " + clientTimeoutMs + "ms 未返回，请先重新抓取快照对账，禁止自动重试。");
        timeoutErr.liveState = "STATE_UNKNOWN";
        reject(timeoutErr);
      }, clientTimeoutMs);
    });
    // R3-03: lp_live_apply is only served inside the extension iframe.
    // From any other command space the platform rejects the call with
    // `undefined` (no Error object) or resolves it with `undefined`
    // (audit D-R3-03, real EDA 2026-12-09: rpcCall rejects undefined
    // after ~5s, doc external COMMAND_SPACE_NOT_READY). That used to
    // surface as a bare "undefined" / a misleading timeout. Classify it
    // explicitly as RPC_UNAVAILABLE so the caller reports "RPC 不可达，
    // 请在工作台内直接应用" instead of STATE_UNKNOWN-by-timeout.
    const isApplyTopic = topic === RPC_LIVE_APPLY;
    const callPromise = (async () => {
      try {
        return await edaApi.sys_MessageBus.rpcCall(topic, payload, budgetMs);
      } catch (callErr) {
        if (isApplyTopic && (callErr === undefined || callErr === null)) {
          const unavail = new Error("lp_live_apply RPC 在当前环境不可达（扩展 iframe 之外无法调用 RPC，请在嘉立创 EDA 工作台内直接应用，或确认扩展已激活）。");
          unavail.code = "RPC_UNAVAILABLE";
          throw unavail;
        }
        throw callErr;
      }
    })();
    try {
      const racers = [callPromise, timeoutPromise];
      if (abortPromise) racers.push(abortPromise);
      const res = await Promise.race(racers);
      if (isApplyTopic && (res === undefined || res === null)) {
        const unavail = new Error("lp_live_apply RPC 返回空响应（扩展 iframe 之外无法调用 RPC，请在嘉立创 EDA 工作台内直接应用，或确认扩展已激活）。");
        unavail.code = "RPC_UNAVAILABLE";
        throw unavail;
      }
      return { used: true, result: res };
    } finally {
      if (timer) clearTimeout(timer);
      if (signal && onAbort && typeof signal.removeEventListener === "function") {
        signal.removeEventListener("abort", onAbort);
      }
    }
  }

  async function directGetLiveContext(edaApi) {
    let projInfo = null;
    let pcbInfo = null;
    let docInfo = null;
    let canvasOrigin = { offsetX: 0, offsetY: 0 };
    try {
      if (edaApi.dmt_Project && typeof edaApi.dmt_Project.getCurrentProjectInfo === "function") {
        projInfo = await edaApi.dmt_Project.getCurrentProjectInfo();
      }
    } catch (_) {}
    try {
      if (edaApi.dmt_Pcb && typeof edaApi.dmt_Pcb.getCurrentPcbInfo === "function") {
        pcbInfo = await edaApi.dmt_Pcb.getCurrentPcbInfo();
      }
    } catch (_) {}
    try {
      if (edaApi.dmt_SelectControl && typeof edaApi.dmt_SelectControl.getCurrentDocumentInfo === "function") {
        docInfo = await edaApi.dmt_SelectControl.getCurrentDocumentInfo();
      }
    } catch (_) {}
    try {
      if (edaApi.pcb_Document && typeof edaApi.pcb_Document.getCanvasOrigin === "function") {
        const orig = await edaApi.pcb_Document.getCanvasOrigin();
        if (orig && typeof orig.offsetX === "number" && typeof orig.offsetY === "number") {
          canvasOrigin = { offsetX: orig.offsetX, offsetY: orig.offsetY };
        }
      }
    } catch (_) {}
    const projectName = projInfo
      ? (projInfo.friendlyName || String(projInfo.name || "").replace(/^\/+/, "") || "LiveProject")
      : "LiveProject";
    const pcbName = pcbInfo && pcbInfo.name ? pcbInfo.name : "PCB1";
    const pcbUuid = (pcbInfo && pcbInfo.uuid) || (docInfo && docInfo.documentType === 3 ? docInfo.uuid : "") || "";
    const isPcbActive = Boolean(pcbInfo && pcbInfo.uuid) || Boolean(docInfo && docInfo.documentType === 3);
    return {
      ok: true,
      inEda: true,
      projectName,
      projectUuid: projInfo && projInfo.uuid ? projInfo.uuid : "",
      pcbName,
      pcbUuid,
      documentType: docInfo ? docInfo.documentType : null,
      isPcbActive,
      canvasOrigin,
    };
  }

  async function directCollectComponentPads(edaApi) {
    const out = [];
    try {
      if (
        !edaApi.pcb_PrimitiveComponent ||
        typeof edaApi.pcb_PrimitiveComponent.getAll !== "function" ||
        typeof edaApi.pcb_PrimitiveComponent.getAllPinsByPrimitiveId !== "function"
      ) {
        return out;
      }
      const comps = (await edaApi.pcb_PrimitiveComponent.getAll()) || [];
      for (const c of comps) {
        const cid = readEdaState(c, "getState_PrimitiveId", "primitiveId");
        if (!cid) continue;
        const des = readEdaState(c, "getState_Designator", "designator") || "";
        let pins = [];
        try {
          pins = (await edaApi.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(cid)) || [];
        } catch (_) {
          pins = [];
        }
        if (!pins.length) continue;
        const padList = pins.map((p, idx) => {
          const dims = parsePadDims(readEdaState(p, "getState_Pad", "pad"));
          const hole = parseHoleDims(readEdaState(p, "getState_Hole", "hole"));
          return {
            padId: String(readEdaState(p, "getState_PrimitiveId", "primitiveId") || ("lp" + (idx + 1))),
            padNum: String(readEdaState(p, "getState_PadNumber", "padNumber") || (idx + 1)),
            net: String(readEdaState(p, "getState_Net", "net") || ""),
            layer: Number(readEdaState(p, "getState_Layer", "layer") || 1),
            x: Number(readEdaState(p, "getState_X", "x") || 0),
            y: Number(readEdaState(p, "getState_Y", "y") || 0),
            rotation: Number(readEdaState(p, "getState_Rotation", "rotation") || 0),
            width: dims.width,
            height: dims.height,
            holeWidth: hole.width,
            holeHeight: hole.height,
            plated: readEdaState(p, "getState_Metallization", "metallization") !== false,
          };
        });
        out.push({ compId: String(cid), designator: String(des), pads: padList });
      }
    } catch (_) {}
    return out;
  }

  function resolveLiveAttrTarget(op, attrsById, allAttrs) {
    const direct = op.primitiveId ? attrsById[String(op.primitiveId)] : null;
    if (direct) {
      const dVal = String(readEdaState(direct, "getState_Value", "value") || "");
      if (!op.designator || dVal === String(op.designator)) {
        // LC-05: a direct ID hit must also verify the old coordinates,
        // exactly like lines do. An ID reused by a rebuilt object (same
        // designator, different position) must not be modified blindly.
        if (op.oldX !== undefined && op.oldY !== undefined) {
          const cx = Number(readEdaState(direct, "getState_X", "x"));
          const cy = Number(readEdaState(direct, "getState_Y", "y"));
          if (ptDist2d(cx, cy, op.oldX, op.oldY) <= 2.5) {
            return { target: direct, matchedBy: "id" };
          }
          return { target: null, reason: "ID 命中的丝印坐标已变化（原坐标 " + op.oldX + ", " + op.oldY + "，当前 " + cx + ", " + cy + "），可能为重建对象，已拒绝误改" };
        }
        return { target: direct, matchedBy: "id" };
      }
    }
    if (!op.designator) {
      return { target: null, reason: "缺少位号兜底且 ID 未命中：" + op.primitiveId };
    }
    const wantDes = String(op.designator);
    const cands = allAttrs.filter((a) => {
      const k = String(readEdaState(a, "getState_Key", "key") || "");
      const v = String(readEdaState(a, "getState_Value", "value") || "");
      if (k !== "Designator" || v !== wantDes) return false;
      if (op.layer !== undefined && Number(readEdaState(a, "getState_Layer", "layer")) !== Number(op.layer)) return false;
      return true;
    });
    // LC-05: a designator fallback may only hit a candidate whose old
    // coordinates are within tolerance of the op's old coordinates. A
    // same-designator object created after the original was deleted must
    // never be silently modified ("同名不同物").
    const coordOk = (c) => {
      if (op.oldX === undefined || op.oldY === undefined) return true;
      return ptDist2d(readEdaState(c, "getState_X", "x"), readEdaState(c, "getState_Y", "y"), op.oldX, op.oldY) <= 5.0;
    };
    if (cands.length === 1) {
      if (!coordOk(cands[0])) {
        return { target: null, reason: "位号 " + wantDes + " 的唯一候选坐标与原坐标不符，可能为同名不同物，已拒绝误改" };
      }
      return { target: cands[0], matchedBy: "designator" };
    }
    if (cands.length > 1) {
      if (op.parentPrimitiveId) {
        const byParent = cands.filter(
          (c) => String(readEdaState(c, "getState_ParentPrimitiveId", "parentPrimitiveId") || "") === String(op.parentPrimitiveId)
        );
        if (byParent.length === 1) {
          if (!coordOk(byParent[0])) {
            return { target: null, reason: "位号 " + wantDes + " 的父对象候选坐标与原坐标不符，已拒绝误改" };
          }
          return { target: byParent[0], matchedBy: "parent" };
        }
      }
      if (op.oldX !== undefined && op.oldY !== undefined) {
        const near = cands.filter(
          (c) => ptDist2d(readEdaState(c, "getState_X", "x"), readEdaState(c, "getState_Y", "y"), op.oldX, op.oldY) <= 5.0
        );
        if (near.length === 1) return { target: near[0], matchedBy: "designator_coord" };
      }
      return { target: null, reason: "位号 " + wantDes + " 存在多个候选且无法唯一确定，已拒绝误改" };
    }
    return { target: null, reason: "画布上未找到位号属性 " + wantDes + " (id=" + op.primitiveId + ")" };
  }

  function resolveLiveLineTarget(op, linesById, allLines) {
    const tol = 1.5;
    const direct = op.primitiveId ? linesById[String(op.primitiveId)] : null;
    if (direct) {
      const dLayer = Number(readEdaState(direct, "getState_Layer", "layer"));
      if (op.layer === undefined || dLayer === Number(op.layer)) {
        const dsx = Number(readEdaState(direct, "getState_StartX", "startX"));
        const dsy = Number(readEdaState(direct, "getState_StartY", "startY"));
        const dex = Number(readEdaState(direct, "getState_EndX", "endX"));
        const dey = Number(readEdaState(direct, "getState_EndY", "endY"));
        if (op.oldStartX !== undefined && op.oldEndX !== undefined) {
          if (ptDist2d(dsx, dsy, op.oldStartX, op.oldStartY) <= 2.5 && ptDist2d(dex, dey, op.oldEndX, op.oldEndY) <= 2.5) {
            return { target: direct, reversed: false, matchedBy: "id" };
          }
          if (ptDist2d(dsx, dsy, op.oldEndX, op.oldEndY) <= 2.5 && ptDist2d(dex, dey, op.oldStartX, op.oldStartY) <= 2.5) {
            return { target: direct, reversed: true, matchedBy: "id_rev" };
          }
        } else {
          return { target: direct, reversed: false, matchedBy: "id" };
        }
      }
    }
    if (op.oldStartX === undefined || op.oldEndX === undefined) {
      return { target: null, reason: "走线 ID 未命中且缺少原端点坐标：" + op.primitiveId };
    }
    const matches = [];
    for (const l of allLines) {
      if (op.layer !== undefined && Number(readEdaState(l, "getState_Layer", "layer")) !== Number(op.layer)) continue;
      if (op.net && String(readEdaState(l, "getState_Net", "net") || "") !== String(op.net)) continue;
      const sx = Number(readEdaState(l, "getState_StartX", "startX"));
      const sy = Number(readEdaState(l, "getState_StartY", "startY"));
      const ex = Number(readEdaState(l, "getState_EndX", "endX"));
      const ey = Number(readEdaState(l, "getState_EndY", "endY"));
      if (ptDist2d(sx, sy, op.oldStartX, op.oldStartY) <= tol && ptDist2d(ex, ey, op.oldEndX, op.oldEndY) <= tol) {
        matches.push({ target: l, reversed: false, matchedBy: "geom" });
      } else if (ptDist2d(sx, sy, op.oldEndX, op.oldEndY) <= tol && ptDist2d(ex, ey, op.oldStartX, op.oldStartY) <= tol) {
        matches.push({ target: l, reversed: true, matchedBy: "geom_rev" });
      }
    }
    if (matches.length === 1) return matches[0];
    return {
      target: null,
      reason: "走线 " + (op.primitiveId || "") + " 几何匹配数=" + matches.length + "，画布可能已变更，已拒绝误改",
    };
  }

  const LiveCanvasBridge = {
    isAvailable() {
      return Boolean(getEda());
    },

    async getContext() {
      const edaApi = getEda();
      if (!edaApi) return { ok: false, inEda: false };
      if (edaApi.dmt_Pcb || edaApi.dmt_Project || edaApi.pcb_Document) {
        try {
          return await directGetLiveContext(edaApi);
        } catch (_) {}
      }
      try {
        const rpc = await tryRpcCall(edaApi, RPC_LIVE_CONTEXT, {}, 10000);
        if (rpc.used && rpc.result) return rpc.result;
      } catch (_) {}
      return { ok: true, inEda: true, projectName: "LiveProject", pcbName: "PCB1", isPcbActive: false };
    },

    async captureSnapshotPayload() {
      const edaApi = getEda();
      if (!edaApi) {
        throw new Error("当前不在嘉立创 EDA 扩展环境中，无法使用实时画布直连。请切换为本地 .eprj3 工程。");
      }
      if (edaApi.sys_FileManager && (edaApi.dmt_Pcb || edaApi.dmt_SelectControl)) {
        const ctx = await directGetLiveContext(edaApi);
        if (!ctx.isPcbActive) {
          throw new Error("当前激活窗口不是 PCB 画布，请先在嘉立创 EDA 中打开并切换到目标 PCB 文档。");
        }
        let fallbackReason = "";
        if (typeof edaApi.sys_FileManager.getProjectFile === "function") {
          try {
            const pf = await edaApi.sys_FileManager.getProjectFile("", undefined, "epro2");
            if (pf && pf.size > 0) {
              const b64 = await fileToBase64(pf);
              if (b64) {
                return {
                  mode: "epro2",
                  project_name: ctx.projectName,
                  project_uuid: ctx.projectUuid,
                  pcb_name: ctx.pcbName,
                  pcb_uuid: ctx.pcbUuid,
                  canvas_origin: ctx.canvasOrigin,
                  epro2_base64: b64,
                };
              }
            }
            fallbackReason = "getProjectFile 返回空数据";
          } catch (err) {
            fallbackReason = (err && err.message) ? err.message : String(err);
          }
        } else {
          fallbackReason = "当前 EDA 版本不支持 getProjectFile";
        }

        if (typeof edaApi.sys_FileManager.getDocumentSource === "function") {
          const docSource = await edaApi.sys_FileManager.getDocumentSource();
          if (!docSource || typeof docSource !== "string") {
            throw new Error("getDocumentSource 返回空内容，请确认当前已激活目标 PCB 文档。");
          }
          const fpSources = [];
          try {
            if (typeof edaApi.sys_FileManager.getDocumentFootprintSources === "function") {
              const rawFps = await edaApi.sys_FileManager.getDocumentFootprintSources();
              if (Array.isArray(rawFps)) {
                rawFps.forEach((it) => {
                  if (it && it.documentSource) {
                    fpSources.push({
                      footprintUuid: String(it.footprintUuid || ""),
                      documentSource: String(it.documentSource),
                    });
                  }
                });
              }
            }
          } catch (_) {}
          const compPads = fpSources.length === 0 ? await directCollectComponentPads(edaApi) : [];
          return {
            mode: "document_source",
            project_name: ctx.projectName,
            project_uuid: ctx.projectUuid,
            pcb_name: ctx.pcbName,
            pcb_uuid: ctx.pcbUuid,
            canvas_origin: ctx.canvasOrigin,
            document_source: docSource,
            footprint_sources: fpSources,
            component_pads: compPads,
            fallback_reason: fallbackReason,
          };
        }
      }

      const rpc = await tryRpcCall(edaApi, RPC_LIVE_CAPTURE, {}, 45000);
      if (rpc.used && rpc.result) return rpc.result;
      throw new Error("当前嘉立创 EDA 沙箱未暴露 sys_FileManager 接口，请更新插件或检查扩展权限。");
    },

    async applyCanvasOps(canvasOps, opts) {
      const edaApi = getEda();
      if (!edaApi) {
        throw new Error("当前不在嘉立创 EDA 扩展环境中，无法直接修改画布。");
      }
      // LC-14: cooperative cancellation. The Studio caller supplies an
      // AbortSignal via opts.signal; when absent, cancellation is simply
      // unavailable (RPC payloads cannot carry a signal).
      const signal = opts && opts.signal ? opts.signal : null;
      const throwIfAborted = () => {
        if (signal && signal.aborted) {
          const abortErr = new Error("已取消画布应用");
          abortErr.liveState = "CANCELLED";
          throw abortErr;
        }
      };
      throwIfAborted();
      const msgOf = (e) => (e && e.message ? e.message : String(e));
      const rebuildPours = opts && opts.rebuildPours !== undefined
        ? Boolean(opts.rebuildPours)
        : Boolean(canvasOps && canvasOps.rebuild_pours);
      // R2: helpers may live outside the extracted apply function (see
      // CONTRACT_R2 §9); fall back to local implementations so the
      // extracted function stays self-contained.
      const _deepCopy = (typeof liveDeepCopy === "function") ? liveDeepCopy : function (o) {
        if (o === undefined) return undefined;
        return JSON.parse(JSON.stringify(o));
      };
      const _payloadHash = (typeof liveCanvasPayloadHash === "function") ? liveCanvasPayloadHash : function (ops) {
        const canon = (function stringify(v) {
          if (v === null || typeof v !== "object") return JSON.stringify(v);
          if (Array.isArray(v)) return "[" + v.map(stringify).join(",") + "]";
          const keys = Object.keys(v).filter(function (k) { return k !== "batch_id" && k !== "payload_hash"; }).sort();
          return "{" + keys.map(function (k) { return JSON.stringify(k) + ":" + stringify(v[k]); }).join(",") + "}";
        })(ops);
        let h = 0x811c9dc5;
        for (let i = 0; i < canon.length; i++) { h ^= canon.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
        return "fnv1a-" + ("0000000" + h.toString(16)).slice(-8);
      };
      const inFlightMap = (typeof liveApplyInFlight !== "undefined") ? liveApplyInFlight : (globalThis.__lpLiveApplyInFlight || (globalThis.__lpLiveApplyInFlight = new Map()));
      const frozenSet = (typeof liveFrozenPcbs !== "undefined") ? liveFrozenPcbs : (globalThis.__lpLiveFrozenPcbs || (globalThis.__lpLiveFrozenPcbs = new Set()));

      // CONTRACT_R2 §3 step 1: batchId (deterministic legacy id when
      // missing), payloadHash (ops value or FNV), pcbUuid.
      const batchIdDerived = !(canvasOps && canvasOps.batch_id);
      const batchId = batchIdDerived ? "legacy-" + _payloadHash(canvasOps) : String(canvasOps.batch_id);
      const payloadHash = canvasOps && canvasOps.payload_hash ? String(canvasOps.payload_hash) : _payloadHash(canvasOps);
      const pcbUuid = canvasOps && canvasOps.pcb_uuid ? String(canvasOps.pcb_uuid) : "";

      // CONTRACT_R2 §3 step 2 (entry): a second call for an in-flight
      // batch awaits the first one's result/error instead of executing.
      const inFlightAtEntry = inFlightMap.get(batchId);
      if (inFlightAtEntry) {
        const firstRes = await inFlightAtEntry;
        return _deepCopy(firstRes);
      }

      // CONTRACT_R2 §3 step 3: context checks (direct path only) BEFORE
      // any replay return, so a replay can never bypass LC-07 / activity.
      const directAvailable = Boolean(edaApi.pcb_Document && typeof edaApi.pcb_Document.beginCommandGroup === "function");
      let earlyCtx = null;
      if (directAvailable) {
        earlyCtx = await directGetLiveContext(edaApi);
        if (!earlyCtx.isPcbActive) {
          throw new Error("当前激活标签页不是 PCB 画布，请先切换回目标 PCB 再应用修改。");
        }
        if (pcbUuid && earlyCtx.pcbUuid && pcbUuid !== String(earlyCtx.pcbUuid)) {
          throw new Error("当前激活 PCB 与快照生成的 PCB 不一致（快照板 " + pcbUuid + "，当前板 " + earlyCtx.pcbUuid + "），已拒绝应用。");
        }
      }

      // CONTRACT_R2 §3 step 4: frozen gate. No command group is opened
      // and the canvas is untouched when the board is STATE_UNKNOWN.
      let frozenRecord = null;
      if (typeof checkLiveFrozen === "function") {
        frozenRecord = await checkLiveFrozen(pcbUuid, opts && opts.liveState);
      } else {
        if (opts && opts.liveState && typeof opts.liveState.checkFrozen === "function") {
          try { frozenRecord = await opts.liveState.checkFrozen(pcbUuid); } catch (_) { frozenRecord = null; }
        }
        if (!frozenRecord && pcbUuid && frozenSet.has(pcbUuid)) {
          frozenRecord = { state: "STATE_UNKNOWN", pcb_uuid: pcbUuid, batch_id: null, reason: "本地冻结记录" };
        }
      }
      if (frozenRecord) {
        const frozenErr = new Error("该板处于未知态，请先对账（" + (frozenRecord.reason || frozenRecord.batch_id || pcbUuid) + "），暂不发起新的画布应用。");
        frozenErr.liveState = "STATE_UNKNOWN";
        frozenErr.code = "LIVE_PCB_FROZEN";
        throw frozenErr;
      }

      // Registry write (CONTRACT_R2 §2): deep copy in, FIFO cap 512.
      const storeLiveBatch = (res) => {
        const entry = {
          result: _deepCopy(res),
          payloadHash: payloadHash,
          pcbUuid: pcbUuid,
          projectId: (earlyCtx && earlyCtx.projectUuid) || "",
          at: Date.now() / 1000,
        };
        appliedLiveBatches.set(batchId, entry);
        while (appliedLiveBatches.size > 512) {
          const oldest = appliedLiveBatches.keys().next().value;
          if (oldest === undefined) break;
          appliedLiveBatches.delete(oldest);
        }
      };
      // R3-02: server-side batch lookup. The in-memory registry is lost
      // on Bridge restart / iframe reload, so a replay must also consult
      // the persistent server registry (GET /api/live/batch, or an
      // injected opts.liveState.getBatch). Returns the server entry, or
      // null when absent, or { unavailable: true } when the lookup itself
      // fails — a failed lookup never blocks the apply, it only means
      // the replay falls back to the in-memory registry.
      const lookupServerBatch = async () => {
        try {
          if (opts && opts.liveState && typeof opts.liveState.getBatch === "function") {
            const entry = await opts.liveState.getBatch(batchId);
            return entry || null;
          }
          if (typeof apiRequest === "function") {
            const res = await apiRequest("/api/live/batch?batch_id=" + encodeURIComponent(batchId), "GET");
            if (res && res.batch) return res.batch;
            return null;
          }
          return { unavailable: true };
        } catch (_) {
          return { unavailable: true };
        }
      };
      // Best-effort apply-report to Bridge (CONTRACT_R2 §3 step 7 / §7).
      // R3-02: failures are no longer swallowed. The report is retried
      // once; a still-failing report is recorded in liveReportFailures
      // and surfaced on the result as serverReported:false + reportError,
      // so a real apply whose report never reached Bridge is visible
      // instead of leaving the server registry silently empty (audit
      // D-R3-02: the server registry was empty after a real successful
      // live apply). A failed report never changes the apply outcome.
      const reportLiveApplyResult = async (res) => {
        const snapshotId = (opts && opts.snapshotId) || (canvasOps && canvasOps.snapshot_id) || null;
        const applyState = res && res.state ? res.state : "APPLIED_VERIFIED";
        const hasTransport = Boolean(
          (opts && opts.liveState && typeof opts.liveState.recordBatch === "function")
          || (typeof apiRequest === "function")
        );
        if (!hasTransport) return { ok: true, via: "none" };
        let lastErr = null;
        for (let attempt = 0; attempt < 2; attempt++) {
          try {
            if (opts && opts.liveState && typeof opts.liveState.recordBatch === "function") {
              await opts.liveState.recordBatch({ batchId: batchId, pcbUuid: pcbUuid, payloadHash: payloadHash, state: applyState, result: _deepCopy(res), snapshotId: snapshotId });
            } else if (typeof apiRequest === "function") {
              await apiRequest("/api/live/apply-report", "POST", { batch_id: batchId, pcb_uuid: pcbUuid, payload_hash: payloadHash, state: applyState, result: _deepCopy(res), snapshot_id: snapshotId });
            }
            return { ok: true, via: attempt === 0 ? "first" : "retry" };
          } catch (err) {
            lastErr = err;
            if (attempt === 0) await new Promise((r) => setTimeout(r, 250));
          }
        }
        const failure = { batchId: batchId, pcbUuid: pcbUuid, state: applyState, at: Date.now() / 1000, error: msgOf(lastErr), kind: "apply-report" };
        try {
          liveReportFailures.push(failure);
          while (liveReportFailures.length > 20) liveReportFailures.shift();
        } catch (_) {}
        try {
          if (typeof console !== "undefined" && console && typeof console.warn === "function") {
            console.warn("[LayoutPolish] Live Canvas 上报服务端失败（batch " + batchId + "）：" + failure.error + "；本次应用结果仍以本地为准，服务端批次注册表可能缺失该条记录。");
          }
        } catch (_) {}
        return { ok: false, error: failure.error };
      };

      // CONTRACT_R2 §3 step 5: replay. Compares payloadHash + pcbUuid,
      // not batch_id alone; a mismatch is BATCH_CONFLICT, never a silent
      // return of the first result.
      // R3-02: the replay also consults the persistent server registry.
      // A server entry with matching hash/pcb wins over the in-memory
      // one (it survives Bridge restart / iframe reload); when the
      // server is reachable but holds no entry for a batch the memory
      // does hold, the replay is still served from memory but flagged
      // serverRegistryMissing so the persistence gap is visible.
      if (appliedLiveBatches.has(batchId)) {
        const storedEntry = appliedLiveBatches.get(batchId);
        const storedResult = storedEntry && storedEntry.result !== undefined ? storedEntry.result : storedEntry;
        const storedHash = storedEntry && storedEntry.payloadHash !== undefined ? storedEntry.payloadHash : (storedResult && storedResult.payloadHash);
        const storedPcb = storedEntry && storedEntry.pcbUuid !== undefined ? storedEntry.pcbUuid : (storedResult && storedResult.pcbUuid);
        if (storedHash === payloadHash && (storedPcb || "") === (pcbUuid || "")) {
          const replayed = _deepCopy(storedResult);
          if (replayed && typeof replayed === "object") {
            replayed.replayedFromBatch = true;
            const serverEntry = await lookupServerBatch();
            if (serverEntry && serverEntry.unavailable) {
              // The server could not be consulted; replay from memory
              // without claiming anything about the server registry.
            } else if (serverEntry && serverEntry.result) {
              const serverHash = serverEntry.payloadHash || (serverEntry.result && serverEntry.result.payloadHash);
              const serverPcb = serverEntry.pcb_uuid || serverEntry.pcbUuid || (serverEntry.result && serverEntry.result.pcbUuid) || "";
              if (serverHash === payloadHash && String(serverPcb || "") === String(pcbUuid || "")) {
                const serverReplayed = _deepCopy(serverEntry.result);
                serverReplayed.replayedFromBatch = true;
                serverReplayed.registrySource = "server";
                return serverReplayed;
              }
              // Memory and server disagree on what this batch_id means.
              // Neither side may silently win: this is a conflict.
              const conflict = new Error("batch_id 在本地与服务端登记的内容不一致（batch_id " + batchId + "），已拒绝应用。");
              conflict.liveState = "BATCH_CONFLICT";
              throw conflict;
            } else {
              // Reachable, but the server holds no result for this batch.
              replayed.serverRegistryMissing = true;
            }
            replayed.registrySource = replayed.registrySource || "memory";
          }
          return replayed;
        }
        const conflict = new Error("batch_id 已用于不同内容/不同板（batch_id " + batchId + " 已登记为另一份内容或另一块板），已拒绝应用。");
        conflict.liveState = "BATCH_CONFLICT";
        throw conflict;
      }
      {
        // Memory miss: the server registry may still hold this batch
        // (e.g. after a Bridge restart / iframe reload dropped the
        // in-memory registry). Replay from the server when it matches.
        const serverEntry = await lookupServerBatch();
        if (serverEntry && !serverEntry.unavailable && serverEntry.result) {
          const serverHash = serverEntry.payloadHash || (serverEntry.result && serverEntry.result.payloadHash);
          const serverPcb = serverEntry.pcb_uuid || serverEntry.pcbUuid || (serverEntry.result && serverEntry.result.pcbUuid) || "";
          if (serverHash === payloadHash && String(serverPcb || "") === String(pcbUuid || "")) {
            const serverReplayed = _deepCopy(serverEntry.result);
            if (serverReplayed && typeof serverReplayed === "object") {
              serverReplayed.replayedFromBatch = true;
              serverReplayed.registrySource = "server";
              storeLiveBatch(serverReplayed);
            }
            return serverReplayed;
          }
          const conflict = new Error("batch_id 已用于不同内容/不同板（服务端登记的 batch_id " + batchId + " 对应另一份内容或另一块板），已拒绝应用。");
          conflict.liveState = "BATCH_CONFLICT";
          throw conflict;
        }
      }

      // CONTRACT_R2 §3 step 2 (re-check): the replay check above and this
      // placeholder write are adjacent synchronous statements, so a second
      // concurrent call that slipped past the entry check still sees the
      // placeholder here and awaits the first call instead of executing.
      const raced = inFlightMap.get(batchId);
      if (raced) {
        const firstRes = await raced;
        return _deepCopy(firstRes);
      }
      const execPromise = (async () => {
      if (edaApi.pcb_Document && typeof edaApi.pcb_Document.beginCommandGroup === "function") {
        const ctx = earlyCtx || (await directGetLiveContext(edaApi));
        if (!ctx.isPcbActive) {
          throw new Error("当前激活标签页不是 PCB 画布，请先切换回目标 PCB 再应用修改。");
        }
        // LC-07: refuse to apply one board's ops to another board. Ops
        // without a pcb_uuid (older payloads) skip the check.
        if (canvasOps && canvasOps.pcb_uuid && ctx.pcbUuid && String(canvasOps.pcb_uuid) !== String(ctx.pcbUuid)) {
          throw new Error("当前激活 PCB 与快照生成的 PCB 不一致（快照板 " + canvasOps.pcb_uuid + "，当前板 " + ctx.pcbUuid + "），已拒绝应用。");
        }
        const modAttrs = Array.isArray(canvasOps.modify_attributes) ? canvasOps.modify_attributes : [];
        const createStrs = Array.isArray(canvasOps.create_strings) ? canvasOps.create_strings : [];
        const modLines = Array.isArray(canvasOps.modify_lines) ? canvasOps.modify_lines : [];
        const createLines = Array.isArray(canvasOps.create_lines) ? canvasOps.create_lines : [];
        const createVias = Array.isArray(canvasOps.create_vias) ? canvasOps.create_vias : [];
        // LC-01: pcb_PrimitiveVia.create 已在 Windows 真实 EDA doc api
        // 中确认存在（2026-12-09，JLCEDA Pro 4.1.123），但实时创建过
        // 孔的实现尚未接入 Live Canvas。仍明确拒绝而非静默丢弃过孔并
        // 报告 ok:true；接入实现时须按已验证的签名走真实 EDA 验证，
        // 不得凭记忆拼写调用。
        if (createVias.length) {
          throw new Error("当前 Live Canvas 不支持实时创建过孔（本次包含 " + createVias.length + " 个 create_vias），请改用磁盘写回；已拒绝应用，未修改画布。");
        }

        // R3-05: op 字段白名单校验。modify() 会静默忽略它不认识的
        // 字段（实测：未知字段传入后 modify 返回 ok、画布无变化），
        // 所以未知字段必须在命令组开启前就拒绝，而不是事后才发现
        // “改了个寂寞”。白名单只覆盖四类 op 已知会产生的字段；任何
        // 新字段都必须先在这里登记并确认 EDA 真实接受它。
        // R3-11 (P2, 顺手)：创建类 op 的前置校验（空文本、非正字号/
        // 线宽、零长度走线）同样在这里拒绝，EDA 对这些输入要么抛错
        // 要么静默接受，提前拒绝比事后对账更便宜。
        const OP_FIELDS = {
          // R4-01: old* fields are reconcile bookkeeping (recorded old
          // values so isOld can compare all fields symmetrically with
          // isNew). They are never passed to eda.modify — the apply
          // path builds its EDA props field by field from the new
          // values only — so they need no EDA acceptance check.
          modify_attributes: new Set(["primitiveId", "parentPrimitiveId", "designator", "oldX", "oldY", "oldRotation", "oldFontSize", "oldLineWidth", "oldLayer", "oldMirror", "oldValue", "x", "y", "rotation", "fontSize", "lineWidth", "alignMode", "origin", "layer", "mirror", "value", "valueVisible", "keyVisible", "primitiveLock"]),
          create_strings: new Set(["designator", "pinNumber", "net", "layer", "x", "y", "text", "fontFamily", "fontSize", "lineWidth", "rotation", "alignMode", "origin", "reverse", "expansion", "mirror", "primitiveLock"]),
          modify_lines: new Set(["primitiveId", "net", "layer", "lineWidth", "oldLineWidth", "oldStartX", "oldStartY", "oldEndX", "oldEndY", "startX", "startY", "endX", "endY", "primitiveLock"]),
          create_lines: new Set(["lineId", "net", "layer", "startX", "startY", "endX", "endY", "lineWidth", "primitiveLock"]),
        };
        const _failUnknownField = (kind, key) => {
          const err = new Error("op 包含未知字段 \"" + key + "\"（" + kind + "）：该字段不会被 EDA 执行且会被静默忽略，为避免“改了个寂寞”已拒绝应用。");
          err.code = "UNKNOWN_OP_FIELD";
          throw err;
        };
        const _checkFinite = (kind, op, keys) => {
          for (const k of keys) {
            if (op[k] !== undefined && !Number.isFinite(Number(op[k]))) {
              throw new Error("op 字段 \"" + k + "\" 必须为数值（" + kind + "），已拒绝应用。");
            }
          }
        };
        const validateCanvasOpsFields = () => {
          for (const kind of Object.keys(OP_FIELDS)) {
            const list = Array.isArray(canvasOps[kind]) ? canvasOps[kind] : [];
            for (const op of list) {
              for (const k of Object.keys(op)) {
                if (!OP_FIELDS[kind].has(k)) _failUnknownField(kind, k);
              }
            }
          }
          for (const aOp of modAttrs) {
            _checkFinite("modify_attributes", aOp, ["x", "y", "rotation", "fontSize", "lineWidth", "oldRotation", "oldFontSize", "oldLineWidth"]);
            if (aOp.fontSize !== undefined && !(Number(aOp.fontSize) > 0)) throw new Error("丝印字号必须为正数（" + (aOp.designator || aOp.primitiveId) + "）。");
            if (aOp.lineWidth !== undefined && !(Number(aOp.lineWidth) > 0)) throw new Error("丝印线宽必须为正数（" + (aOp.designator || aOp.primitiveId) + "）。");
            if (aOp.oldFontSize !== undefined && !(Number(aOp.oldFontSize) > 0)) throw new Error("丝印旧字号必须为正数（" + (aOp.designator || aOp.primitiveId) + "）。");
            if (aOp.oldLineWidth !== undefined && !(Number(aOp.oldLineWidth) > 0)) throw new Error("丝印旧线宽必须为正数（" + (aOp.designator || aOp.primitiveId) + "）。");
          }
          for (const so of createStrs) {
            _checkFinite("create_strings", so, ["x", "y", "rotation", "fontSize", "lineWidth"]);
            if (!so.text) throw new Error("新建标脚字符串文本为空，已拒绝应用。");
            if (so.fontSize !== undefined && !(Number(so.fontSize) > 0)) throw new Error("新建标脚字符串字号必须为正数。");
            if (so.lineWidth !== undefined && !(Number(so.lineWidth) > 0)) throw new Error("新建标脚字符串线宽必须为正数。");
          }
          for (const lOp of modLines.concat(createLines)) {
            _checkFinite("modify_lines/create_lines", lOp, ["startX", "startY", "endX", "endY", "lineWidth", "oldLineWidth"]);
            if (ptDist2d(Number(lOp.startX), Number(lOp.startY), Number(lOp.endX), Number(lOp.endY)) <= 0.01) {
              throw new Error("走线长度为零（" + (lOp.net || "") + " " + lOp.startX + ", " + lOp.startY + "），已拒绝应用。");
            }
            if (lOp.lineWidth !== undefined && !(Number(lOp.lineWidth) > 0)) throw new Error("走线线宽必须为正数（" + (lOp.net || "") + "）。");
          }
        };
        validateCanvasOpsFields();

        // R3-01: split-guard geometry. EDA natively splits a same-net
        // line when a new/moved segment crosses it (crossing, T-junction
        // or collinear overlap), and rollbackCommandGroup does NOT undo
        // that split (audit D-R3-01, real EDA 2026-12-09). Two segments
        // "cross at interior" when they intersect at a point that is
        // not a shared endpoint of both: a shared endpoint (chamfer
        // bridge meeting a shortened segment, consecutive segments) is
        // safe and allowed; anything else is SPLIT_RISK.
        const SEG_EPS = 0.01;
        const _orient = (ax, ay, bx, by, cx, cy) => (bx - ax) * (cy - ay) - (by - ay) * (cx - ax);
        const _onSeg = (ax, ay, bx, by, px, py) => px >= Math.min(ax, bx) - SEG_EPS && px <= Math.max(ax, bx) + SEG_EPS && py >= Math.min(ay, by) - SEG_EPS && py <= Math.max(ay, by) + SEG_EPS;
        const _isSharedEndpoint = (px, py, a, b) => {
          const nearA = (ptDist2d(px, py, a.sx, a.sy) <= SEG_EPS || ptDist2d(px, py, a.ex, a.ey) <= SEG_EPS);
          const nearB = (ptDist2d(px, py, b.sx, b.sy) <= SEG_EPS || ptDist2d(px, py, b.ex, b.ey) <= SEG_EPS);
          return nearA && nearB;
        };
        const segmentsCrossAtInterior = (a, b) => {
          const d1 = _orient(b.sx, b.sy, b.ex, b.ey, a.sx, a.sy);
          const d2 = _orient(b.sx, b.sy, b.ex, b.ey, a.ex, a.ey);
          const d3 = _orient(a.sx, a.sy, a.ex, a.ey, b.sx, b.sy);
          const d4 = _orient(a.sx, a.sy, a.ex, a.ey, b.ex, b.ey);
          if (((d1 > 0 && d2 < 0) || (d1 < 0 && d2 > 0)) && ((d3 > 0 && d4 < 0) || (d3 < 0 && d4 > 0))) return true;
          const ends = [[a.sx, a.sy], [a.ex, a.ey], [b.sx, b.sy], [b.ex, b.ey]];
          for (const [px, py] of ends) {
            const onA = Math.abs(_orient(a.sx, a.sy, a.ex, a.ey, px, py)) <= SEG_EPS * Math.max(1, ptDist2d(a.sx, a.sy, a.ex, a.ey)) && _onSeg(a.sx, a.sy, a.ex, a.ey, px, py);
            const onB = Math.abs(_orient(b.sx, b.sy, b.ex, b.ey, px, py)) <= SEG_EPS * Math.max(1, ptDist2d(b.sx, b.sy, b.ex, b.ey)) && _onSeg(b.sx, b.sy, b.ex, b.ey, px, py);
            if (onA && onB && !_isSharedEndpoint(px, py, a, b)) return true;
          }
          return false;
        };
        // R3-01: full-state rollback snapshot (line multiset per touched
        // net+layer). Key-based checks cannot see an EDA-native split: a
        // split original keeps its id/key while its geometry is gone.
        // Taken before beginCommandGroup; verifyRollback compares the
        // whole segment multiset, not just keys.
        let lineRollbackSnapshot = null;
        // R3-07: pour snapshot (defs + fill counts) before begin, so a
        // rebuild result can be checked against reality and a rebuild
        // rollback can be verified. Null when the pour read API is
        // unavailable — then pours stay unverified, never "verified".
        let pourSnapshot = null;
        let pourRebuildCheck = null;
        const _isDegeneratePolygon = (poly) => {
          if (!Array.isArray(poly) || poly[0] !== "R") return false;
          const w = Number(poly[3]);
          const h = Number(poly[4]);
          return (Number.isFinite(w) && Number.isFinite(h)) && (w <= 0.05 || h <= 0.05);
        };
        const snapshotPours = async () => {
          if (!edaApi.pcb_PrimitivePour || typeof edaApi.pcb_PrimitivePour.getAll !== "function") return null;
          try {
            const defs = (await edaApi.pcb_PrimitivePour.getAll()) || [];
            const out = { defs: [], fillsById: {} };
            for (const p of defs) {
              const id = String(readEdaState(p, "getState_PrimitiveId", "primitiveId") || "");
              const poly = readEdaState(p, "getState_Polygon", "polygon");
              out.defs.push({ id: id, net: String(readEdaState(p, "getState_Net", "net") || ""), layer: Number(readEdaState(p, "getState_Layer", "layer")), polygon: poly, degenerate: _isDegeneratePolygon(poly) });
            }
            if (edaApi.pcb_PrimitivePoured && typeof edaApi.pcb_PrimitivePoured.getAll === "function") {
              const poured = (await edaApi.pcb_PrimitivePoured.getAll()) || [];
              for (const pe of poured) {
                let pid = String(readEdaState(pe, "getState_PourPrimitiveId", "pourPrimitiveId") || "");
                if (!pid) pid = String(readEdaState(pe, "getState_PrimitiveId", "primitiveId") || "");
                const fills = readEdaState(pe, "getState_PourFills", "pourFills");
                const n = Array.isArray(fills) ? fills.length : 1;
                if (pid) out.fillsById[pid] = (out.fillsById[pid] || 0) + n;
              }
            }
            return out;
          } catch (_) {
            return null;
          }
        };
        // R3-07: pour rollback verification. Compares the post-rollback
        // pour defs + fill counts against the pre-begin snapshot. Equal
        // means the rebuild was inside the transaction and rolled back;
        // anything else (or an unreadable snapshot) is STATE_UNKNOWN.
        const verifyPourRollback = async () => {
          if (!pourSnapshot) return { ok: false, reason: "铺铜重建已尝试且回滚前铺铜快照不可用（pcb_PrimitivePour/pcb_PrimitivePoured 读取失败），无法确认铺铜是否恢复。" };
          const after = await snapshotPours();
          if (!after) return { ok: false, reason: "铺铜回滚验证无法重读铺铜，铺铜状态未知。" };
          if (after.defs.length !== pourSnapshot.defs.length) {
            return { ok: false, reason: "铺铜回滚验证：铺铜定义数量与应用前不一致（" + pourSnapshot.defs.length + " → " + after.defs.length + "）。" };
          }
          for (const d of pourSnapshot.defs) {
            const before = pourSnapshot.fillsById[d.id] || 0;
            const now = after.fillsById[d.id] || 0;
            if (before !== now) {
              return { ok: false, reason: "铺铜回滚验证：铺铜 " + (d.id || d.net) + " 填充数与应用前不一致（" + before + " → " + now + "），铺铜未完全恢复。" };
            }
          }
          return { ok: true };
        };

        const resolvedAttrs = [];
        const skippedOps = [];
        if (modAttrs.length) {
          const allAttrs = (await edaApi.pcb_PrimitiveAttribute.getAll()) || [];
          const attrsById = {};
          allAttrs.forEach((a) => {
            const aid = String(readEdaState(a, "getState_PrimitiveId", "primitiveId") || "");
            if (aid) attrsById[aid] = a;
          });
          for (const aOp of modAttrs) {
            const aRes = resolveLiveAttrTarget(aOp, attrsById, allAttrs);
            if (!aRes.target) throw new Error("丝印属性匹配失败：" + aRes.reason);
            // LC-04: locked attributes abort the whole batch, exactly like
            // locked lines below. Silently skipping them while reporting
            // success was a partial apply reported as a full success.
            if (readEdaState(aRes.target, "getState_PrimitiveLock", "primitiveLock") === true) {
              throw new Error("目标丝印在画布上已锁定，无法安全重排：" + (aOp.designator || aOp.primitiveId));
            }
            resolvedAttrs.push({
              id: String(readEdaState(aRes.target, "getState_PrimitiveId", "primitiveId")),
              op: aOp,
              matchedBy: aRes.matchedBy,
            });
          }
        }

        const resolvedLines = [];
        if (modLines.length) {
          const allLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
          const linesById = {};
          allLines.forEach((l) => {
            const lid = String(readEdaState(l, "getState_PrimitiveId", "primitiveId") || "");
            if (lid) linesById[lid] = l;
          });
          for (const lOp of modLines) {
            const lRes = resolveLiveLineTarget(lOp, linesById, allLines);
            if (!lRes.target) throw new Error("走线匹配失败：" + lRes.reason);
            if (readEdaState(lRes.target, "getState_PrimitiveLock", "primitiveLock") === true) {
              throw new Error("目标走线在画布上已锁定，无法安全倒角：" + (lOp.primitiveId || lOp.net));
            }
            resolvedLines.push({
              id: String(readEdaState(lRes.target, "getState_PrimitiveId", "primitiveId")),
              op: lOp,
              reversed: lRes.reversed,
              matchedBy: lRes.matchedBy,
            });
          }
        }

        // R2-06: dedup pre-check BEFORE begin. If creations exist but the
        // corresponding getAll is missing or throws, refuse with
        // DEDUP_UNAVAILABLE while no command group is open (no rollback
        // needed). The in-group scans below stay as a second check.
        if (createStrs.length) {
          if (!edaApi.pcb_PrimitiveString || typeof edaApi.pcb_PrimitiveString.getAll !== "function") {
            const dedupErr = new Error("创建去重不可用：无法读取已有标脚字符串（pcb_PrimitiveString.getAll 不可用），为避免重复创建已拒绝应用。");
            dedupErr.code = "DEDUP_UNAVAILABLE";
            throw dedupErr;
          }
          try {
            await edaApi.pcb_PrimitiveString.getAll();
          } catch (probeErr) {
            const dedupErr = new Error("创建去重不可用：读取已有标脚字符串失败（" + msgOf(probeErr) + "），为避免重复创建已拒绝应用。");
            dedupErr.code = "DEDUP_UNAVAILABLE";
            throw dedupErr;
          }
        }
        if (createLines.length) {
          if (!edaApi.pcb_PrimitiveLine || typeof edaApi.pcb_PrimitiveLine.getAll !== "function") {
            const dedupErr = new Error("创建去重不可用：无法读取已有走线（pcb_PrimitiveLine.getAll 不可用），为避免重复创建已拒绝应用。");
            dedupErr.code = "DEDUP_UNAVAILABLE";
            throw dedupErr;
          }
          try {
            await edaApi.pcb_PrimitiveLine.getAll();
          } catch (probeErr) {
            const dedupErr = new Error("创建去重不可用：读取已有走线失败（" + msgOf(probeErr) + "），为避免重复创建已拒绝应用。");
            dedupErr.code = "DEDUP_UNAVAILABLE";
            throw dedupErr;
          }
        }

        // R3-01: split guard + snapshots, BEFORE beginCommandGroup.
        // Key helpers (stringKey/lineKey) are defined here because the
        // rollback snapshot below needs lineKey before begin.
        const stringKey = (text, x, y, layer) => [String(text), Number(x).toFixed(4), Number(y).toFixed(4), Number(layer)].join("|");
        const lineKey = (net, layer, sx, sy, ex, ey) => {
          const a = [Number(sx).toFixed(4), Number(sy).toFixed(4)].join(",");
          const b = [Number(ex).toFixed(4), Number(ey).toFixed(4)].join(",");
          const ends = a <= b ? a + "->" + b : b + "->" + a;
          return [String(net || ""), Number(layer), ends].join("|");
        };
        // The guard compares each new/moved segment against the
        // POST-MODIFY geometry: modify_lines run before create_lines in
        // guard therefore replaces each modified line by its new
        // geometry before checking creates, and checks each modify
        // against the other lines' post-modify geometry. Any remaining
        // interior crossing (same net + same layer) is SPLIT_RISK: EDA
        // would split the existing line and rollback could not restore
        // it, so the whole batch is refused with the canvas untouched.
        // Locked lines crossed by a create/modify are called out in the
        // message (R3-04: a lock does not stop EDA from splitting).
        {
          const guardSegments = [];
          for (const co of createLines) {
            guardSegments.push({ kind: "create", op: co, id: null, net: String(co.net || ""), layer: Number(co.layer), sx: Number(co.startX), sy: Number(co.startY), ex: Number(co.endX), ey: Number(co.endY) });
          }
          for (const item of resolvedLines) {
            const lo = item.op;
            guardSegments.push({ kind: "modify", op: lo, id: item.id, net: String(lo.net || ""), layer: Number(lo.layer), sx: Number(lo.startX), sy: Number(lo.startY), ex: Number(lo.endX), ey: Number(lo.endY) });
          }
          if (guardSegments.length) {
            const preBeginLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
            const baseLines = preBeginLines.map((l) => ({
              id: String(readEdaState(l, "getState_PrimitiveId", "primitiveId") || ""),
              net: String(readEdaState(l, "getState_Net", "net") || ""),
              layer: Number(readEdaState(l, "getState_Layer", "layer")),
              sx: Number(readEdaState(l, "getState_StartX", "startX")),
              sy: Number(readEdaState(l, "getState_StartY", "startY")),
              ex: Number(readEdaState(l, "getState_EndX", "endX")),
              ey: Number(readEdaState(l, "getState_EndY", "endY")),
              locked: readEdaState(l, "getState_PrimitiveLock", "primitiveLock") === true,
            }));
            for (const item of resolvedLines) {
              const lo = item.op;
              const replacement = baseLines.find((b) => b.id && b.id === item.id);
              if (replacement) {
                replacement.sx = Number(lo.startX);
                replacement.sy = Number(lo.startY);
                replacement.ex = Number(lo.endX);
                replacement.ey = Number(lo.endY);
              }
            }
            const splitFail = (gs, other) => {
              const err = new Error("本次" + (gs.kind === "create" ? "创建" : "移动") + "的走线会与同网络既有走线相交（网络 " + gs.net + "，层 " + gs.layer + "），嘉立创 EDA 会原生分割既有走线且回滚无法恢复，已拒绝应用，请改用不相交的走线或磁盘写回。" + (other && other.locked ? "被相交的走线已锁定，但锁定不会阻止 EDA 分割。" : ""));
              err.code = "SPLIT_RISK";
              throw err;
            };
            for (const gs of guardSegments) {
              for (const bl of baseLines) {
                if (gs.kind === "modify" && bl.id && bl.id === gs.id) continue;
                if (bl.net !== gs.net || bl.layer !== gs.layer) continue;
                if (segmentsCrossAtInterior(gs, bl)) splitFail(gs, bl);
              }
            }
            for (let i = 0; i < guardSegments.length; i++) {
              for (let j = i + 1; j < guardSegments.length; j++) {
                const a = guardSegments[i];
                const b = guardSegments[j];
                if (a.net !== b.net || a.layer !== b.layer) continue;
                if (segmentsCrossAtInterior(a, b)) splitFail(a, null);
              }
            }
            // R3-01: full-state rollback snapshot from the same read.
            const touched = new Set();
            for (const co of createLines) touched.add(String(co.net || "") + "|" + Number(co.layer));
            for (const item of resolvedLines) touched.add(String(item.op.net || "") + "|" + Number(item.op.layer));
            lineRollbackSnapshot = { touched: [...touched], segments: {} };
            for (const l of preBeginLines) {
              const key = String(readEdaState(l, "getState_Net", "net") || "") + "|" + Number(readEdaState(l, "getState_Layer", "layer"));
              if (!touched.has(key)) continue;
              (lineRollbackSnapshot.segments[key] = lineRollbackSnapshot.segments[key] || []).push(lineKey(readEdaState(l, "getState_Net", "net"), readEdaState(l, "getState_Layer", "layer"), readEdaState(l, "getState_StartX", "startX"), readEdaState(l, "getState_StartY", "startY"), readEdaState(l, "getState_EndX", "endX"), readEdaState(l, "getState_EndY", "endY")));
            }
            for (const k of Object.keys(lineRollbackSnapshot.segments)) lineRollbackSnapshot.segments[k].sort();
          }
          if (rebuildPours) pourSnapshot = await snapshotPours();
        }

        throwIfAborted();
        const groupName = String(canvasOps.command_group_name || "LayoutPolish 实时画布修改");

        // LC-06: re-read the target right before each modify. Resolution
        // happened before beginCommandGroup; the user may have edited the
        // canvas in between (TOCTOU). Any drift aborts the whole batch.
        const recheckAttrBeforeModify = async (item) => {
          const fresh = (await edaApi.pcb_PrimitiveAttribute.getAll()) || [];
          const cur = fresh.find((a) => String(readEdaState(a, "getState_PrimitiveId", "primitiveId") || "") === item.id);
          if (!cur) throw new Error("目标丝印在应用过程中已失效（" + (item.op.designator || item.id) + "），已中止并回滚。");
          if (readEdaState(cur, "getState_PrimitiveLock", "primitiveLock") === true) {
            throw new Error("目标丝印在应用过程中被锁定（" + (item.op.designator || item.id) + "），已中止并回滚。");
          }
          const ao = item.op;
          if (ao.oldX !== undefined && ao.oldY !== undefined) {
            const cx = Number(readEdaState(cur, "getState_X", "x"));
            const cy = Number(readEdaState(cur, "getState_Y", "y"));
            if (ptDist2d(cx, cy, ao.oldX, ao.oldY) > 2.5) {
              throw new Error("目标丝印在应用过程中已被移动（" + (item.op.designator || item.id) + "），已中止并回滚。");
            }
          }
          // R4-02: snapshot the observed pre-modify field values. The
          // recheck already re-reads the whole target right before the
          // modify; recording it here gives verifyRollback a ground
          // truth that does not depend on the op carrying old values
          // (legacy/hand-built ops carry only oldX/oldY).
          item.preBegin = {
            x: readEdaState(cur, "getState_X", "x"),
            y: readEdaState(cur, "getState_Y", "y"),
            rotation: readEdaState(cur, "getState_Rotation", "rotation"),
            fontSize: readEdaState(cur, "getState_FontSize", "fontSize"),
            lineWidth: readEdaState(cur, "getState_LineWidth", "lineWidth"),
            layer: readEdaState(cur, "getState_Layer", "layer"),
            mirror: readEdaState(cur, "getState_Mirror", "mirror"),
            value: readEdaState(cur, "getState_Value", "value"),
            primitiveLock: readEdaState(cur, "getState_PrimitiveLock", "primitiveLock"),
          };
        };
        const recheckLineBeforeModify = async (item) => {
          const fresh = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
          const cur = fresh.find((l) => String(readEdaState(l, "getState_PrimitiveId", "primitiveId") || "") === item.id);
          if (!cur) throw new Error("目标走线在应用过程中已失效（" + (item.op.primitiveId || item.op.net) + "），已中止并回滚。");
          if (readEdaState(cur, "getState_PrimitiveLock", "primitiveLock") === true) {
            throw new Error("目标走线在应用过程中被锁定（" + (item.op.primitiveId || item.op.net) + "），已中止并回滚。");
          }
          const lo = item.op;
          if (lo.oldStartX !== undefined && lo.oldEndX !== undefined) {
            const csx = Number(readEdaState(cur, "getState_StartX", "startX"));
            const csy = Number(readEdaState(cur, "getState_StartY", "startY"));
            const cex = Number(readEdaState(cur, "getState_EndX", "endX"));
            const cey = Number(readEdaState(cur, "getState_EndY", "endY"));
            const fwd = ptDist2d(csx, csy, lo.oldStartX, lo.oldStartY) <= 2.5 && ptDist2d(cex, cey, lo.oldEndX, lo.oldEndY) <= 2.5;
            const rev = ptDist2d(csx, csy, lo.oldEndX, lo.oldEndY) <= 2.5 && ptDist2d(cex, cey, lo.oldStartX, lo.oldStartY) <= 2.5;
            if (!fwd && !rev) throw new Error("目标走线在应用过程中已被移动（" + (item.op.primitiveId || item.op.net) + "），已中止并回滚。");
          }
          // R4-02: same pre-modify snapshot as for attributes (see above).
          item.preBegin = {
            startX: readEdaState(cur, "getState_StartX", "startX"),
            startY: readEdaState(cur, "getState_StartY", "startY"),
            endX: readEdaState(cur, "getState_EndX", "endX"),
            endY: readEdaState(cur, "getState_EndY", "endY"),
            lineWidth: readEdaState(cur, "getState_LineWidth", "lineWidth"),
            primitiveLock: readEdaState(cur, "getState_PrimitiveLock", "primitiveLock"),
          };
        };

        // LC-02: a rollback is only claimed after it is verified by
        // re-reading every target THIS batch actually modified and
        // comparing with its old value, and by confirming every object
        // this batch created is gone again. Targets the batch never
        // touched are NOT verified: a user edit to them between resolve
        // and modify is the user's own state, not a rollback failure
        // (verifying them would wrongly report STATE_UNKNOWN when the
        // user simply moved an object mid-apply).
        // Unverifiable rollback => STATE_UNKNOWN, never "已回滚".
        const verifyRollback = async () => {
          // R4-02: verifyRollback must compare ALL fields the op sets,
          // symmetric with verifyAppliedAfterCommit and reconcile's isOld
          // (D-R4-01). The old code only compared oldX/oldY (attributes)
          // and old endpoints (lines), so a rollback that restored the
          // coordinates but left a drifted fontSize / lineWidth was
          // falsely reported as verified.
          //
          // The primary evidence is the pre-modify snapshot recorded by
          // recheckAttrBeforeModify / recheckLineBeforeModify
          // (item.preBegin): the field values this code itself observed
          // on the live canvas milliseconds before the modify. That
          // makes rollback verification independent of the op carrying
          // old values — legacy/hand-built ops (oldX/oldY only) are
          // provable too, so a genuinely restored canvas is not
          // misreported as STATE_UNKNOWN (round-2 I7: a failed batch
          // must stay retryable after a verified rollback). The op's
          // recorded old values are only a fallback, used when the
          // snapshot has no value for a field (e.g. unreadable at
          // recheck). When neither a snapshot nor an old value exists
          // for a field the op sets, that field's rollback is
          // unprovable and the rollback is STATE_UNKNOWN, never
          // verified. Unreadable fields are skipped, never failed —
          // unreadable is not proof of drift.
          const _rbNum = (cur, getter, prop, snapVal, oldVal, newVal) => {
            if (newVal === undefined) return { skip: true };
            const v = readEdaState(cur, getter, prop);
            if (v === undefined || v === null || !Number.isFinite(Number(v))) return { skip: true };
            const n = Number(v);
            if (snapVal !== undefined && Number.isFinite(Number(snapVal))) {
              return Math.abs(n - Number(snapVal)) <= 0.01
                ? { ok: true }
                : { ok: false, problem: "未恢复到修改前的值（修改前 " + snapVal + "，实际 " + v + "）" };
            }
            if (oldVal !== undefined) {
              return Math.abs(n - Number(oldVal)) <= 0.01
                ? { ok: true }
                : { ok: false, problem: "未恢复到原值（原值 " + oldVal + "，实际 " + v + "）" };
            }
            return { ok: false, problem: "旧值未记录，无法确认是否恢复（实际 " + v + "）" };
          };
          const _rbSame = (cur, getter, prop, snapVal, oldVal, newVal) => {
            if (newVal === undefined) return { skip: true };
            const v = readEdaState(cur, getter, prop);
            if (v === undefined || v === null) return { skip: true };
            if (snapVal !== undefined) {
              return String(v) === String(snapVal)
                ? { ok: true }
                : { ok: false, problem: "未恢复到修改前的值（修改前 " + snapVal + "，实际 " + v + "）" };
            }
            if (oldVal !== undefined) {
              return String(v) === String(oldVal)
                ? { ok: true }
                : { ok: false, problem: "未恢复到原值（原值 " + oldVal + "，实际 " + v + "）" };
            }
            return { ok: false, problem: "旧值未记录，无法确认是否恢复（实际 " + v + "）" };
          };
          const _rbFieldProblem = (fieldLabel, r) => {
            if (r.skip || r.ok) return null;
            return fieldLabel + r.problem;
          };
          try {
            if (modifiedAttrs.length) {
              const fresh = (await edaApi.pcb_PrimitiveAttribute.getAll()) || [];
              const byId = {};
              fresh.forEach((a) => {
                const id = String(readEdaState(a, "getState_PrimitiveId", "primitiveId") || "");
                if (id) byId[id] = a;
              });
              for (const item of modifiedAttrs) {
                const cur = byId[item.id];
                if (!cur) return { ok: false, reason: "回滚验证：丝印 " + (item.op.designator || item.id) + " 在画布上找不到了。" };
                const ao = item.op;
                const label = item.op.designator || item.id;
                const snap = item.preBegin || {};
                // All mismatched fields are named in one reason (like
                // reconcile's drift report), not just the first one.
                const problems = [];
                if (snap.x !== undefined && snap.y !== undefined) {
                  const cx = Number(readEdaState(cur, "getState_X", "x"));
                  const cy = Number(readEdaState(cur, "getState_Y", "y"));
                  if (ptDist2d(cx, cy, snap.x, snap.y) > 0.01) {
                    problems.push("坐标未恢复到修改前的值（修改前 (" + snap.x + "," + snap.y + ")，实际 (" + cx + "," + cy + ")）");
                  }
                } else if (ao.oldX !== undefined && ao.oldY !== undefined) {
                  const cx = Number(readEdaState(cur, "getState_X", "x"));
                  const cy = Number(readEdaState(cur, "getState_Y", "y"));
                  if (ptDist2d(cx, cy, ao.oldX, ao.oldY) > 0.01) {
                    problems.push("坐标未恢复到原值（原值 (" + ao.oldX + "," + ao.oldY + ")，实际 (" + cx + "," + cy + ")）");
                  }
                } else {
                  problems.push("坐标旧值未记录，无法确认坐标是否恢复");
                }
                const fieldChecks = [
                  ["角度", _rbNum(cur, "getState_Rotation", "rotation", snap.rotation, ao.oldRotation, ao.rotation)],
                  ["字号", _rbNum(cur, "getState_FontSize", "fontSize", snap.fontSize, ao.oldFontSize, ao.fontSize)],
                  ["线宽", _rbNum(cur, "getState_LineWidth", "lineWidth", snap.lineWidth, ao.oldLineWidth, ao.lineWidth)],
                  ["层", _rbNum(cur, "getState_Layer", "layer", snap.layer, ao.oldLayer, ao.layer)],
                  ["镜像", _rbSame(cur, "getState_Mirror", "mirror", snap.mirror, ao.oldMirror === undefined ? undefined : Boolean(ao.oldMirror), ao.mirror === undefined ? undefined : Boolean(ao.mirror))],
                  ["值", _rbSame(cur, "getState_Value", "value", snap.value, ao.oldValue, ao.value)],
                ];
                for (const [fieldLabel, r] of fieldChecks) {
                  const p = _rbFieldProblem(fieldLabel, r);
                  if (p) problems.push(p);
                }
                // R3-04: the recheck refused locked targets, so the
                // snapshot lock is false; a lock present after rollback
                // means the canvas was not restored to its pre-begin state.
                const curLock = readEdaState(cur, "getState_PrimitiveLock", "primitiveLock") === true;
                if (curLock !== (snap.primitiveLock === true)) {
                  problems.push("锁定状态未恢复到修改前（修改前 " + (snap.primitiveLock === true ? "已锁定" : "未锁定") + "，实际 " + (curLock ? "已锁定" : "未锁定") + "）");
                }
                if (problems.length) return { ok: false, reason: "回滚验证：丝印 " + label + " " + problems.join("；") + "。" };
              }
            }
            if (modifiedLines.length) {
              const freshLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
              const byId = {};
              freshLines.forEach((l) => {
                const id = String(readEdaState(l, "getState_PrimitiveId", "primitiveId") || "");
                if (id) byId[id] = l;
              });
              for (const item of modifiedLines) {
                const cur = byId[item.id];
                if (!cur) return { ok: false, reason: "回滚验证：走线 " + (item.op.primitiveId || item.op.net) + " 在画布上找不到了。" };
                const lo = item.op;
                const label = item.op.primitiveId || item.op.net;
                const snap = item.preBegin || {};
                const problems = [];
                const csx = Number(readEdaState(cur, "getState_StartX", "startX"));
                const csy = Number(readEdaState(cur, "getState_StartY", "startY"));
                const cex = Number(readEdaState(cur, "getState_EndX", "endX"));
                const cey = Number(readEdaState(cur, "getState_EndY", "endY"));
                const matchEnds = (sx, sy, ex, ey) => (ptDist2d(csx, csy, sx, sy) <= 0.01 && ptDist2d(cex, cey, ex, ey) <= 0.01) || (ptDist2d(csx, csy, ex, ey) <= 0.01 && ptDist2d(cex, cey, sx, sy) <= 0.01);
                if (snap.startX !== undefined && snap.endX !== undefined) {
                  if (!matchEnds(snap.startX, snap.startY, snap.endX, snap.endY)) problems.push("端点未恢复到修改前的值（修改前 (" + snap.startX + "," + snap.startY + ")->(" + snap.endX + "," + snap.endY + ")，实际 (" + csx + "," + csy + ")->(" + cex + "," + cey + ")）");
                } else if (lo.oldStartX !== undefined && lo.oldEndX !== undefined) {
                  if (!matchEnds(lo.oldStartX, lo.oldStartY, lo.oldEndX, lo.oldEndY)) problems.push("端点未恢复到原值（原值 (" + lo.oldStartX + "," + lo.oldStartY + ")->(" + lo.oldEndX + "," + lo.oldEndY + ")，实际 (" + csx + "," + csy + ")->(" + cex + "," + cey + ")）");
                } else {
                  problems.push("端点旧值未记录，无法确认端点是否恢复");
                }
                const wp = _rbFieldProblem("线宽", _rbNum(cur, "getState_LineWidth", "lineWidth", snap.lineWidth, lo.oldLineWidth, lo.lineWidth));
                if (wp) problems.push(wp);
                const curLock = readEdaState(cur, "getState_PrimitiveLock", "primitiveLock") === true;
                if (curLock !== (snap.primitiveLock === true)) {
                  problems.push("锁定状态未恢复到修改前（修改前 " + (snap.primitiveLock === true ? "已锁定" : "未锁定") + "，实际 " + (curLock ? "已锁定" : "未锁定") + "）");
                }
                if (problems.length) return { ok: false, reason: "回滚验证：走线 " + label + " " + problems.join("；") + "。" };
              }
            }
            if (createdStringKeys.length) {
              // R2-06: a missing/unreadable string list means the rollback
              // of creations is unverifiable — never silently skip it.
              if (!edaApi.pcb_PrimitiveString || typeof edaApi.pcb_PrimitiveString.getAll !== "function") {
                return { ok: false, reason: "回滚验证无法读取标脚字符串（pcb_PrimitiveString.getAll 不可用），回滚结果未知。" };
              }
              const freshStrs = (await edaApi.pcb_PrimitiveString.getAll()) || [];
              const keySet = {};
              freshStrs.forEach((s) => {
                keySet[stringKey(readEdaState(s, "getState_Text", "text"), readEdaState(s, "getState_X", "x"), readEdaState(s, "getState_Y", "y"), readEdaState(s, "getState_Layer", "layer"))] = true;
              });
              for (const k of createdStringKeys) {
                if (keySet[k]) return { ok: false, reason: "回滚验证：新建标脚字符串未被回滚删除。" };
              }
            }
            if (createdLineKeys.length) {
              // R2-06: same as strings above — unverifiable is UNKNOWN.
              if (!edaApi.pcb_PrimitiveLine || typeof edaApi.pcb_PrimitiveLine.getAll !== "function") {
                return { ok: false, reason: "回滚验证无法读取走线（pcb_PrimitiveLine.getAll 不可用），回滚结果未知。" };
              }
              const freshLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
              const keySet = {};
              freshLines.forEach((l) => {
                keySet[lineKey(readEdaState(l, "getState_Net", "net"), readEdaState(l, "getState_Layer", "layer"), readEdaState(l, "getState_StartX", "startX"), readEdaState(l, "getState_StartY", "startY"), readEdaState(l, "getState_EndX", "endX"), readEdaState(l, "getState_EndY", "endY"))] = true;
              });
              for (const k of createdLineKeys) {
                if (keySet[k]) return { ok: false, reason: "回滚验证：新建走线未被回滚删除。" };
              }
            }
            // R3-01: full-state rollback verification. The key checks
            // above cannot see an EDA-native split: a split original
            // keeps its id/key while its geometry is gone, and the
            // created line's fragments have different keys than the
            // created line. Compare the whole segment multiset of every
            // net+layer this batch touched against the pre-begin
            // snapshot; any difference means the canvas was not
            // restored (split fragments left behind / original segment
            // lost) and the rollback must NOT be reported verified.
            if (lineRollbackSnapshot) {
              if (!edaApi.pcb_PrimitiveLine || typeof edaApi.pcb_PrimitiveLine.getAll !== "function") {
                return { ok: false, reason: "回滚验证无法读取走线（pcb_PrimitiveLine.getAll 不可用），回滚结果未知。" };
              }
              const freshLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
              const now = {};
              freshLines.forEach((l) => {
                const key = String(readEdaState(l, "getState_Net", "net") || "") + "|" + Number(readEdaState(l, "getState_Layer", "layer"));
                if (!lineRollbackSnapshot.touched.includes(key)) return;
                (now[key] = now[key] || []).push(lineKey(readEdaState(l, "getState_Net", "net"), readEdaState(l, "getState_Layer", "layer"), readEdaState(l, "getState_StartX", "startX"), readEdaState(l, "getState_StartY", "startY"), readEdaState(l, "getState_EndX", "endX"), readEdaState(l, "getState_EndY", "endY")));
              });
              for (const k of Object.keys(now)) now[k].sort();
              for (const k of lineRollbackSnapshot.touched) {
                const before = JSON.stringify(lineRollbackSnapshot.segments[k] || []);
                const after = JSON.stringify(now[k] || []);
                if (before !== after) {
                  return { ok: false, reason: "回滚验证：网络/层 " + k + " 的走线集合与应用前不一致（可能发生原生分割、碎片残留或原走线段丢失），回滚未完全恢复。" };
                }
              }
            }
            return { ok: true };
          } catch (err) {
            return { ok: false, reason: "回滚验证重读画布失败：" + msgOf(err) };
          }
        };

        // LC-09: post-commit verification. A commit that did not throw is
        // APPLIED_UNVERIFIED until every target is re-read and compared.
        // R3-08: compare EVERY field the op asked to change, not just
        // coordinates/endpoints. A field the EDA silently dropped (real
        // EDA: fontSize 45 -> 99 drift reported APPLIED_VERIFIED) must
        // fail verification. A field that cannot be read back at all in
        // this EDA version (getter missing and no plain property) is
        // skipped, never failed — unreadable is not proof of drift.
        const verifyAppliedAfterCommit = async (createdStrKeys, createdLineKeys) => {
          const _numClose = (curVal, expected) => {
            if (curVal === undefined || curVal === null) return true;
            const n = Number(curVal);
            if (!Number.isFinite(n)) return true;
            return Math.abs(n - Number(expected)) <= 0.01;
          };
          try {
            if (resolvedAttrs.length) {
              const fresh = (await edaApi.pcb_PrimitiveAttribute.getAll()) || [];
              const byId = {};
              fresh.forEach((a) => {
                const id = String(readEdaState(a, "getState_PrimitiveId", "primitiveId") || "");
                if (id) byId[id] = a;
              });
              for (const item of resolvedAttrs) {
                const cur = byId[item.id];
                if (!cur) return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 在画布上找不到了。" };
                const ao = item.op;
                if (Math.abs(Number(readEdaState(cur, "getState_X", "x")) - Number(ao.x)) > 0.01
                  || Math.abs(Number(readEdaState(cur, "getState_Y", "y")) - Number(ao.y)) > 0.01) {
                  return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 坐标与期望不符。" };
                }
                if (ao.rotation !== undefined && Math.abs(Number(readEdaState(cur, "getState_Rotation", "rotation")) - Number(ao.rotation)) > 0.01) {
                  return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 朝向与期望不符。" };
                }
                if (ao.fontSize !== undefined && !_numClose(readEdaState(cur, "getState_FontSize", "fontSize"), ao.fontSize)) {
                  return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 字号与期望不符（期望 " + ao.fontSize + "，实际 " + readEdaState(cur, "getState_FontSize", "fontSize") + "）。" };
                }
                if (ao.lineWidth !== undefined && !_numClose(readEdaState(cur, "getState_LineWidth", "lineWidth"), ao.lineWidth)) {
                  return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 线宽与期望不符。" };
                }
                if (ao.layer !== undefined && !_numClose(readEdaState(cur, "getState_Layer", "layer"), ao.layer)) {
                  return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 层与期望不符。" };
                }
                if (ao.mirror !== undefined) {
                  const mv = readEdaState(cur, "getState_Mirror", "mirror");
                  if (mv !== undefined && mv !== null && Boolean(mv) !== Boolean(ao.mirror)) {
                    return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 镜像与期望不符。" };
                  }
                }
                if (ao.value !== undefined) {
                  const vv = readEdaState(cur, "getState_Value", "value");
                  if (vv !== undefined && vv !== null && String(vv) !== String(ao.value)) {
                    return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 值与期望不符。" };
                  }
                }
                // R3-04: EDA stores primitiveLock but does not enforce
                // it. The resolve/recheck steps already refuse locked
                // targets; this closes the remaining gap: if the op did
                // not ask to lock the object but it IS locked after
                // commit, the modify may have run against a lock the
                // code could not see — do not report it verified. If
                // the op did ask to lock it, the lock must be present.
                const lockedNow = readEdaState(cur, "getState_PrimitiveLock", "primitiveLock") === true;
                if (ao.primitiveLock === true && !lockedNow) {
                  return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 要求锁定但锁定未生效。" };
                }
                if (ao.primitiveLock !== true && lockedNow) {
                  return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 在提交后处于锁定状态，无法确认修改是否在锁定下执行。" };
                }
              }
            }
            if (resolvedLines.length || createdLineKeys.length) {
              // R2-06: lines cannot be verified without a readable list.
              if (!edaApi.pcb_PrimitiveLine || typeof edaApi.pcb_PrimitiveLine.getAll !== "function") {
                return { ok: false, reason: "提交后验证无法读取走线（pcb_PrimitiveLine.getAll 不可用），提交结果未知。" };
              }
              const freshLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
              const byId = {};
              const keySet = new Set();
              freshLines.forEach((l) => {
                const id = String(readEdaState(l, "getState_PrimitiveId", "primitiveId") || "");
                if (id) byId[id] = l;
                keySet.add(lineKey(readEdaState(l, "getState_Net", "net"), readEdaState(l, "getState_Layer", "layer"), readEdaState(l, "getState_StartX", "startX"), readEdaState(l, "getState_StartY", "startY"), readEdaState(l, "getState_EndX", "endX"), readEdaState(l, "getState_EndY", "endY")));
              });
              for (const item of resolvedLines) {
                const cur = byId[item.id];
                if (!cur) return { ok: false, reason: "提交后验证：走线 " + (item.op.primitiveId || item.op.net) + " 在画布上找不到了。" };
                const lo = item.op;
                const csx = Number(readEdaState(cur, "getState_StartX", "startX"));
                const csy = Number(readEdaState(cur, "getState_StartY", "startY"));
                const cex = Number(readEdaState(cur, "getState_EndX", "endX"));
                const cey = Number(readEdaState(cur, "getState_EndY", "endY"));
                const expSx = item.reversed ? Number(lo.endX) : Number(lo.startX);
                const expSy = item.reversed ? Number(lo.endY) : Number(lo.startY);
                const expEx = item.reversed ? Number(lo.startX) : Number(lo.endX);
                const expEy = item.reversed ? Number(lo.startY) : Number(lo.endY);
                if (ptDist2d(csx, csy, expSx, expSy) > 0.01 || ptDist2d(cex, cey, expEx, expEy) > 0.01) {
                  return { ok: false, reason: "提交后验证：走线 " + (item.op.primitiveId || item.op.net) + " 端点与期望不符。" };
                }
                // R3-08: line width and net are part of the op; verify
                // them too. Unreadable fields are skipped, not failed.
                if (lo.lineWidth !== undefined && !_numClose(readEdaState(cur, "getState_LineWidth", "lineWidth"), lo.lineWidth)) {
                  return { ok: false, reason: "提交后验证：走线 " + (item.op.primitiveId || item.op.net) + " 线宽与期望不符。" };
                }
                if (lo.net !== undefined) {
                  const nv = readEdaState(cur, "getState_Net", "net");
                  if (nv !== undefined && nv !== null && String(nv) !== String(lo.net)) {
                    return { ok: false, reason: "提交后验证：走线 " + (item.op.primitiveId || item.op.net) + " 网络与期望不符。" };
                  }
                }
                // R3-04: same lock-drift check as for attributes.
                const lockedNow = readEdaState(cur, "getState_PrimitiveLock", "primitiveLock") === true;
                if (lo.primitiveLock === true && !lockedNow) {
                  return { ok: false, reason: "提交后验证：走线 " + (item.op.primitiveId || item.op.net) + " 要求锁定但锁定未生效。" };
                }
                if (lo.primitiveLock !== true && lockedNow) {
                  return { ok: false, reason: "提交后验证：走线 " + (item.op.primitiveId || item.op.net) + " 在提交后处于锁定状态，无法确认修改是否在锁定下执行。" };
                }
              }
              // R3-08: created lines are verified by full fields, not
              // just by the geometry key: a created line whose width
              // drifted must not pass.
              if (createdLineKeys.length) {
                const createdKeySet = new Set(createdLineKeys);
                const byKey = {};
                freshLines.forEach((l) => {
                  byKey[lineKey(readEdaState(l, "getState_Net", "net"), readEdaState(l, "getState_Layer", "layer"), readEdaState(l, "getState_StartX", "startX"), readEdaState(l, "getState_StartY", "startY"), readEdaState(l, "getState_EndX", "endX"), readEdaState(l, "getState_EndY", "endY"))] = l;
                });
                for (const key of createdLineKeys) {
                  if (!keySet.has(key)) return { ok: false, reason: "提交后验证：新建走线在画布上找不到了。" };
                }
                for (const co of createLines) {
                  const key = lineKey(co.net || "", co.layer, co.startX, co.startY, co.endX, co.endY);
                  if (!createdKeySet.has(key)) continue;
                  const cur = byKey[key];
                  if (!cur) continue;
                  if (co.lineWidth !== undefined && !_numClose(readEdaState(cur, "getState_LineWidth", "lineWidth"), co.lineWidth)) {
                    return { ok: false, reason: "提交后验证：新建走线线宽与期望不符（网络 " + (co.net || "") + "）。" };
                  }
                }
              }
            }
            if (createdStrKeys.length) {
              // R2-06: a missing/unreadable string list means the commit
              // of creations is unverifiable — never silently skip it.
              if (!edaApi.pcb_PrimitiveString || typeof edaApi.pcb_PrimitiveString.getAll !== "function") {
                return { ok: false, reason: "提交后验证无法读取标脚字符串（pcb_PrimitiveString.getAll 不可用），提交结果未知。" };
              }
              const freshStrs = (await edaApi.pcb_PrimitiveString.getAll()) || [];
              const keySet = new Set(freshStrs.map((s) => stringKey(readEdaState(s, "getState_Text", "text"), readEdaState(s, "getState_X", "x"), readEdaState(s, "getState_Y", "y"), readEdaState(s, "getState_Layer", "layer"))));
              for (const key of createdStrKeys) {
                if (!keySet.has(key)) return { ok: false, reason: "提交后验证：新建标脚字符串在画布上找不到了。" };
              }
              // R3-08: created strings are verified by full fields, not
              // just by the text/position key: a string whose fontSize
              // or lineWidth drifted must not pass.
              const createdStrKeySet = new Set(createdStrKeys);
              const strByKey = {};
              freshStrs.forEach((s) => {
                strByKey[stringKey(readEdaState(s, "getState_Text", "text"), readEdaState(s, "getState_X", "x"), readEdaState(s, "getState_Y", "y"), readEdaState(s, "getState_Layer", "layer"))] = s;
              });
              for (const so of createStrs) {
                const key = stringKey(so.text || "", so.x, so.y, so.layer !== undefined ? so.layer : 3);
                if (!createdStrKeySet.has(key)) continue;
                const cur = strByKey[key];
                if (!cur) continue;
                if (so.fontSize !== undefined && !_numClose(readEdaState(cur, "getState_FontSize", "fontSize"), so.fontSize)) {
                  return { ok: false, reason: "提交后验证：新建标脚字符串字号与期望不符（\"" + (so.text || "") + "\"，期望 " + so.fontSize + "，实际 " + readEdaState(cur, "getState_FontSize", "fontSize") + "）。" };
                }
                if (so.lineWidth !== undefined && !_numClose(readEdaState(cur, "getState_LineWidth", "lineWidth"), so.lineWidth)) {
                  return { ok: false, reason: "提交后验证：新建标脚字符串线宽与期望不符（\"" + (so.text || "") + "\"）。" };
                }
                if (so.rotation !== undefined && !_numClose(readEdaState(cur, "getState_Rotation", "rotation"), so.rotation)) {
                  return { ok: false, reason: "提交后验证：新建标脚字符串朝向与期望不符（\"" + (so.text || "") + "\"）。" };
                }
              }
            }
            // R3-07: pour rebuild verification. A rebuild whose return
            // value looked fine but left a pour that used to have fills
            // with none (or changed the pour defs) is a partial rebuild
            // and must not report APPLIED_VERIFIED.
            if (rebuildPours && pourRebuildCheck && !pourRebuildCheck.ok) {
              return { ok: false, reason: "提交后验证：铺铜重建未完全完成。" + pourRebuildCheck.reason };
            }
            return { ok: true };
          } catch (err) {
            return { ok: false, reason: "提交后验证重读画布失败：" + msgOf(err) };
          }
        };

        let groupId = null;
        // R2-07/R2-08: rebuildAttempted is set BEFORE the rebuild call.
        // Once a rebuild was attempted, any later failure is STATE_UNKNOWN
        // — a rebuild's side effects cannot be disproven by rollback.
        let rebuildAttempted = false;
        const counts = {
          modified_attributes: 0,
          created_strings: 0,
          modified_lines: 0,
          created_lines: 0,
          rebuilt_pours: 0,
          fallback_matched: 0,
        };
        const createdStringKeys = [];
        const createdLineKeys = [];
        // LC-02: only targets this batch actually modified are rollback-
        // verified (see verifyRollback). Populated after each successful
        // modify; created keys above serve the same role for creations.
        const modifiedAttrs = [];
        const modifiedLines = [];
        try {
          const grpRes = await edaApi.pcb_Document.beginCommandGroup(groupName);
          groupId = grpRes && typeof grpRes === "object" ? grpRes.groupId : grpRes;
          if (!groupId) throw new Error("开启画布命令组失败，已中止修改。");
          // LC-07: the board may have switched between resolve and begin.
          const ctxAfterBegin = await directGetLiveContext(edaApi);
          if (canvasOps && canvasOps.pcb_uuid && ctxAfterBegin.pcbUuid && String(canvasOps.pcb_uuid) !== String(ctxAfterBegin.pcbUuid)) {
            throw new Error("应用开始后激活 PCB 已切换，已中止并回滚。");
          }
          for (const item of resolvedAttrs) {
            throwIfAborted();
            await recheckAttrBeforeModify(item);
            const ao = item.op;
            const prop = { x: Number(ao.x), y: Number(ao.y), rotation: Number(ao.rotation) };
            if (ao.fontSize !== undefined) prop.fontSize = Number(ao.fontSize);
            if (ao.lineWidth !== undefined) prop.lineWidth = Number(ao.lineWidth);
            if (ao.alignMode !== undefined) prop.alignMode = Number(ao.alignMode);
            if (ao.layer !== undefined) prop.layer = Number(ao.layer);
            if (ao.mirror !== undefined) prop.mirror = Boolean(ao.mirror);
            // R3-05: pass through every field the op carries. The prop
            // builder used to drop value/valueVisible/keyVisible/
            // primitiveLock, so an op asking for them was a silent no-op
            // while reporting success. R3-04: primitiveLock is passed
            // through (EDA stores it; enforcement is done by the
            // resolve/recheck/verify steps, not by trusting EDA).
            if (ao.value !== undefined) prop.value = String(ao.value);
            if (ao.valueVisible !== undefined) prop.valueVisible = Boolean(ao.valueVisible);
            if (ao.keyVisible !== undefined) prop.keyVisible = Boolean(ao.keyVisible);
            if (ao.primitiveLock !== undefined) prop.primitiveLock = Boolean(ao.primitiveLock);
            await edaApi.pcb_PrimitiveAttribute.modify(item.id, prop);
            modifiedAttrs.push(item);
            counts.modified_attributes += 1;
            if (item.matchedBy !== "id") counts.fallback_matched += 1;
          }
          // LC-08: skip strings that already exist on the canvas (the
          // in-memory batch registry covers exact retries; this scan
          // covers retries after a workbench reload). R2-06: a failed
          // scan is DEDUP_UNAVAILABLE, never a silent skip.
          let existingStringKeys = null;
          if (createStrs.length && edaApi.pcb_PrimitiveString && typeof edaApi.pcb_PrimitiveString.getAll === "function") {
            try {
              const allStrs = (await edaApi.pcb_PrimitiveString.getAll()) || [];
              existingStringKeys = new Set(allStrs.map((s) => stringKey(readEdaState(s, "getState_Text", "text"), readEdaState(s, "getState_X", "x"), readEdaState(s, "getState_Y", "y"), readEdaState(s, "getState_Layer", "layer"))));
            } catch (scanErr) {
              const dedupErr = new Error("创建去重扫描失败：无法读取已有标脚字符串（" + msgOf(scanErr) + "），为避免重复创建已中止并回滚。");
              dedupErr.code = "DEDUP_UNAVAILABLE";
              throw dedupErr;
            }
          }
          for (const so of createStrs) {
            throwIfAborted();
            const key = stringKey(so.text || "", so.x, so.y, so.layer !== undefined ? so.layer : 3);
            if (existingStringKeys && existingStringKeys.has(key)) {
              skippedOps.push("已跳过已存在的标脚字符串：" + (so.text || "") + "（" + so.x + ", " + so.y + "）");
              continue;
            }
            await edaApi.pcb_PrimitiveString.create(
              Number(so.layer !== undefined ? so.layer : 3),
              Number(so.x),
              Number(so.y),
              String(so.text || ""),
              String(so.fontFamily || "default"),
              Number(so.fontSize !== undefined ? so.fontSize : 35),
              Number(so.lineWidth !== undefined ? so.lineWidth : 6),
              Number(so.alignMode !== undefined ? so.alignMode : 3),
              Number(so.rotation !== undefined ? so.rotation : 0),
              Boolean(so.reverse),
              Number(so.expansion || 0),
              Boolean(so.mirror),
              Boolean(so.primitiveLock)
            );
            counts.created_strings += 1;
            createdStringKeys.push(key);
            if (existingStringKeys) existingStringKeys.add(key);
          }
          for (const lItem of resolvedLines) {
            throwIfAborted();
            await recheckLineBeforeModify(lItem);
            const lo = lItem.op;
            const lProp = lItem.reversed
              ? { startX: Number(lo.endX), startY: Number(lo.endY), endX: Number(lo.startX), endY: Number(lo.startY) }
              : { startX: Number(lo.startX), startY: Number(lo.startY), endX: Number(lo.endX), endY: Number(lo.endY) };
            if (lo.lineWidth !== undefined) lProp.lineWidth = Number(lo.lineWidth);
            // R3-05/R3-04: pass primitiveLock through instead of dropping
            // it (see the attribute prop builder above).
            if (lo.primitiveLock !== undefined) lProp.primitiveLock = Boolean(lo.primitiveLock);
            await edaApi.pcb_PrimitiveLine.modify(lItem.id, lProp);
            modifiedLines.push(lItem);
            counts.modified_lines += 1;
            if (lItem.matchedBy !== "id") counts.fallback_matched += 1;
          }
          let existingLineKeys = null;
          if (createLines.length) {
            try {
              const allLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
              existingLineKeys = new Set(allLines.map((l) => lineKey(readEdaState(l, "getState_Net", "net"), readEdaState(l, "getState_Layer", "layer"), readEdaState(l, "getState_StartX", "startX"), readEdaState(l, "getState_StartY", "startY"), readEdaState(l, "getState_EndX", "endX"), readEdaState(l, "getState_EndY", "endY"))));
            } catch (scanErr) {
              const dedupErr = new Error("创建去重扫描失败：无法读取已有走线（" + msgOf(scanErr) + "），为避免重复创建已中止并回滚。");
              dedupErr.code = "DEDUP_UNAVAILABLE";
              throw dedupErr;
            }
          }
          for (const co of createLines) {
            throwIfAborted();
            const key = lineKey(co.net || "", co.layer, co.startX, co.startY, co.endX, co.endY);
            if (existingLineKeys && existingLineKeys.has(key)) {
              skippedOps.push("已跳过已存在的走线：" + (co.net || "") + "（" + co.startX + ", " + co.startY + " → " + co.endX + ", " + co.endY + "）");
              continue;
            }
            await edaApi.pcb_PrimitiveLine.create(
              String(co.net || ""),
              Number(co.layer),
              Number(co.startX),
              Number(co.startY),
              Number(co.endX),
              Number(co.endY),
              co.lineWidth !== undefined ? Number(co.lineWidth) : undefined,
              Boolean(co.primitiveLock)
            );
            counts.created_lines += 1;
            createdLineKeys.push(key);
            if (existingLineKeys) existingLineKeys.add(key);
          }
          if (rebuildPours) {
            // LC-03: a requested rebuild that never ran must not be
            // reported as rebuilt. Refuse to commit instead.
            if (!edaApi.pcb_PrimitivePour || typeof edaApi.pcb_PrimitivePour.rebuildAllCopperRegions !== "function") {
              throw new Error("本次要求重建铺铜，但当前 EDA 未提供 rebuildAllCopperRegions，已拒绝提交。");
            }
            rebuildAttempted = true;
            const poured = await edaApi.pcb_PrimitivePour.rebuildAllCopperRegions();
            counts.rebuilt_pours = Array.isArray(poured) ? poured.length : 1;
            // R3-07: the rebuild return value is not the truth. Real
            // EDA returns one entry per pour that HAS fills and omits
            // no-fill pours (5 pours -> return length 5 while one pour
            // has no fills), and silently clamps a degenerate 0x0 pour
            // to 0.0394x0.0394. Compare the post-rebuild snapshot with
            // the pre-begin snapshot instead: a pour that had fills and
            // now has none is a partial rebuild; a pour whose defs
            // changed is unexpected. A pour with no fills before AND
            // after is expected, not a failure. When the pour read API
            // is unavailable the check stays unverified (never failed).
            const afterPours = await snapshotPours();
            if (pourSnapshot && afterPours) {
              counts.pours_with_fills = 0;
              counts.pours_without_fills = 0;
              counts.degenerate_pours = 0;
              for (const d of afterPours.defs) {
                if ((afterPours.fillsById[d.id] || 0) > 0) counts.pours_with_fills += 1;
                else counts.pours_without_fills += 1;
                if (d.degenerate) counts.degenerate_pours += 1;
              }
              if (afterPours.defs.length !== pourSnapshot.defs.length) {
                pourRebuildCheck = { ok: false, reason: "铺铜定义数量在重建前后变化（" + pourSnapshot.defs.length + " → " + afterPours.defs.length + "）。" };
              } else {
                pourRebuildCheck = { ok: true };
                for (const d of pourSnapshot.defs) {
                  const before = pourSnapshot.fillsById[d.id] || 0;
                  const now = afterPours.fillsById[d.id] || 0;
                  if (before > 0 && now === 0) {
                    pourRebuildCheck = { ok: false, reason: "铺铜 " + (d.id || d.net) + " 重建前有 " + before + " 处填充，重建后为 0（部分完成）。" };
                    break;
                  }
                }
              }
              if (pourRebuildCheck.ok) {
                const degenerate = afterPours.defs.filter((d) => d.degenerate);
                if (degenerate.length) {
                  pourRebuildCheck.degeneratePours = degenerate.map((d) => d.id || d.net);
                }
              }
            } else {
              pourRebuildCheck = { ok: true, unverified: true };
            }
          }
          throwIfAborted();
          await edaApi.pcb_Document.commitCommandGroup(groupId);
        } catch (err) {
          if (err && err.liveState === "CANCELLED" && !groupId) throw err;
          if (!groupId) {
            const wrap = new Error("画布应用失败（命令组未开启，无需回滚）：" + msgOf(err));
            if (err && err.code) wrap.code = err.code;
            throw wrap;
          }
          let rollbackError = null;
          try {
            await edaApi.pcb_Document.rollbackCommandGroup(groupId);
          } catch (rbErr) {
            rollbackError = rbErr;
          }
          if (rollbackError) {
            const unknown = new Error("画布应用失败，且回滚失败，画布状态未知（STATE_UNKNOWN）：请勿继续修改，先人工核对画布。原始错误：" + msgOf(err) + "；回滚错误：" + msgOf(rollbackError));
            unknown.liveState = "STATE_UNKNOWN";
            throw unknown;
          }
          const rb = await verifyRollback();
          if (!rb.ok) {
            const unknown = new Error("画布应用失败，回滚后验证未通过，画布状态未知（STATE_UNKNOWN）：请勿继续修改，先人工核对画布。" + rb.reason);
            unknown.liveState = "STATE_UNKNOWN";
            throw unknown;
          }
          if (rebuildAttempted) {
            // R3-07 (was R2-07/R2-08): a rebuild was attempted, so a
            // verified geometry rollback is not automatically a verified
            // full rollback — but it is no longer unverifiable either.
            // pcb_PrimitivePour / pcb_PrimitivePoured read APIs exist
            // (doc api 4.1.123, confirmed 2026-12-09), so the pour
            // state after rollback is compared against the pre-begin
            // snapshot: equal means the rebuild was inside the
            // transaction and rolled back; anything else (or an
            // unreadable snapshot) stays STATE_UNKNOWN.
            const pr = await verifyPourRollback();
            if (!pr.ok) {
              const unknown = new Error("画布应用失败，几何修改已回滚并验证恢复；但铺铜重建的回滚状态未通过验证（STATE_UNKNOWN）：请人工核对铺铜后再继续。" + pr.reason + "原始错误：" + msgOf(err));
              unknown.liveState = "STATE_UNKNOWN";
              throw unknown;
            }
          }
          if (err && err.liveState === "CANCELLED") throw err;
          // R2-19: a verified rollback is machine-readable now.
          const rolledBack = new Error("画布应用失败，修改已回滚并验证恢复（" + msgOf(err) + "）");
          rolledBack.liveState = "ROLLBACK_VERIFIED";
          if (err && err.code) rolledBack.code = err.code;
          throw rolledBack;
        }
        // LC-09: post-commit verification. Deliberately outside the try
        // above: a committed group must never be rolled back blindly.
        const verification = await verifyAppliedAfterCommit(createdStringKeys, createdLineKeys);
        if (!verification.ok) {
          const unknown = new Error("画布应用已提交，但提交后验证失败，画布状态未知（STATE_UNKNOWN）：请勿继续修改，先人工核对画布。" + verification.reason);
          unknown.liveState = "STATE_UNKNOWN";
          throw unknown;
        }
        // R2-09/R2-10: APPLIED_VERIFIED means the post-commit
        // verification passed. R3-07: pours are verified when the pour
        // read API was available and the rebuild check passed
        // (geometry+pour-fills); otherwise the scope stays
        // geometry-only and poursVerified stays false.
        const poursVerified = Boolean(rebuildPours && pourRebuildCheck && pourRebuildCheck.ok && !pourRebuildCheck.unverified);
        const result = { ok: true, state: "APPLIED_VERIFIED", verified: true, groupId, groupName, counts, poursRebuilt: counts.rebuilt_pours > 0, poursVerified: poursVerified, verificationScope: poursVerified ? "geometry+pour-fills" : "geometry-only", verification_scope: { label: "APPLIED_VERIFIED_LOCAL", levels: { local_finding: "verified", geometry: poursVerified ? "verified" : "partial", format: "not_verified", connectivity: "not_verified", drc: "not_verified", electrical_function: "not_verified" }, not_verified: ["format", "connectivity", "drc", "electrical_function"] }, not_verified: ["format", "connectivity", "drc", "electrical_function"], skipped: skippedOps, batchId, pcbUuid, payloadHash };
        if (batchIdDerived) result.batchIdDerived = true;
        if (pourRebuildCheck && pourRebuildCheck.degeneratePours && pourRebuildCheck.degeneratePours.length) {
          result.degeneratePours = pourRebuildCheck.degeneratePours;
        }
        // R3-02: report first, then store, so the registry copy also
        // carries the report outcome (serverReported / reportError).
        const reportOutcome = await reportLiveApplyResult(result);
        result.serverReported = reportOutcome.ok;
        if (!reportOutcome.ok) result.reportError = reportOutcome.error;
        storeLiveBatch(result);
        return result;
      }

      // LC-10: RPC fallback. A timeout / lost response is STATE_UNKNOWN,
      // never "already rolled back": the extension side may have committed.
      let rpc;
      try {
        rpc = await tryRpcCall(edaApi, RPC_LIVE_APPLY, { canvas_ops: canvasOps, rebuild_pours: rebuildPours }, 45000, signal);
      } catch (rpcErr) {
        if (rpcErr && rpcErr.liveState === "CANCELLED") throw rpcErr;
        // R3-03: RPC_UNAVAILABLE means the call never reached the
        // extension (wrong command space) — it is a definitive routing
        // failure, not an unknown commit. Re-throw it as-is instead of
        // misclassifying it as a lost response / STATE_UNKNOWN.
        if (rpcErr && rpcErr.code === "RPC_UNAVAILABLE") throw rpcErr;
        const unknown = new Error("画布应用请求已发送但未收到响应，提交结果未知（STATE_UNKNOWN）：无法确认是否已提交，禁止自动重试，请先重新抓取快照对账。原始错误：" + msgOf(rpcErr));
        unknown.liveState = "STATE_UNKNOWN";
        throw unknown;
      }
      // R2-14: the RPC path registers the batch exactly like the direct
      // path (deep copy) and reports it to Bridge before returning.
      if (rpc.used && rpc.result) {
        const rpcOut = _deepCopy(rpc.result);
        if (rpcOut && typeof rpcOut === "object") {
          if (rpcOut.batchId === undefined) rpcOut.batchId = batchId;
          if (rpcOut.pcbUuid === undefined) rpcOut.pcbUuid = pcbUuid;
          if (rpcOut.payloadHash === undefined) rpcOut.payloadHash = payloadHash;
          if (batchIdDerived) rpcOut.batchIdDerived = true;
          if (rebuildPours && rpcOut.poursVerified === undefined) {
            rpcOut.poursVerified = false;
            rpcOut.verificationScope = "geometry-only";
          }
          // R3-02: report first, then store, so the registry copy also
          // carries the report outcome (serverReported / reportError).
          const rpcReportOutcome = await reportLiveApplyResult(rpcOut);
          rpcOut.serverReported = rpcReportOutcome.ok;
          if (!rpcReportOutcome.ok) rpcOut.reportError = rpcReportOutcome.error;
          storeLiveBatch(rpcOut);
        }
        return rpcOut;
      }
      throw new Error("当前嘉立创 EDA 环境不支持 beginCommandGroup 或实时修改接口（需 V4.1.93+）");
      })();
      inFlightMap.set(batchId, execPromise);
      try {
        const res = await execPromise;
        return _deepCopy(res);
      } catch (err) {
        // R2-01: entering STATE_UNKNOWN freezes this board locally (and
        // best-effort reports it to Bridge) until it is reconciled.
        if (err && err.liveState === "STATE_UNKNOWN" && pcbUuid) {
          frozenSet.add(pcbUuid);
          try {
            let report = null;
            if (opts && opts.liveState && typeof opts.liveState.reportUnknown === "function") {
              report = opts.liveState.reportUnknown({ pcbUuid: pcbUuid, batchId: batchId, reason: err.message || String(err), projectId: "" });
            } else if (typeof apiRequest === "function") {
              report = apiRequest("/api/live/freeze", "POST", { pcb_uuid: pcbUuid, batch_id: batchId, reason: err.message || String(err) });
            }
            // R3-02: a failed freeze report is recorded, not swallowed:
            // otherwise the board is frozen locally while the server
            // never learns about it.
            if (report && typeof report.catch === "function") report.catch(function (freezeErr) {
              try {
                liveReportFailures.push({ batchId: batchId, pcbUuid: pcbUuid, state: "STATE_UNKNOWN", at: Date.now() / 1000, error: msgOf(freezeErr), kind: "freeze-report" });
                while (liveReportFailures.length > 20) liveReportFailures.shift();
              } catch (_) {}
            });
          } catch (_) {}
        }
        throw err;
      } finally {
        if (inFlightMap.get(batchId) === execPromise) inFlightMap.delete(batchId);
      }
    },

    // R2-16 / CONTRACT_R2 §7: read-only reconciliation. Never calls any
    // modify/create/commit API — it only re-reads the canvas and compares
    // each op's expected NEW value against its OLD value.
    // All new -> APPLIED_VERIFIED; all old (creations absent) ->
    // ROLLBACK_VERIFIED; anything else (or a re-read failure) ->
    // STATE_UNKNOWN.
    async reconcileLiveBatch(canvasOps, opts) {
      const edaApi = getEda();
      const msgOf = (e) => (e && e.message ? e.message : String(e));
      if (!edaApi) {
        return { state: "STATE_UNKNOWN", reason: "当前不在嘉立创 EDA 扩展环境中，无法读取画布。" };
      }
      const stringKey = (text, x, y, layer) => [String(text), Number(x).toFixed(4), Number(y).toFixed(4), Number(layer)].join("|");
      const lineKey = (net, layer, sx, sy, ex, ey) => {
        const a = [Number(sx).toFixed(4), Number(sy).toFixed(4)].join(",");
        const b = [Number(ex).toFixed(4), Number(ey).toFixed(4)].join(",");
        const ends = a <= b ? a + "->" + b : b + "->" + a;
        return [String(net || ""), Number(layer), ends].join("|");
      };
      try {
        if (edaApi.pcb_Document && typeof edaApi.pcb_Document.beginCommandGroup === "function") {
          const ctx = await directGetLiveContext(edaApi);
          if (!ctx.isPcbActive) {
            return { state: "STATE_UNKNOWN", reason: "当前激活标签页不是 PCB 画布，无法对账。" };
          }
          if (canvasOps && canvasOps.pcb_uuid && ctx.pcbUuid && String(canvasOps.pcb_uuid) !== String(ctx.pcbUuid)) {
            return { state: "STATE_UNKNOWN", reason: "当前激活 PCB 与快照生成的 PCB 不一致，无法对账。" };
          }
        }
        const modAttrs = Array.isArray(canvasOps && canvasOps.modify_attributes) ? canvasOps.modify_attributes : [];
        const createStrs = Array.isArray(canvasOps && canvasOps.create_strings) ? canvasOps.create_strings : [];
        const modLines = Array.isArray(canvasOps && canvasOps.modify_lines) ? canvasOps.modify_lines : [];
        const createLines = Array.isArray(canvasOps && canvasOps.create_lines) ? canvasOps.create_lines : [];
        const createVias = Array.isArray(canvasOps && canvasOps.create_vias) ? canvasOps.create_vias : [];
        if (createVias.length) {
          return { state: "STATE_UNKNOWN", reason: "本次包含无法验证的过孔创建（create_vias），无法对账。" };
        }
        const verdicts = [];
        if (modAttrs.length) {
          if (!edaApi.pcb_PrimitiveAttribute || typeof edaApi.pcb_PrimitiveAttribute.getAll !== "function") {
            return { state: "STATE_UNKNOWN", reason: "对账重读失败：pcb_PrimitiveAttribute.getAll 不可用。" };
          }
          const allAttrs = (await edaApi.pcb_PrimitiveAttribute.getAll()) || [];
          for (const aOp of modAttrs) {
            let cur = null;
            if (aOp.primitiveId) {
              cur = allAttrs.find((a) => String(readEdaState(a, "getState_PrimitiveId", "primitiveId") || "") === String(aOp.primitiveId));
            }
            if (!cur && aOp.designator) {
              const cands = allAttrs.filter((a) => {
                const k = String(readEdaState(a, "getState_Key", "key") || "");
                const v = String(readEdaState(a, "getState_Value", "value") || "");
                if (k !== "Designator" || v !== String(aOp.designator)) return false;
                if (aOp.layer !== undefined && Number(readEdaState(a, "getState_Layer", "layer")) !== Number(aOp.layer)) return false;
                return true;
              });
              if (cands.length === 1) cur = cands[0];
              else if (cands.length > 1) {
                return { state: "STATE_UNKNOWN", reason: "对账失败：位号 " + aOp.designator + " 存在多个候选，无法唯一确定。" };
              }
            }
            if (!cur) {
              return { state: "STATE_UNKNOWN", reason: "对账失败：丝印 " + (aOp.designator || aOp.primitiveId) + " 在画布上找不到了。" };
            }
            const cx = Number(readEdaState(cur, "getState_X", "x"));
            const cy = Number(readEdaState(cur, "getState_Y", "y"));
            const rot = Number(readEdaState(cur, "getState_Rotation", "rotation"));
            // R3-08: reconcile compares the same full fields as the
            // post-commit verification. Unreadable fields are skipped;
            // a readable field that matches neither new nor old makes
            // the whole batch STATE_UNKNOWN (it is neither applied nor
            // rolled back).
            const _closeOrUnreadable = (getter, prop, expected) => {
              const v = readEdaState(cur, getter, prop);
              if (v === undefined || v === null || !Number.isFinite(Number(v))) return true;
              return Math.abs(Number(v) - Number(expected)) <= 0.01;
            };
            const _sameOrUnreadable = (getter, prop, expected) => {
              const v = readEdaState(cur, getter, prop);
              if (v === undefined || v === null) return true;
              return String(v) === String(expected);
            };
            const isNew = Math.abs(cx - Number(aOp.x)) <= 0.01 && Math.abs(cy - Number(aOp.y)) <= 0.01
              && (aOp.rotation === undefined || Math.abs(rot - Number(aOp.rotation)) <= 0.01)
              && (aOp.fontSize === undefined || _closeOrUnreadable("getState_FontSize", "fontSize", aOp.fontSize))
              && (aOp.lineWidth === undefined || _closeOrUnreadable("getState_LineWidth", "lineWidth", aOp.lineWidth))
              && (aOp.layer === undefined || _closeOrUnreadable("getState_Layer", "layer", aOp.layer))
              && (aOp.mirror === undefined || _sameOrUnreadable("getState_Mirror", "mirror", Boolean(aOp.mirror)))
              && (aOp.value === undefined || _sameOrUnreadable("getState_Value", "value", aOp.value));
            // R4-01: isOld must compare ALL fields the op sets, symmetric
            // with isNew. A set field proves "old" only when its current
            // value matches the recorded old value. When the op carries no
            // old value for a field it sets, that field's rollback is
            // unprovable: a readable current value is neither new nor
            // provably old, so the op is not old. (A rollback claim needs
            // evidence, not the absence of a contradiction — the old code
            // judged by coordinates alone, so a field-only op whose value
            // drifted externally was misjudged as ROLLBACK_VERIFIED.)
            const _oldClose = (getter, prop, oldExpected, newExpected) => {
              const v = readEdaState(cur, getter, prop);
              if (v === undefined || v === null || !Number.isFinite(Number(v))) return true;
              if (oldExpected !== undefined) return Math.abs(Number(v) - Number(oldExpected)) <= 0.01;
              if (newExpected === undefined) return true;
              return false;
            };
            const _oldSame = (getter, prop, oldExpected, newExpected) => {
              const v = readEdaState(cur, getter, prop);
              if (v === undefined || v === null) return true;
              if (oldExpected !== undefined) return String(v) === String(oldExpected);
              if (newExpected === undefined) return true;
              return false;
            };
            const isOld = aOp.oldX !== undefined && aOp.oldY !== undefined && ptDist2d(cx, cy, aOp.oldX, aOp.oldY) <= 0.01
              && _oldClose("getState_Rotation", "rotation", aOp.oldRotation, aOp.rotation)
              && _oldClose("getState_FontSize", "fontSize", aOp.oldFontSize, aOp.fontSize)
              && _oldClose("getState_LineWidth", "lineWidth", aOp.oldLineWidth, aOp.lineWidth)
              && _oldClose("getState_Layer", "layer", aOp.oldLayer, aOp.layer)
              && _oldSame("getState_Mirror", "mirror", aOp.oldMirror === undefined ? undefined : Boolean(aOp.oldMirror), aOp.mirror === undefined ? undefined : Boolean(aOp.mirror))
              && _oldSame("getState_Value", "value", aOp.oldValue, aOp.value);
            if (isNew) verdicts.push("new");
            else if (isOld) verdicts.push("old");
            else {
              // R4-01: name the fields that actually drifted instead of
              // blaming the coordinates (the old text said "坐标既非期望
              // 新值也非旧值" even when the coordinates were exactly the
              // new values and only e.g. the fontSize had drifted).
              const _fmtOld = (v) => (v === undefined ? "未记录" : String(v));
              const _mismatchNum = (label, getter, prop, newExpected, oldExpected) => {
                if (newExpected === undefined) return null;
                const v = readEdaState(cur, getter, prop);
                if (v === undefined || v === null || !Number.isFinite(Number(v))) return null;
                if (Math.abs(Number(v) - Number(newExpected)) <= 0.01) return null;
                if (oldExpected !== undefined && Math.abs(Number(v) - Number(oldExpected)) <= 0.01) return null;
                return label + "：期望新值 " + newExpected + " / 旧值 " + _fmtOld(oldExpected) + "，实际 " + v;
              };
              const _mismatchStr = (label, getter, prop, newExpected, oldExpected) => {
                if (newExpected === undefined) return null;
                const v = readEdaState(cur, getter, prop);
                if (v === undefined || v === null) return null;
                if (String(v) === String(newExpected)) return null;
                if (oldExpected !== undefined && String(v) === String(oldExpected)) return null;
                return label + "：期望新值 " + newExpected + " / 旧值 " + _fmtOld(oldExpected) + "，实际 " + v;
              };
              const _mismatched = [];
              const _coordNew = Math.abs(cx - Number(aOp.x)) <= 0.01 && Math.abs(cy - Number(aOp.y)) <= 0.01;
              const _coordOld = aOp.oldX !== undefined && aOp.oldY !== undefined && ptDist2d(cx, cy, aOp.oldX, aOp.oldY) <= 0.01;
              if (!_coordNew && !_coordOld) _mismatched.push("坐标：期望新值 (" + aOp.x + "," + aOp.y + ") / 旧值 (" + _fmtOld(aOp.oldX) + "," + _fmtOld(aOp.oldY) + ")，实际 (" + cx + "," + cy + ")");
              const _fieldMismatches = [
                _mismatchNum("角度", "getState_Rotation", "rotation", aOp.rotation, aOp.oldRotation),
                _mismatchNum("字号", "getState_FontSize", "fontSize", aOp.fontSize, aOp.oldFontSize),
                _mismatchNum("线宽", "getState_LineWidth", "lineWidth", aOp.lineWidth, aOp.oldLineWidth),
                _mismatchNum("层", "getState_Layer", "layer", aOp.layer, aOp.oldLayer),
                _mismatchStr("镜像", "getState_Mirror", "mirror", aOp.mirror === undefined ? undefined : Boolean(aOp.mirror), aOp.oldMirror === undefined ? undefined : Boolean(aOp.oldMirror)),
                _mismatchStr("值", "getState_Value", "value", aOp.value, aOp.oldValue),
              ];
              for (const _m of _fieldMismatches) if (_m) _mismatched.push(_m);
              return { state: "STATE_UNKNOWN", reason: "对账失败：丝印 " + (aOp.designator || aOp.primitiveId) + " 字段与期望不符（" + (_mismatched.length ? _mismatched.join("；") : "无法确定各字段与期望值的关系") + "）。" };
            }
          }
        }
        if (modLines.length || createLines.length) {
          if (!edaApi.pcb_PrimitiveLine || typeof edaApi.pcb_PrimitiveLine.getAll !== "function") {
            return { state: "STATE_UNKNOWN", reason: "对账重读失败：pcb_PrimitiveLine.getAll 不可用。" };
          }
          const allLines = (await edaApi.pcb_PrimitiveLine.getAll()) || [];
          const byId = {};
          allLines.forEach((l) => {
            const id = String(readEdaState(l, "getState_PrimitiveId", "primitiveId") || "");
            if (id) byId[id] = l;
          });
          const lineEnds = (l) => ({
            sx: Number(readEdaState(l, "getState_StartX", "startX")),
            sy: Number(readEdaState(l, "getState_StartY", "startY")),
            ex: Number(readEdaState(l, "getState_EndX", "endX")),
            ey: Number(readEdaState(l, "getState_EndY", "endY")),
          });
          for (const lOp of modLines) {
            let cur = lOp.primitiveId ? byId[String(lOp.primitiveId)] : null;
            let ends = cur ? lineEnds(cur) : null;
            // R3-08: matchNew also requires the line width to match
            // (when the op sets one); a readable width that drifted is
            // neither new nor old.
            const widthMatchesNew = (l) => {
              if (lOp.lineWidth === undefined) return true;
              const w = readEdaState(l, "getState_LineWidth", "lineWidth");
              if (w === undefined || w === null || !Number.isFinite(Number(w))) return true;
              return Math.abs(Number(w) - Number(lOp.lineWidth)) <= 0.01;
            };
            // R4-01: matchOld must compare the width too, symmetric with
            // matchNew + widthMatchesNew. A width-only op whose width
            // drifted was judged "old" by endpoints alone. When no old
            // width was recorded, a readable width is unprovable as
            // rolled back (same rule as the attribute side).
            const widthMatchesOld = (l) => {
              if (lOp.lineWidth === undefined) return true;
              const w = readEdaState(l, "getState_LineWidth", "lineWidth");
              if (w === undefined || w === null || !Number.isFinite(Number(w))) return true;
              if (lOp.oldLineWidth !== undefined) return Math.abs(Number(w) - Number(lOp.oldLineWidth)) <= 0.01;
              return false;
            };
            const matchNew = (e) => ((ptDist2d(e.sx, e.sy, lOp.startX, lOp.startY) <= 0.01 && ptDist2d(e.ex, e.ey, lOp.endX, lOp.endY) <= 0.01)
              || (ptDist2d(e.sx, e.sy, lOp.endX, lOp.endY) <= 0.01 && ptDist2d(e.ex, e.ey, lOp.startX, lOp.startY) <= 0.01));
            const matchOld = (e) => lOp.oldStartX !== undefined && lOp.oldEndX !== undefined
              && ((ptDist2d(e.sx, e.sy, lOp.oldStartX, lOp.oldStartY) <= 0.01 && ptDist2d(e.ex, e.ey, lOp.oldEndX, lOp.oldEndY) <= 0.01)
              || (ptDist2d(e.sx, e.sy, lOp.oldEndX, lOp.oldEndY) <= 0.01 && ptDist2d(e.ex, e.ey, lOp.oldStartX, lOp.oldStartY) <= 0.01));
            if (!cur) {
              const found = allLines.find((l) => matchNew(lineEnds(l)) || matchOld(lineEnds(l)));
              if (found) { cur = found; ends = lineEnds(found); }
            }
            if (!cur) {
              return { state: "STATE_UNKNOWN", reason: "对账失败：走线 " + (lOp.primitiveId || lOp.net) + " 在画布上找不到了。" };
            }
            if (matchNew(ends) && widthMatchesNew(cur)) verdicts.push("new");
            else if (matchOld(ends) && widthMatchesOld(cur)) verdicts.push("old");
            else {
              // R4-01: name the part that actually drifted (endpoints
              // and/or width) instead of the generic "端点/线宽既非期望
              // 新值也非旧值".
              const _lineParts = [];
              if (!matchNew(ends) && !matchOld(ends)) _lineParts.push("端点：期望新值 (" + lOp.startX + "," + lOp.startY + ")->(" + lOp.endX + "," + lOp.endY + ") / 旧值 (" + (lOp.oldStartX === undefined ? "未记录" : lOp.oldStartX) + "," + (lOp.oldStartY === undefined ? "未记录" : lOp.oldStartY) + ")->(" + (lOp.oldEndX === undefined ? "未记录" : lOp.oldEndX) + "," + (lOp.oldEndY === undefined ? "未记录" : lOp.oldEndY) + ")，实际 (" + ends.sx + "," + ends.sy + ")->(" + ends.ex + "," + ends.ey + ")");
              if (lOp.lineWidth !== undefined) {
                const _w = readEdaState(cur, "getState_LineWidth", "lineWidth");
                if (_w !== undefined && _w !== null && Number.isFinite(Number(_w)) && Math.abs(Number(_w) - Number(lOp.lineWidth)) > 0.01 && (lOp.oldLineWidth === undefined || Math.abs(Number(_w) - Number(lOp.oldLineWidth)) > 0.01)) {
                  _lineParts.push("线宽：期望新值 " + lOp.lineWidth + " / 旧值 " + (lOp.oldLineWidth === undefined ? "未记录" : lOp.oldLineWidth) + "，实际 " + _w);
                }
              }
              return { state: "STATE_UNKNOWN", reason: "对账失败：走线 " + (lOp.primitiveId || lOp.net) + " 字段与期望不符（" + (_lineParts.length ? _lineParts.join("；") : "无法确定各字段与期望值的关系") + "）。" };
            }
          }
          if (createLines.length) {
            const lineByKey = {};
            allLines.forEach((l) => {
              lineByKey[lineKey(readEdaState(l, "getState_Net", "net"), readEdaState(l, "getState_Layer", "layer"), readEdaState(l, "getState_StartX", "startX"), readEdaState(l, "getState_StartY", "startY"), readEdaState(l, "getState_EndX", "endX"), readEdaState(l, "getState_EndY", "endY"))] = l;
            });
            const keySet = new Set(Object.keys(lineByKey));
            for (const co of createLines) {
              const key = lineKey(co.net || "", co.layer, co.startX, co.startY, co.endX, co.endY);
              if (!keySet.has(key)) { verdicts.push("old"); continue; }
              // R3-08: present by geometry but with a drifted width is
              // neither applied nor rolled back.
              if (co.lineWidth !== undefined) {
                const w = readEdaState(lineByKey[key], "getState_LineWidth", "lineWidth");
                if (w !== undefined && w !== null && Number.isFinite(Number(w)) && Math.abs(Number(w) - Number(co.lineWidth)) > 0.01) {
                  return { state: "STATE_UNKNOWN", reason: "对账失败：新建走线线宽与期望不符（网络 " + (co.net || "") + "）。" };
                }
              }
              verdicts.push("new");
            }
          }
        }
        if (createStrs.length) {
          if (!edaApi.pcb_PrimitiveString || typeof edaApi.pcb_PrimitiveString.getAll !== "function") {
            return { state: "STATE_UNKNOWN", reason: "对账重读失败：pcb_PrimitiveString.getAll 不可用。" };
          }
          const allStrs = (await edaApi.pcb_PrimitiveString.getAll()) || [];
          const strByKey = {};
          allStrs.forEach((s) => {
            strByKey[stringKey(readEdaState(s, "getState_Text", "text"), readEdaState(s, "getState_X", "x"), readEdaState(s, "getState_Y", "y"), readEdaState(s, "getState_Layer", "layer"))] = s;
          });
          const keySet = new Set(Object.keys(strByKey));
          for (const so of createStrs) {
            const key = stringKey(so.text || "", so.x, so.y, so.layer !== undefined ? so.layer : 3);
            if (!keySet.has(key)) { verdicts.push("old"); continue; }
            // R3-08: present by key but with drifted fields is neither
            // applied nor rolled back.
            const cur = strByKey[key];
            const drifted = (getter, prop, expected) => {
              if (expected === undefined) return false;
              const v = readEdaState(cur, getter, prop);
              if (v === undefined || v === null || !Number.isFinite(Number(v))) return false;
              return Math.abs(Number(v) - Number(expected)) > 0.01;
            };
            if (drifted("getState_FontSize", "fontSize", so.fontSize) || drifted("getState_LineWidth", "lineWidth", so.lineWidth) || drifted("getState_Rotation", "rotation", so.rotation)) {
              return { state: "STATE_UNKNOWN", reason: "对账失败：新建标脚字符串字段与期望不符（\"" + (so.text || "") + "\"）。" };
            }
            verdicts.push("new");
          }
        }
        if (!verdicts.length) return { state: "APPLIED_VERIFIED", reason: "无可比对的修改项" };
        if (verdicts.every((v) => v === "new")) return { state: "APPLIED_VERIFIED" };
        if (verdicts.every((v) => v === "old")) return { state: "ROLLBACK_VERIFIED" };
        return { state: "STATE_UNKNOWN", reason: "对账失败：部分目标符合新值、部分符合旧值，画布处于混合状态。" };
      } catch (err) {
        return { state: "STATE_UNKNOWN", reason: "对账重读画布失败：" + msgOf(err) };
      }
    },

    async navigate(x, y) {
      const edaApi = getEda();
      if (!edaApi) return { ok: false, inEda: false };
      if (edaApi.pcb_Document && typeof edaApi.pcb_Document.navigateToCoordinates === "function") {
        const ok = await edaApi.pcb_Document.navigateToCoordinates(Number(x), Number(y));
        let canvasPt = { x: Number(x), y: Number(y) };
        try {
          if (typeof edaApi.pcb_Document.convertDataOriginToCanvasOrigin === "function") {
            const c = await edaApi.pcb_Document.convertDataOriginToCanvasOrigin(Number(x), Number(y));
            if (c && Number.isFinite(c.x) && Number.isFinite(c.y)) canvasPt = { x: c.x, y: c.y };
          }
        } catch (_) {}
        return { ok: Boolean(ok), inEda: true, dataX: Number(x), dataY: Number(y), canvasX: canvasPt.x, canvasY: canvasPt.y };
      }
      const rpc = await tryRpcCall(edaApi, RPC_LIVE_NAVIGATE, { x: Number(x), y: Number(y) }, 10000);
      if (rpc.used && rpc.result) return Object.assign({ inEda: true }, rpc.result);
      return { ok: false, inEda: true };
    },
  };

  async function captureAndUploadLiveSnapshot() {
    if (connected && !bridgeLiveSupported) {
      throw new Error(
        "当前本地桥接仍为旧版本 (v" + (bridgeVersion || "0.8.0") + ")，暂不支持画布直连。\n" +
        "请点击顶部「重启升级至 v0.9」，或在终端运行：python -m layout_polish.cli bridge start（会自动替换旧桥接）。"
      );
    }
    const rawPayload = await LiveCanvasBridge.captureSnapshotPayload();
    const res = await apiRequest("/api/live/snapshot", "POST", rawPayload);
    if (isLiveProject(state.project)) {
      state.project.activeProjectName = res.project_name || state.project.activeProjectName || "";
      state.project.activePcbName = res.active_pcb_title || state.project.activePcbName || "";
    }
    return res;
  }

  // ---- Studio Phase 2: push canvas to Studio + bridge mailbox link ----
  // The Studio server owns POST /api/live/link/push,
  // GET /api/live/link/requests and POST /api/live/link/result. This
  // workbench only pushes its current canvas and executes link requests
  // against the live canvas; it never reimplements apply — locate goes
  // through LiveCanvasBridge.navigate and apply through
  // LiveCanvasBridge.applyCanvasOps, with their outcome reported
  // honestly (never upgraded to VERIFIED).
  const LIVE_LINK_POLL_MS = 2000;
  const LIVE_LINK_BACKOFF_MS = 10000;
  const LIVE_LINK_MAX_RESULT_ATTEMPTS = 3;
  let liveLinkPollerTimer = null;
  let liveLinkPollerBusy = false;
  let liveLinkPollerBackoffUntil = 0;
  const liveLinkPendingResults = [];

  // "推送到 Studio" re-entrancy guard + button busy state: without it
  // a slow push (snapshot capture + upload takes seconds) invites
  // repeated clicks, and every click used to upload a fresh snapshot
  // -- the 6-duplicate incident (2026-12-10). The server now dedupes
  // identical pushes as well; this is the UX half of the fix.
  let pushToStudioBusy = false;

  async function pushCurrentCanvasToStudio() {
    if (pushToStudioBusy) {
      return { ok: false, error: "推送进行中，请稍候" };
    }
    pushToStudioBusy = true;
    const btn = dom.btnPushStudio;
    const prevLabel = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "推送中…";
    }
    try {
      if (!LiveCanvasBridge.isAvailable()) {
        throw new Error("当前不在嘉立创 EDA 扩展环境中，无法推送当前画布。");
      }
      // Reuse the exact snapshot capture+upload path the workbench
      // already uses for "当前画布（实时直连）".
      const snap = await captureAndUploadLiveSnapshot();
      const snapshotId = snap && snap.snapshot_id ? String(snap.snapshot_id) : "";
      if (!snapshotId) {
        throw new Error("快照上传未返回 snapshot_id，推送失败。");
      }
      const ctx = await LiveCanvasBridge.getContext();
      const pcbUuid = (ctx && ctx.pcbUuid) || "";
      if (!pcbUuid) {
        throw new Error("未读取到当前画布 pcb_uuid，推送失败。");
      }
      await apiRequest("/api/live/link/push", "POST", {
        snapshot_id: snapshotId,
        pcb_uuid: pcbUuid,
        project_name: (ctx && ctx.projectName) || (state.project && state.project.activeProjectName) || "",
        pcb_title: (ctx && ctx.pcbName) || (state.project && state.project.activePcbName) || "",
      });
      try {
        await apiRequest("/api/live/sync/register", "POST", {
          session_id: pcbUuid,
          document_uuid: pcbUuid,
          title: (ctx && (ctx.pcbName || ctx.projectName)) || "",
          pcb_title: (ctx && ctx.pcbName) || "",
          client_version: "0.9.0",
          capabilities: probeLiveCapabilities(),
        });
      } catch (_) {}
      startLiveSyncPoller();
      if (snap && snap.already_exists) {
        toast("该画布已在 Studio 中，无需重复推送（live:" + snapshotId + "）", "ok");
      } else {
        toast("已推送到 Studio，可在 Studio 中打开 live:" + snapshotId, "ok");
      }
      return { ok: true, snapshot_id: snapshotId, pcb_uuid: pcbUuid, already_exists: Boolean(snap && snap.already_exists) };
    } catch (err) {
      toast("推送到 Studio 失败：" + (err && err.message ? err.message : String(err)), "err");
      return { ok: false, error: err && err.message ? err.message : String(err) };
    } finally {
      pushToStudioBusy = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = prevLabel || "推送到 Studio";
      }
    }
  }

  async function flushLiveLinkPendingResults() {
    while (liveLinkPendingResults.length) {
      const entry = liveLinkPendingResults[0];
      entry.attempts += 1;
      try {
        await apiRequest("/api/live/link/result", "POST", entry.payload);
        liveLinkPendingResults.shift();
      } catch (_) {
        if (entry.attempts >= LIVE_LINK_MAX_RESULT_ATTEMPTS) {
          console.warn(
            "[LayoutPolish] Studio link result 上报失败已达 " + LIVE_LINK_MAX_RESULT_ATTEMPTS +
            " 次，丢弃（服务端 120s 后会重派，应用本身按 batch_id 幂等）：" + entry.payload.request_id
          );
          liveLinkPendingResults.shift();
        }
        return; // keep the rest queued; retry on the next poll tick.
      }
    }
  }

  async function liveLinkInventoryHash(obj) {
    const text = typeof canonicalJson === "function" ? canonicalJson(obj) : JSON.stringify(obj);
    try {
      if (typeof crypto !== "undefined" && crypto.subtle && typeof TextEncoder !== "undefined") {
        const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
        return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
      }
    } catch (_) {}
    let h1 = 0x811c9dc5;
    let h2 = 0x9e3779b9;
    for (let i = 0; i < text.length; i++) {
      const ch = text.charCodeAt(i);
      h1 ^= ch; h1 = Math.imul(h1, 0x01000193) >>> 0;
      h2 ^= (ch + i) & 0xffff; h2 = Math.imul(h2, 0x85ebca6b) >>> 0;
    }
    const p1 = ("00000000" + h1.toString(16)).slice(-8);
    const p2 = ("00000000" + h2.toString(16)).slice(-8);
    return (p1 + p2 + p1 + p2);
  }

  async function postLiveLinkResult(payload) {
    liveLinkPendingResults.push({ payload, attempts: 0 });
    await flushLiveLinkPendingResults();
  }

  async function executeLiveLinkBatches(req) {
    const batches = req.canvas_ops_batches;
    const totalOpsSum = batches.reduce((acc, item) => {
      const ops = item && item.canvas_ops ? item.canvas_ops : item;
      return acc + Number((ops && ops.total_ops) || 0);
    }, 0);
    if (!state.yolo && typeof window.confirm === "function") {
      const summary = "Studio 请求按序分批应用到当前画布：" + (req.command || "selective-fix") +
        "，共 " + batches.length + " 批 / " + totalOpsSum + " 项操作，遇错即止。确认执行？";
      if (!window.confirm(summary)) {
        return {
          request_id: req.request_id,
          ok: false,
          state: "FAILED",
          verified: false,
          error: "用户在插件端拒绝确认，画布未修改",
          batch_id: (req.canvas_ops && req.canvas_ops.batch_id) || undefined,
        };
      }
    }
    const batchResults = [];
    const mergedCounts = { modified: 0, created: 0 };
    let finalState = "APPLIED_VERIFIED";
    let firstError = "";
    let lastBatchId = (req.canvas_ops && req.canvas_ops.batch_id) || "";
    for (let i = 0; i < batches.length; i++) {
      const entry = batches[i];
      const itemOps = entry && entry.canvas_ops ? entry.canvas_ops : entry;
      const bid = (itemOps && itemOps.batch_id) || (entry && entry.batch_id) || "";
      const fid = (entry && entry.finding_id) || null;
      if (bid) lastBatchId = bid;
      let res = null;
      let errObj = null;
      try {
        res = await LiveCanvasBridge.applyCanvasOps(itemOps, {});
      } catch (err) {
        errObj = err;
      }
      const bState = errObj
        ? ((errObj && errObj.liveState) || "FAILED")
        : ((res && res.state) || "APPLIED_UNVERIFIED");
      const bOk = !errObj && Boolean(res && res.state === "APPLIED_VERIFIED");
      const bErr = errObj ? (errObj && errObj.message ? errObj.message : String(errObj)) : (res && res.error ? String(res.error) : "");
      if (res && res.counts) {
        mergedCounts.modified += Number(res.counts.modified || 0);
        mergedCounts.created += Number(res.counts.created || 0);
      }
      batchResults.push({
        index: i,
        batch_id: bid,
        finding_id: fid,
        ok: bOk,
        state: bState,
        verified: bOk,
        ...(bErr ? { error: bErr } : {}),
        ...(res && res.counts ? { counts: res.counts } : {}),
      });
      if (!bOk) {
        finalState = bState;
        firstError = bErr || ("第 " + (i + 1) + " 批未通过校验（" + bState + "），已停止后续批次");
        for (let j = i + 1; j < batches.length; j++) {
          const restEntry = batches[j];
          const restOps = restEntry && restEntry.canvas_ops ? restEntry.canvas_ops : restEntry;
          batchResults.push({
            index: j,
            batch_id: (restOps && restOps.batch_id) || (restEntry && restEntry.batch_id) || "",
            finding_id: (restEntry && restEntry.finding_id) || null,
            ok: false,
            state: "SKIPPED",
            verified: false,
            error: "前序批次失败或状态未知，已停止执行",
          });
        }
        break;
      }
    }
    return {
      request_id: req.request_id,
      ok: finalState === "APPLIED_VERIFIED",
      state: finalState,
      verified: finalState === "APPLIED_VERIFIED",
      counts: mergedCounts,
      batch_results: batchResults,
      batch_id: lastBatchId,
      ...(firstError ? { error: firstError } : {}),
      ...(req.snapshot_id ? { snapshot_id: req.snapshot_id } : {}),
    };
  }

  async function executeLiveLinkReconcile(req, pcbUuid) {
    let snap = null;
    try {
      snap = await captureAndUploadLiveSnapshot();
    } catch (err) {
      return {
        request_id: req.request_id,
        ok: false,
        state: "STATE_UNKNOWN",
        verified: false,
        error: "对账失败：无法抓取最新画布快照（" + (err && err.message ? err.message : String(err)) + "）",
      };
    }
    const rawList = Array.isArray(req.canvas_ops_batches) && req.canvas_ops_batches.length
      ? req.canvas_ops_batches
      : (req.canvas_ops ? [req.canvas_ops] : []);
    if (!rawList.length) {
      const invHash = await liveLinkInventoryHash({
        pcb_uuid: pcbUuid,
        snapshot_id: (snap && snap.snapshot_id) || "",
        state: "STATE_UNKNOWN",
      });
      return {
        request_id: req.request_id,
        ok: false,
        state: "STATE_UNKNOWN",
        verified: false,
        after_snapshot_id: (snap && snap.snapshot_id) || "",
        after_fingerprint: (snap && snap.content_hash) || "",
        canvas_inventory_hash: invHash,
        confirmed_by: req.confirmed_by || "user",
        error: "reconcile 请求缺少 canvas_ops，已抓取最新快照，请在工作台人工核对",
      };
    }
    const verdicts = [];
    for (const item of rawList) {
      const ops = item && item.canvas_ops ? item.canvas_ops : item;
      const rec = await LiveCanvasBridge.reconcileLiveBatch(ops, {});
      verdicts.push({
        batch_id: (ops && ops.batch_id) || "",
        state: (rec && rec.state) || "STATE_UNKNOWN",
        reason: (rec && rec.reason) || "",
      });
    }
    let aggState = "STATE_UNKNOWN";
    if (verdicts.every((v) => v.state === "APPLIED_VERIFIED")) aggState = "APPLIED_VERIFIED";
    else if (verdicts.every((v) => v.state === "ROLLBACK_VERIFIED")) aggState = "ROLLBACK_VERIFIED";
    const reasonText = verdicts.map((v) => v.reason).filter(Boolean).join("；");
    const invHash = await liveLinkInventoryHash({
      pcb_uuid: pcbUuid,
      snapshot_id: (snap && snap.snapshot_id) || "",
      state: aggState,
      verdicts,
    });
    const verified = aggState === "APPLIED_VERIFIED" || aggState === "ROLLBACK_VERIFIED";
    return {
      request_id: req.request_id,
      ok: verified,
      state: aggState,
      verified,
      after_snapshot_id: (snap && snap.snapshot_id) || "",
      after_fingerprint: (snap && snap.content_hash) || "",
      canvas_inventory_hash: invHash,
      confirmed_by: req.confirmed_by || "user",
      batch_results: verdicts,
      ...(reasonText ? { reason: reasonText, error: verified ? undefined : reasonText } : {}),
      ...(req.canvas_ops && req.canvas_ops.batch_id ? { batch_id: req.canvas_ops.batch_id } : {}),
    };
  }

  async function liveLinkPollOnce() {
    if (liveLinkPollerBusy) return;
    if (Date.now() < liveLinkPollerBackoffUntil) return;
    if (!LiveCanvasBridge.isAvailable() || !isLiveProject(state.project)) return;
    liveLinkPollerBusy = true;
    try {
      const ctx = await LiveCanvasBridge.getContext();
      const pcbUuid = (ctx && ctx.pcbUuid) || "";
      if (!ctx || !ctx.isPcbActive || !pcbUuid) return;
      await flushLiveLinkPendingResults();
      let data;
      try {
        data = await apiRequest("/api/live/link/requests?pcb_uuid=" + encodeURIComponent(pcbUuid), "GET");
      } catch (_) {
        // Bridge unreachable: back off silently to one attempt per
        // 10s, never spam the UI with error toasts.
        liveLinkPollerBackoffUntil = Date.now() + LIVE_LINK_BACKOFF_MS;
        return;
      }
      liveLinkPollerBackoffUntil = 0;
      const requests = data && Array.isArray(data.requests) ? data.requests : [];
      // One at a time, in order; never two concurrent link applies.
      for (const req of requests) {
        if (!req || req.pcb_uuid !== pcbUuid) continue; // other board: server re-queues it.
        if (req.kind === "locate") {
          let ok = false;
          let error;
          try {
            const nav = await LiveCanvasBridge.navigate(Number(req.x), Number(req.y));
            ok = Boolean(nav && nav.ok);
            if (!ok) error = "画布跳转未生效";
          } catch (err) {
            error = err && err.message ? err.message : String(err);
          }
          await postLiveLinkResult({
            request_id: req.request_id,
            ok,
            state: ok ? "APPLIED_VERIFIED" : "APPLIED_UNVERIFIED",
            verified: ok,
            ...(error ? { error } : {}),
          });
        } else if (req.kind === "apply" && Array.isArray(req.canvas_ops_batches) && req.canvas_ops_batches.length > 0) {
          const batchOutcome = await executeLiveLinkBatches(req);
          await postLiveLinkResult(batchOutcome);
        } else if (req.kind === "apply") {
          if (!req.canvas_ops || typeof req.canvas_ops !== "object") {
            await postLiveLinkResult({
              request_id: req.request_id, ok: false, state: "FAILED", verified: false,
              error: "link 请求缺少 canvas_ops",
            });
            continue;
          }
          // P0-6: mailbox apply needs local human confirmation (unless
          // YOLO standing authorization); token alone never writes canvas.
          if (!state.yolo && typeof window.confirm === "function") {
            const ops = req.canvas_ops;
            const summary = "Studio 请求应用到当前画布：" + (req.command || ops.command || "apply") +
              "，共 " + (ops.total_ops || 0) + " 项操作，ops hash " +
              String(ops.payload_hash || "").slice(0, 12) + "…。确认执行？";
            if (!window.confirm(summary)) {
              await postLiveLinkResult({
                request_id: req.request_id, ok: false, state: "FAILED", verified: false,
                error: "用户在插件端拒绝确认，画布未修改", batch_id: req.canvas_ops.batch_id,
              });
              continue;
            }
          }
          let outcome;
          try {
            const res = await LiveCanvasBridge.applyCanvasOps(req.canvas_ops, {});
            outcome = {
              request_id: req.request_id,
              ok: Boolean(res && res.state === "APPLIED_VERIFIED"),
              state: (res && res.state) || "APPLIED_UNVERIFIED",
              verified: Boolean(res && res.state === "APPLIED_VERIFIED"),
              ...(res && res.error ? { error: res.error } : {}),
              ...(res && res.counts ? { counts: res.counts } : {}),
              batch_id: req.canvas_ops.batch_id,
              ...(req.canvas_ops.snapshot_id ? { snapshot_id: req.canvas_ops.snapshot_id } : {}),
            };
          } catch (err) {
            outcome = {
              request_id: req.request_id,
              ok: false,
              state: (err && err.liveState) || "FAILED",
              verified: false,
              error: err && err.message ? err.message : String(err),
              batch_id: req.canvas_ops.batch_id,
            };
          }
          await postLiveLinkResult(outcome);
        } else if (req.kind === "reconcile") {
          const recOutcome = await executeLiveLinkReconcile(req, pcbUuid);
          await postLiveLinkResult(recOutcome);
        } else {
          // Unknown kind: report honestly instead of executing anything.
          await postLiveLinkResult({
            request_id: req.request_id, ok: false, state: "FAILED", verified: false,
            error: "未知的 link 请求类型：" + String(req.kind),
          });
        }
      }
    } finally {
      liveLinkPollerBusy = false;
    }
  }

  function startLiveLinkPoller() {
    if (liveLinkPollerTimer) return; // double-start is a no-op.
    if (!LiveCanvasBridge.isAvailable()) return;
    liveLinkPollerTimer = setInterval(() => { liveLinkPollOnce(); }, LIVE_LINK_POLL_MS);
    liveLinkPollOnce();
  }

  function stopLiveLinkPoller() {
    if (liveLinkPollerTimer) {
      clearInterval(liveLinkPollerTimer);
      liveLinkPollerTimer = null;
    }
  }


  // ---- Live Sync read-only command poller ----
  // The server queue carries ONLY navigate / capture_snapshot.  Any
  // other kind (including apply_canvas_ops) is reported failed and
  // NEVER executed here: canvas writes go through the mailbox above
  // (preview batch + execution token + human confirmation).
  let liveSyncPollTimer = null;
  let liveSyncPollBusy = false;
  let liveSyncBackoffMs = 2000;
  const LIVE_SYNC_MAX_BACKOFF_MS = 30000;

  function probeLiveCapabilities() {
    const edaApi = getEda();
    return {
      rebuildAllCopperRegions: Boolean(
        edaApi && edaApi.pcb_PrimitivePour &&
        typeof edaApi.pcb_PrimitivePour.rebuildAllCopperRegions === "function"
      ),
      navigateToCoordinates: Boolean(
        edaApi && edaApi.pcb_Document &&
        typeof edaApi.pcb_Document.navigateToCoordinates === "function"
      ),
      beginCommandGroup: Boolean(
        edaApi && edaApi.pcb_Document &&
        typeof edaApi.pcb_Document.beginCommandGroup === "function"
      ),
    };
  }

  async function executeLiveSyncCommand(cmd, sessionId) {
    const kind = cmd && cmd.kind;
    const payload = (cmd && cmd.payload) || {};
    try {
      let resPayload = {};
      if (kind === "navigate") {
        resPayload = await LiveCanvasBridge.navigate(Number(payload.x), Number(payload.y));
        if (!resPayload || !resPayload.ok) throw new Error("画布跳转未生效");
      } else if (kind === "capture_snapshot") {
        const pushed = await pushCurrentCanvasToStudio();
        if (!pushed || !pushed.ok) {
          throw new Error((pushed && pushed.error) || "画布抓取推送失败");
        }
        resPayload = {
          captured: true,
          snapshot_id: pushed.snapshot_id || "",
          after_project_ref: pushed.snapshot_id ? "live:" + pushed.snapshot_id : "",
        };
      } else {
        throw new Error(
          "WRITE_COMMAND_REFUSED: Live Sync 只执行只读指令，拒绝执行 " + String(kind) +
          "；画布写回只走 mailbox + 执行令牌"
        );
      }
      await apiRequest("/api/live/sync/result", "POST", {
        command_id: cmd.command_id,
        session_id: sessionId,
        ok: true,
        result: resPayload,
      });
    } catch (cmdErr) {
      try {
        await apiRequest("/api/live/sync/result", "POST", {
          command_id: cmd.command_id,
          session_id: sessionId,
          ok: false,
          error: cmdErr && cmdErr.message ? cmdErr.message : String(cmdErr),
        });
      } catch (_) {}
    }
  }

  function scheduleLiveSyncPoll(delayMs) {
    if (liveSyncPollTimer !== null) {
      try { clearTimeout(liveSyncPollTimer); } catch (_) {}
      liveSyncPollTimer = null;
    }
    liveSyncPollTimer = setTimeout(runLiveSyncPoll, Math.max(200, delayMs || 500));
  }

  async function runLiveSyncPoll() {
    liveSyncPollTimer = null;
    if (liveSyncPollBusy) {
      scheduleLiveSyncPoll(1500);
      return;
    }
    if (!LiveCanvasBridge.isAvailable() || !isLiveProject(state.project)) {
      scheduleLiveSyncPoll(3000);
      return;
    }
    liveSyncPollBusy = true;
    try {
      const ctx = await LiveCanvasBridge.getContext();
      const pcbUuid = (ctx && ctx.pcbUuid) || "";
      if (!ctx || !ctx.isPcbActive || !pcbUuid) {
        liveSyncPollBusy = false;
        scheduleLiveSyncPoll(3000);
        return;
      }
      const res = await apiRequest("/api/live/sync/poll", "POST", {
        session_id: pcbUuid,
        document_uuid: pcbUuid,
        title: (ctx && (ctx.pcbName || ctx.projectName)) || "",
        pcb_title: (ctx && ctx.pcbName) || "",
        client_version: "0.9.0",
        capabilities: probeLiveCapabilities(),
        wait_ms: 8000,
      });
      liveSyncBackoffMs = 2000;
      const cmds = Array.isArray(res && res.commands) ? res.commands : [];
      for (const cmd of cmds) {
        await executeLiveSyncCommand(cmd, pcbUuid);
      }
      liveSyncPollBusy = false;
      scheduleLiveSyncPoll(cmds.length > 0 ? 250 : 600);
    } catch (_) {
      liveSyncPollBusy = false;
      const nextDelay = liveSyncBackoffMs;
      liveSyncBackoffMs = Math.min(LIVE_SYNC_MAX_BACKOFF_MS, Math.round(liveSyncBackoffMs * 1.8));
      scheduleLiveSyncPoll(nextDelay);
    }
  }

  function startLiveSyncPoller() {
    if (liveSyncPollTimer !== null || liveSyncPollBusy) return;
    if (!LiveCanvasBridge.isAvailable()) return;
    scheduleLiveSyncPoll(400);
  }

  function stopLiveSyncPoller() {
    if (liveSyncPollTimer !== null) {
      try { clearTimeout(liveSyncPollTimer); } catch (_) {}
      liveSyncPollTimer = null;
    }
  }

  function syncLiveLinkPoller() {
    if (isLiveProject(state.project) && LiveCanvasBridge.isAvailable()) {
      startLiveLinkPoller();
      startLiveSyncPoller();
    } else {
      stopLiveLinkPoller();
      stopLiveSyncPoller();
    }
  }

  function saveState() {
    try {
      const slim = {
        ...state,
        tabs: state.tabs.map((t) => ({ ...t, messages: t.messages.slice(-40) })),
        history: (state.history || []).slice(0, 15),
      };
      localStorage.setItem(STORAGE_KEY, JSON.stringify(slim));
    } catch (_) {}
  }

  function activeTab() {
    return state.tabs.find((t) => t.id === state.activeTabId) || state.tabs[0];
  }

  // ---- Dual-transport API client (JLCEDA sys_ClientUrl + native fetch + session token auth) ----
  function readEdaStoredToken() {
    const edaApi = getEda();
    if (!edaApi || !edaApi.sys_Storage || typeof edaApi.sys_Storage.getExtensionUserConfig !== "function") {
      return "";
    }
    try {
      const saved = edaApi.sys_Storage.getExtensionUserConfig(TOKEN_STORAGE_KEY);
      if (typeof saved === "string") return saved.trim();
      if (saved && typeof saved === "object" && typeof saved.token === "string") {
        if (!saved.port || Number(saved.port) === resolveBridgePort()) {
          return saved.token.trim();
        }
      }
    } catch (_) {}
    return "";
  }

  function persistEdaStoredToken(tok) {
    if (!tok) return;
    const edaApi = getEda();
    if (!edaApi || !edaApi.sys_Storage || typeof edaApi.sys_Storage.setExtensionUserConfig !== "function") {
      return;
    }
    try {
      const res = edaApi.sys_Storage.setExtensionUserConfig(TOKEN_STORAGE_KEY, {
        port: resolveBridgePort(),
        token: tok,
        updatedAt: Date.now(),
      });
      if (res && typeof res.catch === "function") res.catch(() => {});
    } catch (_) {}
  }

  async function lowLevelTransport(url, method, headers, body) {
    const edaApi = getEda();
    let rawText = "";
    let status = 0;
    let clientUrlErr = null;

    if (edaApi && edaApi.sys_ClientUrl && typeof edaApi.sys_ClientUrl.request === "function") {
      try {
        const resp = await edaApi.sys_ClientUrl.request(url, method || "GET", body, { headers });
        status = resp.status;
        rawText = await resp.text();
      } catch (err) {
        clientUrlErr = err;
      }
    }

    if (!status) {
      try {
        const resp = await window.fetch(url, { method: method || "GET", headers, body });
        status = resp.status;
        rawText = await resp.text();
      } catch (err) {
        const detail = clientUrlErr ? String(clientUrlErr) : String(err);
        throw new Error(
          "无法连接本地桥接服务 (" + url + ")。\n" +
          "1) 轻量后台拉起：python -m layout_polish.cli bridge start\n" +
          "2) 或前台启动：python -m layout_polish.cli serve\n" +
          "3) 嘉立创 EDA 扩展管理器中需勾选「允许外部交互」\n详情：" + detail
        );
      }
    }
    return { status, rawText };
  }

  async function ensureSessionToken(forceRefresh) {
    if (!forceRefresh) {
      if (manualToken) return manualToken;
      if (sessionToken) return sessionToken;
      if (typeof window.__LP_SESSION_TOKEN__ === "string" && window.__LP_SESSION_TOKEN__.trim()) {
        sessionToken = window.__LP_SESSION_TOKEN__.trim();
        return sessionToken;
      }
      const edaTok = readEdaStoredToken();
      if (edaTok) {
        sessionToken = edaTok;
        return sessionToken;
      }
    } else {
      sessionToken = "";
    }

    if (handshakePromise) return handshakePromise;
    handshakePromise = (async () => {
      const clientId = getEda() ? "jlceda-eext" : "layout-polish-ui";
      const url = state.serverUrl.replace(/\/+$/, "") + "/api/auth/handshake";
      const headers = {
        "Content-Type": "application/json",
        [CLIENT_HEADER]: clientId,
      };
      try {
        const res = await lowLevelTransport(url, "POST", headers, JSON.stringify({ client: clientId }));
        if (res.status === 200 && res.rawText) {
          const data = JSON.parse(res.rawText);
          if (data && data.ok && typeof data.token === "string" && data.token.trim()) {
            sessionToken = data.token.trim();
            persistEdaStoredToken(sessionToken);
            return sessionToken;
          }
        }
      } catch (_) {}
      return manualToken || "";
    })();
    try {
      return await handshakePromise;
    } finally {
      handshakePromise = null;
    }
  }

  async function apiRequest(path, method, payload, _retried) {
    const cleanPath = String(path || "").split("?")[0];
    const url = state.serverUrl.replace(/\/+$/, "") + path;
    const headers = payload !== undefined ? { "Content-Type": "application/json" } : {};
    const body = payload !== undefined ? JSON.stringify(payload) : undefined;
    const needsAuth = !PUBLIC_API_PATHS.has(cleanPath);

    if (needsAuth) {
      const tok = manualToken || sessionToken || (await ensureSessionToken(false));
      if (tok) headers[TOKEN_HEADER] = tok;
    }

    const { status, rawText } = await lowLevelTransport(url, method || "GET", headers, body);

    if (status === 401 && needsAuth && !_retried) {
      manualToken = "";
      const fresh = await ensureSessionToken(true);
      if (fresh) {
        return apiRequest(path, method, payload, true);
      }
    }

    let data = {};
    try { data = rawText ? JSON.parse(rawText) : {}; } catch (_) { data = { ok: false, error: rawText.slice(0, 300) }; }
    if (status === 500 && data && data.success === false && !("ok" in data)) {
      throw new Error(
        "无法连接本地桥接服务 (" + url + ")。\n" +
        "本地分析引擎当前未启动，请在终端运行：\n" +
        "python -m layout_polish.cli bridge start\n（或 python -m layout_polish.cli serve）"
      );
    }
    if (status >= 400 || data.ok === false) {
      if ("ok" in data && !connected) {
        setConnectionState(true, "");
      }
      throw new Error(data.error || "请求失败 (HTTP " + status + ")");
    }
    if (!connected && cleanPath !== "/api/health") {
      setConnectionState(true, "");
    }
    return data;
  }

  // ---- P1-12 egress confirmation ----
  function formatEgressManifest(m) {
    if (!m) return "";
    const counts = Object.entries(m.counts || {}).map(([k, v]) => k + "=" + v).join(", ");
    const lines = [
      "用途：" + (m.purpose_label || m.purpose || ""),
      "目标 endpoint：" + (m.destinations || [m.destination_origin]).join(", "),
      "厂商/模型：" + (m.vendor || "") + " / " + (m.model || ""),
      "数据类别：" + (m.categories || []).join(", "),
      "字段：" + (m.fields || []).join(", "),
    ];
    if (counts) lines.push("估计数量：" + counts);
    if (Array.isArray(m.items) && m.items.length) lines.push("条目：" + m.items.join(", "));
    lines.push("脱敏状态：" + (m.sanitization || ""));
    if (m.transport === "plaintext_http") lines.push("警告：非本地明文 HTTP，内容与 API Key 将明文传输！");
    return lines.join("\n");
  }

  async function apiRequestWithEgress(path, payload) {
    let body = Object.assign({}, payload || {});
    for (let attempt = 0; attempt < 4; attempt++) {
      const res = await apiRequest(path, "POST", body);
      const manifests = (res && (res.egress_manifests
        || (res.result && res.result.egress_manifests)
        || (res.egress_manifest ? [res.egress_manifest] : null))) || [];
      const required = Boolean(res && (res.egress_confirmation_required
        || (res.result && res.result.egress_confirmation_required)));
      if (!required || !manifests.length) return res;
      const text = "云端数据出境确认（尚未发送任何数据）\n\n"
        + manifests.map(formatEgressManifest).join("\n\n---\n\n")
        + "\n\n确认后将按上述清单发送；拒绝则改用离线 rules（横评/连通性测试将取消）。";
      const confirmed = typeof window.confirm === "function" ? window.confirm(text) : false;
      if (confirmed) {
        const ids = new Set([].concat(body.egress_confirmation_ids || []));
        manifests.forEach((m) => { if (m.manifest_id) ids.add(m.manifest_id); });
        body = Object.assign({}, body, { egress_confirmation_ids: Array.from(ids) });
        continue;
      }
      // Rejection: never send; fall back to offline rules where the
      // command has a rules mode, otherwise cancel honestly.
      if (body.model && body.model !== "rules") {
        state.model = "rules";
        state.modelManuallyChosen = true;
        saveState();
        renderTopbar();
        const retry = Object.assign({}, body, { model: "rules" });
        delete retry.egress_confirmation_ids;
        if (retry.options && retry.options.vendor) {
          retry.options = Object.assign({}, retry.options, { vendor: "rules" });
        }
        toast("已拒绝云端出境，改用离线 rules", "warn");
        return apiRequest(path, "POST", retry);
      }
      toast("已拒绝云端出境，未发送任何数据", "warn");
      return Object.assign({}, res, {
        egress_rejected: true,
        reply: "已拒绝云端数据出境：未发送任何数据，操作已取消。",
      });
    }
    throw new Error("egress 确认重试次数超限，未发送数据");
  }

  function setConnectionState(isConn, versionText, liveSupported) {
    connected = isConn;
    if (versionText !== undefined) bridgeVersion = versionText || "";
    if (liveSupported !== undefined) bridgeLiveSupported = Boolean(liveSupported);
    if (isConn) {
      dom.statusDot.className = "status-dot ok";
      dom.statusLabel.textContent = bridgeVersion ? "已连接 v" + bridgeVersion : "已连接";
      if (dom.statusPill) dom.statusPill.title = "本地桥接运行中（点击刷新状态）";
      if (dom.offlineGuide) dom.offlineGuide.classList.add("hidden");
      if (dom.staleBridgeBanner) {
        const isStale = !bridgeLiveSupported;
        dom.staleBridgeBanner.classList.toggle("hidden", !isStale);
        if (isStale && dom.staleBridgeText) {
          dom.staleBridgeText.textContent =
            "检测到本地桥接为旧版 (v" + (bridgeVersion || "0.8.0") + ")，暂不支持画布直连实时修改";
        }
      }
    } else {
      dom.statusDot.className = "status-dot err";
      dom.statusLabel.textContent = "未连接 · 点击启动";
      if (dom.statusPill) dom.statusPill.title = "本地桥接未启动，点击一键启动";
      if (dom.offlineGuide) dom.offlineGuide.classList.remove("hidden");
      if (dom.staleBridgeBanner) dom.staleBridgeBanner.classList.add("hidden");
    }
  }

  function resolveBridgePort() {
    try {
      const u = new URL(state.serverUrl || ("http://127.0.0.1:" + DEFAULT_PORT));
      const p = Number(u.port || DEFAULT_PORT);
      if (Number.isInteger(p) && p >= 1024 && p <= 65535) return p;
    } catch (_) {}
    return DEFAULT_PORT;
  }

  function triggerBridgeProtocol(action) {
    const uri = "layoutpolish://" + action + "?port=" + resolveBridgePort();
    const edaApi = getEda();
    if (edaApi && edaApi.sys_Window && typeof edaApi.sys_Window.open === "function") {
      try {
        edaApi.sys_Window.open(uri, "_self");
        return true;
      } catch (_) {}
    }
    try {
      const a = document.createElement("a");
      a.href = uri;
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      a.remove();
      return true;
    } catch (_) {
      return false;
    }
  }

  async function probeHealthOnce() {
    try {
      const health = await apiRequest("/api/health", "GET");
      return Boolean(health && health.ok);
    } catch (_) {
      return false;
    }
  }

  async function startBridgeAndWait(onConnected) {
    if (startingBridge) {
      toast("正在唤醒本地桥接，请稍候...");
      return false;
    }
    if (await probeHealthOnce()) {
      await refreshMetadata();
      toast("本地桥接已就绪", "ok");
      if (typeof onConnected === "function") onConnected();
      return true;
    }
    startingBridge = true;
    dom.statusDot.className = "status-dot";
    dom.statusLabel.textContent = "正在启动桥接...";
    toast("正在一键启动本地桥接服务...");
    triggerBridgeProtocol("start");
    try {
      for (let i = 0; i < 28; i++) {
        await new Promise((r) => setTimeout(r, 350));
        if (await probeHealthOnce()) {
          await refreshMetadata();
          toast("本地桥接已启动并连接", "ok");
          if (typeof onConnected === "function") onConnected();
          return true;
        }
      }
      setConnectionState(false, "");
      toast("未能自动唤醒桥接，请先运行一次 register-protocol 或手动启动", "warn");
      return false;
    } finally {
      startingBridge = false;
    }
  }

  async function stopBridgeFromUi() {
    try {
      if (connected) {
        await apiRequest("/api/shutdown", "POST", {});
      } else {
        triggerBridgeProtocol("stop");
      }
    } catch (_) {
      triggerBridgeProtocol("stop");
    }
    sessionToken = "";
    await new Promise((r) => setTimeout(r, 350));
    setConnectionState(false, "");
    toast("本地桥接已停止");
  }

  async function restartBridgeToLatest() {
    if (startingBridge) {
      toast("正在重启本地桥接，请稍候...");
      return false;
    }
    startingBridge = true;
    dom.statusDot.className = "status-dot";
    dom.statusLabel.textContent = "正在升级桥接...";
    toast("正在停止旧版桥接并启动 v0.9 实时画布桥接...");
    try {
      try {
        await apiRequest("/api/shutdown", "POST", {});
      } catch (_) {}
      sessionToken = "";
      await new Promise((r) => setTimeout(r, 450));
      triggerBridgeProtocol("restart");
      for (let i = 0; i < 28; i++) {
        await new Promise((r) => setTimeout(r, 350));
        try {
          const h = await apiRequest("/api/health", "GET");
          if (h && h.ok && h.live_canvas_supported) {
            await refreshMetadata();
            toast("本地桥接已升级至 v" + (h.version || "0.9.0"), "ok");
            return true;
          }
        } catch (_) {}
      }
      await refreshMetadata();
      toast("未能自动重启，请在终端执行 python -m layout_polish.cli bridge start", "warn");
      return false;
    } finally {
      startingBridge = false;
    }
  }

  // ---- Connection & metadata bootstrap ----
  async function refreshMetadata() {
    dom.statusDot.className = "status-dot";
    dom.statusLabel.textContent = "探测桥接...";
    try {
      const health = await apiRequest("/api/health", "GET");
      setConnectionState(Boolean(health.ok), health.version || "", Boolean(health.live_canvas_supported));
      await ensureSessionToken(false);
      const [cmdRes, modRes, projRes, liveCtx] = await Promise.all([
        apiRequest("/api/commands", "GET"),
        apiRequest("/api/models", "GET"),
        apiRequest("/api/projects", "GET"),
        LiveCanvasBridge.getContext(),
      ]);
      const activeEdaName = liveCtx && liveCtx.inEda ? (liveCtx.projectName || null) : null;
      commandsCache = cmdRes.commands || [];
      modelsCache = modRes.models || modelsCache;
      const diskProjects = projRes.projects || [];
      const liveEntry = LiveCanvasBridge.isAvailable() ? makeLiveCanvasProject(liveCtx) : null;
      projectsCache = liveEntry ? [liveEntry, ...diskProjects] : diskProjects;
      const recVendor = modRes.recommended_vendor || "llm";
      const recModel = modelsCache.find((m) => m.id === recVendor && m.configured);
      if (state.neverAutoSwitchCloud === false && state.model === "rules" && !state.modelManuallyChosen && recModel) {
        state.model = recModel.id;
        saveState();
      }
      populateVendorSelect();
      if (projectsCache.length) {
        const cur = state.project;
        const shouldAutoSelectLive = Boolean(
          liveEntry &&
            (!state.liveDefaultApplied ||
              !cur ||
              isLiveProject(cur) ||
              !state.projectManuallyChosen ||
              /[\\/]temp[\\/]/i.test(String(cur.path || "")))
        );
        if (shouldAutoSelectLive) {
          state.project = liveEntry;
          state.liveDefaultApplied = true;
          state.projectManuallyChosen = false;
          saveState();
        } else {
          const exact = cur && projectsCache.find((p) => p.path === cur.path);
          const byName = !exact && cur && projectsCache.find((p) => p.name.toLowerCase() === String(cur.name || "").toLowerCase());
          const byLiveSession = projectsCache.find((p) => p.source === "eda-session");
          const byEdaName = activeEdaName && projectsCache.find((p) => p.name.toLowerCase() === activeEdaName.toLowerCase());
          if (exact) {
            state.project = exact;
          } else if (byName) {
            state.project = byName;
            saveState();
          } else if (!cur || /[\\/]temp[\\/]/i.test(String(cur.path || ""))) {
            state.project = liveEntry || byLiveSession || byEdaName || projectsCache[0];
            saveState();
          }
        }
      }
      renderTopbar();
    } catch (_) {
      setConnectionState(false, "", false);
    }
  }

  function syncVendorAdvancedInputs() {
    if (!dom.vendorSelect) return;
    const cur = modelsCache.find((m) => m.id === dom.vendorSelect.value);
    if (!cur) return;
    if (dom.modelNameInput) {
      dom.modelNameInput.placeholder = "默认 " + (cur.default_model || cur.model || "");
      dom.modelNameInput.value = cur.model || "";
    }
    if (dom.baseUrlInput) {
      dom.baseUrlInput.placeholder = cur.default_base_url || cur.base_url || "OpenAI 兼容接口地址 (LLM_BASE_URL)";
      dom.baseUrlInput.value = cur.base_url || "";
    }
    if (dom.apiKeyInput) {
      if (cur.is_local) {
        dom.apiKeyInput.placeholder = "本地 Ollama/vLLM 无需填写 Key（可直接点击「测试」）";
      } else {
        dom.apiKeyInput.placeholder = cur.configured
          ? "已配置 LLM_API_KEY（留空保存保留原 Key，或填新 Key 覆盖）"
          : "粘贴 " + (cur.env || "LLM_API_KEY");
      }
    }
  }

  function populateVendorSelect() {
    if (!dom.vendorSelect) return;
    const prev = dom.vendorSelect.value;
    dom.vendorSelect.innerHTML = "";
    modelsCache.filter((m) => m.id !== "rules").forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.id;
      const tags = [];
      if (m.recommended) tags.push("推荐");
      if (m.is_local) tags.push("本地");
      else if (m.configured) tags.push("✓");
      opt.textContent = m.label + (tags.length ? " (" + tags.join(" ") + ")" : "");
      dom.vendorSelect.appendChild(opt);
    });
    if (prev && Array.from(dom.vendorSelect.options).some((o) => o.value === prev)) {
      dom.vendorSelect.value = prev;
    } else if (state.model !== "rules" && Array.from(dom.vendorSelect.options).some((o) => o.value === state.model)) {
      dom.vendorSelect.value = state.model;
    } else if (Array.from(dom.vendorSelect.options).some((o) => o.value === "llm")) {
      dom.vendorSelect.value = "llm";
    }
    syncVendorAdvancedInputs();
  }

  // ---- Motion: scroll reveal, stagger, toasts ----
  const seenMessages = new WeakSet();
  const STAGGER_SELECTOR =
    ".metric-row, .rec-item, .advice-step, .detail-item, .t6-table tbody tr, .card-actions > button";
  let revealObserver = null;

  function prefersReducedMotion() {
    return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function reveal(node, index) {
    if (prefersReducedMotion()) return;
    node.style.setProperty("--i", String(index || 0));
    node.classList.add("reveal");
    if (!("IntersectionObserver" in window)) {
      node.classList.add("is-in");
      return;
    }
    if (!revealObserver) {
      revealObserver = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (!entry.isIntersecting) return;
            entry.target.classList.add("is-in");
            revealObserver.unobserve(entry.target);
          });
        },
        { root: dom.canvas, threshold: 0.06, rootMargin: "0px 0px -4% 0px" }
      );
    }
    revealObserver.observe(node);
  }

  function applyMotion() {
    const boxes = dom.messages.children;
    for (let i = 0; i < boxes.length; i++) {
      const box = boxes[i];
      const msg = box.__lpMessage;
      if (!msg || seenMessages.has(msg)) continue;
      seenMessages.add(msg);
      reveal(box, 0);
      const parts = box.querySelectorAll(STAGGER_SELECTOR);
      for (let j = 0; j < parts.length; j++) reveal(parts[j], Math.min(j, 12));
    }
  }

  function toast(text, tone) {
    if (!dom.toasts || !text) return;
    const node = document.createElement("div");
    node.className = "toast" + (tone ? " " + tone : "");
    node.textContent = text;
    dom.toasts.appendChild(node);
    while (dom.toasts.children.length > 3) dom.toasts.firstChild.remove();
    setTimeout(() => {
      node.classList.add("out");
      setTimeout(() => node.remove(), 260);
    }, 2000);
  }

  // ---- Rendering ----
  function renderTopbar() {
    const p = state.project;
    const live = isLiveProject(p);
    dom.projectPillName.textContent = !p
      ? "未选工程"
      : live
        ? (p.activePcbName ? "⚡ 当前画布 · " + p.activePcbName : "⚡ 当前画布（实时直连）")
        : p.name;
    dom.projectPill.classList.toggle("active", Boolean(p) && !live);
    dom.projectPill.classList.toggle("is-live", live);
    dom.projectPill.title = !p
      ? "点击选择当前画布或本地 .eprj3 工程"
      : live
        ? "画布直连实时修改模式（云端/本地通用，应用支持 Ctrl+Z 一键撤销）"
        : p.path;
    dom.btnFolder.classList.toggle("has-project", Boolean(p));

    const m = modelsCache.find((x) => x.id === state.model);
    dom.modelLabel.textContent = m ? m.label : state.model;
    dom.toggleYolo.checked = Boolean(state.yolo);
    if (dom.yoloLabel) dom.yoloLabel.textContent = live ? "直接应用画布" : "直接写回";
    if (dom.yoloWrap) {
      dom.yoloWrap.title = live
        ? "关闭：先预览再确认应用到当前画布；开启：直接实时应用到画布（支持 Ctrl+Z 一键撤销）"
        : "关闭：写回前先预览并确认；开启：直接安全写回（仍会自动备份与格式校验）";
    }

    if (dom.btnPushStudio) {
      dom.btnPushStudio.classList.toggle("hidden", !live);
      dom.btnPushStudio.title = live
        ? "将当前画布快照推送到 Studio，在 Studio 中打开 live: 链接继续处理"
        : "";
    }
    syncLiveLinkPoller();

    const isCustom = Object.keys(DEFAULT_PARAMS).some((k) => state.params[k] !== DEFAULT_PARAMS[k]);
    dom.paramsLabel.textContent = isCustom ? "自定义" : "标准";
    document.documentElement.setAttribute("data-theme", state.theme || "dark");
    dom.serverInput.value = state.serverUrl;
    dom.welcomeTip.textContent = !p
      ? "点击下方文件夹选择工程，或输入 / 选择功能"
      : live
        ? "当前模式：画布直连实时修改（免关重开 · 支持 Ctrl+Z 撤销）· 点击上方快捷功能开始"
        : "当前工程：" + p.name + " · 点击上方快捷功能或输入 / 选择";
  }

  function renderTabs() {
    dom.tabs.innerHTML = "";
    state.tabs.forEach((tab, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab-num" + (tab.id === state.activeTabId ? " active" : "");
      btn.textContent = String(idx + 1);
      btn.title = tab.title || "对话 " + (idx + 1);
      btn.addEventListener("click", () => {
        state.activeTabId = tab.id;
        saveState();
        renderTabs();
        renderMessages();
      });
      btn.addEventListener("contextmenu", (e) => {
        if (state.tabs.length <= 1) return;
        e.preventDefault();
        state.tabs = state.tabs.filter((t) => t.id !== tab.id);
        if (state.activeTabId === tab.id) state.activeTabId = state.tabs[0].id;
        saveState();
        renderTabs();
        renderMessages();
      });
      dom.tabs.appendChild(btn);
    });
  }

  function renderMessages() {
    const tab = activeTab();
    const hasMsgs = tab.messages.length > 0;
    dom.welcome.classList.toggle("hidden", hasMsgs);
    dom.messages.classList.toggle("hidden", !hasMsgs);
    if (dom.quickBar) dom.quickBar.classList.toggle("hidden", !hasMsgs);
    dom.messages.innerHTML = "";
    if (!hasMsgs) return;

    const actions = {
      inEda: LiveCanvasBridge.isAvailable(),
      quickRun: (cmd, forceDry) => executeDirect(cmd, forceDry !== undefined ? forceDry : true),
      runRecommendation: (act) => executeRecommendation(act),
      runSequence: (acts) => executeSequence(acts),
      confirmWrite: (meta) => executeConfirmWrite(meta),
      applyLiveCanvas: (meta, board, opts) => executeLiveApply(meta, board, opts),
      reconcileLiveUnknown: (meta, board) => executeReconcileLiveUnknown(meta, board),
      compareLiveReport: (beforeSnapId, afterSnapId) => executeCompareLiveReport(beforeSnapId, afterSnapId),
      jumpToCoords: (x, y, label) => executeJumpToCoords(x, y, label),
      switchToLiveCanvas: () => {
        const liveOpt = projectsCache.find((p) => isLiveProject(p)) || makeLiveCanvasProject(null);
        selectProject(liveOpt);
      },
      adviseFocus: (focus) => executeAdvise(focus, "生成 " + focus + " 整改方案"),
      compareReport: (snapshotPath) => executeCompareReport(snapshotPath),
      openReport: (rptRes) => openReportViewer(rptRes),
      runEvalModels: (vendors) => executeEvalModels(vendors),
      selectProject: (p) => { selectProject(p); },
      selectProjectPath: (path) => addAndSelectProject(path),
    };

    tab.messages.forEach((m) => {
      const box = document.createElement("div");
      box.className = "msg " + (m.role === "user" ? "msg-user" : "msg-assistant");
      box.__lpMessage = m;
      if (m.role === "user") {
        box.textContent = m.text;
      } else if (m.pending) {
        const th = document.createElement("div");
        th.className = "thinking";
        const sp = document.createElement("span");
        sp.className = "spinner";
        th.appendChild(sp);
        th.appendChild(document.createTextNode(m.text || "正在运行确定性引擎..."));
        box.appendChild(th);
      } else if (m.error) {
        const err = document.createElement("div");
        err.className = "msg-error";
        const errTxt = document.createElement("div");
        errTxt.textContent = m.error;
        err.appendChild(errTxt);
        if (String(m.error).indexOf("无法连接本地桥接服务") !== -1) {
          const actRow = document.createElement("div");
          actRow.className = "msg-error-actions";
          const startBtn = document.createElement("button");
          startBtn.type = "button";
          startBtn.className = "btn-primary-sm";
          startBtn.textContent = "一键启动本地桥接";
          startBtn.addEventListener("click", () => {
            startBtn.disabled = true;
            startBtn.textContent = "正在启动...";
            startBridgeAndWait().finally(() => {
              startBtn.disabled = false;
              startBtn.textContent = connected ? "已连接" : "一键启动本地桥接";
            });
          });
          const probeBtn = document.createElement("button");
          probeBtn.type = "button";
          probeBtn.className = "btn-secondary-sm";
          probeBtn.textContent = "重新探测";
          probeBtn.addEventListener("click", () => refreshMetadata());
          actRow.appendChild(startBtn);
          actRow.appendChild(probeBtn);
          err.appendChild(actRow);
        }
        box.appendChild(err);
      } else {
        const metaRow = document.createElement("div");
        metaRow.className = "msg-meta";
        if (m.command) {
          const b = document.createElement("span");
          b.className = "badge accent";
          b.textContent = commandTitle(m.command);
          metaRow.appendChild(b);
        }
        if (m.intent && m.intent.source) {
          const s = document.createElement("span");
          s.className = "badge";
          s.textContent = SOURCE_LABELS[m.intent.source] || m.intent.source;
          metaRow.appendChild(s);
        }
        if (typeof m.elapsed_ms === "number") {
          metaRow.appendChild(document.createTextNode(formatDuration(m.elapsed_ms)));
        }
        if (metaRow.childNodes.length) box.appendChild(metaRow);

        (m.notices || []).forEach((n) => {
          const note = document.createElement("div");
          note.className = "msg-notice";
          note.textContent = n;
          box.appendChild(note);
        });

        if (m.text) {
          const txt = document.createElement("div");
          txt.className = "msg-text";
          txt.textContent = m.text;
          box.appendChild(txt);
        }

        if (m.command && m.result && window.LPRenderers) {
          const card = window.LPRenderers.renderResult(m.command, m.result, m, actions);
          if (card) box.appendChild(card);
        }
      }
      dom.messages.appendChild(box);
    });
    applyMotion();
    dom.canvas.scrollTop = dom.canvas.scrollHeight;
  }

  // ---- Command execution ----
  function paramsForCommand(cmd) {
    const p = state.params;
    if (cmd === "audit" || cmd === "report") {
      return {
        max_decouple_mm: p.max_decouple_mm,
        max_gnd_via_mm: p.max_gnd_via_mm,
        max_skew_mm: p.max_skew_mm,
        board_margin_mil: p.board_margin_mil,
      };
    }
    if (cmd === "silkscreen") {
      return {
        pad_margin_mil: p.pad_margin_mil,
        board_margin_mil: p.board_margin_mil,
        repack_all: Boolean(p.repack_all),
      };
    }
    if (cmd === "pin-labels") {
      return {
        font_size_mil: p.pin_font_size_mil,
        pad_margin_mil: p.pad_margin_mil,
        board_margin_mil: p.board_margin_mil,
      };
    }
    if (cmd === "chamfer") {
      return { include_acute: !p.right_angle_only };
    }
    if (cmd === "advise") {
      return {
        focus: p.advise_focus || "M3",
        max_decouple_mm: p.max_decouple_mm,
        max_gnd_via_mm: p.max_gnd_via_mm,
        max_skew_mm: p.max_skew_mm,
        board_margin_mil: p.board_margin_mil,
      };
    }
    return {};
  }

  function setBusy(v) {
    busy = v;
    dom.btnSend.disabled = v;
    document.documentElement.setAttribute("data-busy", v ? "1" : "0");
  }

  function firstBoardWithCanvasOps(result) {
    if (!result || !Array.isArray(result.boards)) return null;
    return result.boards.find((b) => b && b.canvas_ops && Number(b.canvas_ops.total_ops || 0) > 0) || null;
  }

  async function executeJumpToCoords(xMil, yMil, label) {
    if (!LiveCanvasBridge.isAvailable()) {
      toast("坐标 (" + xMil + ", " + yMil + " mil) 仅在嘉立创 EDA 内部支持画布跳转", "warn");
      return;
    }
    try {
      const res = await LiveCanvasBridge.navigate(xMil, yMil);
      if (res && res.ok) {
        const cx = Number.isFinite(res.canvasX) ? res.canvasX.toFixed(1) : xMil;
        const cy = Number.isFinite(res.canvasY) ? res.canvasY.toFixed(1) : yMil;
        toast("已定位至 " + (label || "目标点") + " (" + cx + ", " + cy + " mil)", "ok");
      } else {
        toast("画布跳转未生效，请确认已激活目标 PCB 画布", "warn");
      }
    } catch (err) {
      toast("定位失败：" + (err.message || String(err)), "err");
    }
  }

  async function applyLiveOpsToMessage(meta, board, opts) {
    const targetBoard = board || firstBoardWithCanvasOps(meta && meta.result);
    if (!targetBoard || !targetBoard.canvas_ops || !targetBoard.canvas_ops.total_ops) {
      throw new Error("当前结果中没有可应用到画布的变更指令");
    }
    // LC-14: give yolo/auto-apply paths a cancellation controller too.
    if (!liveApplyAbortController && typeof AbortController !== "undefined") {
      liveApplyAbortController = new AbortController();
    }
    const callOpts = Object.assign({}, opts || {});
    if (!callOpts.signal && liveApplyAbortController) {
      callOpts.signal = liveApplyAbortController.signal;
    }
    try {
      const applyRes = await LiveCanvasBridge.applyCanvasOps(targetBoard.canvas_ops, callOpts);
      let afterSnap = null;
      let afterSnapError = null;
      try {
        afterSnap = await captureAndUploadLiveSnapshot();
      } catch (err) {
        afterSnapError = err && err.message ? err.message : String(err);
      }
      meta.pending_live_apply = false;
      meta.live_apply_state = applyRes && applyRes.state ? applyRes.state : "APPLIED_VERIFIED";
      if (afterSnap) {
        meta.live_applied = true;
        meta.live_after_snapshot_id = afterSnap.snapshot_id;
        // R2-24/R2-20: store a deep copy so later mutation of the result
        // can never pollute the batch registry's copy.
        meta.live_apply_result = liveDeepCopy(applyRes);
      } else {
        // LC-11: a failed after-snapshot must not be recorded as a
        // verified apply. The compare-report entry must say why instead
        // of silently doing nothing (see executeCompareLiveReport).
        meta.live_applied = "unverified";
        meta.live_apply_state = "APPLIED_UNVERIFIED";
        meta.live_after_snapshot_id = null;
        meta.live_after_snapshot_error = afterSnapError;
        // R2-20: the stored result is a deep copy whose state is
        // downgraded in sync — the registry copy is never touched.
        const downgraded = liveDeepCopy(applyRes);
        if (downgraded && typeof downgraded === "object") downgraded.state = "APPLIED_UNVERIFIED";
        meta.live_apply_result = downgraded;
        toast("已提交到画布，但未能抓取应用后快照，未验证", "warn");
      }
      meta.live_before_snapshot_id = meta.live_snapshot_id || null;
      return applyRes;
    } catch (err) {
      // R2-01/R2-19: machine-readable failure states on the message meta.
      if (err && err.liveState === "STATE_UNKNOWN") {
        meta.live_apply_state = "STATE_UNKNOWN";
        meta.live_apply_blocked = true;
        // Best-effort freeze report to Bridge; never blocks the error.
        try {
          const ops = (targetBoard && targetBoard.canvas_ops) || {};
          const pcbUuid = ops.pcb_uuid ? String(ops.pcb_uuid) : "";
          const batchId = ops.batch_id ? String(ops.batch_id) : "";
          if (callOpts.liveState && typeof callOpts.liveState.reportUnknown === "function") {
            await callOpts.liveState.reportUnknown({ pcbUuid: pcbUuid, batchId: batchId, reason: err.message || String(err), projectId: "" });
          } else {
            await apiRequest("/api/live/freeze", "POST", { pcb_uuid: pcbUuid, batch_id: batchId, reason: err.message || String(err) });
          }
        } catch (_) {}
      } else if (err && err.liveState === "ROLLBACK_VERIFIED") {
        meta.live_apply_state = "ROLLBACK_VERIFIED";
      }
      throw err;
    } finally {
      liveApplyAbortController = null;
    }
  }

  async function executeLiveApply(meta, board, opts) {
    if (busy) return false;
    // R2-01: frozen gate at the entry — never start an apply on a board
    // in STATE_UNKNOWN (local set + best-effort server query).
    const targetBoard = board || firstBoardWithCanvasOps(meta && meta.result);
    const pcbUuid = targetBoard && targetBoard.canvas_ops && targetBoard.canvas_ops.pcb_uuid
      ? String(targetBoard.canvas_ops.pcb_uuid)
      : "";
    if (pcbUuid) {
      let frozen = null;
      try {
        frozen = await checkLiveFrozen(pcbUuid, opts && opts.liveState);
      } catch (_) {
        frozen = null;
      }
      if (frozen) {
        toast("该板处于未知态，请先对账（重新抓取快照对账），暂不发起新的画布应用", "err");
        return false;
      }
    }
    setBusy(true);
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    liveApplyAbortController = controller;
    let applyErr = null;
    try {
      await applyLiveOpsToMessage(
        meta,
        board,
        Object.assign({}, opts || {}, controller ? { signal: controller.signal } : {})
      );
      // R2-20: the success toast is only for a verified apply. For
      // APPLIED_UNVERIFIED the warning toast from applyLiveOpsToMessage
      // already fired and must not be followed by a success toast.
      if (meta && meta.live_apply_state === "APPLIED_VERIFIED") {
        toast("已实时应用到当前画布（支持 Ctrl+Z 撤销）", "ok");
      }
      return true;
    } catch (err) {
      applyErr = err;
      const tab = activeTab();
      tab.messages.push({ role: "assistant", error: err.message || String(err) });
      // LC-10/LC-02: never claim "已自动回滚" here. The apply layer
      // reports verified rollback, cancellation, or STATE_UNKNOWN itself.
      if (err && err.liveState === "STATE_UNKNOWN") {
        toast("画布状态未知（STATE_UNKNOWN），请勿重试，先人工核对画布", "err");
      } else if (err && err.liveState === "ROLLBACK_VERIFIED") {
        toast("应用失败，但修改已回滚并验证恢复，可以重新尝试", "warn");
      } else if (err && err.liveState === "CANCELLED") {
        toast("已取消画布应用", "warn");
      } else {
        toast("应用到画布失败，详见上方消息", "err");
      }
      return false;
    } finally {
      // R2-17: busy still resets (no UI deadlock), but a STATE_UNKNOWN
      // error keeps the board frozen — the apply entry gate blocks the
      // next attempt until reconciliation clears it.
      if (applyErr && applyErr.liveState === "STATE_UNKNOWN" && pcbUuid) {
        liveFrozenPcbs.add(pcbUuid);
      }
      liveApplyAbortController = null;
      setBusy(false);
      saveState();
      renderTopbar();
      renderMessages();
    }
  }

  // R2-16 / CONTRACT_R2 §7: Studio reconcile flow for a frozen board.
  // 1) capture a fresh snapshot; 2) read-only reconcileLiveBatch;
  // 3) on either VERIFIED state, POST /api/live/reconcile and, only on
  // server success, clear the local freeze + unblock the message.
  async function executeReconcileLiveUnknown(meta, board) {
    const targetBoard = board || firstBoardWithCanvasOps(meta && meta.result);
    if (!targetBoard || !targetBoard.canvas_ops) {
      toast("当前结果中没有可对账的画布变更指令", "err");
      return false;
    }
    const canvasOps = targetBoard.canvas_ops;
    const pcbUuid = canvasOps.pcb_uuid ? String(canvasOps.pcb_uuid) : "";
    if (busy) return false;
    setBusy(true);
    try {
      let snap = null;
      try {
        snap = await captureAndUploadLiveSnapshot();
      } catch (err) {
        toast("对账失败：无法抓取新快照（" + (err.message || String(err)) + "）", "err");
        return false;
      }
      const rec = await LiveCanvasBridge.reconcileLiveBatch(canvasOps, {});
      if (rec.state !== "APPLIED_VERIFIED" && rec.state !== "ROLLBACK_VERIFIED") {
        toast("对账未通过，仍处于未知态，已保持冻结（" + (rec.reason || "画布与期望值不一致") + "）", "err");
        return false;
      }
      try {
        await apiRequest("/api/live/reconcile", "POST", {
          pcb_uuid: pcbUuid,
          snapshot_id: (snap && snap.snapshot_id) || null,
          confirmed_by: "user",
          state: rec.state,
        });
      } catch (err) {
        toast("对账比对通过，但上报桥接失败，冻结未解除（" + (err.message || String(err)) + "）", "err");
        return false;
      }
      if (pcbUuid) liveFrozenPcbs.delete(pcbUuid);
      meta.live_apply_blocked = false;
      meta.live_apply_state = rec.state;
      if (rec.state === "ROLLBACK_VERIFIED") meta.live_apply_result = null;
      toast(
        rec.state === "APPLIED_VERIFIED"
          ? "对账通过：画布修改已确认，冻结已解除"
          : "对账通过：修改已确认回滚，冻结已解除",
        "ok"
      );
      saveState();
      renderMessages();
      return true;
    } finally {
      setBusy(false);
      renderTopbar();
      renderMessages();
    }
  }

  async function executeCompareLiveReport(beforeSnapId, afterSnapId) {
    if (busy) return;
    if (!beforeSnapId || !afterSnapId) {
      // LC-11: never silently do nothing when the after-snapshot is
      // missing (e.g. the post-apply snapshot capture failed). Say why.
      const tab = activeTab();
      tab.messages.push({ role: "assistant", error: "无法生成对比报告：缺少应用前/应用后快照（应用后快照抓取失败时，提交状态为未验证，请重新抓取快照后再对比）。" });
      renderMessages();
      return;
    }
    const tab = activeTab();
    tab.messages.push({ role: "user", text: "生成当前画布修改前后对比红线报告" });
    const placeholder = { role: "assistant", pending: true, text: "正在对比修改前后画布快照生成双栏红线报告..." };
    tab.messages.push(placeholder);
    renderMessages();
    setBusy(true);
    try {
      const mergedOpts = Object.assign({}, paramsForCommand("report"), {
        compare_after: LIVE_PROJECT_PREFIX + afterSnapId,
      });
      const res = await apiRequestWithEgress("/api/run", {
        command: "report",
        project: LIVE_PROJECT_PREFIX + beforeSnapId,
        model: state.model,
        options: mergedOpts,
        dry_run: true,
      });
      Object.assign(placeholder, {
        pending: false,
        text: res.reply,
        command: "report",
        intent: res.intent,
        project: res.project,
        options: res.options,
        result: res.result,
        live_mode: true,
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
    } catch (err) {
      Object.assign(placeholder, { pending: false, error: err.message || String(err) });
    } finally {
      setBusy(false);
      saveState();
      renderMessages();
    }
  }

  function needsLiveSnapshotForMessage(trimmed) {
    if (!isLiveProject(state.project) || /@\S+/.test(trimmed)) return false;
    if (/^\/(?:doctor|连接诊断|help|帮助|eval-models|模型横评|projects|工程列表)(?:\s|$)/i.test(trimmed)) {
      return false;
    }
    return true;
  }

  async function sendChat(text) {
    const trimmed = text.trim();
    if (!trimmed || busy) return;
    closePopover();
    const tab = activeTab();
    if (!tab.messages.length) tab.title = trimmed.slice(0, 18);
    tab.messages.push({ role: "user", text: trimmed });
    const usingLive = needsLiveSnapshotForMessage(trimmed);
    const placeholder = {
      role: "assistant",
      pending: true,
      text: usingLive ? "正在抓取当前画布实时快照并分析..." : "正在分析并执行...",
    };
    tab.messages.push(placeholder);
    dom.input.value = "";
    autoResizeInput();
    renderTabs();
    renderMessages();
    setBusy(true);

    try {
      let projectArg = state.project ? state.project.path : null;
      if (usingLive) {
        const snap = await captureAndUploadLiveSnapshot();
        projectArg = snap.project_ref;
        placeholder.text = "正在分析当前画布（" + (snap.active_pcb_title || "PCB") + "）...";
        renderMessages();
      }
      const res = await apiRequestWithEgress("/api/chat", {
        message: trimmed,
        project: projectArg,
        model: state.model,
        yolo: Boolean(state.yolo),
      });
      syncResolvedProject(res.project);
      Object.assign(placeholder, {
        pending: false,
        text: res.reply,
        command: res.command,
        intent: res.intent,
        project: res.project,
        options: res.options,
        result: res.result,
        dry_run: res.dry_run,
        pending_write: res.pending_write,
        live_mode: Boolean(res.live_mode),
        pending_live_apply: Boolean(res.pending_live_apply),
        live_snapshot_id: res.live_snapshot_id || null,
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
      if (res.live_mode && res.pending_live_apply && state.yolo) {
        await applyLiveOpsToMessage(placeholder, firstBoardWithCanvasOps(res.result), {});
        toast("已实时应用到当前画布（支持 Ctrl+Z 撤销）", "ok");
      }
    } catch (err) {
      Object.assign(placeholder, { pending: false, error: err.message || String(err) });
    } finally {
      setBusy(false);
      saveState();
      renderTopbar();
      renderMessages();
    }
  }

  async function executeDirect(cmd, forceDryRun, customOptions) {
    if (busy) return;
    closePopover();
    const tab = activeTab();
    const dryRun = forceDryRun === true ? true : !state.yolo;
    const title = commandTitle(cmd);
    const needsProj = !["doctor", "projects", "help", "eval-models"].includes(cmd);
    const writes = ["silkscreen", "pin-labels", "chamfer"].includes(cmd);
    const usingLive = needsProj && isLiveProject(state.project);
    const actionPrefix = forceDryRun === true && writes ? "预览" : "执行";
    const projDisplay = usingLive
      ? ("当前画布" + (state.project.activePcbName ? " · " + state.project.activePcbName : ""))
      : (state.project ? state.project.name : "");
    const label = needsProj && state.project
      ? actionPrefix + "「" + projDisplay + "」的" + title
      : actionPrefix + "：" + title;
    if (!tab.messages.length) tab.title = title;
    tab.messages.push({ role: "user", text: label });
    const placeholder = {
      role: "assistant",
      pending: true,
      text: usingLive ? "正在抓取当前画布实时快照..." : ("正在" + actionPrefix + "「" + title + "」..."),
    };
    tab.messages.push(placeholder);
    renderTabs();
    renderMessages();
    setBusy(true);

    try {
      let projectArg = state.project ? state.project.path : null;
      if (usingLive) {
        const snap = await captureAndUploadLiveSnapshot();
        projectArg = snap.project_ref;
        placeholder.text = "正在对当前画布（" + (snap.active_pcb_title || "PCB") + "）" + actionPrefix + "「" + title + "」...";
        renderMessages();
      }
      const mergedOpts = Object.assign({}, paramsForCommand(cmd), customOptions || {});
      if (!dryRun && state.yolo) mergedOpts.yolo_authorized = true;
      const res = await apiRequestWithEgress("/api/run", {
        command: cmd,
        project: projectArg,
        model: state.model,
        options: mergedOpts,
        dry_run: dryRun,
      });
      syncResolvedProject(res.project);
      Object.assign(placeholder, {
        pending: false,
        text: res.reply,
        command: res.command,
        intent: res.intent,
        project: res.project,
        options: res.options,
        result: res.result,
        dry_run: res.dry_run,
        pending_write: res.pending_write,
        live_mode: Boolean(res.live_mode),
        pending_live_apply: Boolean(res.pending_live_apply),
        live_snapshot_id: res.live_snapshot_id || null,
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
      if (res.live_mode && res.pending_live_apply && forceDryRun !== true && state.yolo) {
        await applyLiveOpsToMessage(placeholder, firstBoardWithCanvasOps(res.result), {});
        toast("已实时应用到当前画布（支持 Ctrl+Z 撤销）", "ok");
      }
    } catch (err) {
      Object.assign(placeholder, { pending: false, error: err.message || String(err) });
    } finally {
      setBusy(false);
      saveState();
      renderTopbar();
      renderMessages();
    }
  }

  async function executeCompareReport(snapshotPath) {
    if (!state.project) return;
    const tab = activeTab();
    tab.messages.push({ role: "user", text: "生成「" + state.project.name + "」整改前后对比红线报告" });
    const placeholder = { role: "assistant", pending: true, text: "正在对比写回前快照与当前 PCB 生成双栏红线报告..." };
    tab.messages.push(placeholder);
    renderMessages();
    setBusy(true);
    try {
      const mergedOpts = Object.assign({}, paramsForCommand("report"), {
        compare_after: state.project.path,
      });
      const res = await apiRequestWithEgress("/api/run", {
        command: "report",
        project: snapshotPath,
        model: state.model,
        options: mergedOpts,
        dry_run: true,
      });
      Object.assign(placeholder, {
        pending: false,
        text: res.reply,
        command: "report",
        intent: res.intent,
        project: state.project.path,
        options: res.options,
        result: res.result,
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
    } catch (err) {
      Object.assign(placeholder, { pending: false, error: err.message || String(err) });
    } finally {
      setBusy(false);
      saveState();
      renderMessages();
    }
  }

  async function openReportViewer(rptRes) {
    try {
      await apiRequest("/api/reports/open", "POST", {
        report_id: rptRes.report_id || "",
        path: rptRes.out || "",
      });
    } catch (_) {
      if (rptRes.report_url) {
        const tok = manualToken || sessionToken;
        const sep = rptRes.report_url.indexOf("?") === -1 ? "?" : "&";
        const suffix = tok ? sep + "token=" + encodeURIComponent(tok) : "";
        const fullUrl = state.serverUrl.replace(/\/+$/, "") + rptRes.report_url + suffix;
        window.open(fullUrl, "_blank");
      }
    }
  }

  async function executeEvalModels(vendors) {
    if (busy) return;
    closePopover();
    const tab = activeTab();
    const label = vendors && vendors.length ? "实测大模型横评：" + vendors.join(", ") : "复跑全部已配置厂商 T6 横评实测";
    tab.messages.push({ role: "user", text: label });
    const placeholder = { role: "assistant", pending: true, text: "正在对已配置的大模型运行 8 项确定性横评任务（可能需要数十秒）..." };
    tab.messages.push(placeholder);
    renderTabs();
    renderMessages();
    setBusy(true);
    try {
      const res = await apiRequestWithEgress("/api/run", {
        command: "eval-models",
        options: Object.assign({ refresh: true }, vendors && vendors.length ? { vendors } : {}),
        dry_run: true,
      });
      Object.assign(placeholder, {
        pending: false,
        text: res.reply,
        command: "eval-models",
        intent: res.intent,
        result: res.result,
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
    } catch (err) {
      Object.assign(placeholder, { pending: false, error: err.message || String(err) });
    } finally {
      setBusy(false);
      saveState();
      renderMessages();
    }
  }

  async function executeAdvise(focus, buttonLabel) {
    if (busy) return;
    closePopover();
    const tab = activeTab();
    const usingLive = isLiveProject(state.project);
    const label = (state.project ? "为「" + state.project.name + "」" : "") + (buttonLabel || "生成整改方案");
    tab.messages.push({ role: "user", text: label });
    const placeholder = {
      role: "assistant",
      pending: true,
      text: usingLive ? "正在抓取当前画布实时快照并生成整改方案..." : "正在结合真实体检数据生成整改方案...",
    };
    tab.messages.push(placeholder);
    renderMessages();
    setBusy(true);
    try {
      let projectArg = state.project ? state.project.path : null;
      if (usingLive) {
        const snap = await captureAndUploadLiveSnapshot();
        projectArg = snap.project_ref;
      }
      const res = await apiRequestWithEgress("/api/advise", {
        project: projectArg,
        focus: focus || state.params.advise_focus || "M3",
        model: state.model,
      });
      Object.assign(placeholder, {
        pending: false,
        text: res.reply,
        command: "advise",
        intent: res.intent,
        project: res.project,
        result: res.result,
        live_mode: Boolean(res.live_mode),
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
    } catch (err) {
      Object.assign(placeholder, { pending: false, error: err.message || String(err) });
    } finally {
      setBusy(false);
      saveState();
      renderMessages();
    }
  }

  async function executeRecommendation(act) {
    if (!act) return;
    if (act.kind === "advise") {
      await executeAdvise(act.focus, act.button_label);
      return;
    }
    if (act.kind === "run" && act.command) {
      const forceDry = act.dry_run !== false;
      await executeDirect(act.command, forceDry, act.options || {});
    }
  }

  async function executeSequence(acts) {
    for (const act of acts || []) {
      await executeRecommendation(act);
    }
  }

  async function executeConfirmWrite(meta) {
    if (busy) return false;
    const tab = activeTab();
    const placeholder = { role: "assistant", pending: true, text: "正在安全写回并进行官方格式校验..." };
    tab.messages.push(placeholder);
    renderMessages();
    setBusy(true);
    try {
      const res = await apiRequestWithEgress("/api/run", {
        command: meta.command,
        project: meta.project || (state.project ? state.project.path : null),
        model: state.model,
        options: Object.assign({}, meta.options || {}, {
          execution_token: (meta.result && meta.result.execution_token) || meta.execution_token || null,
        }),
        dry_run: false,
      });
      meta.pending_write = false;
      Object.assign(placeholder, {
        pending: false,
        text: res.reply,
        command: res.command,
        intent: { source: "confirm" },
        project: res.project,
        options: res.options,
        result: res.result,
        dry_run: false,
        pending_write: false,
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
      return true;
    } catch (err) {
      Object.assign(placeholder, { pending: false, error: err.message || String(err) });
      return false;
    } finally {
      setBusy(false);
      saveState();
      renderMessages();
    }
  }

  function syncResolvedProject(resolvedPath) {
    if (!resolvedPath || String(resolvedPath).startsWith(LIVE_PROJECT_PREFIX)) return;
    const found = projectsCache.find((p) => p.path === resolvedPath);
    if (found) state.project = found;
  }

  function selectProject(p) {
    state.project = p;
    state.liveDefaultApplied = true;
    state.projectManuallyChosen = Boolean(p && !isLiveProject(p));
    saveState();
    renderTopbar();
    closePopover();
    if (p) toast("已切换工程：" + p.name, "ok");
  }

  async function addAndSelectProject(path) {
    const clean = (path || "").trim();
    if (!clean) return;
    try {
      const res = await apiRequest("/api/projects/add", "POST", { path: clean });
      if (res.project) {
        if (!projectsCache.some((x) => x.path === res.project.path)) projectsCache.unshift(res.project);
        selectProject(res.project);
      }
    } catch (err) {
      const tab = activeTab();
      tab.messages.push({ role: "assistant", error: err.message || String(err) });
      renderMessages();
    }
  }

  // ---- Popovers (slash / mention / model / params / projects / history) ----
  function closePopover() {
    popoverMode = null;
    acItems = [];
    acIndex = 0;
    dom.popover.classList.add("hidden");
    dom.popover.innerHTML = "";
  }

  function openPopover(mode, renderFn) {
    if (popoverMode === mode && mode !== "slash" && mode !== "mention") {
      closePopover();
      return;
    }
    popoverMode = mode;
    dom.popover.innerHTML = "";
    renderFn(dom.popover);
    dom.popover.classList.remove("hidden");
  }

  function renderAutocompleteList(mode, items, title) {
    acItems = items;
    acIndex = Math.min(acIndex, Math.max(0, items.length - 1));
    if (!items.length) { closePopover(); return; }
    openPopover(mode, (box) => {
      const hd = document.createElement("div");
      hd.className = "pop-title";
      hd.textContent = title;
      box.appendChild(hd);
      items.forEach((it, idx) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pop-item" + (idx === acIndex ? " selected" : "");
        const main = document.createElement("div");
        main.className = "pop-item-main";
        const nm = document.createElement("span");
        nm.className = "pop-item-name";
        nm.textContent = it.primary;
        const ds = document.createElement("span");
        ds.className = "pop-item-desc";
        ds.textContent = it.desc || "";
        main.appendChild(nm);
        main.appendChild(ds);
        btn.appendChild(main);
        if (it.tag) {
          const tg = document.createElement("span");
          tg.className = "badge accent";
          tg.textContent = it.tag;
          btn.appendChild(tg);
        }
        btn.addEventListener("mousedown", (e) => { e.preventDefault(); applyAutocomplete(it); });
        box.appendChild(btn);
      });
    });
  }

  function applyAutocomplete(item) {
    const val = dom.input.value;
    if (popoverMode === "slash") {
      dom.input.value = "/" + item.value + " ";
    } else if (popoverMode === "mention") {
      dom.input.value = val.replace(/@[^\s@]*$/, "@" + item.value + " ");
      if (item.project) selectProject(item.project);
    }
    closePopover();
    dom.input.focus();
  }

  function checkAutocomplete() {
    const val = dom.input.value;
    if (val.startsWith("/") && !val.includes(" ")) {
      const q = val.slice(1).toLowerCase();
      const hits = commandsCache
        .filter((c) => {
          const sl = (c.slash || c.title || c.name).toLowerCase();
          return sl.includes(q) || c.title.toLowerCase().includes(q) || c.name.includes(q);
        })
        .map((c) => {
          const sl = c.slash || c.title || c.name;
          return { primary: "/" + sl, desc: c.description, tag: c.tag, value: sl };
        });
      renderAutocompleteList("slash", hits, "快捷功能（Tab / Enter 选中）");
      return;
    }
    const m = val.match(/@([^\s@]*)$/);
    if (m) {
      const q = m[1].toLowerCase();
      const hits = projectsCache
        .filter((p) => p.name.toLowerCase().includes(q))
        .map((p) => ({
          primary: "@" + p.name,
          desc: p.path,
          tag: PROJECT_SOURCE_LABELS[p.source] || p.source,
          value: p.name,
          project: p,
        }));
      renderAutocompleteList("mention", hits, "选择本地工程");
      return;
    }
    if (popoverMode === "slash" || popoverMode === "mention") closePopover();
  }

  function openModelPopover() {
    openPopover("model", (box) => {
      const hd = document.createElement("div");
      hd.className = "pop-title";
      hd.textContent = "推理引擎 / 10 家 OpenAI 兼容预设（确定性测量始终由本地引擎完成）";
      box.appendChild(hd);
      const neverBtn = document.createElement("button");
      neverBtn.type = "button";
      neverBtn.className = "pop-item" + (state.neverAutoSwitchCloud !== false ? " selected" : "");
      const neverMain = document.createElement("div");
      neverMain.className = "pop-item-main";
      const neverName = document.createElement("span");
      neverName.className = "pop-item-name";
      neverName.textContent = "永不自动切换到云端模型";
      const neverDesc = document.createElement("span");
      neverDesc.className = "pop-item-desc";
      neverDesc.textContent = "默认开启：保存 Key 不切换引擎，首次出境先看清单确认";
      neverMain.appendChild(neverName);
      neverMain.appendChild(neverDesc);
      neverBtn.appendChild(neverMain);
      const neverTag = document.createElement("span");
      neverTag.className = "badge " + (state.neverAutoSwitchCloud !== false ? "ok" : "");
      neverTag.textContent = state.neverAutoSwitchCloud !== false ? "开" : "关";
      neverBtn.appendChild(neverTag);
      neverBtn.addEventListener("click", () => {
        state.neverAutoSwitchCloud = state.neverAutoSwitchCloud === false;
        saveState();
        closePopover();
        openModelPopover();
        toast(state.neverAutoSwitchCloud ? "已开启：永不自动切换到云端模型" : "已关闭永不自动切换（首次出境仍需确认）", "warn");
      });
      box.appendChild(neverBtn);
      modelsCache.forEach((m) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pop-item" + (m.id === state.model ? " selected" : "");
        const main = document.createElement("div");
        main.className = "pop-item-main";
        const nm = document.createElement("span");
        nm.className = "pop-item-name";
        nm.textContent = m.id === "rules"
          ? m.label + "（本地离线确定性）"
          : m.label + "（" + m.model + "）" + (m.recommended ? " · 案例推荐" : "");
        const ds = document.createElement("span");
        ds.className = "pop-item-desc";
        ds.textContent = m.configured
          ? (m.id === "rules" ? "已就绪" : (m.is_local ? "本地服务：" : "已就绪 · ") + (m.base_url || ""))
          : "点击右上角设置填写 " + (m.env || "");
        main.appendChild(nm);
        main.appendChild(ds);
        btn.appendChild(main);
        const tg = document.createElement("span");
        tg.className = "badge " + (m.configured ? "ok" : (m.recommended ? "accent" : ""));
        tg.textContent = m.id === state.model ? "当前" : (m.is_local && m.id !== "rules" ? "本地" : (m.configured ? "可用" : (m.recommended ? "推荐" : "未配 Key")));
        btn.appendChild(tg);
        btn.addEventListener("click", () => {
          state.model = m.id;
          state.modelManuallyChosen = true;
          saveState();
          renderTopbar();
          closePopover();
          toast("推理引擎：" + m.label, "ok");
        });
        box.appendChild(btn);
      });
    });
  }

  function openParamsPopover() {
    openPopover("params", (box) => {
      const hd = document.createElement("div");
      hd.className = "pop-title";
      hd.appendChild(document.createTextNode("M1–M5 默认参数配置"));
      const rst = document.createElement("button");
      rst.type = "button";
      rst.className = "ctl-accent";
      rst.textContent = "重置";
      rst.addEventListener("click", () => {
        state.params = { ...DEFAULT_PARAMS };
        saveState();
        renderTopbar();
        closePopover();
      });
      hd.appendChild(rst);
      box.appendChild(hd);

      const form = document.createElement("div");
      form.className = "pop-form";
      const numFields = [
        ["max_decouple_mm", "去耦电容最大距离 (mm)", 0.5],
        ["max_gnd_via_mm", "电容地过孔最大距离 (mm)", 0.5],
        ["max_skew_mm", "差分对允许线长差 (mm，留空=按协议)", 0.5],
        ["pad_margin_mil", "丝印距焊盘间距 (mil)", 0.5],
        ["board_margin_mil", "丝印距板框间距 (mil)", 1.0],
        ["pin_font_size_mil", "排针功能标脚字高 (mil)", 0.5],
      ];
      numFields.forEach(([key, label, step]) => {
        const row = document.createElement("label");
        row.className = "pop-field";
        row.textContent = label;
        const inp = document.createElement("input");
        inp.type = "number";
        inp.step = String(step);
        inp.value = state.params[key] == null ? "" : String(state.params[key]);
        if (key === "max_skew_mm") inp.placeholder = "按协议";
        inp.addEventListener("change", () => {
          if (key === "max_skew_mm" && inp.value.trim() === "") {
            state.params.max_skew_mm = null; state.params.max_skew_explicit = false;
            saveState(); renderTopbar(); return;
          }
          const v = Number(inp.value);
          if (Number.isFinite(v) && v >= 0) {
            state.params[key] = v;
            if (key === "max_skew_mm") state.params.max_skew_explicit = true;
            saveState(); renderTopbar();
          }
        });
        row.appendChild(inp);
        form.appendChild(row);
      });

      const focusRow = document.createElement("label");
      focusRow.className = "pop-field";
      focusRow.textContent = "AI 改板建议默认聚焦";
      const focusSel = document.createElement("select");
      [["M3", "M3 去耦"], ["M5", "M5 地平面"], ["M4", "M4 差分"], ["M2", "M2 直锐角"]].forEach(([val, txt]) => {
        const o = document.createElement("option");
        o.value = val;
        o.textContent = txt;
        focusSel.appendChild(o);
      });
      focusSel.value = state.params.advise_focus || "M3";
      focusSel.addEventListener("change", () => { state.params.advise_focus = focusSel.value; saveState(); renderTopbar(); });
      focusRow.appendChild(focusSel);
      form.appendChild(focusRow);

      const boolFields = [
        ["repack_all", "丝印全局重排全部位号（含原无冲突项）"],
        ["right_angle_only", "倒角仅处理直角拐点（跳过锐角）"],
      ];
      boolFields.forEach(([key, label]) => {
        const row = document.createElement("label");
        row.className = "pop-field";
        row.textContent = label;
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = Boolean(state.params[key]);
        cb.addEventListener("change", () => { state.params[key] = cb.checked; saveState(); renderTopbar(); });
        row.appendChild(cb);
        form.appendChild(row);
      });
      box.appendChild(form);
    });
  }

  function openProjectsPopover() {
    openPopover("projects", (box) => {
      const hd = document.createElement("div");
      hd.className = "pop-title";
      hd.appendChild(document.createTextNode("选择 .eprj3 工程"));
      const ref = document.createElement("button");
      ref.type = "button";
      ref.className = "ctl-accent";
      ref.textContent = "刷新";
      ref.addEventListener("click", async () => { await refreshMetadata(); closePopover(); openProjectsPopover(); });
      hd.appendChild(ref);
      box.appendChild(hd);

      projectsCache.forEach((p, idx) => {
        if (idx > 0 && isLiveProject(projectsCache[idx - 1]) && !isLiveProject(p)) {
          const div = document.createElement("div");
          div.className = "pop-divider";
          box.appendChild(div);
        }
        const live = isLiveProject(p);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pop-item" + (state.project && state.project.path === p.path ? " selected" : "");
        const main = document.createElement("div");
        main.className = "pop-item-main";
        const nm = document.createElement("span");
        nm.className = "pop-item-name";
        nm.textContent = live ? "⚡ " + p.name : p.name;
        const ds = document.createElement("span");
        ds.className = "pop-item-desc";
        ds.textContent = live
          ? ((p.activeProjectName ? p.activeProjectName + " · " + (p.activePcbName || "PCB") + " · " : "") + "全在线/本地通用，实时应用支持 Ctrl+Z 撤销")
          : p.path;
        main.appendChild(nm);
        main.appendChild(ds);
        btn.appendChild(main);
        const tg = document.createElement("span");
        tg.className = "badge" + (live ? " ok" : "");
        tg.textContent = PROJECT_SOURCE_LABELS[p.source] || p.source;
        btn.appendChild(tg);
        btn.addEventListener("click", () => selectProject(p));
        box.appendChild(btn);
      });

      const addRow = document.createElement("div");
      addRow.className = "pop-row-actions";
      const inp = document.createElement("input");
      inp.type = "text";
      inp.className = "pop-input";
      inp.placeholder = "粘贴本地 .eprj3 目录路径...";
      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "btn-primary-sm";
      addBtn.textContent = "添加";
      addBtn.addEventListener("click", () => addAndSelectProject(inp.value));
      inp.addEventListener("keydown", (e) => { if (e.key === "Enter") addAndSelectProject(inp.value); });
      addRow.appendChild(inp);
      addRow.appendChild(addBtn);

      const edaApi = getEda();
      if (edaApi && edaApi.sys_FileSystem && typeof edaApi.sys_FileSystem.openReadFolderPathDialog === "function") {
        const pickBtn = document.createElement("button");
        pickBtn.type = "button";
        pickBtn.className = "btn-secondary-sm";
        pickBtn.textContent = "浏览";
        pickBtn.addEventListener("click", async () => {
          try {
            const folder = await edaApi.sys_FileSystem.openReadFolderPathDialog();
            if (folder) await addAndSelectProject(folder);
          } catch (_) {}
        });
        addRow.appendChild(pickBtn);
      }
      box.appendChild(addRow);
    });
  }

  function openHistoryPopover() {
    openPopover("history", (box) => {
      const hd = document.createElement("div");
      hd.className = "pop-title";
      hd.appendChild(document.createTextNode("历史对话 (" + (state.history || []).length + ")"));
      if ((state.history || []).length) {
        const clr = document.createElement("button");
        clr.type = "button";
        clr.className = "ctl-accent";
        clr.textContent = "清空";
        clr.addEventListener("click", () => { state.history = []; saveState(); closePopover(); });
        hd.appendChild(clr);
      }
      box.appendChild(hd);
      if (!(state.history || []).length) {
        const empty = document.createElement("div");
        empty.className = "pop-item-desc";
        empty.style.padding = "8px";
        empty.textContent = "暂无已归档对话（点击清空对话图标会自动归档）。";
        box.appendChild(empty);
        return;
      }
      state.history.forEach((h) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pop-item";
        const main = document.createElement("div");
        main.className = "pop-item-main";
        const nm = document.createElement("span");
        nm.className = "pop-item-name";
        nm.textContent = h.title || "历史对话";
        const ds = document.createElement("span");
        ds.className = "pop-item-desc";
        ds.textContent = h.savedAt + " · " + (h.messages || []).length + " 条消息";
        main.appendChild(nm);
        main.appendChild(ds);
        btn.appendChild(main);
        btn.addEventListener("click", () => {
          const id = state.nextTabId++;
          state.tabs.push({ id, title: h.title, messages: h.messages });
          state.activeTabId = id;
          saveState();
          renderTabs();
          renderMessages();
          closePopover();
        });
        box.appendChild(btn);
      });
    });
  }

  // ---- Input & events ----
  function autoResizeInput() {
    dom.input.style.height = "auto";
    dom.input.style.height = Math.min(140, Math.max(40, dom.input.scrollHeight)) + "px";
  }

  dom.input.addEventListener("input", () => { autoResizeInput(); checkAutocomplete(); });
  dom.input.addEventListener("keydown", (e) => {
    if ((popoverMode === "slash" || popoverMode === "mention") && acItems.length) {
      if (e.key === "ArrowDown") { e.preventDefault(); acIndex = (acIndex + 1) % acItems.length; checkAutocomplete(); return; }
      if (e.key === "ArrowUp") { e.preventDefault(); acIndex = (acIndex - 1 + acItems.length) % acItems.length; checkAutocomplete(); return; }
      if (e.key === "Tab") { e.preventDefault(); applyAutocomplete(acItems[acIndex]); return; }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const item = acItems[acIndex];
        if (popoverMode === "slash" && dom.input.value.trim().toLowerCase() === "/" + item.value) {
          closePopover();
          sendChat(dom.input.value);
        } else {
          applyAutocomplete(item);
        }
        return;
      }
      if (e.key === "Escape") { e.preventDefault(); closePopover(); return; }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendChat(dom.input.value);
    }
  });

  $("btn-send").addEventListener("click", () => sendChat(dom.input.value));
  $("btn-status").addEventListener("click", () => {
    if (!connected) {
      startBridgeAndWait();
    } else {
      refreshMetadata();
    }
  });
  const startBridgeBtn = $("btn-start-bridge");
  if (startBridgeBtn) startBridgeBtn.addEventListener("click", () => startBridgeAndWait());
  const restartBridgeBtn = $("btn-restart-bridge");
  if (restartBridgeBtn) restartBridgeBtn.addEventListener("click", () => restartBridgeToLatest());
  const startBridgeDrawerBtn = $("btn-start-bridge-drawer");
  if (startBridgeDrawerBtn) startBridgeDrawerBtn.addEventListener("click", () => startBridgeAndWait());
  const stopBridgeDrawerBtn = $("btn-stop-bridge-drawer");
  if (stopBridgeDrawerBtn) stopBridgeDrawerBtn.addEventListener("click", () => stopBridgeFromUi());
  const retryBtn = $("btn-retry-conn");
  if (retryBtn) retryBtn.addEventListener("click", () => refreshMetadata());

  document.querySelectorAll(".btn-copy-cmd").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cmdText = btn.dataset.copy || "";
      if (navigator.clipboard && navigator.clipboard.writeText && cmdText) {
        navigator.clipboard.writeText(cmdText);
        const old = btn.textContent;
        btn.textContent = "已复制";
        toast("启动命令已复制到剪贴板", "ok");
        setTimeout(() => { btn.textContent = old; }, 1400);
      }
    });
  });

  $("btn-project-pill").addEventListener("click", () => openProjectsPopover());
  $("btn-folder").addEventListener("click", () => openProjectsPopover());
  $("btn-model").addEventListener("click", () => openModelPopover());
  $("btn-params").addEventListener("click", () => openParamsPopover());
  $("btn-history").addEventListener("click", () => openHistoryPopover());
  $("btn-t6").addEventListener("click", () => executeDirect("eval-models", true));
  $("btn-doctor").addEventListener("click", () => executeDirect("doctor", true));
  $("btn-settings").addEventListener("click", () => dom.settingsDrawer.classList.toggle("hidden"));
  $("btn-save-server").addEventListener("click", () => {
    const v = dom.serverInput.value.trim();
    if (v) {
      state.serverUrl = v;
      sessionToken = "";
      saveState();
      dom.settingsDrawer.classList.add("hidden");
      refreshMetadata();
    }
  });
  const btnSaveToken = $("btn-save-token");
  if (btnSaveToken && dom.sessionTokenInput) {
    btnSaveToken.addEventListener("click", () => {
      manualToken = dom.sessionTokenInput.value.trim();
      sessionToken = "";
      toast(manualToken ? "已应用手动会话令牌，正在重新连接..." : "已恢复自动安全握手，正在重新连接...");
      refreshMetadata();
    });
  }
  if (dom.vendorSelect) {
    dom.vendorSelect.addEventListener("change", () => syncVendorAdvancedInputs());
  }
  $("btn-save-key").addEventListener("click", async () => {
    const vendor = dom.vendorSelect ? dom.vendorSelect.value : "";
    const apiKey = dom.apiKeyInput ? dom.apiKeyInput.value.trim() : "";
    const modelName = dom.modelNameInput ? dom.modelNameInput.value.trim() : "";
    const baseUrl = dom.baseUrlInput ? dom.baseUrlInput.value.trim() : "";
    if (!vendor) return;
    const cur = modelsCache.find((m) => m.id === vendor);
    const payload = { vendor, model: modelName, base_url: baseUrl };
    if (apiKey || !(cur && cur.configured)) {
      payload.api_key = apiKey;
    }
    dom.keyStatusMsg.textContent = "正在保存到本机 .env...";
    try {
      const res = await apiRequest("/api/models/key", "POST", payload);
      dom.apiKeyInput.value = "";
      if (res.configured) {
        if (state.neverAutoSwitchCloud === false) {
          state.model = vendor;
          state.modelManuallyChosen = true;
          saveState();
          dom.keyStatusMsg.textContent = "已保存并切换到 " + vendor + "（" + (res.model || "") + "，仅存本机 .env）";
          toast("已保存 " + vendor + " 并切换为当前引擎", "ok");
        } else {
          // P1-12: saving a key is configuration, not consent; the
          // current engine stays as-is until manually selected, and
          // first egress still requires manifest confirmation.
          dom.keyStatusMsg.textContent = "已保存 " + vendor + " 配置（未自动切换引擎；手动选择后首次出境需确认清单）";
          toast("已保存 " + vendor + " 配置，未自动切换引擎", "ok");
        }
      } else {
        if (state.model === vendor) { state.model = "rules"; saveState(); }
        dom.keyStatusMsg.textContent = "已更新 " + vendor + " 配置（尚未填写 API Key）";
        toast("已更新 " + vendor + " 配置（尚未填写 Key）", "warn");
      }
      await refreshMetadata();
    } catch (err) {
      dom.keyStatusMsg.textContent = "保存失败：" + (err.message || String(err));
      toast("保存失败：" + (err.message || String(err)), "err");
    }
  });
  const btnClearKey = $("btn-clear-key");
  if (btnClearKey) {
    btnClearKey.addEventListener("click", async () => {
      const vendor = dom.vendorSelect ? dom.vendorSelect.value : "";
      if (!vendor) return;
      dom.keyStatusMsg.textContent = "正在清除 " + vendor + " 配置...";
      try {
        await apiRequest("/api/models/key", "POST", { vendor, api_key: "", model: "", base_url: "" });
        dom.apiKeyInput.value = "";
        if (dom.modelNameInput) dom.modelNameInput.value = "";
        if (dom.baseUrlInput) dom.baseUrlInput.value = "";
        if (state.model === vendor) { state.model = "rules"; saveState(); }
        dom.keyStatusMsg.textContent = "已清除 " + vendor + " 的 API Key 与自定义项";
        toast("已清除 " + vendor + " 配置", "ok");
        await refreshMetadata();
      } catch (err) {
        dom.keyStatusMsg.textContent = "清除失败：" + (err.message || String(err));
        toast("清除失败：" + (err.message || String(err)), "err");
      }
    });
  }
  const btnTestKey = $("btn-test-key");
  if (btnTestKey) {
    btnTestKey.addEventListener("click", async () => {
      const vendor = dom.vendorSelect ? dom.vendorSelect.value : "";
      if (!vendor) return;
      dom.keyStatusMsg.textContent = "正在测试 " + vendor + " 连通性...";
      btnTestKey.disabled = true;
      try {
        const res = await apiRequestWithEgress("/api/models/test", { vendor });
        if (res.egress_rejected) {
          dom.keyStatusMsg.textContent = "已拒绝出境确认，未发送连通性测试请求";
          return;
        }
        dom.keyStatusMsg.textContent = "✓ " + res.vendor + " (" + res.model + ") 连通正常 · " + res.latency_ms + " ms";
        toast(res.vendor + " 连通正常 · " + res.latency_ms + " ms", "ok");
      } catch (err) {
        dom.keyStatusMsg.textContent = "✗ 测试失败：" + (err.message || String(err));
        toast("连通性测试失败", "err");
      } finally {
        btnTestKey.disabled = false;
      }
    });
  }
  $("btn-theme").addEventListener("click", () => {
    state.theme = state.theme === "dark" ? "light" : "dark";
    saveState();
    renderTopbar();
  });
  if (dom.btnPushStudio) {
    dom.btnPushStudio.addEventListener("click", () => {
      pushCurrentCanvasToStudio();
    });
  }

  dom.toggleYolo.addEventListener("change", () => {
    state.yolo = dom.toggleYolo.checked;
    saveState();
    const live = isLiveProject(state.project);
    toast(
      live
        ? (state.yolo ? "已开启直接应用画布（支持 Ctrl+Z 撤销）" : "已关闭直接应用，修改画布前先预览确认")
        : (state.yolo ? "已开启直接写回（仍自动备份 + 格式校验）" : "已关闭直接写回，写回前先预览确认"),
      state.yolo ? "warn" : ""
    );
  });

  $("btn-new-tab").addEventListener("click", () => {
    const id = state.nextTabId++;
    state.tabs.push({ id, title: "对话 " + id, messages: [] });
    if (state.tabs.length > 8) state.tabs.shift();
    state.activeTabId = id;
    saveState();
    renderTabs();
    renderMessages();
  });

  $("btn-clear-chat").addEventListener("click", () => {
    const tab = activeTab();
    if (tab.messages.length) {
      state.history.unshift({
        title: tab.title,
        savedAt: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
        messages: tab.messages.slice(),
      });
      tab.messages = [];
      tab.title = "对话 " + tab.id;
      saveState();
      renderTabs();
      renderMessages();
      toast("对话已归档到历史记录");
    }
  });

  document.querySelectorAll(".quick-chip, .quick-pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => executeDirect(btn.dataset.cmd, false));
  });

  document.addEventListener("click", (e) => {
    if (!popoverMode) return;
    if (dom.popover.contains(e.target)) return;
    if (e.target.closest("#btn-model, #btn-params, #btn-folder, #btn-project-pill, #btn-history, #input")) return;
    closePopover();
  });

  // ---- Native window: drag to move, edges to resize (driven by eda.sys_IFrame.modifyIFrame) ----
  const WINDOW_ID = "lp_v08_workbench";
  const WINDOW_ID_CANDIDATES = [WINDOW_ID, "7c4e8a2f1d9b4e30a6f5c2d8b1e490a3." + WINDOW_ID];
  const WINDOW_GEOMETRY_KEY = "lp_v08_window_geometry";
  const MIN_WINDOW_WIDTH = 420;
  const MIN_WINDOW_HEIGHT = 360;
  let winApi = null;
  let winGeom = null;
  let windowId = WINDOW_ID;
  let lastApplyOk = true;

  function clampNumber(value, min, max, fallback) {
    const num = Number(value);
    if (!Number.isFinite(num)) return fallback;
    return Math.round(Math.min(max, Math.max(min, num)));
  }

  function resolveWindowApi() {
    const candidates = [];
    try { if (window.eda) candidates.push(window.eda); } catch (_) {}
    try {
      if (window.parent && window.parent !== window && window.parent.eda) candidates.push(window.parent.eda);
    } catch (_) {}
    for (const api of candidates) {
      try {
        if (api && api.sys_IFrame && typeof api.sys_IFrame.modifyIFrame === "function") return api;
      } catch (_) {}
    }
    return null;
  }

  function viewportSize() {
    try {
      const size = winApi.sys_Window.getViewportSize();
      if (size && size.width > 0 && size.height > 0) return size;
    } catch (_) {}
    return { width: window.innerWidth, height: window.innerHeight };
  }

  function defaultWindowGeometry(vw, vh) {
    const width = Math.min(860, Math.max(620, Math.round(vw * 0.56)));
    const height = Math.min(760, Math.max(540, Math.round(vh * 0.78)));
    return {
      x: Math.max(0, Math.round((vw - width) / 2)),
      y: Math.max(0, Math.round((vh - height) / 2)),
      width: width,
      height: height,
    };
  }

  // Window-size bug (user report 2026-12-10): getExtensionUserConfig is
  // ASYNC — it must be awaited. Called without await, the returned
  // Promise is truthy and typeof "object", so saved.width is undefined
  // and this always fell back to the default geometry; the localStorage
  // fallback below was unreachable for the same reason.
  async function readWindowGeometry() {
    const vp = viewportSize();
    const base = defaultWindowGeometry(vp.width, vp.height);
    let saved = null;
    try {
      saved = await winApi.sys_Storage.getExtensionUserConfig(WINDOW_GEOMETRY_KEY);
    } catch (_) {}
    if (!saved) {
      try {
        saved = JSON.parse(localStorage.getItem(WINDOW_GEOMETRY_KEY) || "null");
      } catch (_) {}
    }
    if (!saved || typeof saved !== "object") return base;
    const width = clampNumber(saved.width, MIN_WINDOW_WIDTH, vp.width, base.width);
    const height = clampNumber(saved.height, MIN_WINDOW_HEIGHT, vp.height, base.height);
    return {
      x: clampNumber(saved.x, 0, Math.max(0, vp.width - width), base.x),
      y: clampNumber(saved.y, 0, Math.max(0, vp.height - height), base.y),
      width: width,
      height: height,
    };
  }

  let persistTimer = null;
  function flushWindowGeometry() {
    if (!winGeom) return;
    clearTimeout(persistTimer);
    persistTimer = null;
    try {
      const res = winApi.sys_Storage.setExtensionUserConfig(WINDOW_GEOMETRY_KEY, winGeom);
      if (res && typeof res.catch === "function") res.catch(() => {});
    } catch (_) {}
    try {
      localStorage.setItem(WINDOW_GEOMETRY_KEY, JSON.stringify(winGeom));
    } catch (_) {}
  }
  function persistWindowGeometry() {
    clearTimeout(persistTimer);
    persistTimer = setTimeout(flushWindowGeometry, 350);
  }

  let applyPending = false;
  function applyWindowGeometry(next) {
    winGeom = next;
    if (applyPending) return;
    applyPending = true;
    requestAnimationFrame(() => {
      applyPending = false;
      try {
        const res = winApi.sys_IFrame.modifyIFrame(windowId, {
          x: winGeom.x,
          y: winGeom.y,
          width: winGeom.width,
          height: winGeom.height,
        });
        if (res && typeof res.then === "function") {
          res.then(
            (ok) => {
              lastApplyOk = ok !== false;
              if (!lastApplyOk) reportWindowFailure();
            },
            () => {
              lastApplyOk = false;
              reportWindowFailure();
            }
          );
        }
      } catch (_) {
        lastApplyOk = false;
        reportWindowFailure();
      }
    });
  }

  let failureReported = false;
  function reportWindowFailure() {
    if (failureReported) return;
    failureReported = true;
    toast("窗口调整未生效：当前 EDA 环境不支持 modifyIFrame（需 v4.1.102+）", "warn");
  }

  function beginWindowGesture(event, mode) {
    if (!winGeom || event.button !== 0) return;
    const origin = { sx: event.screenX, sy: event.screenY, geom: Object.assign({}, winGeom) };
    const target = event.currentTarget;
    try { target.setPointerCapture(event.pointerId); } catch (_) {}
    document.body.classList.add("win-gesture");

    const onMove = (ev) => {
      const dx = ev.screenX - origin.sx;
      const dy = ev.screenY - origin.sy;
      const vp = viewportSize();
      const next = Object.assign({}, origin.geom);
      if (mode === "move") {
        next.x = clampNumber(origin.geom.x + dx, 0, Math.max(0, vp.width - next.width), origin.geom.x);
        next.y = clampNumber(origin.geom.y + dy, 0, Math.max(0, vp.height - next.height), origin.geom.y);
      } else {
        if (mode.indexOf("e") >= 0) {
          next.width = clampNumber(origin.geom.width + dx, MIN_WINDOW_WIDTH, vp.width, origin.geom.width);
        }
        if (mode.indexOf("s") >= 0) {
          next.height = clampNumber(origin.geom.height + dy, MIN_WINDOW_HEIGHT, vp.height, origin.geom.height);
        }
      }
      applyWindowGeometry(next);
    };

    const onEnd = () => {
      target.removeEventListener("pointermove", onMove);
      target.removeEventListener("pointerup", onEnd);
      target.removeEventListener("pointercancel", onEnd);
      document.body.classList.remove("win-gesture");
      persistWindowGeometry();
    };

    target.addEventListener("pointermove", onMove);
    target.addEventListener("pointerup", onEnd);
    target.addEventListener("pointercancel", onEnd);
    event.preventDefault();
  }

  async function initWindowControls() {
    winApi = resolveWindowApi();
    if (!winApi) return;
    let resolved = false;
    for (const candidate of WINDOW_ID_CANDIDATES) {
      try {
        const ok = await winApi.sys_IFrame.modifyIFrame(candidate, {});
        if (ok) {
          windowId = candidate;
          resolved = true;
          break;
        }
      } catch (_) {}
    }
    if (!resolved) {
      winApi = null;
      return;
    }
    winGeom = await readWindowGeometry();

    const topbar = document.querySelector(".topbar");
    const tabbar = document.querySelector(".tabbar");
    [topbar, tabbar].forEach((surface) => {
      if (!surface) return;
      surface.addEventListener("pointerdown", (e) => {
        if (e.target.closest("button, input, select, textarea, a")) return;
        beginWindowGesture(e, "move");
      });
    });

    const dock = document.querySelector(".dock");
    [
      { cls: "win-handle win-handle-e", mode: "e" },
      { cls: "win-handle win-handle-s", mode: "s" },
      { cls: "win-handle win-handle-se", mode: "se" },
    ].forEach((item) => {
      const node = document.createElement("div");
      node.className = item.cls;
      node.setAttribute("aria-hidden", "true");
      document.body.appendChild(node);
      node.addEventListener("pointerdown", (e) => beginWindowGesture(e, item.mode));
    });

    const edgeHandle = document.querySelector(".win-handle-e");
    const syncHandles = () => {
      if (edgeHandle && dock) edgeHandle.style.height = Math.max(120, dock.offsetHeight) + "px";
    };
    syncHandles();

    window.addEventListener("resize", () => {
      syncHandles();
      const width = window.innerWidth;
      const height = window.innerHeight;
      if (width < MIN_WINDOW_WIDTH || height < MIN_WINDOW_HEIGHT) return;
      if (Math.abs(width - winGeom.width) < 2 && Math.abs(height - winGeom.height) < 2) return;
      const vp = viewportSize();
      const maximized = width >= vp.width - 8;
      winGeom = {
        x: maximized ? 0 : winGeom.x,
        y: maximized ? 0 : winGeom.y,
        width: width,
        height: height,
      };
      persistWindowGeometry();
    });
  }

  // ---- Bootstrap ----
  async function init() {
    const edaApi = getEda();
    if (edaApi && edaApi.sys_Window && typeof edaApi.sys_Window.getCurrentTheme === "function") {
      try {
        const t = await edaApi.sys_Window.getCurrentTheme();
        if (t === "light" || t === "dark") state.theme = t;
      } catch (_) {}
    }
    renderTopbar();
    renderTabs();
    renderMessages();
    // LC-14: warn before closing mid-apply. A group already begun
    // in EDA cannot be cancelled from here, and its outcome would
    // be unknown (STATE_UNKNOWN) rather than cleanly rolled back.
    // R2-18: also warn when a board is frozen in STATE_UNKNOWN — closing
    // would drop the in-memory replay registry with it.
    window.addEventListener("beforeunload", (e) => {
      stopLiveLinkPoller();
      // Persist the last size immediately: the debounced persist above
      // may not have fired yet if the user resized right before closing.
      flushWindowGeometry();
      if (busy || liveFrozenPcbs.size > 0) {
        e.preventDefault();
        e.returnValue = busy
          ? "正在应用画布修改，关闭将导致状态未知。"
          : "有板处于未知态未解除，关闭前请先对账。";
      }
    });
    initWindowControls().catch(() => {});
    document
      .querySelectorAll("#quick-grid .quick-chip, .welcome-secondary .quick-pill-btn, .welcome-tip")
      .forEach((node, idx) => reveal(node, idx));
    await refreshMetadata();
  }

  init();
})();

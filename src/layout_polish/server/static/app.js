/* LayoutPolish Agent v0.8 — Claudian Interactive Bridge Controller */
(function () {
  "use strict";

  const STORAGE_KEY = "layout_polish_bridge_v08";
  const DEFAULT_PORT = Number(window.__LP_DEFAULT_PORT__ || 8765);
  const TOKEN_HEADER = "X-LayoutPolish-Token";
  const CLIENT_HEADER = "X-LayoutPolish-Client";
  const TOKEN_STORAGE_KEY = "lp_v08_session_token";
  const PUBLIC_API_PATHS = new Set(["/api/health", "/api/auth/handshake"]);
  const DEFAULT_PARAMS = {
    max_decouple_mm: 5.0,
    max_gnd_via_mm: 3.0,
    max_skew_mm: 2.0,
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
    "eda-session": "当前打开",
    recent: "最近添加",
    samples: "内置示例",
  };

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
      if (!Array.isArray(merged.tabs) || !merged.tabs.length) merged.tabs = base.tabs;
      if (!merged.tabs.some((t) => t.id === merged.activeTabId)) merged.activeTabId = merged.tabs[0].id;
      return merged;
    } catch (_) {
      return base;
    }
  }

  const state = loadState();
  let connected = false;
  let startingBridge = false;
  let busy = false;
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
    btnSend: $("btn-send"),
    toasts: $("toasts"),
  };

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

  function setConnectionState(isConn, versionText) {
    connected = isConn;
    if (isConn) {
      dom.statusDot.className = "status-dot ok";
      dom.statusLabel.textContent = versionText ? "已连接 v" + versionText : "已连接";
      if (dom.statusPill) dom.statusPill.title = "本地桥接运行中（点击刷新状态）";
      if (dom.offlineGuide) dom.offlineGuide.classList.add("hidden");
    } else {
      dom.statusDot.className = "status-dot err";
      dom.statusLabel.textContent = "未连接 · 点击启动";
      if (dom.statusPill) dom.statusPill.title = "本地桥接未启动，点击一键启动";
      if (dom.offlineGuide) dom.offlineGuide.classList.remove("hidden");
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

  async function detectActiveEdaProjectName() {
    const edaApi = getEda();
    if (!edaApi || !edaApi.dmt_Project || typeof edaApi.dmt_Project.getCurrentProjectInfo !== "function") {
      return null;
    }
    try {
      const info = await edaApi.dmt_Project.getCurrentProjectInfo();
      return info ? (info.friendlyName || info.name || null) : null;
    } catch (_) {
      return null;
    }
  }

  // ---- Connection & metadata bootstrap ----
  async function refreshMetadata() {
    dom.statusDot.className = "status-dot";
    dom.statusLabel.textContent = "探测桥接...";
    try {
      const health = await apiRequest("/api/health", "GET");
      setConnectionState(Boolean(health.ok), health.version || "");
      await ensureSessionToken(false);
      const [cmdRes, modRes, projRes, activeEdaName] = await Promise.all([
        apiRequest("/api/commands", "GET"),
        apiRequest("/api/models", "GET"),
        apiRequest("/api/projects", "GET"),
        detectActiveEdaProjectName(),
      ]);
      commandsCache = cmdRes.commands || [];
      modelsCache = modRes.models || modelsCache;
      projectsCache = projRes.projects || [];
      const recVendor = modRes.recommended_vendor || "Google-Gemini";
      const recModel = modelsCache.find((m) => m.id === recVendor && m.configured);
      if (state.model === "rules" && !state.modelManuallyChosen && recModel) {
        state.model = recModel.id;
        saveState();
      }
      populateVendorSelect();
      if (projectsCache.length) {
        const cur = state.project;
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
          state.project = byLiveSession || byEdaName || projectsCache[0];
          saveState();
        }
      }
      renderTopbar();
    } catch (_) {
      setConnectionState(false, "");
    }
  }

  function syncVendorAdvancedInputs() {
    if (!dom.vendorSelect) return;
    const cur = modelsCache.find((m) => m.id === dom.vendorSelect.value);
    if (!cur) return;
    if (dom.modelNameInput) {
      dom.modelNameInput.placeholder = "默认 " + (cur.default_model || cur.model || "");
      dom.modelNameInput.value = cur.model && cur.default_model && cur.model !== cur.default_model ? cur.model : "";
    }
    if (dom.baseUrlInput) {
      dom.baseUrlInput.placeholder = cur.default_base_url || cur.base_url || "接口地址 Base URL（可选）";
      dom.baseUrlInput.value = cur.base_url && cur.default_base_url && cur.base_url !== cur.default_base_url ? cur.base_url : "";
    }
    if (dom.apiKeyInput) {
      if (cur.is_local) {
        dom.apiKeyInput.placeholder = "本地 Ollama 无需填写 Key（可直接点击「测试」）";
      } else {
        dom.apiKeyInput.placeholder = cur.configured
          ? "已配置 Key（留空保存保留原 Key，或填新 Key 覆盖）"
          : "粘贴 " + (cur.env || "API Key");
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
    } else if (Array.from(dom.vendorSelect.options).some((o) => o.value === "Google-Gemini")) {
      dom.vendorSelect.value = "Google-Gemini";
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
    dom.projectPillName.textContent = p ? p.name : "未选工程";
    dom.projectPill.classList.toggle("active", Boolean(p));
    dom.projectPill.title = p ? p.path : "点击选择当前 .eprj3 工程";
    dom.btnFolder.classList.toggle("has-project", Boolean(p));

    const m = modelsCache.find((x) => x.id === state.model);
    dom.modelLabel.textContent = m ? m.label : state.model;
    dom.toggleYolo.checked = Boolean(state.yolo);

    const isCustom = Object.keys(DEFAULT_PARAMS).some((k) => state.params[k] !== DEFAULT_PARAMS[k]);
    dom.paramsLabel.textContent = isCustom ? "自定义" : "标准";
    document.documentElement.setAttribute("data-theme", state.theme || "dark");
    dom.serverInput.value = state.serverUrl;
    dom.welcomeTip.textContent = p
      ? "当前工程：" + p.name + " · 点击上方快捷功能或输入 / 选择"
      : "点击下方文件夹选择工程，或输入 / 选择功能";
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
      quickRun: (cmd, forceDry) => executeDirect(cmd, forceDry !== undefined ? forceDry : true),
      runRecommendation: (act) => executeRecommendation(act),
      runSequence: (acts) => executeSequence(acts),
      confirmWrite: (meta) => executeConfirmWrite(meta),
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

  async function sendChat(text) {
    const trimmed = text.trim();
    if (!trimmed || busy) return;
    closePopover();
    const tab = activeTab();
    if (!tab.messages.length) tab.title = trimmed.slice(0, 18);
    tab.messages.push({ role: "user", text: trimmed });
    const placeholder = { role: "assistant", pending: true, text: "正在分析并执行..." };
    tab.messages.push(placeholder);
    dom.input.value = "";
    autoResizeInput();
    renderTabs();
    renderMessages();
    setBusy(true);

    try {
      const res = await apiRequest("/api/chat", "POST", {
        message: trimmed,
        project: state.project ? state.project.path : null,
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
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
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
    const actionPrefix = forceDryRun === true && writes ? "预览" : "执行";
    const label = needsProj && state.project
      ? actionPrefix + "「" + state.project.name + "」的" + title
      : actionPrefix + "：" + title;
    if (!tab.messages.length) tab.title = title;
    tab.messages.push({ role: "user", text: label });
    const placeholder = { role: "assistant", pending: true, text: "正在" + actionPrefix + "「" + title + "」..." };
    tab.messages.push(placeholder);
    renderTabs();
    renderMessages();
    setBusy(true);

    try {
      const mergedOpts = Object.assign({}, paramsForCommand(cmd), customOptions || {});
      const res = await apiRequest("/api/run", "POST", {
        command: cmd,
        project: state.project ? state.project.path : null,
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
        elapsed_ms: res.elapsed_ms,
        notices: res.notices || [],
      });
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
      const res = await apiRequest("/api/run", "POST", {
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
      const res = await apiRequest("/api/run", "POST", {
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
    const label = (state.project ? "为「" + state.project.name + "」" : "") + (buttonLabel || "生成整改方案");
    tab.messages.push({ role: "user", text: label });
    const placeholder = { role: "assistant", pending: true, text: "正在结合真实体检数据生成整改方案..." };
    tab.messages.push(placeholder);
    renderMessages();
    setBusy(true);
    try {
      const res = await apiRequest("/api/advise", "POST", {
        project: state.project ? state.project.path : null,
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
      const res = await apiRequest("/api/run", "POST", {
        command: meta.command,
        project: meta.project || (state.project ? state.project.path : null),
        model: state.model,
        options: meta.options || {},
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
    if (!resolvedPath) return;
    const found = projectsCache.find((p) => p.path === resolvedPath);
    if (found) state.project = found;
  }

  function selectProject(p) {
    state.project = p;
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
      hd.textContent = "推理引擎 / 12 家 OpenAI 兼容预设（确定性测量始终由本地引擎完成）";
      box.appendChild(hd);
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
        ["max_skew_mm", "差分对允许线长差 (mm)", 0.5],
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
        inp.value = String(state.params[key]);
        inp.addEventListener("change", () => {
          const v = Number(inp.value);
          if (Number.isFinite(v) && v >= 0) { state.params[key] = v; saveState(); renderTopbar(); }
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

      projectsCache.forEach((p) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "pop-item" + (state.project && state.project.path === p.path ? " selected" : "");
        const main = document.createElement("div");
        main.className = "pop-item-main";
        const nm = document.createElement("span");
        nm.className = "pop-item-name";
        nm.textContent = p.name;
        const ds = document.createElement("span");
        ds.className = "pop-item-desc";
        ds.textContent = p.path;
        main.appendChild(nm);
        main.appendChild(ds);
        btn.appendChild(main);
        const tg = document.createElement("span");
        tg.className = "badge";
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
        state.model = vendor;
        state.modelManuallyChosen = true;
        saveState();
        dom.keyStatusMsg.textContent = "已保存并切换到 " + vendor + "（" + (res.model || "") + "，仅存本机 .env）";
        toast("已保存 " + vendor + " 并切换为当前引擎", "ok");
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
        const res = await apiRequest("/api/models/test", "POST", { vendor });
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
  dom.toggleYolo.addEventListener("change", () => {
    state.yolo = dom.toggleYolo.checked;
    saveState();
    toast(
      state.yolo ? "已开启直接写回（仍自动备份 + 格式校验）" : "已关闭直接写回，写回前先预览确认",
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

  function readWindowGeometry() {
    const vp = viewportSize();
    const base = defaultWindowGeometry(vp.width, vp.height);
    let saved = null;
    try {
      saved = winApi.sys_Storage.getExtensionUserConfig(WINDOW_GEOMETRY_KEY);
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
  function persistWindowGeometry() {
    clearTimeout(persistTimer);
    persistTimer = setTimeout(() => {
      try {
        const res = winApi.sys_Storage.setExtensionUserConfig(WINDOW_GEOMETRY_KEY, winGeom);
        if (res && typeof res.catch === "function") res.catch(() => {});
      } catch (_) {}
      try {
        localStorage.setItem(WINDOW_GEOMETRY_KEY, JSON.stringify(winGeom));
      } catch (_) {}
    }, 350);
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
    winGeom = readWindowGeometry();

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
    initWindowControls().catch(() => {});
    document
      .querySelectorAll("#quick-grid .quick-chip, .welcome-secondary .quick-pill-btn, .welcome-tip")
      .forEach((node, idx) => reveal(node, idx));
    await refreshMetadata();
  }

  init();
})();

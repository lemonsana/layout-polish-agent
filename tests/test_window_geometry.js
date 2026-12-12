"use strict";
/* Window-size persistence regression tests (user report 2026-12-10:
 * the workbench reopens at the fixed default size after the user resized
 * it smaller; collapse/re-expand also loses the size).
 *
 * Drives the REAL shipped geometry code from all three copies with fake
 * EDA storage / DOM:
 *   extensions/layout-polish-eext/dist/index.js   (extension host side)
 *   src/layout_polish/server/static/app.js        (Studio side, source of truth)
 *   extensions/layout-polish-eext/iframe/index.html (inlined from app.js)
 *
 * Root cause under test: `eda.sys_Storage.getExtensionUserConfig` is
 * ASYNC (awaited everywhere else, e.g. the token read), but
 * `readWindowGeometry` called it WITHOUT await. A Promise is truthy and
 * `typeof === "object"`, so `saved.width` was `undefined` and the code
 * always fell back to the default geometry; the host side then wrote
 * that default back to storage, destroying any persisted user size.
 *
 * Run: `node tests/test_window_geometry.js` — exits 0 on pass, 1 on fail.
 */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..");
const DIST = fs.readFileSync(
  path.join(ROOT, "extensions/layout-polish-eext/dist/index.js"),
  "utf8"
);
const APP = fs.readFileSync(
  path.join(ROOT, "src/layout_polish/server/static/app.js"),
  "utf8"
);
const IFRAME = fs.readFileSync(
  path.join(ROOT, "extensions/layout-polish-eext/iframe/index.html"),
  "utf8"
);

const KEY = "lp_v08_window_geometry";
const SAVED_SMALL = { x: 100, y: 80, width: 500, height: 420 };
const VIEWPORT = { width: 1366, height: 840 };

let failures = [];
function check(name, cond, detail) {
  if (cond) {
    console.log("  ok - " + name);
  } else {
    failures.push(name + (detail ? " :: " + detail : ""));
    console.log("  FAIL - " + name + (detail ? " :: " + detail : ""));
  }
}
function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

// Brace-matched function extractor (mirrors
// tests/extract_live_apply_fix3.py, but in JS so this file stays
// self-contained). Skips strings / template literals / comments.
function extractFn(src, pattern) {
  const m = pattern.exec(src);
  if (!m) throw new Error("pattern not found: " + pattern);
  let i = src.indexOf("{", m.index);
  let depth = 0;
  let j = i;
  let state = "code";
  while (j < src.length) {
    const c = src[j];
    const nxt = src[j + 1] || "";
    if (state === "code") {
      if (c === "/" && nxt === "/") { state = "line_comment"; j += 2; continue; }
      if (c === "/" && nxt === "*") { state = "block_comment"; j += 2; continue; }
      if (c === "'") state = "sq";
      else if (c === '"') state = "dq";
      else if (c === "`") state = "tpl";
      else if (c === "{") depth += 1;
      else if (c === "}") {
        depth -= 1;
        if (depth === 0) return src.slice(m.index, j + 1);
      }
    } else if (state === "line_comment") {
      if (c === "\n") state = "code";
    } else if (state === "block_comment") {
      if (c === "*" && nxt === "/") { state = "code"; j += 2; continue; }
    } else if (state === "sq" || state === "dq") {
      if (c === "\\") { j += 2; continue; }
      if ((state === "sq" && c === "'") || (state === "dq" && c === '"')) state = "code";
    } else if (state === "tpl") {
      if (c === "\\") { j += 2; continue; }
      if (c === "`") state = "code";
      else if (c === "$" && nxt === "{") { depth += 1; j += 2; continue; }
    }
    j += 1;
  }
  throw new Error("unbalanced braces for " + pattern);
}

function geometryBlock(src) {
  const start = src.indexOf("// ---- Native window");
  const end = src.indexOf("// ---- Bootstrap ----", start);
  if (start < 0 || end < 0) throw new Error("geometry block markers not found");
  return src.slice(start, end);
}

// ---------------------------------------------------------------- dist ---
async function testDist() {
  console.log("dist/index.js (extension host side):");
  const constLines = [...DIST.matchAll(
    /var (WORKBENCH_ID|WINDOW_GEOMETRY_KEY|MIN_WINDOW_WIDTH|MIN_WINDOW_HEIGHT) = [^;]+;/g
  )].map((m) => m[0]).join("\n");
  const fns = [
    "clampNumber",
    "defaultWindowGeometry",
    "readViewportSize",
    "readWindowGeometry",
    "openOrShowPopup",
  ].map((name) => extractFn(DIST, new RegExp("(?:async\\s+)?function " + name + "\\("))).join("\n");

  function runCase(store, opened) {
    const eda = {
      sys_Storage: {
        getExtensionUserConfig: async (k) => (k in store ? store[k] : null),
        setExtensionUserConfig: async (k, v) => { store[k] = v; return true; },
      },
      sys_Window: { getViewportSize: () => ({ ...VIEWPORT }) },
      sys_IFrame: {
        showIFrame: async () => true,
        openIFrame: async (...args) => { opened.push(args); return true; },
        hideIFrame: async () => true,
      },
    };
    const ctx = vm.createContext({
      eda,
      console,
      setTimeout,
      clearTimeout,
      registerLiveRpcServices: () => {},
      handshakeBridgeToken: async () => true,
      startLiveLinkPoller: () => {},
      stopLiveLinkPoller: () => {},
      startLiveSyncPoller: () => {},
      stopLiveSyncPoller: () => {},
      toast: () => {},
      errMsg: (e) => String(e && e.message ? e.message : e),
    });
    const script = constLines + "\nvar isOpen = false;\nvar isVisible = false;\n" + fns;
    vm.runInContext(script, ctx);
    return ctx;
  }

  // 1. async read restores a saved small geometry from a Promise store.
  {
    const store = { [KEY]: { ...SAVED_SMALL } };
    const ctx = runCase(store, []);
    check(
      "readWindowGeometry is async",
      ctx.readWindowGeometry.constructor.name === "AsyncFunction",
      "got " + ctx.readWindowGeometry.constructor.name
    );
    const g = await ctx.readWindowGeometry(VIEWPORT.width, VIEWPORT.height);
    check(
      "async read restores saved small geometry",
      g.width === 500 && g.height === 420 && g.x === 100 && g.y === 80,
      JSON.stringify(g)
    );
  }

  // 2. empty store -> default geometry.
  {
    const ctx = runCase({}, []);
    const g = await ctx.readWindowGeometry(VIEWPORT.width, VIEWPORT.height);
    const base = ctx.defaultWindowGeometry(VIEWPORT.width, VIEWPORT.height);
    check("empty store falls back to default", JSON.stringify(g) === JSON.stringify(base));
  }

  // 3. open restores the saved size AND does not overwrite it with default.
  {
    const store = { [KEY]: { ...SAVED_SMALL } };
    const opened = [];
    const ctx = runCase(store, opened);
    const ok = await ctx.openOrShowPopup();
    check("openOrShowPopup opens", ok === true);
    check(
      "open uses the saved small size, not the default",
      opened.length === 1 && opened[0][1] === 500 && opened[0][2] === 420,
      opened.length ? `w=${opened[0][1]} h=${opened[0][2]}` : "openIFrame never called"
    );
    check(
      "open does not overwrite the saved size with the default",
      store[KEY] && store[KEY].width === 500 && store[KEY].height === 420,
      JSON.stringify(store[KEY])
    );
  }

  // 4. open with nothing saved -> default size, and nothing written back.
  {
    const store = {};
    const opened = [];
    const ctx = runCase(store, opened);
    await ctx.openOrShowPopup();
    const base = ctx.defaultWindowGeometry(VIEWPORT.width, VIEWPORT.height);
    check(
      "open with no saved value uses the default size",
      opened.length === 1 && opened[0][1] === base.width && opened[0][2] === base.height,
      opened.length ? `w=${opened[0][1]} h=${opened[0][2]}` : "openIFrame never called"
    );
    check(
      "open with no saved value writes no default back to storage",
      !(KEY in store),
      JSON.stringify(store)
    );
  }
}

// ------------------------------------------------- iframe / app.js -------
function makeIframeHarness(src, store, lsStore) {
  const listeners = {};
  const elements = [];
  function mkEl() {
    const el = {
      _listeners: {},
      classList: { add() {}, remove() {} },
      style: {},
      offsetHeight: 200,
      setAttribute() {},
      addEventListener(t, f) { (el._listeners[t] = el._listeners[t] || []).push(f); },
      removeEventListener() {},
      setPointerCapture() {},
    };
    elements.push(el);
    return el;
  }
  const win = {
    innerWidth: 1366,
    innerHeight: 840,
    addEventListener(t, f) { (listeners[t] = listeners[t] || []).push(f); },
    removeEventListener() {},
    eda: null, // set below (circular: eda needs win for nothing)
  };
  const eda = {
    sys_IFrame: { modifyIFrame: async () => true },
    sys_Window: { getViewportSize: () => ({ ...VIEWPORT }) },
    sys_Storage: {
      getExtensionUserConfig: async (k) => (k in store ? store[k] : null),
      setExtensionUserConfig: async (k, v) => { store[k] = v; return true; },
    },
  };
  win.eda = eda;
  const doc = {
    body: mkEl(),
    querySelector: () => mkEl(),
    createElement: () => mkEl(),
  };
  // body.appendChild is used by initWindowControls for the edge handles.
  doc.body.appendChild = () => {};
  const ls = {
    getItem: (k) => (k in lsStore ? lsStore[k] : null),
    setItem: (k, v) => { lsStore[k] = String(v); },
  };
  const ctx = vm.createContext({
    window: win,
    document: doc,
    localStorage: ls,
    console,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (cb) => setTimeout(cb, 0),
    toast: () => {},
  });
  ctx.__store = store;
  ctx.__lsStore = lsStore;
  ctx.__elements = elements;
  // The geometry block is one contiguous section; the driver is appended
  // to the same script so it shares the block's lexical scope.
  return { ctx, win, listeners, elements, runDriver: (driver) =>
    vm.runInContext(geometryBlock(src) + "\n" + driver, ctx) };
}

async function testWorkbenchCopy(label, src) {
  console.log(label + ":");
  // 1. async read restores a saved small geometry from a Promise store.
  {
    const store = { [KEY]: { ...SAVED_SMALL } };
    const h = makeIframeHarness(src, store, {});
    const out = {};
    h.ctx.__out = out;
    h.runDriver(`(async () => {
      winApi = resolveWindowApi();
      __out.isAsync = readWindowGeometry.constructor.name === "AsyncFunction";
      __out.g = await readWindowGeometry();
    })();`);
    await sleep(50);
    check(
      "readWindowGeometry is async",
      out.isAsync === true,
      "got " + out.isAsync
    );
    check(
      "async read restores saved small geometry",
      out.g && out.g.width === 500 && out.g.height === 420 && out.g.x === 100 && out.g.y === 80,
      JSON.stringify(out.g)
    );
  }

  // 2. empty extension storage falls back to localStorage.
  {
    const store = {};
    const lsStore = { [KEY]: JSON.stringify({ x: 50, y: 40, width: 600, height: 500 }) };
    const h = makeIframeHarness(src, store, lsStore);
    const out = {};
    h.ctx.__out = out;
    h.runDriver(`(async () => {
      winApi = resolveWindowApi();
      __out.g = await readWindowGeometry();
    })();`);
    await sleep(50);
    check(
      "localStorage fallback is reached when extension storage is empty",
      out.g && out.g.width === 600 && out.g.height === 500,
      JSON.stringify(out.g)
    );
  }

  // 3. native resize persists the new size (debounced) to extension storage.
  {
    const store = { [KEY]: { ...SAVED_SMALL } };
    const h = makeIframeHarness(src, store, {});
    const out = {};
    h.ctx.__out = out;
    h.runDriver(`(async () => {
      await initWindowControls();
      __out.winGeomAfterInit = winGeom ? { ...winGeom } : null;
    })();`);
    await sleep(50);
    check(
      "initWindowControls starts from the saved small size",
      out.winGeomAfterInit && out.winGeomAfterInit.width === 500 && out.winGeomAfterInit.height === 420,
      JSON.stringify(out.winGeomAfterInit)
    );
    // Native outer-window resize: the iframe's inner size changes.
    h.win.innerWidth = 640;
    h.win.innerHeight = 480;
    (h.listeners.resize || []).forEach((fn) => fn());
    await sleep(500); // past the 350 ms persist debounce
    check(
      "native resize persists the new size",
      store[KEY] && store[KEY].width === 640 && store[KEY].height === 480,
      JSON.stringify(store[KEY])
    );
  }

  // 4. in-iframe edge-drag gesture starts from the real size, not default.
  {
    const store = { [KEY]: { ...SAVED_SMALL } };
    const h = makeIframeHarness(src, store, {});
    const out = {};
    h.ctx.__out = out;
    h.runDriver(`(async () => {
      await initWindowControls();
      const east = __elements.find((el) => (el.className || "").includes("win-handle-e"));
      __out.hasEast = !!east;
      if (!east) return;
      const down = (east._listeners.pointerdown || [])[0];
      __out.hasDown = !!down;
      if (!down) return;
      down({ button: 0, screenX: 600, screenY: 300, pointerId: 1, currentTarget: east, preventDefault() {} });
      const move = (east._listeners.pointermove || [])[0];
      __out.hasMove = !!move;
      if (!move) return;
      move({ screenX: 620, screenY: 300 });
      await new Promise((r) => setTimeout(r, 50)); // requestAnimationFrame stub
      __out.w = winGeom ? winGeom.width : null;
    })();`);
    await sleep(100);
    check("east edge handle exists", out.hasEast === true);
    check("east handle has a pointerdown handler", out.hasDown === true);
    check("gesture registers a pointermove handler", out.hasMove === true);
    check(
      "edge drag grows from the saved size (500+20), not the default (860+20)",
      out.w === 520,
      "width=" + out.w
    );
  }

  // 5. flush writes the last size immediately (used on beforeunload).
  {
    const store = { [KEY]: { ...SAVED_SMALL } };
    const h = makeIframeHarness(src, store, {});
    const out = {};
    h.ctx.__out = out;
    h.runDriver(`(async () => {
      await initWindowControls();
      winGeom = { x: 100, y: 80, width: 700, height: 500 };
      flushWindowGeometry();
      __out.stored = __store["${KEY}"] ? { ...__store["${KEY}"] } : null;
    })();`);
    await sleep(50);
    check(
      "flushWindowGeometry persists synchronously",
      out.stored && out.stored.width === 700 && out.stored.height === 500,
      JSON.stringify(out.stored)
    );
  }
}

async function main() {
  console.log("window geometry persistence:");
  const appBlock = geometryBlock(APP);
  const iframeBlock = geometryBlock(IFRAME);
  check("geometry block identical in app.js and iframe/index.html", appBlock === iframeBlock);
  await testDist();
  await testWorkbenchCopy("src/layout_polish/server/static/app.js", APP);
  await testWorkbenchCopy("extensions/layout-polish-eext/iframe/index.html", IFRAME);
  console.log(failures.length === 0 ? "ALL PASS" : failures.length + " FAILURES:");
  for (const f of failures) console.log("  - " + f);
  process.exit(failures.length === 0 ? 0 : 1);
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});

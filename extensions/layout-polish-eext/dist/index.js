/* JLCEDA Pro Extension Entry (v0.9.0 — Live Canvas Mode + centered floating Claudian popup + on-demand bridge). */
var edaEsbuildExportName = (function () {
	"use strict";

	var VERSION = "0.9.0";
	var WORKBENCH_ID = "lp_v08_workbench";
	var WINDOW_GEOMETRY_KEY = "lp_v08_window_geometry";
	var TOKEN_STORAGE_KEY = "lp_v08_session_token";
	var CLIENT_HEADER = "X-LayoutPolish-Client";
	var CLIENT_ID = "jlceda-eext";
	var MIN_WINDOW_WIDTH = 420;
	var MIN_WINDOW_HEIGHT = 360;
	var DEFAULT_PORT = 8765;
	var TAB_LISTENER_ID = "lp_v08_tab_open";

	var RPC_LIVE_CONTEXT = "lp_live_context";
	var RPC_LIVE_CAPTURE = "lp_live_capture";
	var RPC_LIVE_APPLY = "lp_live_apply";
	var RPC_LIVE_NAVIGATE = "lp_live_navigate";
	var RPC_LIVE_RECONCILE = "lp_live_reconcile";

	var initialized = false;
	var rpcRegistered = false;
	// LC-08: batch_id -> first apply result, for exact-retry replay.
	// R2-23: a Map (like Studio), never a plain object — "__proto__" /
	// "constructor" batch_ids must not fake-replay via the prototype chain.
	// R2-22: capped at 512 entries, FIFO eviction of the oldest.
	// Entry shape (CONTRACT_R2 §2): { result, payloadHash, pcbUuid, projectId, at }.
	var appliedLiveBatches = new Map();
	// R2-05: batch_id -> in-flight apply Promise (concurrency guard).
	var liveApplyInFlight = new Map();
	// R2-01: pcb_uuid set frozen in STATE_UNKNOWN until reconciled.
	var liveFrozenPcbs = new Set();
	// R3-02: apply-report / freeze-report failures that were swallowed.
	// Kept visible (capped) so a lost report is diagnosable instead of
	// silently leaving the server registry empty after a real apply.
	var liveReportFailures = [];
	var isOpen = false;
	var isVisible = false;
	var warnedOffline = false;

	function readState(obj, getterName, propKey) {
		if (!obj) return undefined;
		try {
			if (typeof obj[getterName] === "function") {
				return obj[getterName]();
			}
		} catch (_) {}
		return obj[propKey];
	}

	function errMsg(err) {
		if (!err) return "未知错误";
		if (typeof err === "string") return err;
		return err.message || String(err);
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
		var isReal = poly.__lpRealPolygon === true
			|| typeof poly.getPolygon === "function"
			|| typeof poly.getState_Polygon === "function"
			|| (typeof poly.polygon === "function");
		if (!isReal) {
			throw new Error("complexPolygon 不是有效的 IPCB_Polygon 实例（缺少多边形访问器），裸对象会被 EDA 静默忽略，已拒绝。");
		}
		return poly;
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
		var keys = Object.keys(value)
			.filter(function (k) { return k !== "batch_id" && k !== "payload_hash"; })
			.sort();
		return "{" + keys.map(function (k) { return JSON.stringify(k) + ":" + canonicalJson(value[k]); }).join(",") + "}";
	}

	// R2-03 / R2-15 / CONTRACT_R2 §1: FNV-1a 32-bit over canonical JSON.
	// Returns "fnv1a-" + 8 hex digits.
	function liveCanvasPayloadHash(ops) {
		var canon = canonicalJson(ops);
		var h = 0x811c9dc5;
		for (var i = 0; i < canon.length; i++) {
			h ^= canon.charCodeAt(i);
			h = Math.imul(h, 0x01000193) >>> 0;
		}
		return "fnv1a-" + ("0000000" + h.toString(16)).slice(-8);
	}

	// Bridge session-token header (server/lifecycle.py TOKEN_HEADER).
	var TOKEN_HEADER = "X-LayoutPolish-Token";

	// R2-01/R2-14 / CONTRACT_R2 §5: best-effort Bridge HTTP calls (frozen
	// check, apply-report, freeze report). The token comes from the stored
	// handshake token, refreshed via handshakeBridgeToken() when missing; a
	// 401 retries once after a fresh handshake. Any failure throws to the
	// caller, which treats it as best-effort (local-only fallback for the
	// frozen check; apply-report/freeze failures never affect the result).
	async function liveBridgeRequest(path, method, payload) {
		if (!eda.sys_ClientUrl || typeof eda.sys_ClientUrl.request !== "function") {
			throw new Error("当前环境不支持 sys_ClientUrl");
		}
		var url = "http://127.0.0.1:" + DEFAULT_PORT + path;
		async function readStoredToken() {
			try {
				if (eda.sys_Storage && typeof eda.sys_Storage.getExtensionUserConfig === "function") {
					var saved = await eda.sys_Storage.getExtensionUserConfig(TOKEN_STORAGE_KEY);
					if (saved && typeof saved.token === "string" && saved.token) return saved.token;
				}
			} catch (_) {}
			return null;
		}
		async function doRequest(token) {
			var hdrs = { "Content-Type": "application/json" };
			hdrs[CLIENT_HEADER] = CLIENT_ID;
			if (token) hdrs[TOKEN_HEADER] = token;
			if (payload !== undefined) {
				return await eda.sys_ClientUrl.request(url, method, JSON.stringify(payload), { headers: hdrs });
			}
			return await eda.sys_ClientUrl.request(url, method, undefined, { headers: hdrs });
		}
		var token = await readStoredToken();
		if (!token) token = await handshakeBridgeToken();
		var resp = await doRequest(token);
		if (resp && resp.status === 401) {
			var fresh = await handshakeBridgeToken();
			if (fresh) resp = await doRequest(fresh);
		}
		if (!resp || resp.status < 200 || resp.status >= 300) {
			throw new Error("桥接请求失败 (HTTP " + (resp ? resp.status : "?") + ")：" + path);
		}
		var text = await resp.text();
		try { return JSON.parse(text || "{}"); } catch (_) { return {}; }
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
		var serverSaidClear = false;
		if (liveState && typeof liveState.checkFrozen === "function") {
			try {
				var rec = await liveState.checkFrozen(pcbUuid);
				if (rec) return rec;
				serverSaidClear = true;
			} catch (_) {}
		}
		try {
			var st = await liveBridgeRequest("/api/live/state?pcb_uuid=" + encodeURIComponent(pcbUuid), "GET");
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

	async function getActiveProjectName() {
		try {
			if (eda.dmt_Project && typeof eda.dmt_Project.getCurrentProjectInfo === "function") {
				var info = await eda.dmt_Project.getCurrentProjectInfo();
				if (info) return info.friendlyName || info.name || "my_board";
			}
		} catch (_) {}
		return "my_board";
	}

	function toast(msg, kind, sec) {
		try {
			if (eda.sys_Message && typeof eda.sys_Message.showToastMessage === "function") {
				eda.sys_Message.showToastMessage(msg, kind || "info", sec || 4);
			}
		} catch (_) {}
	}

	function showDialog(title, content) {
		try {
			if (eda.sys_Dialog && typeof eda.sys_Dialog.showInformationMessage === "function") {
				eda.sys_Dialog.showInformationMessage(content, title, "知道了");
				return;
			}
		} catch (_) {}
		toast(title + ": " + content, "info", 5);
	}

	function clampNumber(value, min, max, fallback) {
		var num = Number(value);
		if (!isFinite(num)) return fallback;
		if (num < min) return min;
		if (num > max) return max;
		return Math.round(num);
	}

	function readViewportSize() {
		var vw = 1366;
		var vh = 840;
		try {
			if (eda.sys_Window && typeof eda.sys_Window.getViewportSize === "function") {
				var size = eda.sys_Window.getViewportSize();
				if (size && typeof size.width === "number" && size.width > 0) vw = size.width;
				if (size && typeof size.height === "number" && size.height > 0) vh = size.height;
			}
		} catch (_) {}
		return { width: vw, height: vh };
	}

	function defaultWindowGeometry(vw, vh) {
		var width = Math.min(860, Math.max(620, Math.round(vw * 0.56)));
		var height = Math.min(760, Math.max(540, Math.round(vh * 0.78)));
		return {
			x: Math.max(0, Math.round((vw - width) / 2)),
			y: Math.max(0, Math.round((vh - height) / 2)),
			width: width,
			height: height
		};
	}

	// Window-size bug (user report 2026-12-10): getExtensionUserConfig is
	// ASYNC — it must be awaited (see the token read above). Called
	// without await, the returned Promise is truthy and typeof "object",
	// so saved.width is undefined and this always fell back to the
	// default geometry.
	async function readWindowGeometry(vw, vh) {
		var base = defaultWindowGeometry(vw, vh);
		try {
			var saved = await eda.sys_Storage.getExtensionUserConfig(WINDOW_GEOMETRY_KEY);
			if (saved && typeof saved === "object") {
				var width = clampNumber(saved.width, MIN_WINDOW_WIDTH, vw, base.width);
				var height = clampNumber(saved.height, MIN_WINDOW_HEIGHT, vh, base.height);
				return {
					x: clampNumber(saved.x, 0, Math.max(0, vw - width), base.x),
					y: clampNumber(saved.y, 0, Math.max(0, vh - height), base.y),
					width: width,
					height: height
				};
			}
		} catch (_) {}
		return base;
	}

	// ---- Live Canvas Mode helpers (verified against JLCEDA Pro V4.1.123 API) ----
	function uint8ToBase64(bytes) {
		var chunkSize = 0x8000;
		var parts = [];
		for (var i = 0; i < bytes.length; i += chunkSize) {
			var sub = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
			parts.push(String.fromCharCode.apply(null, sub));
		}
		return btoa(parts.join(""));
	}

	async function fileToBase64(fileObj) {
		if (!fileObj) return "";
		if (typeof fileObj.arrayBuffer === "function") {
			var ab = await fileObj.arrayBuffer();
			return uint8ToBase64(new Uint8Array(ab));
		}
		if (typeof FileReader !== "undefined") {
			return await new Promise(function (resolve, reject) {
				var reader = new FileReader();
				reader.onload = function () {
					var res = String(reader.result || "");
					var comma = res.indexOf(",");
					resolve(comma >= 0 ? res.slice(comma + 1) : res);
				};
				reader.onerror = function () {
					reject(new Error("读取工程二进制数据失败"));
				};
				reader.readAsDataURL(fileObj);
			});
		}
		throw new Error("当前运行环境不支持读取 File 二进制内容");
	}

	async function liveGetContext() {
		var projInfo = null;
		var pcbInfo = null;
		var docInfo = null;
		var canvasOrigin = { offsetX: 0, offsetY: 0 };
		try {
			if (eda.dmt_Project && typeof eda.dmt_Project.getCurrentProjectInfo === "function") {
				projInfo = await eda.dmt_Project.getCurrentProjectInfo();
			}
		} catch (_) {}
		try {
			if (eda.dmt_Pcb && typeof eda.dmt_Pcb.getCurrentPcbInfo === "function") {
				pcbInfo = await eda.dmt_Pcb.getCurrentPcbInfo();
			}
		} catch (_) {}
		try {
			if (eda.dmt_SelectControl && typeof eda.dmt_SelectControl.getCurrentDocumentInfo === "function") {
				docInfo = await eda.dmt_SelectControl.getCurrentDocumentInfo();
			}
		} catch (_) {}
		try {
			if (eda.pcb_Document && typeof eda.pcb_Document.getCanvasOrigin === "function") {
				var orig = await eda.pcb_Document.getCanvasOrigin();
				if (orig && typeof orig.offsetX === "number" && typeof orig.offsetY === "number") {
					canvasOrigin = { offsetX: orig.offsetX, offsetY: orig.offsetY };
				}
			}
		} catch (_) {}

		var projectName = projInfo ? (projInfo.friendlyName || String(projInfo.name || "").replace(/^\/+/, "") || "LiveProject") : "LiveProject";
		var pcbName = pcbInfo && pcbInfo.name ? pcbInfo.name : "PCB1";
		var pcbUuid = (pcbInfo && pcbInfo.uuid) || (docInfo && docInfo.documentType === 3 ? docInfo.uuid : "") || "";
		var isPcbActive = Boolean(pcbInfo && pcbInfo.uuid) || Boolean(docInfo && docInfo.documentType === 3);
		return {
			ok: true,
			inEda: true,
			projectName: projectName,
			projectUuid: projInfo && projInfo.uuid ? projInfo.uuid : "",
			pcbName: pcbName,
			pcbUuid: pcbUuid,
			documentType: docInfo ? docInfo.documentType : null,
			isPcbActive: isPcbActive,
			canvasOrigin: canvasOrigin
		};
	}

	function parsePadShapeDims(rawPad) {
		if (Array.isArray(rawPad)) {
			var w = Number(rawPad[1] || 20);
			var h = Number(rawPad[2] !== undefined ? rawPad[2] : w);
			return { width: isFinite(w) && w > 0 ? w : 20, height: isFinite(h) && h > 0 ? h : 20 };
		}
		if (rawPad && typeof rawPad === "object") {
			var ow = Number(rawPad.width || 20);
			var oh = Number(rawPad.height || ow);
			return { width: isFinite(ow) && ow > 0 ? ow : 20, height: isFinite(oh) && oh > 0 ? oh : 20 };
		}
		return { width: 20, height: 20 };
	}

	function parseHoleDims(rawHole) {
		if (Array.isArray(rawHole)) {
			var w = Number(rawHole[1] || 0);
			var h = Number(rawHole[2] !== undefined ? rawHole[2] : w);
			return { width: isFinite(w) && w > 0 ? w : 0, height: isFinite(h) && h > 0 ? h : 0 };
		}
		if (rawHole && typeof rawHole === "object") {
			var ow = Number(rawHole.width || 0);
			var oh = Number(rawHole.height || ow);
			return { width: isFinite(ow) && ow > 0 ? ow : 0, height: isFinite(oh) && oh > 0 ? oh : 0 };
		}
		return { width: 0, height: 0 };
	}

	async function collectComponentPadsFallback() {
		var result = [];
		try {
			if (
				!eda.pcb_PrimitiveComponent ||
				typeof eda.pcb_PrimitiveComponent.getAll !== "function" ||
				typeof eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId !== "function"
			) {
				return result;
			}
			var comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
			for (var i = 0; i < comps.length; i++) {
				var c = comps[i];
				var cid = readState(c, "getState_PrimitiveId", "primitiveId");
				if (!cid) continue;
				var des = readState(c, "getState_Designator", "designator") || "";
				var pins = [];
				try {
					pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(cid)) || [];
				} catch (_) {
					pins = [];
				}
				if (!pins.length) continue;
				var padList = [];
				for (var j = 0; j < pins.length; j++) {
					var p = pins[j];
					var dims = parsePadShapeDims(readState(p, "getState_Pad", "pad"));
					var hole = parseHoleDims(readState(p, "getState_Hole", "hole"));
					padList.push({
						padId: String(readState(p, "getState_PrimitiveId", "primitiveId") || ("lp" + (j + 1))),
						padNum: String(readState(p, "getState_PadNumber", "padNumber") || (j + 1)),
						net: String(readState(p, "getState_Net", "net") || ""),
						layer: Number(readState(p, "getState_Layer", "layer") || 1),
						x: Number(readState(p, "getState_X", "x") || 0),
						y: Number(readState(p, "getState_Y", "y") || 0),
						rotation: Number(readState(p, "getState_Rotation", "rotation") || 0),
						width: dims.width,
						height: dims.height,
						holeWidth: hole.width,
						holeHeight: hole.height,
						plated: readState(p, "getState_Metallization", "metallization") !== false
					});
				}
				result.push({ compId: String(cid), designator: String(des), pads: padList });
			}
		} catch (_) {}
		return result;
	}

	async function liveCaptureSnapshot() {
		var ctx = await liveGetContext();
		if (!ctx.isPcbActive) {
			throw new Error("当前激活标签页不是 PCB 画布，请先在嘉立创 EDA 中打开并切换到目标 PCB 文档。");
		}
		var fallbackReason = "";
		if (eda.sys_FileManager && typeof eda.sys_FileManager.getProjectFile === "function") {
			try {
				var projFile = await eda.sys_FileManager.getProjectFile("", undefined, "epro2");
				if (projFile && projFile.size > 0) {
					var b64 = await fileToBase64(projFile);
					if (b64) {
						return {
							ok: true,
							mode: "epro2",
							project_name: ctx.projectName,
							project_uuid: ctx.projectUuid,
							pcb_name: ctx.pcbName,
							pcb_uuid: ctx.pcbUuid,
							canvas_origin: ctx.canvasOrigin,
							epro2_base64: b64
						};
					}
				}
				fallbackReason = "getProjectFile 返回空数据";
			} catch (err) {
				fallbackReason = errMsg(err);
			}
		} else {
			fallbackReason = "当前 EDA 版本不支持 getProjectFile";
		}

		// Graceful fallback: getDocumentSource + getDocumentFootprintSources (+ component pads if footprints empty)
		if (!eda.sys_FileManager || typeof eda.sys_FileManager.getDocumentSource !== "function") {
			throw new Error("无法抓取当前画布：getProjectFile 失败（" + fallbackReason + "），且当前环境不支持 getDocumentSource。");
		}
		var docSource = await eda.sys_FileManager.getDocumentSource();
		if (!docSource || typeof docSource !== "string") {
			throw new Error("getDocumentSource 返回空内容，请确认当前已激活一个 PCB 文档。");
		}
		var fpSources = [];
		try {
			if (typeof eda.sys_FileManager.getDocumentFootprintSources === "function") {
				var rawFps = await eda.sys_FileManager.getDocumentFootprintSources();
				if (Array.isArray(rawFps)) {
					for (var i = 0; i < rawFps.length; i++) {
						var it = rawFps[i];
						if (it && it.documentSource) {
							fpSources.push({
								footprintUuid: String(it.footprintUuid || ""),
								documentSource: String(it.documentSource)
							});
						}
					}
				}
			}
		} catch (_) {}

		var compPads = fpSources.length === 0 ? await collectComponentPadsFallback() : [];
		return {
			ok: true,
			mode: "document_source",
			project_name: ctx.projectName,
			project_uuid: ctx.projectUuid,
			pcb_name: ctx.pcbName,
			pcb_uuid: ctx.pcbUuid,
			canvas_origin: ctx.canvasOrigin,
			document_source: docSource,
			footprint_sources: fpSources,
			component_pads: compPads,
			fallback_reason: fallbackReason
		};
	}

	function ptDist(x1, y1, x2, y2) {
		var dx = Number(x1) - Number(x2);
		var dy = Number(y1) - Number(y2);
		return Math.sqrt(dx * dx + dy * dy);
	}

	function resolveAttributeTarget(op, attrsById, allAttrs) {
		var direct = op.primitiveId ? attrsById[String(op.primitiveId)] : null;
		if (direct) {
			var dVal = String(readState(direct, "getState_Value", "value") || "");
			if (!op.designator || dVal === String(op.designator)) {
				// LC-05: a direct ID hit must also verify the old coordinates,
				// exactly like lines do. An ID reused by a rebuilt object (same
				// designator, different position) must not be modified blindly.
				if (op.oldX !== undefined && op.oldY !== undefined) {
					var cx = Number(readState(direct, "getState_X", "x"));
					var cy = Number(readState(direct, "getState_Y", "y"));
					if (ptDist(cx, cy, op.oldX, op.oldY) <= 2.5) {
						return { target: direct, matchedBy: "id" };
					}
					return { target: null, reason: "ID 命中的丝印坐标已变化（原坐标 " + op.oldX + ", " + op.oldY + "，当前 " + cx + ", " + cy + "），可能为重建对象，已拒绝误改" };
				}
				return { target: direct, matchedBy: "id" };
			}
		}
		if (!op.designator) {
			return { target: null, reason: "缺少位号兜底标识且 ID 未命中：" + op.primitiveId };
		}
		var wantDes = String(op.designator);
		var candidates = [];
		for (var i = 0; i < allAttrs.length; i++) {
			var a = allAttrs[i];
			var key = String(readState(a, "getState_Key", "key") || "");
			var val = String(readState(a, "getState_Value", "value") || "");
			if (key !== "Designator" || val !== wantDes) continue;
			if (op.layer !== undefined && Number(readState(a, "getState_Layer", "layer")) !== Number(op.layer)) continue;
			candidates.push(a);
		}
		// LC-05: a designator fallback may only hit a candidate whose old
		// coordinates are within tolerance of the op's old coordinates.
		// A same-designator object created after the original was deleted
		// must never be silently modified ("同名不同物").
		function coordOk(c) {
			if (op.oldX === undefined || op.oldY === undefined) return true;
			return ptDist(readState(c, "getState_X", "x"), readState(c, "getState_Y", "y"), op.oldX, op.oldY) <= 5.0;
		}
		if (candidates.length === 1) {
			if (!coordOk(candidates[0])) {
				return { target: null, reason: "位号 " + wantDes + " 的唯一候选坐标与原坐标不符，可能为同名不同物，已拒绝误改" };
			}
			return { target: candidates[0], matchedBy: "designator" };
		}
		if (candidates.length > 1) {
			if (op.parentPrimitiveId) {
				var byParent = candidates.filter(function (c) {
					return String(readState(c, "getState_ParentPrimitiveId", "parentPrimitiveId") || "") === String(op.parentPrimitiveId);
				});
				if (byParent.length === 1) {
					if (!coordOk(byParent[0])) {
						return { target: null, reason: "位号 " + wantDes + " 的父对象候选坐标与原坐标不符，已拒绝误改" };
					}
					return { target: byParent[0], matchedBy: "parent" };
				}
			}
			if (op.oldX !== undefined && op.oldY !== undefined) {
				var near = candidates.filter(function (c) {
					return ptDist(readState(c, "getState_X", "x"), readState(c, "getState_Y", "y"), op.oldX, op.oldY) <= 5.0;
				});
				if (near.length === 1) return { target: near[0], matchedBy: "designator_coord" };
			}
			return { target: null, reason: "位号 " + wantDes + " 存在多个候选且无法唯一确定，已拒绝误改" };
		}
		return { target: null, reason: "画布上未找到位号属性 " + wantDes + " (id=" + op.primitiveId + ")" };
	}

	function resolveLineTarget(op, linesById, allLines) {
		var tol = 1.5;
		var direct = op.primitiveId ? linesById[String(op.primitiveId)] : null;
		if (direct) {
			var dLayer = Number(readState(direct, "getState_Layer", "layer"));
			if (op.layer === undefined || dLayer === Number(op.layer)) {
				var dsx = Number(readState(direct, "getState_StartX", "startX"));
				var dsy = Number(readState(direct, "getState_StartY", "startY"));
				var dex = Number(readState(direct, "getState_EndX", "endX"));
				var dey = Number(readState(direct, "getState_EndY", "endY"));
				if (op.oldStartX !== undefined && op.oldEndX !== undefined) {
					var fwd = ptDist(dsx, dsy, op.oldStartX, op.oldStartY) <= 2.5 && ptDist(dex, dey, op.oldEndX, op.oldEndY) <= 2.5;
					var rev = ptDist(dsx, dsy, op.oldEndX, op.oldEndY) <= 2.5 && ptDist(dex, dey, op.oldStartX, op.oldStartY) <= 2.5;
					if (fwd) return { target: direct, reversed: false, matchedBy: "id" };
					if (rev) return { target: direct, reversed: true, matchedBy: "id_rev" };
				} else {
					return { target: direct, reversed: false, matchedBy: "id" };
				}
			}
		}
		if (op.oldStartX === undefined || op.oldEndX === undefined) {
			return { target: null, reason: "走线 ID 未命中且缺少原端点几何兜底坐标：" + op.primitiveId };
		}
		var matches = [];
		for (var i = 0; i < allLines.length; i++) {
			var l = allLines[i];
			if (op.layer !== undefined && Number(readState(l, "getState_Layer", "layer")) !== Number(op.layer)) continue;
			if (op.net && String(readState(l, "getState_Net", "net") || "") !== String(op.net)) continue;
			var sx = Number(readState(l, "getState_StartX", "startX"));
			var sy = Number(readState(l, "getState_StartY", "startY"));
			var ex = Number(readState(l, "getState_EndX", "endX"));
			var ey = Number(readState(l, "getState_EndY", "endY"));
			if (ptDist(sx, sy, op.oldStartX, op.oldStartY) <= tol && ptDist(ex, ey, op.oldEndX, op.oldEndY) <= tol) {
				matches.push({ target: l, reversed: false, matchedBy: "geom" });
			} else if (ptDist(sx, sy, op.oldEndX, op.oldEndY) <= tol && ptDist(ex, ey, op.oldStartX, op.oldStartY) <= tol) {
				matches.push({ target: l, reversed: true, matchedBy: "geom_rev" });
			}
		}
		if (matches.length === 1) return matches[0];
		return {
			target: null,
			reason: "走线 " + (op.primitiveId || "") + "（net=" + (op.net || "") + "）几何匹配数=" + matches.length + "，画布可能已变更，已拒绝误改"
		};
	}

	async function liveApplyCanvasOps(req, opts) {
		var ops = req && req.canvas_ops ? req.canvas_ops : req;
		var autoRebuildPours = req && req.rebuild_pours !== undefined ? Boolean(req.rebuild_pours) : Boolean(ops && ops.rebuild_pours);
		if (!ops || typeof ops !== "object") {
			throw new Error("缺少有效的 canvas_ops 变更指令集");
		}
		// LC-14: cooperative cancellation. The signal is supplied by a
		// direct caller via opts.signal (RPC payloads cannot carry one).
		var signal = (opts && opts.signal) || (req && req.signal) || null;
		function throwIfAborted() {
			if (signal && signal.aborted) {
				var abortErr = new Error("已取消画布应用");
				abortErr.liveState = "CANCELLED";
				throw abortErr;
			}
		}
		throwIfAborted();
		// R2: helpers may live outside the extracted apply function (see
		// CONTRACT_R2 §9); fall back to local implementations so the
		// extracted function stays self-contained.
		var _deepCopy = (typeof liveDeepCopy === "function") ? liveDeepCopy : function (o) {
			if (o === undefined) return undefined;
			return JSON.parse(JSON.stringify(o));
		};
		var _payloadHash = (typeof liveCanvasPayloadHash === "function") ? liveCanvasPayloadHash : function (opsArg) {
			var canon = (function stringify(v) {
				if (v === null || typeof v !== "object") return JSON.stringify(v);
				if (Array.isArray(v)) return "[" + v.map(stringify).join(",") + "]";
				var keys = Object.keys(v).filter(function (k) { return k !== "batch_id" && k !== "payload_hash"; }).sort();
				return "{" + keys.map(function (k) { return JSON.stringify(k) + ":" + stringify(v[k]); }).join(",") + "}";
			})(opsArg);
			var h = 0x811c9dc5;
			for (var i = 0; i < canon.length; i++) { h ^= canon.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
			return "fnv1a-" + ("0000000" + h.toString(16)).slice(-8);
		};
		var inFlightMap = (typeof liveApplyInFlight !== "undefined") ? liveApplyInFlight : (globalThis.__lpLiveApplyInFlight || (globalThis.__lpLiveApplyInFlight = new Map()));
		var frozenSet = (typeof liveFrozenPcbs !== "undefined") ? liveFrozenPcbs : (globalThis.__lpLiveFrozenPcbs || (globalThis.__lpLiveFrozenPcbs = new Set()));

		// CONTRACT_R2 §3 step 1: batchId (deterministic legacy id when
		// missing), payloadHash (ops value or FNV), pcbUuid.
		var batchIdDerived = !(ops && ops.batch_id);
		var batchId = batchIdDerived ? "legacy-" + _payloadHash(ops) : String(ops.batch_id);
		var payloadHash = ops && ops.payload_hash ? String(ops.payload_hash) : _payloadHash(ops);
		var pcbUuid = ops && ops.pcb_uuid ? String(ops.pcb_uuid) : "";

		// CONTRACT_R2 §3 step 2 (entry): a second call for an in-flight
		// batch awaits the first one's result/error instead of executing.
		var inFlightAtEntry = inFlightMap.get(batchId);
		if (inFlightAtEntry) {
			var firstRes = await inFlightAtEntry;
			return _deepCopy(firstRes);
		}

		// CONTRACT_R2 §3 step 3: context checks BEFORE any replay return,
		// so a replay can never bypass LC-07 / activity.
		var earlyCtx = await liveGetContext();
		if (!earlyCtx.isPcbActive) {
			throw new Error("当前激活标签页不是 PCB 画布，请先切换回目标 PCB 再应用修改。");
		}
		// LC-07: refuse to apply one board's ops to another board. Ops
		// without a pcb_uuid (older payloads) skip the check.
		if (pcbUuid && earlyCtx.pcbUuid && pcbUuid !== String(earlyCtx.pcbUuid)) {
			throw new Error("当前激活 PCB 与快照生成的 PCB 不一致（快照板 " + pcbUuid + "，当前板 " + earlyCtx.pcbUuid + "），已拒绝应用。");
		}

		// CONTRACT_R2 §3 step 4: frozen gate. No command group is opened
		// and the canvas is untouched when the board is STATE_UNKNOWN.
		var frozenRecord = null;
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
			var frozenErr = new Error("该板处于未知态，请先对账（" + (frozenRecord.reason || frozenRecord.batch_id || pcbUuid) + "），暂不发起新的画布应用。");
			frozenErr.liveState = "STATE_UNKNOWN";
			frozenErr.code = "LIVE_PCB_FROZEN";
			throw frozenErr;
		}

		// Registry write (CONTRACT_R2 §2): deep copy in, FIFO cap 512.
		var storeLiveBatch = function (res) {
			var entry = {
				result: _deepCopy(res),
				payloadHash: payloadHash,
				pcbUuid: pcbUuid,
				projectId: (earlyCtx && earlyCtx.projectUuid) || "",
				at: Date.now() / 1000
			};
			appliedLiveBatches.set(batchId, entry);
			while (appliedLiveBatches.size > 512) {
				var oldest = appliedLiveBatches.keys().next().value;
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
		var lookupServerBatch = async function () {
			try {
				if (opts && opts.liveState && typeof opts.liveState.getBatch === "function") {
					var entry = await opts.liveState.getBatch(batchId);
					return entry || null;
				}
				if (typeof liveBridgeRequest === "function") {
					var res = await liveBridgeRequest("/api/live/batch?batch_id=" + encodeURIComponent(batchId), "GET");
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
		var reportLiveApplyResult = async function (res) {
			var snapshotId = (opts && opts.snapshotId) || (ops && ops.snapshot_id) || null;
			var applyState = res && res.state ? res.state : "APPLIED_VERIFIED";
			var hasTransport = Boolean(
				(opts && opts.liveState && typeof opts.liveState.recordBatch === "function")
				|| (typeof liveBridgeRequest === "function")
			);
			if (!hasTransport) return { ok: true, via: "none" };
			var lastErr = null;
			for (var attempt = 0; attempt < 2; attempt++) {
				try {
					if (opts && opts.liveState && typeof opts.liveState.recordBatch === "function") {
						await opts.liveState.recordBatch({ batchId: batchId, pcbUuid: pcbUuid, payloadHash: payloadHash, state: applyState, result: _deepCopy(res), snapshotId: snapshotId });
					} else if (typeof liveBridgeRequest === "function") {
						await liveBridgeRequest("/api/live/apply-report", "POST", { batch_id: batchId, pcb_uuid: pcbUuid, payload_hash: payloadHash, state: applyState, result: _deepCopy(res), snapshot_id: snapshotId });
					}
					return { ok: true, via: attempt === 0 ? "first" : "retry" };
				} catch (err) {
					lastErr = err;
					if (attempt === 0) await new Promise(function (r) { setTimeout(r, 250); });
				}
			}
			var failure = { batchId: batchId, pcbUuid: pcbUuid, state: applyState, at: Date.now() / 1000, error: errMsg(lastErr), kind: "apply-report" };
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
		// R2-23: appliedLiveBatches is a Map, so "__proto__" / "constructor"
		// batch_ids cannot fake-replay via the prototype chain.
		// R3-02: the replay also consults the persistent server registry.
		// A server entry with matching hash/pcb wins over the in-memory
		// one (it survives Bridge restart / iframe reload); when the
		// server is reachable but holds no entry for a batch the memory
		// does hold, the replay is still served from memory but flagged
		// serverRegistryMissing so the persistence gap is visible.
		if (appliedLiveBatches.has(batchId)) {
			var storedEntry = appliedLiveBatches.get(batchId);
			var storedResult = storedEntry && storedEntry.result !== undefined ? storedEntry.result : storedEntry;
			var storedHash = storedEntry && storedEntry.payloadHash !== undefined ? storedEntry.payloadHash : (storedResult && storedResult.payloadHash);
			var storedPcb = storedEntry && storedEntry.pcbUuid !== undefined ? storedEntry.pcbUuid : (storedResult && storedResult.pcbUuid);
			if (storedHash === payloadHash && (storedPcb || "") === (pcbUuid || "")) {
				var replayed = _deepCopy(storedResult);
				if (replayed && typeof replayed === "object") {
					replayed.replayedFromBatch = true;
					var serverEntry = await lookupServerBatch();
					if (serverEntry && serverEntry.unavailable) {
						// The server could not be consulted; replay from memory
						// without claiming anything about the server registry.
					} else if (serverEntry && serverEntry.result) {
						var serverHash = serverEntry.payloadHash || (serverEntry.result && serverEntry.result.payloadHash);
						var serverPcb = serverEntry.pcb_uuid || serverEntry.pcbUuid || (serverEntry.result && serverEntry.result.pcbUuid) || "";
						if (serverHash === payloadHash && String(serverPcb || "") === String(pcbUuid || "")) {
							var serverReplayed = _deepCopy(serverEntry.result);
							serverReplayed.replayedFromBatch = true;
							serverReplayed.registrySource = "server";
							return serverReplayed;
						}
						// Memory and server disagree on what this batch_id means.
						// Neither side may silently win: this is a conflict.
						var conflict = new Error("batch_id 在本地与服务端登记的内容不一致（batch_id " + batchId + "），已拒绝应用。");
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
			var conflict = new Error("batch_id 已用于不同内容/不同板（batch_id " + batchId + " 已登记为另一份内容或另一块板），已拒绝应用。");
			conflict.liveState = "BATCH_CONFLICT";
			throw conflict;
		}
		{
			// Memory miss: the server registry may still hold this batch
			// (e.g. after a Bridge restart / iframe reload dropped the
			// in-memory registry). Replay from the server when it matches.
			var serverEntry2 = await lookupServerBatch();
			if (serverEntry2 && !serverEntry2.unavailable && serverEntry2.result) {
				var serverHash2 = serverEntry2.payloadHash || (serverEntry2.result && serverEntry2.result.payloadHash);
				var serverPcb2 = serverEntry2.pcb_uuid || serverEntry2.pcbUuid || (serverEntry2.result && serverEntry2.result.pcbUuid) || "";
				if (serverHash2 === payloadHash && String(serverPcb2 || "") === String(pcbUuid || "")) {
					var serverReplayed2 = _deepCopy(serverEntry2.result);
					if (serverReplayed2 && typeof serverReplayed2 === "object") {
						serverReplayed2.replayedFromBatch = true;
						serverReplayed2.registrySource = "server";
						storeLiveBatch(serverReplayed2);
					}
					return serverReplayed2;
				}
				var conflict2 = new Error("batch_id 已用于不同内容/不同板（服务端登记的 batch_id " + batchId + " 对应另一份内容或另一块板），已拒绝应用。");
				conflict2.liveState = "BATCH_CONFLICT";
				throw conflict2;
			}
		}

		// CONTRACT_R2 §3 step 2 (re-check): the replay check above and this
		// placeholder write are adjacent synchronous statements, so a second
		// concurrent call that slipped past the entry check still sees the
		// placeholder here and awaits the first call instead of executing.
		var raced = inFlightMap.get(batchId);
		if (raced) {
			var firstRes2 = await raced;
			return _deepCopy(firstRes2);
		}
		var execPromise = (async function () {
		var ctx = earlyCtx || (await liveGetContext());
		if (!ctx.isPcbActive) {
			throw new Error("当前激活标签页不是 PCB 画布，请先切换回目标 PCB 再应用修改。");
		}
		// LC-07: refuse to apply one board's ops to another board. Ops
		// without a pcb_uuid (older payloads) skip the check.
		if (ops.pcb_uuid && ctx.pcbUuid && String(ops.pcb_uuid) !== String(ctx.pcbUuid)) {
			throw new Error("当前激活 PCB 与快照生成的 PCB 不一致（快照板 " + ops.pcb_uuid + "，当前板 " + ctx.pcbUuid + "），已拒绝应用。");
		}
		if (!eda.pcb_Document || typeof eda.pcb_Document.beginCommandGroup !== "function") {
			throw new Error("当前嘉立创 EDA 版本不支持 beginCommandGroup（需 V4.1.93+）");
		}

		var modAttrs = Array.isArray(ops.modify_attributes) ? ops.modify_attributes : [];
		var createStrs = Array.isArray(ops.create_strings) ? ops.create_strings : [];
		var modLines = Array.isArray(ops.modify_lines) ? ops.modify_lines : [];
		var createLines = Array.isArray(ops.create_lines) ? ops.create_lines : [];
		var createVias = Array.isArray(ops.create_vias) ? ops.create_vias : [];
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
		var OP_FIELDS = {
			modify_attributes: ["primitiveId", "parentPrimitiveId", "designator", "oldX", "oldY", "oldRotation", "oldFontSize", "oldLineWidth", "oldLayer", "oldMirror", "oldValue", "x", "y", "rotation", "fontSize", "lineWidth", "alignMode", "origin", "layer", "mirror", "value", "valueVisible", "keyVisible", "primitiveLock"],
			create_strings: ["designator", "pinNumber", "net", "layer", "x", "y", "text", "fontFamily", "fontSize", "lineWidth", "rotation", "alignMode", "origin", "reverse", "expansion", "mirror", "primitiveLock"],
			modify_lines: ["primitiveId", "net", "layer", "lineWidth", "oldLineWidth", "oldStartX", "oldStartY", "oldEndX", "oldEndY", "startX", "startY", "endX", "endY", "primitiveLock"],
			create_lines: ["lineId", "net", "layer", "startX", "startY", "endX", "endY", "lineWidth", "primitiveLock"]
		};
		function failUnknownField(kind, key) {
			var err = new Error("op 包含未知字段 \"" + key + "\"（" + kind + "）：该字段不会被 EDA 执行且会被静默忽略，为避免“改了个寂寞”已拒绝应用。");
			err.code = "UNKNOWN_OP_FIELD";
			throw err;
		}
		function checkFinite(kind, op, keys) {
			for (var i = 0; i < keys.length; i++) {
				var k = keys[i];
				if (op[k] !== undefined && !isFinite(Number(op[k]))) {
					throw new Error("op 字段 \"" + k + "\" 必须为数值（" + kind + "），已拒绝应用。");
				}
			}
		}
		function validateCanvasOpsFields() {
			var kinds = Object.keys(OP_FIELDS);
			for (var ki = 0; ki < kinds.length; ki++) {
				var kind = kinds[ki];
				var list = Array.isArray(ops[kind]) ? ops[kind] : [];
				for (var oi = 0; oi < list.length; oi++) {
					var opKeys = Object.keys(list[oi]);
					for (var ci = 0; ci < opKeys.length; ci++) {
						if (OP_FIELDS[kind].indexOf(opKeys[ci]) < 0) failUnknownField(kind, opKeys[ci]);
					}
				}
			}
			for (var ai = 0; ai < modAttrs.length; ai++) {
				var aOp = modAttrs[ai];
				checkFinite("modify_attributes", aOp, ["x", "y", "rotation", "fontSize", "lineWidth", "oldRotation", "oldFontSize", "oldLineWidth"]);
				if (aOp.fontSize !== undefined && !(Number(aOp.fontSize) > 0)) throw new Error("丝印字号必须为正数（" + (aOp.designator || aOp.primitiveId) + "）。");
				if (aOp.lineWidth !== undefined && !(Number(aOp.lineWidth) > 0)) throw new Error("丝印线宽必须为正数（" + (aOp.designator || aOp.primitiveId) + "）。");
			}
			for (var si = 0; si < createStrs.length; si++) {
				var so = createStrs[si];
				checkFinite("create_strings", so, ["x", "y", "rotation", "fontSize", "lineWidth"]);
				if (!so.text) throw new Error("新建标脚字符串文本为空，已拒绝应用。");
				if (so.fontSize !== undefined && !(Number(so.fontSize) > 0)) throw new Error("新建标脚字符串字号必须为正数。");
				if (so.lineWidth !== undefined && !(Number(so.lineWidth) > 0)) throw new Error("新建标脚字符串线宽必须为正数。");
			}
			var allLineOps = modLines.concat(createLines);
			for (var li = 0; li < allLineOps.length; li++) {
				var lOp = allLineOps[li];
				checkFinite("modify_lines/create_lines", lOp, ["startX", "startY", "endX", "endY", "lineWidth", "oldLineWidth"]);
				if (ptDist(Number(lOp.startX), Number(lOp.startY), Number(lOp.endX), Number(lOp.endY)) <= 0.01) {
					throw new Error("走线长度为零（" + (lOp.net || "") + " " + lOp.startX + ", " + lOp.startY + "），已拒绝应用。");
				}
				if (lOp.lineWidth !== undefined && !(Number(lOp.lineWidth) > 0)) throw new Error("走线线宽必须为正数（" + (lOp.net || "") + "）。");
			}
		}
		validateCanvasOpsFields();

		// R3-01: split-guard geometry. EDA natively splits a same-net
		// line when a new/moved segment crosses it (crossing, T-junction
		// or collinear overlap), and rollbackCommandGroup does NOT undo
		// that split (audit D-R3-01, real EDA 2026-12-09). Two segments
		// "cross at interior" when they intersect at a point that is
		// not a shared endpoint of both: a shared endpoint (chamfer
		// bridge meeting a shortened segment, consecutive segments) is
		// safe and allowed; anything else is SPLIT_RISK.
		var SEG_EPS = 0.01;
		function orient(ax, ay, bx, by, cx, cy) { return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax); }
		function onSeg(ax, ay, bx, by, px, py) { return px >= Math.min(ax, bx) - SEG_EPS && px <= Math.max(ax, bx) + SEG_EPS && py >= Math.min(ay, by) - SEG_EPS && py <= Math.max(ay, by) + SEG_EPS; }
		function isSharedEndpoint(px, py, a, b) {
			var nearA = (ptDist(px, py, a.sx, a.sy) <= SEG_EPS || ptDist(px, py, a.ex, a.ey) <= SEG_EPS);
			var nearB = (ptDist(px, py, b.sx, b.sy) <= SEG_EPS || ptDist(px, py, b.ex, b.ey) <= SEG_EPS);
			return nearA && nearB;
		}
		function segmentsCrossAtInterior(a, b) {
			var d1 = orient(b.sx, b.sy, b.ex, b.ey, a.sx, a.sy);
			var d2 = orient(b.sx, b.sy, b.ex, b.ey, a.ex, a.ey);
			var d3 = orient(a.sx, a.sy, a.ex, a.ey, b.sx, b.sy);
			var d4 = orient(a.sx, a.sy, a.ex, a.ey, b.ex, b.ey);
			if (((d1 > 0 && d2 < 0) || (d1 < 0 && d2 > 0)) && ((d3 > 0 && d4 < 0) || (d3 < 0 && d4 > 0))) return true;
			var ends = [[a.sx, a.sy], [a.ex, a.ey], [b.sx, b.sy], [b.ex, b.ey]];
			for (var i = 0; i < ends.length; i++) {
				var px = ends[i][0];
				var py = ends[i][1];
				var onA = Math.abs(orient(a.sx, a.sy, a.ex, a.ey, px, py)) <= SEG_EPS * Math.max(1, ptDist(a.sx, a.sy, a.ex, a.ey)) && onSeg(a.sx, a.sy, a.ex, a.ey, px, py);
				var onB = Math.abs(orient(b.sx, b.sy, b.ex, b.ey, px, py)) <= SEG_EPS * Math.max(1, ptDist(b.sx, b.sy, b.ex, b.ey)) && onSeg(b.sx, b.sy, b.ex, b.ey, px, py);
				if (onA && onB && !isSharedEndpoint(px, py, a, b)) return true;
			}
			return false;
		}
		// R3-01: full-state rollback snapshot (line multiset per touched
		// net+layer). Key-based checks cannot see an EDA-native split: a
		// split original keeps its id/key while its geometry is gone.
		// Taken before beginCommandGroup; verifyRollback compares the
		// whole segment multiset, not just keys.
		var lineRollbackSnapshot = null;
		// R3-07: pour snapshot (defs + fill counts) before begin, so a
		// rebuild result can be checked against reality and a rebuild
		// rollback can be verified. Null when the pour read API is
		// unavailable — then pours stay unverified, never "verified".
		var pourSnapshot = null;
		var pourRebuildCheck = null;
		function isDegeneratePolygon(poly) {
			if (!Array.isArray(poly) || poly[0] !== "R") return false;
			var w = Number(poly[3]);
			var h = Number(poly[4]);
			return (isFinite(w) && isFinite(h)) && (w <= 0.05 || h <= 0.05);
		}
		async function snapshotPours() {
			if (!eda.pcb_PrimitivePour || typeof eda.pcb_PrimitivePour.getAll !== "function") return null;
			try {
				var defs = (await eda.pcb_PrimitivePour.getAll()) || [];
				var out = { defs: [], fillsById: {} };
				for (var i = 0; i < defs.length; i++) {
					var p = defs[i];
					var id = String(readState(p, "getState_PrimitiveId", "primitiveId") || "");
					var poly = readState(p, "getState_Polygon", "polygon");
					out.defs.push({ id: id, net: String(readState(p, "getState_Net", "net") || ""), layer: Number(readState(p, "getState_Layer", "layer")), polygon: poly, degenerate: isDegeneratePolygon(poly) });
				}
				if (eda.pcb_PrimitivePoured && typeof eda.pcb_PrimitivePoured.getAll === "function") {
					var poured = (await eda.pcb_PrimitivePoured.getAll()) || [];
					for (var j = 0; j < poured.length; j++) {
						var pe = poured[j];
						var pid = String(readState(pe, "getState_PourPrimitiveId", "pourPrimitiveId") || "");
						if (!pid) pid = String(readState(pe, "getState_PrimitiveId", "primitiveId") || "");
						var fills = readState(pe, "getState_PourFills", "pourFills");
						var n = Array.isArray(fills) ? fills.length : 1;
						if (pid) out.fillsById[pid] = (out.fillsById[pid] || 0) + n;
					}
				}
				return out;
			} catch (_) {
				return null;
			}
		}
		// R3-07: pour rollback verification. Compares the post-rollback
		// pour defs + fill counts against the pre-begin snapshot. Equal
		// means the rebuild was inside the transaction and rolled back;
		// anything else (or an unreadable snapshot) is STATE_UNKNOWN.
		async function verifyPourRollback() {
			if (!pourSnapshot) return { ok: false, reason: "铺铜重建已尝试且回滚前铺铜快照不可用（pcb_PrimitivePour/pcb_PrimitivePoured 读取失败），无法确认铺铜是否恢复。" };
			var after = await snapshotPours();
			if (!after) return { ok: false, reason: "铺铜回滚验证无法重读铺铜，铺铜状态未知。" };
			if (after.defs.length !== pourSnapshot.defs.length) {
				return { ok: false, reason: "铺铜回滚验证：铺铜定义数量与应用前不一致（" + pourSnapshot.defs.length + " → " + after.defs.length + "）。" };
			}
			for (var i = 0; i < pourSnapshot.defs.length; i++) {
				var d = pourSnapshot.defs[i];
				var before = pourSnapshot.fillsById[d.id] || 0;
				var now = after.fillsById[d.id] || 0;
				if (before !== now) {
					return { ok: false, reason: "铺铜回滚验证：铺铜 " + (d.id || d.net) + " 填充数与应用前不一致（" + before + " → " + now + "），铺铜未完全恢复。" };
				}
			}
			return { ok: true };
		}

		// Pre-resolve every attribute & line target BEFORE mutating canvas
		var resolvedAttrs = [];
		var skippedOps = [];
		if (modAttrs.length) {
			var allAttrs = (await eda.pcb_PrimitiveAttribute.getAll()) || [];
			var attrsById = {};
			for (var i = 0; i < allAttrs.length; i++) {
				var aid = String(readState(allAttrs[i], "getState_PrimitiveId", "primitiveId") || "");
				if (aid) attrsById[aid] = allAttrs[i];
			}
			for (var aIdx = 0; aIdx < modAttrs.length; aIdx++) {
				var aOp = modAttrs[aIdx];
				var aRes = resolveAttributeTarget(aOp, attrsById, allAttrs);
				if (!aRes.target) {
					throw new Error("丝印属性匹配失败：" + aRes.reason);
				}
				// LC-04: locked attributes abort the whole batch, exactly
				// like locked lines below.
				if (readState(aRes.target, "getState_PrimitiveLock", "primitiveLock") === true) {
					throw new Error("目标丝印在画布上已锁定，无法安全重排：" + (aOp.designator || aOp.primitiveId));
				}
				resolvedAttrs.push({
					id: String(readState(aRes.target, "getState_PrimitiveId", "primitiveId")),
					op: aOp,
					matchedBy: aRes.matchedBy
				});
			}
		}

		var resolvedLines = [];
		if (modLines.length) {
			var allLines = (await eda.pcb_PrimitiveLine.getAll()) || [];
			var linesById = {};
			for (var j = 0; j < allLines.length; j++) {
				var lid = String(readState(allLines[j], "getState_PrimitiveId", "primitiveId") || "");
				if (lid) linesById[lid] = allLines[j];
			}
			for (var lIdx = 0; lIdx < modLines.length; lIdx++) {
				var lOp = modLines[lIdx];
				var lRes = resolveLineTarget(lOp, linesById, allLines);
				if (!lRes.target) {
					throw new Error("走线匹配失败：" + lRes.reason);
				}
				if (readState(lRes.target, "getState_PrimitiveLock", "primitiveLock") === true) {
					throw new Error("目标走线在画布上已锁定，无法安全倒角：" + (lOp.primitiveId || lOp.net));
				}
				resolvedLines.push({
					id: String(readState(lRes.target, "getState_PrimitiveId", "primitiveId")),
					op: lOp,
					reversed: lRes.reversed,
					matchedBy: lRes.matchedBy
				});
			}
		}

		// R2-06: dedup pre-check BEFORE begin. If creations exist but the
		// corresponding getAll is missing or throws, refuse with
		// DEDUP_UNAVAILABLE while no command group is open (no rollback
		// needed). The in-group scans below stay as a second check.
		if (createStrs.length) {
			if (!eda.pcb_PrimitiveString || typeof eda.pcb_PrimitiveString.getAll !== "function") {
				var dedupErrS = new Error("创建去重不可用：无法读取已有标脚字符串（pcb_PrimitiveString.getAll 不可用），为避免重复创建已拒绝应用。");
				dedupErrS.code = "DEDUP_UNAVAILABLE";
				throw dedupErrS;
			}
			try {
				await eda.pcb_PrimitiveString.getAll();
			} catch (probeErrS) {
				var dedupErrS2 = new Error("创建去重不可用：读取已有标脚字符串失败（" + errMsg(probeErrS) + "），为避免重复创建已拒绝应用。");
				dedupErrS2.code = "DEDUP_UNAVAILABLE";
				throw dedupErrS2;
			}
		}
		if (createLines.length) {
			if (!eda.pcb_PrimitiveLine || typeof eda.pcb_PrimitiveLine.getAll !== "function") {
				var dedupErrL = new Error("创建去重不可用：无法读取已有走线（pcb_PrimitiveLine.getAll 不可用），为避免重复创建已拒绝应用。");
				dedupErrL.code = "DEDUP_UNAVAILABLE";
				throw dedupErrL;
			}
			try {
				await eda.pcb_PrimitiveLine.getAll();
			} catch (probeErrL) {
				var dedupErrL2 = new Error("创建去重不可用：读取已有走线失败（" + errMsg(probeErrL) + "），为避免重复创建已拒绝应用。");
				dedupErrL2.code = "DEDUP_UNAVAILABLE";
				throw dedupErrL2;
			}
		}

		// R3-01: split guard + snapshots, BEFORE beginCommandGroup.
		// The guard compares each new/moved segment against the
		// POST-MODIFY geometry: modify_lines run before create_lines in
		// the group, so a chamfer bridge whose endpoint lies on the
		// ORIGINAL (pre-shorten) segment is safe — the segment is
		// shortened first and the bridge then meets its endpoint. The
		// guard therefore replaces each modified line by its new
		// geometry before checking creates, and checks each modify
		// against the other lines' post-modify geometry. Any remaining
		// interior crossing (same net + same layer) is SPLIT_RISK: EDA
		// would split the existing line and rollback could not restore
		// it, so the whole batch is refused with the canvas untouched.
		// Locked lines crossed by a create/modify are called out in the
		// message (R3-04: a lock does not stop EDA from splitting).
		{
			var guardSegments = [];
			for (var gi = 0; gi < createLines.length; gi++) {
				var co = createLines[gi];
				guardSegments.push({ kind: "create", op: co, id: null, net: String(co.net || ""), layer: Number(co.layer), sx: Number(co.startX), sy: Number(co.startY), ex: Number(co.endX), ey: Number(co.endY) });
			}
			for (var gj = 0; gj < resolvedLines.length; gj++) {
				var gItem = resolvedLines[gj];
				var glo = gItem.op;
				guardSegments.push({ kind: "modify", op: glo, id: gItem.id, net: String(glo.net || ""), layer: Number(glo.layer), sx: Number(glo.startX), sy: Number(glo.startY), ex: Number(glo.endX), ey: Number(glo.endY) });
			}
			if (guardSegments.length) {
				var preBeginLines = (await eda.pcb_PrimitiveLine.getAll()) || [];
				var baseLines = [];
				for (var bi = 0; bi < preBeginLines.length; bi++) {
					var bl0 = preBeginLines[bi];
					baseLines.push({
						id: String(readState(bl0, "getState_PrimitiveId", "primitiveId") || ""),
						net: String(readState(bl0, "getState_Net", "net") || ""),
						layer: Number(readState(bl0, "getState_Layer", "layer")),
						sx: Number(readState(bl0, "getState_StartX", "startX")),
						sy: Number(readState(bl0, "getState_StartY", "startY")),
						ex: Number(readState(bl0, "getState_EndX", "endX")),
						ey: Number(readState(bl0, "getState_EndY", "endY")),
						locked: readState(bl0, "getState_PrimitiveLock", "primitiveLock") === true
					});
				}
				for (var ri = 0; ri < resolvedLines.length; ri++) {
					var rItem = resolvedLines[ri];
					var rlo = rItem.op;
					for (var bi2 = 0; bi2 < baseLines.length; bi2++) {
						if (baseLines[bi2].id && baseLines[bi2].id === rItem.id) {
							baseLines[bi2].sx = Number(rlo.startX);
							baseLines[bi2].sy = Number(rlo.startY);
							baseLines[bi2].ex = Number(rlo.endX);
							baseLines[bi2].ey = Number(rlo.endY);
						}
					}
				}
				var splitFail = function (gs, other) {
					var err = new Error("本次" + (gs.kind === "create" ? "创建" : "移动") + "的走线会与同网络既有走线相交（网络 " + gs.net + "，层 " + gs.layer + "），嘉立创 EDA 会原生分割既有走线且回滚无法恢复，已拒绝应用，请改用不相交的走线或磁盘写回。" + (other && other.locked ? "被相交的走线已锁定，但锁定不会阻止 EDA 分割。" : ""));
					err.code = "SPLIT_RISK";
					throw err;
				};
				for (var si = 0; si < guardSegments.length; si++) {
					var gs = guardSegments[si];
					for (var sj = 0; sj < baseLines.length; sj++) {
						var bl = baseLines[sj];
						if (gs.kind === "modify" && bl.id && bl.id === gs.id) continue;
						if (bl.net !== gs.net || bl.layer !== gs.layer) continue;
						if (segmentsCrossAtInterior(gs, bl)) splitFail(gs, bl);
					}
				}
				for (var pi = 0; pi < guardSegments.length; pi++) {
					for (var pj = pi + 1; pj < guardSegments.length; pj++) {
						var pa = guardSegments[pi];
						var pb = guardSegments[pj];
						if (pa.net !== pb.net || pa.layer !== pb.layer) continue;
						if (segmentsCrossAtInterior(pa, pb)) splitFail(pa, null);
					}
				}
				// R3-01: full-state rollback snapshot from the same read.
				var touched = {};
				var touchedList = [];
				var touchKey = function (net, layer) { return String(net || "") + "|" + Number(layer); };
				for (var ci = 0; ci < createLines.length; ci++) {
					var tk = touchKey(createLines[ci].net, createLines[ci].layer);
					if (!touched[tk]) { touched[tk] = true; touchedList.push(tk); }
				}
				for (var ti = 0; ti < resolvedLines.length; ti++) {
					var tk2 = touchKey(resolvedLines[ti].op.net, resolvedLines[ti].op.layer);
					if (!touched[tk2]) { touched[tk2] = true; touchedList.push(tk2); }
				}
				lineRollbackSnapshot = { touched: touchedList, segments: {} };
				for (var li = 0; li < preBeginLines.length; li++) {
					var sl = preBeginLines[li];
					var sk = String(readState(sl, "getState_Net", "net") || "") + "|" + Number(readState(sl, "getState_Layer", "layer"));
					if (!touched[sk]) continue;
					if (!lineRollbackSnapshot.segments[sk]) lineRollbackSnapshot.segments[sk] = [];
					lineRollbackSnapshot.segments[sk].push(lineKey(readState(sl, "getState_Net", "net"), readState(sl, "getState_Layer", "layer"), readState(sl, "getState_StartX", "startX"), readState(sl, "getState_StartY", "startY"), readState(sl, "getState_EndX", "endX"), readState(sl, "getState_EndY", "endY")));
				}
				for (var sk2 in lineRollbackSnapshot.segments) lineRollbackSnapshot.segments[sk2].sort();
			}
			if (autoRebuildPours) pourSnapshot = await snapshotPours();
		}

		throwIfAborted();
		var groupName = String(ops.command_group_name || "LayoutPolish 实时画布修改");

		function stringKey(text, x, y, layer) {
			return [String(text), Number(x).toFixed(4), Number(y).toFixed(4), Number(layer)].join("|");
		}
		function lineKey(net, layer, sx, sy, ex, ey) {
			var a = [Number(sx).toFixed(4), Number(sy).toFixed(4)].join(",");
			var b = [Number(ex).toFixed(4), Number(ey).toFixed(4)].join(",");
			var ends = a <= b ? a + "->" + b : b + "->" + a;
			return [String(net || ""), Number(layer), ends].join("|");
		}

		// LC-06: re-read the target right before each modify. Resolution
		// happened before beginCommandGroup; the user may have edited the
		// canvas in between (TOCTOU). Any drift aborts the whole batch.
		async function recheckAttrBeforeModify(item) {
			var fresh = (await eda.pcb_PrimitiveAttribute.getAll()) || [];
			var cur = null;
			for (var i = 0; i < fresh.length; i++) {
				if (String(readState(fresh[i], "getState_PrimitiveId", "primitiveId") || "") === item.id) { cur = fresh[i]; break; }
			}
			if (!cur) throw new Error("目标丝印在应用过程中已失效（" + (item.op.designator || item.id) + "），已中止并回滚。");
			if (readState(cur, "getState_PrimitiveLock", "primitiveLock") === true) {
				throw new Error("目标丝印在应用过程中被锁定（" + (item.op.designator || item.id) + "），已中止并回滚。");
			}
			var ao = item.op;
			if (ao.oldX !== undefined && ao.oldY !== undefined) {
				var cx = Number(readState(cur, "getState_X", "x"));
				var cy = Number(readState(cur, "getState_Y", "y"));
				if (ptDist(cx, cy, ao.oldX, ao.oldY) > 2.5) {
					throw new Error("目标丝印在应用过程中已被移动（" + (item.op.designator || item.id) + "），已中止并回滚。");
				}
			}
			// R4-02: snapshot the observed pre-modify field values (see app.js).
			item.preBegin = {
				x: readState(cur, "getState_X", "x"),
				y: readState(cur, "getState_Y", "y"),
				rotation: readState(cur, "getState_Rotation", "rotation"),
				fontSize: readState(cur, "getState_FontSize", "fontSize"),
				lineWidth: readState(cur, "getState_LineWidth", "lineWidth"),
				layer: readState(cur, "getState_Layer", "layer"),
				mirror: readState(cur, "getState_Mirror", "mirror"),
				value: readState(cur, "getState_Value", "value"),
				primitiveLock: readState(cur, "getState_PrimitiveLock", "primitiveLock"),
			};
		}
		async function recheckLineBeforeModify(item) {
			var fresh = (await eda.pcb_PrimitiveLine.getAll()) || [];
			var cur = null;
			for (var i = 0; i < fresh.length; i++) {
				if (String(readState(fresh[i], "getState_PrimitiveId", "primitiveId") || "") === item.id) { cur = fresh[i]; break; }
			}
			if (!cur) throw new Error("目标走线在应用过程中已失效（" + (item.op.primitiveId || item.op.net) + "），已中止并回滚。");
			if (readState(cur, "getState_PrimitiveLock", "primitiveLock") === true) {
				throw new Error("目标走线在应用过程中被锁定（" + (item.op.primitiveId || item.op.net) + "），已中止并回滚。");
			}
			var lo = item.op;
			if (lo.oldStartX !== undefined && lo.oldEndX !== undefined) {
				var csx = Number(readState(cur, "getState_StartX", "startX"));
				var csy = Number(readState(cur, "getState_StartY", "startY"));
				var cex = Number(readState(cur, "getState_EndX", "endX"));
				var cey = Number(readState(cur, "getState_EndY", "endY"));
				var fwd = ptDist(csx, csy, lo.oldStartX, lo.oldStartY) <= 2.5 && ptDist(cex, cey, lo.oldEndX, lo.oldEndY) <= 2.5;
				var rev = ptDist(csx, csy, lo.oldEndX, lo.oldEndY) <= 2.5 && ptDist(cex, cey, lo.oldStartX, lo.oldStartY) <= 2.5;
				if (!fwd && !rev) throw new Error("目标走线在应用过程中已被移动（" + (item.op.primitiveId || item.op.net) + "），已中止并回滚。");
			}
			// R4-02: same pre-modify snapshot as for attributes (see above).
			item.preBegin = {
				startX: readState(cur, "getState_StartX", "startX"),
				startY: readState(cur, "getState_StartY", "startY"),
				endX: readState(cur, "getState_EndX", "endX"),
				endY: readState(cur, "getState_EndY", "endY"),
				lineWidth: readState(cur, "getState_LineWidth", "lineWidth"),
				primitiveLock: readState(cur, "getState_PrimitiveLock", "primitiveLock"),
			};
		}

		// LC-02: a rollback is only claimed after it is verified by
		// re-reading every target THIS batch actually modified and
		// comparing with its old value, and by confirming every object
		// this batch created is gone again. Targets the batch never
		// touched are NOT verified: a user edit to them between resolve
		// and modify is the user's own state, not a rollback failure
		// (verifying them would wrongly report STATE_UNKNOWN when the
		// user simply moved an object mid-apply).
		// Unverifiable rollback => STATE_UNKNOWN, never "已回滚".
		async function verifyRollback() {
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
			var _rbNum = function (cur, getter, prop, snapVal, oldVal, newVal) {
				if (newVal === undefined) return { skip: true };
				var v = readState(cur, getter, prop);
				if (v === undefined || v === null || !Number.isFinite(Number(v))) return { skip: true };
				var n = Number(v);
				if (snapVal !== undefined && Number.isFinite(Number(snapVal))) {
					return Math.abs(n - Number(snapVal)) <= 0.01 ? { ok: true } : { ok: false, problem: "未恢复到修改前的值（修改前 " + snapVal + "，实际 " + v + "）" };
				}
				if (oldVal !== undefined) {
					return Math.abs(n - Number(oldVal)) <= 0.01 ? { ok: true } : { ok: false, problem: "未恢复到原值（原值 " + oldVal + "，实际 " + v + "）" };
				}
				return { ok: false, problem: "旧值未记录，无法确认是否恢复（实际 " + v + "）" };
			};
			var _rbSame = function (cur, getter, prop, snapVal, oldVal, newVal) {
				if (newVal === undefined) return { skip: true };
				var v = readState(cur, getter, prop);
				if (v === undefined || v === null) return { skip: true };
				if (snapVal !== undefined) {
					return String(v) === String(snapVal) ? { ok: true } : { ok: false, problem: "未恢复到修改前的值（修改前 " + snapVal + "，实际 " + v + "）" };
				}
				if (oldVal !== undefined) {
					return String(v) === String(oldVal) ? { ok: true } : { ok: false, problem: "未恢复到原值（原值 " + oldVal + "，实际 " + v + "）" };
				}
				return { ok: false, problem: "旧值未记录，无法确认是否恢复（实际 " + v + "）" };
			};
			var _rbFieldProblem = function (fieldLabel, r) {
				if (r.skip || r.ok) return null;
				return fieldLabel + r.problem;
			};
			try {
				if (modifiedAttrs.length) {
					var fresh = (await eda.pcb_PrimitiveAttribute.getAll()) || [];
					var byId = {};
					for (var i = 0; i < fresh.length; i++) {
						var aid = String(readState(fresh[i], "getState_PrimitiveId", "primitiveId") || "");
						if (aid) byId[aid] = fresh[i];
					}
					for (var a = 0; a < modifiedAttrs.length; a++) {
						var item = modifiedAttrs[a];
						var cur = byId[item.id];
						if (!cur) return { ok: false, reason: "回滚验证：丝印 " + (item.op.designator || item.id) + " 在画布上找不到了。" };
						var ao = item.op;
						var aLabel = item.op.designator || item.id;
						var aSnap = item.preBegin || {};
						// All mismatched fields are named in one reason (like
						// reconcile's drift report), not just the first one.
						var aProblems = [];
						if (aSnap.x !== undefined && aSnap.y !== undefined) {
							var cx = Number(readState(cur, "getState_X", "x"));
							var cy = Number(readState(cur, "getState_Y", "y"));
							if (ptDist(cx, cy, aSnap.x, aSnap.y) > 0.01) {
								aProblems.push("坐标未恢复到修改前的值（修改前 (" + aSnap.x + "," + aSnap.y + ")，实际 (" + cx + "," + cy + ")）");
							}
						} else if (ao.oldX !== undefined && ao.oldY !== undefined) {
							var cx2 = Number(readState(cur, "getState_X", "x"));
							var cy2 = Number(readState(cur, "getState_Y", "y"));
							if (ptDist(cx2, cy2, ao.oldX, ao.oldY) > 0.01) {
								aProblems.push("坐标未恢复到原值（原值 (" + ao.oldX + "," + ao.oldY + ")，实际 (" + cx2 + "," + cy2 + ")）");
							}
						} else {
							aProblems.push("坐标旧值未记录，无法确认坐标是否恢复");
						}
						var aChecks = [
							["角度", _rbNum(cur, "getState_Rotation", "rotation", aSnap.rotation, ao.oldRotation, ao.rotation)],
							["字号", _rbNum(cur, "getState_FontSize", "fontSize", aSnap.fontSize, ao.oldFontSize, ao.fontSize)],
							["线宽", _rbNum(cur, "getState_LineWidth", "lineWidth", aSnap.lineWidth, ao.oldLineWidth, ao.lineWidth)],
							["层", _rbNum(cur, "getState_Layer", "layer", aSnap.layer, ao.oldLayer, ao.layer)],
							["镜像", _rbSame(cur, "getState_Mirror", "mirror", aSnap.mirror, ao.oldMirror === undefined ? undefined : Boolean(ao.oldMirror), ao.mirror === undefined ? undefined : Boolean(ao.mirror))],
							["值", _rbSame(cur, "getState_Value", "value", aSnap.value, ao.oldValue, ao.value)],
						];
						for (var f = 0; f < aChecks.length; f++) {
							var aProblem = _rbFieldProblem(aChecks[f][0], aChecks[f][1]);
							if (aProblem) aProblems.push(aProblem);
						}
						// R3-04: the recheck refused locked targets, so the
						// snapshot lock is false; a lock present after rollback
						// means the canvas was not restored to its pre-begin state.
						var aLock = readState(cur, "getState_PrimitiveLock", "primitiveLock") === true;
						if (aLock !== (aSnap.primitiveLock === true)) {
							aProblems.push("锁定状态未恢复到修改前（修改前 " + (aSnap.primitiveLock === true ? "已锁定" : "未锁定") + "，实际 " + (aLock ? "已锁定" : "未锁定") + "）");
						}
						if (aProblems.length) return { ok: false, reason: "回滚验证：丝印 " + aLabel + " " + aProblems.join("；") + "。" };
					}
				}
				if (modifiedLines.length) {
					var freshLines = (await eda.pcb_PrimitiveLine.getAll()) || [];
					var byIdL = {};
					for (var j = 0; j < freshLines.length; j++) {
						var lid = String(readState(freshLines[j], "getState_PrimitiveId", "primitiveId") || "");
						if (lid) byIdL[lid] = freshLines[j];
					}
					for (var b = 0; b < modifiedLines.length; b++) {
						var lItem = modifiedLines[b];
						var curL = byIdL[lItem.id];
						if (!curL) return { ok: false, reason: "回滚验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 在画布上找不到了。" };
						var lo = lItem.op;
						var lLabel = lItem.op.primitiveId || lItem.op.net;
						var lSnap = lItem.preBegin || {};
						var lProblems = [];
						var csx = Number(readState(curL, "getState_StartX", "startX"));
						var csy = Number(readState(curL, "getState_StartY", "startY"));
						var cex = Number(readState(curL, "getState_EndX", "endX"));
						var cey = Number(readState(curL, "getState_EndY", "endY"));
						var matchEnds = function (sx, sy, ex, ey) { return (ptDist(csx, csy, sx, sy) <= 0.01 && ptDist(cex, cey, ex, ey) <= 0.01) || (ptDist(csx, csy, ex, ey) <= 0.01 && ptDist(cex, cey, sx, sy) <= 0.01); };
						if (lSnap.startX !== undefined && lSnap.endX !== undefined) {
							if (!matchEnds(lSnap.startX, lSnap.startY, lSnap.endX, lSnap.endY)) lProblems.push("端点未恢复到修改前的值（修改前 (" + lSnap.startX + "," + lSnap.startY + ")->(" + lSnap.endX + "," + lSnap.endY + ")，实际 (" + csx + "," + csy + ")->(" + cex + "," + cey + ")）");
						} else if (lo.oldStartX !== undefined && lo.oldEndX !== undefined) {
							if (!matchEnds(lo.oldStartX, lo.oldStartY, lo.oldEndX, lo.oldEndY)) lProblems.push("端点未恢复到原值（原值 (" + lo.oldStartX + "," + lo.oldStartY + ")->(" + lo.oldEndX + "," + lo.oldEndY + ")，实际 (" + csx + "," + csy + ")->(" + cex + "," + cey + ")）");
						} else {
							lProblems.push("端点旧值未记录，无法确认端点是否恢复");
						}
						var wProblem = _rbFieldProblem("线宽", _rbNum(curL, "getState_LineWidth", "lineWidth", lSnap.lineWidth, lo.oldLineWidth, lo.lineWidth));
						if (wProblem) lProblems.push(wProblem);
						var lLock = readState(curL, "getState_PrimitiveLock", "primitiveLock") === true;
						if (lLock !== (lSnap.primitiveLock === true)) {
							lProblems.push("锁定状态未恢复到修改前（修改前 " + (lSnap.primitiveLock === true ? "已锁定" : "未锁定") + "，实际 " + (lLock ? "已锁定" : "未锁定") + "）");
						}
						if (lProblems.length) return { ok: false, reason: "回滚验证：走线 " + lLabel + " " + lProblems.join("；") + "。" };
					}
				}
				if (createdStringKeys.length) {
					// R2-06: a missing/unreadable string list means the rollback
					// of creations is unverifiable — never silently skip it.
					if (!eda.pcb_PrimitiveString || typeof eda.pcb_PrimitiveString.getAll !== "function") {
						return { ok: false, reason: "回滚验证无法读取标脚字符串（pcb_PrimitiveString.getAll 不可用），回滚结果未知。" };
					}
					var freshStrs = (await eda.pcb_PrimitiveString.getAll()) || [];
					var strKeySet = {};
					for (var s = 0; s < freshStrs.length; s++) {
						var st = freshStrs[s];
						strKeySet[stringKey(readState(st, "getState_Text", "text"), readState(st, "getState_X", "x"), readState(st, "getState_Y", "y"), readState(st, "getState_Layer", "layer"))] = true;
					}
					for (var d = 0; d < createdStringKeys.length; d++) {
						if (strKeySet[createdStringKeys[d]]) return { ok: false, reason: "回滚验证：新建标脚字符串未被回滚删除。" };
					}
				}
				if (createdLineKeys.length) {
					// R2-06: same as strings above — unverifiable is UNKNOWN.
					if (!eda.pcb_PrimitiveLine || typeof eda.pcb_PrimitiveLine.getAll !== "function") {
						return { ok: false, reason: "回滚验证无法读取走线（pcb_PrimitiveLine.getAll 不可用），回滚结果未知。" };
					}
					var freshLines2 = (await eda.pcb_PrimitiveLine.getAll()) || [];
					var lineKeySet = {};
					for (var m = 0; m < freshLines2.length; m++) {
						var ln = freshLines2[m];
						lineKeySet[lineKey(readState(ln, "getState_Net", "net"), readState(ln, "getState_Layer", "layer"), readState(ln, "getState_StartX", "startX"), readState(ln, "getState_StartY", "startY"), readState(ln, "getState_EndX", "endX"), readState(ln, "getState_EndY", "endY"))] = true;
					}
					for (var e = 0; e < createdLineKeys.length; e++) {
						if (lineKeySet[createdLineKeys[e]]) return { ok: false, reason: "回滚验证：新建走线未被回滚删除。" };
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
					if (!eda.pcb_PrimitiveLine || typeof eda.pcb_PrimitiveLine.getAll !== "function") {
						return { ok: false, reason: "回滚验证无法读取走线（pcb_PrimitiveLine.getAll 不可用），回滚结果未知。" };
					}
					var freshLines3 = (await eda.pcb_PrimitiveLine.getAll()) || [];
					var now = {};
					for (var n = 0; n < freshLines3.length; n++) {
						var fl = freshLines3[n];
						var nk = String(readState(fl, "getState_Net", "net") || "") + "|" + Number(readState(fl, "getState_Layer", "layer"));
						if (lineRollbackSnapshot.touched.indexOf(nk) < 0) continue;
						if (!now[nk]) now[nk] = [];
						now[nk].push(lineKey(readState(fl, "getState_Net", "net"), readState(fl, "getState_Layer", "layer"), readState(fl, "getState_StartX", "startX"), readState(fl, "getState_StartY", "startY"), readState(fl, "getState_EndX", "endX"), readState(fl, "getState_EndY", "endY")));
					}
					for (var nk2 in now) now[nk2].sort();
					for (var t = 0; t < lineRollbackSnapshot.touched.length; t++) {
						var tk = lineRollbackSnapshot.touched[t];
						var before = JSON.stringify(lineRollbackSnapshot.segments[tk] || []);
						var after = JSON.stringify(now[tk] || []);
						if (before !== after) {
							return { ok: false, reason: "回滚验证：网络/层 " + tk + " 的走线集合与应用前不一致（可能发生原生分割、碎片残留或原走线段丢失），回滚未完全恢复。" };
						}
					}
				}
				return { ok: true };
			} catch (err) {
				return { ok: false, reason: "回滚验证重读画布失败：" + errMsg(err) };
			}
		}

		// LC-09: post-commit verification. A commit that did not throw is
		// APPLIED_UNVERIFIED until every target is re-read and compared.
		// R3-08: compare EVERY field the op asked to change, not just
		// coordinates/endpoints. A field the EDA silently dropped (real
		// EDA: fontSize 45 -> 99 drift reported APPLIED_VERIFIED) must
		// fail verification. A field that cannot be read back at all in
		// this EDA version (getter missing and no plain property) is
		// skipped, never failed — unreadable is not proof of drift.
		async function verifyAppliedAfterCommit(createdStrKeys, createdLineKeys) {
			function numClose(curVal, expected) {
				if (curVal === undefined || curVal === null) return true;
				var n = Number(curVal);
				if (!isFinite(n)) return true;
				return Math.abs(n - Number(expected)) <= 0.01;
			}
			try {
				if (resolvedAttrs.length) {
					var fresh = (await eda.pcb_PrimitiveAttribute.getAll()) || [];
					var byId = {};
					for (var i = 0; i < fresh.length; i++) {
						var aid = String(readState(fresh[i], "getState_PrimitiveId", "primitiveId") || "");
						if (aid) byId[aid] = fresh[i];
					}
					for (var a = 0; a < resolvedAttrs.length; a++) {
						var item = resolvedAttrs[a];
						var cur = byId[item.id];
						if (!cur) return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 在画布上找不到了。" };
						var ao = item.op;
						if (Math.abs(Number(readState(cur, "getState_X", "x")) - Number(ao.x)) > 0.01
							|| Math.abs(Number(readState(cur, "getState_Y", "y")) - Number(ao.y)) > 0.01) {
							return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 坐标与期望不符。" };
						}
						if (ao.rotation !== undefined && Math.abs(Number(readState(cur, "getState_Rotation", "rotation")) - Number(ao.rotation)) > 0.01) {
							return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 朝向与期望不符。" };
						}
						if (ao.fontSize !== undefined && !numClose(readState(cur, "getState_FontSize", "fontSize"), ao.fontSize)) {
							return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 字号与期望不符（期望 " + ao.fontSize + "，实际 " + readState(cur, "getState_FontSize", "fontSize") + "）。" };
						}
						if (ao.lineWidth !== undefined && !numClose(readState(cur, "getState_LineWidth", "lineWidth"), ao.lineWidth)) {
							return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 线宽与期望不符。" };
						}
						if (ao.layer !== undefined && !numClose(readState(cur, "getState_Layer", "layer"), ao.layer)) {
							return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 层与期望不符。" };
						}
						if (ao.mirror !== undefined) {
							var mv = readState(cur, "getState_Mirror", "mirror");
							if (mv !== undefined && mv !== null && Boolean(mv) !== Boolean(ao.mirror)) {
								return { ok: false, reason: "提交后验证：丝印 " + (item.op.designator || item.id) + " 镜像与期望不符。" };
							}
						}
						if (ao.value !== undefined) {
							var vv = readState(cur, "getState_Value", "value");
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
						var lockedNow = readState(cur, "getState_PrimitiveLock", "primitiveLock") === true;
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
					if (!eda.pcb_PrimitiveLine || typeof eda.pcb_PrimitiveLine.getAll !== "function") {
						return { ok: false, reason: "提交后验证无法读取走线（pcb_PrimitiveLine.getAll 不可用），提交结果未知。" };
					}
					var freshLines = (await eda.pcb_PrimitiveLine.getAll()) || [];
					var byIdL = {};
					var keySet = {};
					for (var j = 0; j < freshLines.length; j++) {
						var l = freshLines[j];
						var lid = String(readState(l, "getState_PrimitiveId", "primitiveId") || "");
						if (lid) byIdL[lid] = l;
						keySet[lineKey(readState(l, "getState_Net", "net"), readState(l, "getState_Layer", "layer"), readState(l, "getState_StartX", "startX"), readState(l, "getState_StartY", "startY"), readState(l, "getState_EndX", "endX"), readState(l, "getState_EndY", "endY"))] = true;
					}
					for (var b = 0; b < resolvedLines.length; b++) {
						var lItem = resolvedLines[b];
						var curL = byIdL[lItem.id];
						if (!curL) return { ok: false, reason: "提交后验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 在画布上找不到了。" };
						var lo = lItem.op;
						var csx = Number(readState(curL, "getState_StartX", "startX"));
						var csy = Number(readState(curL, "getState_StartY", "startY"));
						var cex = Number(readState(curL, "getState_EndX", "endX"));
						var cey = Number(readState(curL, "getState_EndY", "endY"));
						var expSx = lItem.reversed ? Number(lo.endX) : Number(lo.startX);
						var expSy = lItem.reversed ? Number(lo.endY) : Number(lo.startY);
						var expEx = lItem.reversed ? Number(lo.startX) : Number(lo.endX);
						var expEy = lItem.reversed ? Number(lo.startY) : Number(lo.endY);
						if (ptDist(csx, csy, expSx, expSy) > 0.01 || ptDist(cex, cey, expEx, expEy) > 0.01) {
							return { ok: false, reason: "提交后验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 端点与期望不符。" };
						}
						// R3-08: line width and net are part of the op; verify
						// them too. Unreadable fields are skipped, not failed.
						if (lo.lineWidth !== undefined && !numClose(readState(curL, "getState_LineWidth", "lineWidth"), lo.lineWidth)) {
							return { ok: false, reason: "提交后验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 线宽与期望不符。" };
						}
						if (lo.net !== undefined) {
							var nv = readState(curL, "getState_Net", "net");
							if (nv !== undefined && nv !== null && String(nv) !== String(lo.net)) {
								return { ok: false, reason: "提交后验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 网络与期望不符。" };
							}
						}
						// R3-04: same lock-drift check as for attributes.
						var lockedNowL = readState(curL, "getState_PrimitiveLock", "primitiveLock") === true;
						if (lo.primitiveLock === true && !lockedNowL) {
							return { ok: false, reason: "提交后验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 要求锁定但锁定未生效。" };
						}
						if (lo.primitiveLock !== true && lockedNowL) {
							return { ok: false, reason: "提交后验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 在提交后处于锁定状态，无法确认修改是否在锁定下执行。" };
						}
					}
					// R3-08: created lines are verified by full fields, not
					// just by the geometry key: a created line whose width
					// drifted must not pass.
					if (createdLineKeys.length) {
						var createdKeySet = {};
						for (var ck = 0; ck < createdLineKeys.length; ck++) createdKeySet[createdLineKeys[ck]] = true;
						var lineByKey = {};
						for (var lk = 0; lk < freshLines.length; lk++) {
							var ll = freshLines[lk];
							lineByKey[lineKey(readState(ll, "getState_Net", "net"), readState(ll, "getState_Layer", "layer"), readState(ll, "getState_StartX", "startX"), readState(ll, "getState_StartY", "startY"), readState(ll, "getState_EndX", "endX"), readState(ll, "getState_EndY", "endY"))] = ll;
						}
						for (var c = 0; c < createdLineKeys.length; c++) {
							if (!keySet[createdLineKeys[c]]) return { ok: false, reason: "提交后验证：新建走线在画布上找不到了。" };
						}
						for (var co2 = 0; co2 < createLines.length; co2++) {
							var co = createLines[co2];
							var ckey = lineKey(co.net || "", co.layer, co.startX, co.startY, co.endX, co.endY);
							if (!createdKeySet[ckey]) continue;
							var curC = lineByKey[ckey];
							if (!curC) continue;
							if (co.lineWidth !== undefined && !numClose(readState(curC, "getState_LineWidth", "lineWidth"), co.lineWidth)) {
								return { ok: false, reason: "提交后验证：新建走线线宽与期望不符（网络 " + (co.net || "") + "）。" };
							}
						}
					}
				}
				if (createdStrKeys.length) {
					// R2-06: a missing/unreadable string list means the commit
					// of creations is unverifiable — never silently skip it.
					if (!eda.pcb_PrimitiveString || typeof eda.pcb_PrimitiveString.getAll !== "function") {
						return { ok: false, reason: "提交后验证无法读取标脚字符串（pcb_PrimitiveString.getAll 不可用），提交结果未知。" };
					}
					var freshStrs = (await eda.pcb_PrimitiveString.getAll()) || [];
					var strKeySet = {};
					for (var s = 0; s < freshStrs.length; s++) {
						var st = freshStrs[s];
						strKeySet[stringKey(readState(st, "getState_Text", "text"), readState(st, "getState_X", "x"), readState(st, "getState_Y", "y"), readState(st, "getState_Layer", "layer"))] = true;
					}
					for (var d = 0; d < createdStrKeys.length; d++) {
						if (!strKeySet[createdStrKeys[d]]) return { ok: false, reason: "提交后验证：新建标脚字符串在画布上找不到了。" };
					}
					// R3-08: created strings are verified by full fields, not
					// just by the text/position key: a string whose fontSize
					// or lineWidth drifted must not pass.
					var createdStrKeySet = {};
					for (var csk = 0; csk < createdStrKeys.length; csk++) createdStrKeySet[createdStrKeys[csk]] = true;
					var strByKey = {};
					for (var sb = 0; sb < freshStrs.length; sb++) {
						var sb0 = freshStrs[sb];
						strByKey[stringKey(readState(sb0, "getState_Text", "text"), readState(sb0, "getState_X", "x"), readState(sb0, "getState_Y", "y"), readState(sb0, "getState_Layer", "layer"))] = sb0;
					}
					for (var so2 = 0; so2 < createStrs.length; so2++) {
						var so = createStrs[so2];
						var skey = stringKey(so.text || "", so.x, so.y, so.layer !== undefined ? so.layer : 3);
						if (!createdStrKeySet[skey]) continue;
						var curS = strByKey[skey];
						if (!curS) continue;
						if (so.fontSize !== undefined && !numClose(readState(curS, "getState_FontSize", "fontSize"), so.fontSize)) {
							return { ok: false, reason: "提交后验证：新建标脚字符串字号与期望不符（\"" + (so.text || "") + "\"，期望 " + so.fontSize + "，实际 " + readState(curS, "getState_FontSize", "fontSize") + "）。" };
						}
						if (so.lineWidth !== undefined && !numClose(readState(curS, "getState_LineWidth", "lineWidth"), so.lineWidth)) {
							return { ok: false, reason: "提交后验证：新建标脚字符串线宽与期望不符（\"" + (so.text || "") + "\"）。" };
						}
						if (so.rotation !== undefined && !numClose(readState(curS, "getState_Rotation", "rotation"), so.rotation)) {
							return { ok: false, reason: "提交后验证：新建标脚字符串朝向与期望不符（\"" + (so.text || "") + "\"）。" };
						}
					}
				}
				// R3-07: pour rebuild verification. A rebuild whose return
				// value looked fine but left a pour that used to have fills
				// with none (or changed the pour defs) is a partial rebuild
				// and must not report APPLIED_VERIFIED.
				if (autoRebuildPours && pourRebuildCheck && !pourRebuildCheck.ok) {
					return { ok: false, reason: "提交后验证：铺铜重建未完全完成。" + pourRebuildCheck.reason };
				}
				return { ok: true };
			} catch (err) {
				return { ok: false, reason: "提交后验证重读画布失败：" + errMsg(err) };
			}
		}

		var groupId = null;
		// R2-07/R2-08: rebuildAttempted is set BEFORE the rebuild call.
		// Once a rebuild was attempted, any later failure is STATE_UNKNOWN
		// — a rebuild's side effects cannot be disproven by rollback.
		var rebuildAttempted = false;
		var counts = {
			modified_attributes: 0,
			created_strings: 0,
			modified_lines: 0,
			created_lines: 0,
			rebuilt_pours: 0,
			fallback_matched: 0
		};
		var createdStringKeys = [];
		var createdLineKeys = [];
		// LC-02: only targets this batch actually modified are rollback-
		// verified (see verifyRollback). Populated after each successful
		// modify; created keys above serve the same role for creations.
		var modifiedAttrs = [];
		var modifiedLines = [];
		try {
			var grpRes = await eda.pcb_Document.beginCommandGroup(groupName);
			groupId = grpRes && typeof grpRes === "object" ? grpRes.groupId : grpRes;
			if (!groupId) {
				throw new Error("开启画布命令组失败，已中止修改。");
			}
			// LC-07: the board may have switched between resolve and begin.
			var ctxAfterBegin = await liveGetContext();
			if (ops.pcb_uuid && ctxAfterBegin.pcbUuid && String(ops.pcb_uuid) !== String(ctxAfterBegin.pcbUuid)) {
				throw new Error("应用开始后激活 PCB 已切换，已中止并回滚。");
			}
			for (var ma = 0; ma < resolvedAttrs.length; ma++) {
				throwIfAborted();
				var item = resolvedAttrs[ma];
				await recheckAttrBeforeModify(item);
				var ao = item.op;
				var prop = {
					x: Number(ao.x),
					y: Number(ao.y),
					rotation: Number(ao.rotation)
				};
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
				await eda.pcb_PrimitiveAttribute.modify(item.id, prop);
				modifiedAttrs.push(item);
				counts.modified_attributes += 1;
				if (item.matchedBy !== "id") counts.fallback_matched += 1;
			}

			// LC-08: skip strings that already exist on the canvas (the
			// in-memory batch registry above covers exact retries; this
			// scan covers retries after a workbench reload). R2-06: a failed
			// scan is DEDUP_UNAVAILABLE, never a silent skip.
			var existingStringKeys = null;
			if (createStrs.length && eda.pcb_PrimitiveString && typeof eda.pcb_PrimitiveString.getAll === "function") {
				try {
					var allStrs = (await eda.pcb_PrimitiveString.getAll()) || [];
					existingStringKeys = {};
					for (var si = 0; si < allStrs.length; si++) {
						var s0 = allStrs[si];
						existingStringKeys[stringKey(readState(s0, "getState_Text", "text"), readState(s0, "getState_X", "x"), readState(s0, "getState_Y", "y"), readState(s0, "getState_Layer", "layer"))] = true;
					}
				} catch (scanErrS) {
					var dedupScanErrS = new Error("创建去重扫描失败：无法读取已有标脚字符串（" + errMsg(scanErrS) + "），为避免重复创建已中止并回滚。");
					dedupScanErrS.code = "DEDUP_UNAVAILABLE";
					throw dedupScanErrS;
				}
			}
			for (var cs = 0; cs < createStrs.length; cs++) {
				throwIfAborted();
				var so = createStrs[cs];
				var sKey = stringKey(so.text || "", so.x, so.y, so.layer !== undefined ? so.layer : 3);
				if (existingStringKeys && existingStringKeys[sKey]) {
					skippedOps.push("已跳过已存在的标脚字符串：" + (so.text || "") + "（" + so.x + ", " + so.y + "）");
					continue;
				}
				await eda.pcb_PrimitiveString.create(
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
				createdStringKeys.push(sKey);
				if (existingStringKeys) existingStringKeys[sKey] = true;
			}

			// Shorten existing corner segments BEFORE creating 45-degree bridges to avoid unwanted line splits
			for (var ml = 0; ml < resolvedLines.length; ml++) {
				throwIfAborted();
				var lItem = resolvedLines[ml];
				await recheckLineBeforeModify(lItem);
				var lo = lItem.op;
				var lProp = lItem.reversed
					? {
						startX: Number(lo.endX),
						startY: Number(lo.endY),
						endX: Number(lo.startX),
						endY: Number(lo.startY)
					}
					: {
						startX: Number(lo.startX),
						startY: Number(lo.startY),
						endX: Number(lo.endX),
						endY: Number(lo.endY)
					};
				if (lo.lineWidth !== undefined) lProp.lineWidth = Number(lo.lineWidth);
				// R3-05/R3-04: pass primitiveLock through instead of dropping
				// it (see the attribute prop builder above).
				if (lo.primitiveLock !== undefined) lProp.primitiveLock = Boolean(lo.primitiveLock);
				await eda.pcb_PrimitiveLine.modify(lItem.id, lProp);
				modifiedLines.push(lItem);
				counts.modified_lines += 1;
				if (lItem.matchedBy !== "id") counts.fallback_matched += 1;
			}

			var existingLineKeys = null;
			if (createLines.length) {
				try {
					var allLinesNow = (await eda.pcb_PrimitiveLine.getAll()) || [];
					existingLineKeys = {};
					for (var li = 0; li < allLinesNow.length; li++) {
						var ln = allLinesNow[li];
						existingLineKeys[lineKey(readState(ln, "getState_Net", "net"), readState(ln, "getState_Layer", "layer"), readState(ln, "getState_StartX", "startX"), readState(ln, "getState_StartY", "startY"), readState(ln, "getState_EndX", "endX"), readState(ln, "getState_EndY", "endY"))] = true;
					}
				} catch (scanErrL) {
					var dedupScanErrL = new Error("创建去重扫描失败：无法读取已有走线（" + errMsg(scanErrL) + "），为避免重复创建已中止并回滚。");
					dedupScanErrL.code = "DEDUP_UNAVAILABLE";
					throw dedupScanErrL;
				}
			}
			for (var cl = 0; cl < createLines.length; cl++) {
				throwIfAborted();
				var co = createLines[cl];
				var lKey = lineKey(co.net || "", co.layer, co.startX, co.startY, co.endX, co.endY);
				if (existingLineKeys && existingLineKeys[lKey]) {
					skippedOps.push("已跳过已存在的走线：" + (co.net || "") + "（" + co.startX + ", " + co.startY + " → " + co.endX + ", " + co.endY + "）");
					continue;
				}
				await eda.pcb_PrimitiveLine.create(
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
				createdLineKeys.push(lKey);
				if (existingLineKeys) existingLineKeys[lKey] = true;
			}

			if (autoRebuildPours) {
				// LC-03: a requested rebuild that never ran must not be
				// reported as rebuilt. Refuse to commit instead.
				if (!eda.pcb_PrimitivePour || typeof eda.pcb_PrimitivePour.rebuildAllCopperRegions !== "function") {
					throw new Error("本次要求重建铺铜，但当前 EDA 未提供 rebuildAllCopperRegions，已拒绝提交。");
				}
				rebuildAttempted = true;
				var poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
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
				var afterPours = await snapshotPours();
				if (pourSnapshot && afterPours) {
					counts.pours_with_fills = 0;
					counts.pours_without_fills = 0;
					counts.degenerate_pours = 0;
					for (var di = 0; di < afterPours.defs.length; di++) {
						if ((afterPours.fillsById[afterPours.defs[di].id] || 0) > 0) counts.pours_with_fills += 1;
						else counts.pours_without_fills += 1;
						if (afterPours.defs[di].degenerate) counts.degenerate_pours += 1;
					}
					if (afterPours.defs.length !== pourSnapshot.defs.length) {
						pourRebuildCheck = { ok: false, reason: "铺铜定义数量在重建前后变化（" + pourSnapshot.defs.length + " → " + afterPours.defs.length + "）。" };
					} else {
						pourRebuildCheck = { ok: true };
						for (var pi2 = 0; pi2 < pourSnapshot.defs.length; pi2++) {
							var pd = pourSnapshot.defs[pi2];
							var pBefore = pourSnapshot.fillsById[pd.id] || 0;
							var pNow = afterPours.fillsById[pd.id] || 0;
							if (pBefore > 0 && pNow === 0) {
								pourRebuildCheck = { ok: false, reason: "铺铜 " + (pd.id || pd.net) + " 重建前有 " + pBefore + " 处填充，重建后为 0（部分完成）。" };
								break;
							}
						}
					}
					if (pourRebuildCheck.ok) {
						var degenerate = [];
						for (var dg = 0; dg < afterPours.defs.length; dg++) {
							if (afterPours.defs[dg].degenerate) degenerate.push(afterPours.defs[dg].id || afterPours.defs[dg].net);
						}
						if (degenerate.length) pourRebuildCheck.degeneratePours = degenerate;
					}
				} else {
					pourRebuildCheck = { ok: true, unverified: true };
				}
			}

			throwIfAborted();
			await eda.pcb_Document.commitCommandGroup(groupId);
		} catch (applyErr) {
			if (applyErr && applyErr.liveState === "CANCELLED" && !groupId) throw applyErr;
			if (!groupId) {
				var wrap = new Error("画布应用失败（命令组未开启，无需回滚）：" + errMsg(applyErr));
				if (applyErr && applyErr.code) wrap.code = applyErr.code;
				throw wrap;
			}
			var rollbackError = null;
			try {
				await eda.pcb_Document.rollbackCommandGroup(groupId);
			} catch (rbErr) {
				rollbackError = rbErr;
			}
			if (rollbackError) {
				var unknown = new Error("画布应用失败，且回滚失败，画布状态未知（STATE_UNKNOWN）：请勿继续修改，先人工核对画布。原始错误：" + errMsg(applyErr) + "；回滚错误：" + errMsg(rollbackError));
				unknown.liveState = "STATE_UNKNOWN";
				throw unknown;
			}
			var rb = await verifyRollback();
			if (!rb.ok) {
				var unknown2 = new Error("画布应用失败，回滚后验证未通过，画布状态未知（STATE_UNKNOWN）：请勿继续修改，先人工核对画布。" + rb.reason);
				unknown2.liveState = "STATE_UNKNOWN";
				throw unknown2;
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
				var pr = await verifyPourRollback();
				if (!pr.ok) {
					var unknown3 = new Error("画布应用失败，几何修改已回滚并验证恢复；但铺铜重建的回滚状态未通过验证（STATE_UNKNOWN）：请人工核对铺铜后再继续。" + pr.reason + "原始错误：" + errMsg(applyErr));
					unknown3.liveState = "STATE_UNKNOWN";
					throw unknown3;
				}
			}
			if (applyErr && applyErr.liveState === "CANCELLED") throw applyErr;
			// R2-19: a verified rollback is machine-readable now.
			var rolledBack = new Error("画布应用失败，修改已回滚并验证恢复（" + errMsg(applyErr) + "）");
			rolledBack.liveState = "ROLLBACK_VERIFIED";
			if (applyErr && applyErr.code) rolledBack.code = applyErr.code;
			throw rolledBack;
		}
		// LC-09: post-commit verification. Deliberately outside the try
		// above: a committed group must never be rolled back blindly.
		var verification = await verifyAppliedAfterCommit(createdStringKeys, createdLineKeys);
		if (!verification.ok) {
			var unknownV = new Error("画布应用已提交，但提交后验证失败，画布状态未知（STATE_UNKNOWN）：请勿继续修改，先人工核对画布。" + verification.reason);
			unknownV.liveState = "STATE_UNKNOWN";
			throw unknownV;
		}
		// R2-09/R2-10: APPLIED_VERIFIED means the post-commit
		// verification passed. R3-07: pours are verified when the pour
		// read API was available and the rebuild check passed
		// (geometry+pour-fills); otherwise the scope stays
		// geometry-only and poursVerified stays false.
		var poursVerified = Boolean(autoRebuildPours && pourRebuildCheck && pourRebuildCheck.ok && !pourRebuildCheck.unverified);
		var result = {
			ok: true,
			state: "APPLIED_VERIFIED",
			verified: true,
			groupId: groupId,
			groupName: groupName,
			counts: counts,
			poursRebuilt: counts.rebuilt_pours > 0,
			poursVerified: poursVerified,
			verificationScope: poursVerified ? "geometry+pour-fills" : "geometry-only",
			verification_scope: { label: "APPLIED_VERIFIED_LOCAL", levels: { local_finding: "verified", geometry: poursVerified ? "verified" : "partial", format: "not_verified", connectivity: "not_verified", drc: "not_verified", electrical_function: "not_verified" }, not_verified: ["format", "connectivity", "drc", "electrical_function"] },
			not_verified: ["format", "connectivity", "drc", "electrical_function"],
			skipped: skippedOps,
			batchId: batchId,
			pcbUuid: pcbUuid,
			payloadHash: payloadHash
		};
		if (batchIdDerived) result.batchIdDerived = true;
		if (pourRebuildCheck && pourRebuildCheck.degeneratePours && pourRebuildCheck.degeneratePours.length) {
			result.degeneratePours = pourRebuildCheck.degeneratePours;
		}
		// R3-02: report first, then store, so the registry copy also
		// carries the report outcome (serverReported / reportError).
		var reportOutcome = await reportLiveApplyResult(result);
		result.serverReported = reportOutcome.ok;
		if (!reportOutcome.ok) result.reportError = reportOutcome.error;
		storeLiveBatch(result);
		return result;
		})();
		inFlightMap.set(batchId, execPromise);
		try {
			var res = await execPromise;
			return _deepCopy(res);
		} catch (err) {
			// R2-01: entering STATE_UNKNOWN freezes this board locally (and
			// best-effort reports it to Bridge) until it is reconciled.
			if (err && err.liveState === "STATE_UNKNOWN" && pcbUuid) {
				frozenSet.add(pcbUuid);
				try {
					var report = null;
					if (opts && opts.liveState && typeof opts.liveState.reportUnknown === "function") {
						report = opts.liveState.reportUnknown({ pcbUuid: pcbUuid, batchId: batchId, reason: err.message || String(err), projectId: "" });
					} else if (typeof liveBridgeRequest === "function") {
						report = liveBridgeRequest("/api/live/freeze", "POST", { pcb_uuid: pcbUuid, batch_id: batchId, reason: err.message || String(err) });
					}
					// R3-02: a failed freeze report is recorded, not swallowed:
					// otherwise the board is frozen locally while the server
					// never learns about it.
					if (report && typeof report.catch === "function") report.catch(function (freezeErr) {
						try {
							liveReportFailures.push({ batchId: batchId, pcbUuid: pcbUuid, state: "STATE_UNKNOWN", at: Date.now() / 1000, error: errMsg(freezeErr), kind: "freeze-report" });
							while (liveReportFailures.length > 20) liveReportFailures.shift();
						} catch (_) {}
					});
				} catch (_) {}
			}
			throw err;
		} finally {
			if (inFlightMap.get(batchId) === execPromise) inFlightMap.delete(batchId);
		}
	}

	// R2-16 / CONTRACT_R2 §7: read-only reconciliation. Never calls any
	// modify/create/commit API — it only re-reads the canvas and compares
	// each op's expected NEW value against its OLD value.
	// All new -> APPLIED_VERIFIED; all old (creations absent) ->
	// ROLLBACK_VERIFIED; anything else (or a re-read failure) ->
	// STATE_UNKNOWN.
	async function reconcileLiveBatch(canvasOps, opts) {
		if (typeof eda === "undefined" || !eda) {
			return { state: "STATE_UNKNOWN", reason: "当前不在嘉立创 EDA 扩展环境中，无法读取画布。" };
		}
		function stringKey(text, x, y, layer) {
			return [String(text), Number(x).toFixed(4), Number(y).toFixed(4), Number(layer)].join("|");
		}
		function lineKey(net, layer, sx, sy, ex, ey) {
			var a = [Number(sx).toFixed(4), Number(sy).toFixed(4)].join(",");
			var b = [Number(ex).toFixed(4), Number(ey).toFixed(4)].join(",");
			var ends = a <= b ? a + "->" + b : b + "->" + a;
			return [String(net || ""), Number(layer), ends].join("|");
		}
		try {
			if (eda.pcb_Document && typeof eda.pcb_Document.beginCommandGroup === "function") {
				var ctx = await liveGetContext();
				if (!ctx.isPcbActive) {
					return { state: "STATE_UNKNOWN", reason: "当前激活标签页不是 PCB 画布，无法对账。" };
				}
				if (canvasOps && canvasOps.pcb_uuid && ctx.pcbUuid && String(canvasOps.pcb_uuid) !== String(ctx.pcbUuid)) {
					return { state: "STATE_UNKNOWN", reason: "当前激活 PCB 与快照生成的 PCB 不一致，无法对账。" };
				}
			}
			var modAttrs = Array.isArray(canvasOps && canvasOps.modify_attributes) ? canvasOps.modify_attributes : [];
			var createStrs = Array.isArray(canvasOps && canvasOps.create_strings) ? canvasOps.create_strings : [];
			var modLines = Array.isArray(canvasOps && canvasOps.modify_lines) ? canvasOps.modify_lines : [];
			var createLines = Array.isArray(canvasOps && canvasOps.create_lines) ? canvasOps.create_lines : [];
			var createVias = Array.isArray(canvasOps && canvasOps.create_vias) ? canvasOps.create_vias : [];
			if (createVias.length) {
				return { state: "STATE_UNKNOWN", reason: "本次包含无法验证的过孔创建（create_vias），无法对账。" };
			}
			var verdicts = [];
			if (modAttrs.length) {
				if (!eda.pcb_PrimitiveAttribute || typeof eda.pcb_PrimitiveAttribute.getAll !== "function") {
					return { state: "STATE_UNKNOWN", reason: "对账重读失败：pcb_PrimitiveAttribute.getAll 不可用。" };
				}
				var allAttrs = (await eda.pcb_PrimitiveAttribute.getAll()) || [];
				for (var ai = 0; ai < modAttrs.length; ai++) {
					var aOp = modAttrs[ai];
					var cur = null;
					if (aOp.primitiveId) {
						for (var fi = 0; fi < allAttrs.length; fi++) {
							if (String(readState(allAttrs[fi], "getState_PrimitiveId", "primitiveId") || "") === String(aOp.primitiveId)) { cur = allAttrs[fi]; break; }
						}
					}
					if (!cur && aOp.designator) {
						var cands = [];
						for (var ci = 0; ci < allAttrs.length; ci++) {
							var ca = allAttrs[ci];
							var ck = String(readState(ca, "getState_Key", "key") || "");
							var cv = String(readState(ca, "getState_Value", "value") || "");
							if (ck !== "Designator" || cv !== String(aOp.designator)) continue;
							if (aOp.layer !== undefined && Number(readState(ca, "getState_Layer", "layer")) !== Number(aOp.layer)) continue;
							cands.push(ca);
						}
						if (cands.length === 1) cur = cands[0];
						else if (cands.length > 1) {
							return { state: "STATE_UNKNOWN", reason: "对账失败：位号 " + aOp.designator + " 存在多个候选，无法唯一确定。" };
						}
					}
					if (!cur) {
						return { state: "STATE_UNKNOWN", reason: "对账失败：丝印 " + (aOp.designator || aOp.primitiveId) + " 在画布上找不到了。" };
					}
					var cx = Number(readState(cur, "getState_X", "x"));
					var cy = Number(readState(cur, "getState_Y", "y"));
					var rot = Number(readState(cur, "getState_Rotation", "rotation"));
					// R3-08: reconcile compares the same full fields as the
					// post-commit verification. Unreadable fields are skipped;
					// a readable field that matches neither new nor old makes
					// the whole batch STATE_UNKNOWN (it is neither applied nor
					// rolled back).
					var closeOrUnreadable = function (getter, prop, expected) {
						var v = readState(cur, getter, prop);
						if (v === undefined || v === null || !isFinite(Number(v))) return true;
						return Math.abs(Number(v) - Number(expected)) <= 0.01;
					};
					var sameOrUnreadable = function (getter, prop, expected) {
						var v = readState(cur, getter, prop);
						if (v === undefined || v === null) return true;
						return String(v) === String(expected);
					};
					var isNew = Math.abs(cx - Number(aOp.x)) <= 0.01 && Math.abs(cy - Number(aOp.y)) <= 0.01
						&& (aOp.rotation === undefined || Math.abs(rot - Number(aOp.rotation)) <= 0.01)
						&& (aOp.fontSize === undefined || closeOrUnreadable("getState_FontSize", "fontSize", aOp.fontSize))
						&& (aOp.lineWidth === undefined || closeOrUnreadable("getState_LineWidth", "lineWidth", aOp.lineWidth))
						&& (aOp.layer === undefined || closeOrUnreadable("getState_Layer", "layer", aOp.layer))
						&& (aOp.mirror === undefined || sameOrUnreadable("getState_Mirror", "mirror", Boolean(aOp.mirror)))
						&& (aOp.value === undefined || sameOrUnreadable("getState_Value", "value", aOp.value));
					// R4-01: isOld must compare ALL fields the op sets, symmetric
					// with isNew. A set field proves "old" only when its current
					// value matches the recorded old value. When the op carries no
					// old value for a field it sets, that field's rollback is
					// unprovable: a readable current value is neither new nor
					// provably old, so the op is not old.
					var oldClose = function (getter, prop, oldExpected, newExpected) {
						var v = readState(cur, getter, prop);
						if (v === undefined || v === null || !isFinite(Number(v))) return true;
						if (oldExpected !== undefined) return Math.abs(Number(v) - Number(oldExpected)) <= 0.01;
						if (newExpected === undefined) return true;
						return false;
					};
					var oldSame = function (getter, prop, oldExpected, newExpected) {
						var v = readState(cur, getter, prop);
						if (v === undefined || v === null) return true;
						if (oldExpected !== undefined) return String(v) === String(oldExpected);
						if (newExpected === undefined) return true;
						return false;
					};
					var isOld = aOp.oldX !== undefined && aOp.oldY !== undefined && ptDist(cx, cy, aOp.oldX, aOp.oldY) <= 0.01
						&& oldClose("getState_Rotation", "rotation", aOp.oldRotation, aOp.rotation)
						&& oldClose("getState_FontSize", "fontSize", aOp.oldFontSize, aOp.fontSize)
						&& oldClose("getState_LineWidth", "lineWidth", aOp.oldLineWidth, aOp.lineWidth)
						&& oldClose("getState_Layer", "layer", aOp.oldLayer, aOp.layer)
						&& oldSame("getState_Mirror", "mirror", aOp.oldMirror === undefined ? undefined : Boolean(aOp.oldMirror), aOp.mirror === undefined ? undefined : Boolean(aOp.mirror))
						&& oldSame("getState_Value", "value", aOp.oldValue, aOp.value);
					if (isNew) verdicts.push("new");
					else if (isOld) verdicts.push("old");
					else {
						// R4-01: name the fields that actually drifted instead of
						// blaming the coordinates.
						var fmtOld = function (v) { return v === undefined ? "未记录" : String(v); };
						var mismatchNum = function (label, getter, prop, newExpected, oldExpected) {
							if (newExpected === undefined) return null;
							var v = readState(cur, getter, prop);
							if (v === undefined || v === null || !isFinite(Number(v))) return null;
							if (Math.abs(Number(v) - Number(newExpected)) <= 0.01) return null;
							if (oldExpected !== undefined && Math.abs(Number(v) - Number(oldExpected)) <= 0.01) return null;
							return label + "：期望新值 " + newExpected + " / 旧值 " + fmtOld(oldExpected) + "，实际 " + v;
						};
						var mismatchStr = function (label, getter, prop, newExpected, oldExpected) {
							if (newExpected === undefined) return null;
							var v = readState(cur, getter, prop);
							if (v === undefined || v === null) return null;
							if (String(v) === String(newExpected)) return null;
							if (oldExpected !== undefined && String(v) === String(oldExpected)) return null;
							return label + "：期望新值 " + newExpected + " / 旧值 " + fmtOld(oldExpected) + "，实际 " + v;
						};
						var mismatched = [];
						var coordNew = Math.abs(cx - Number(aOp.x)) <= 0.01 && Math.abs(cy - Number(aOp.y)) <= 0.01;
						var coordOld = aOp.oldX !== undefined && aOp.oldY !== undefined && ptDist(cx, cy, aOp.oldX, aOp.oldY) <= 0.01;
						if (!coordNew && !coordOld) mismatched.push("坐标：期望新值 (" + aOp.x + "," + aOp.y + ") / 旧值 (" + fmtOld(aOp.oldX) + "," + fmtOld(aOp.oldY) + ")，实际 (" + cx + "," + cy + ")");
						var fieldMismatches = [
							mismatchNum("角度", "getState_Rotation", "rotation", aOp.rotation, aOp.oldRotation),
							mismatchNum("字号", "getState_FontSize", "fontSize", aOp.fontSize, aOp.oldFontSize),
							mismatchNum("线宽", "getState_LineWidth", "lineWidth", aOp.lineWidth, aOp.oldLineWidth),
							mismatchNum("层", "getState_Layer", "layer", aOp.layer, aOp.oldLayer),
							mismatchStr("镜像", "getState_Mirror", "mirror", aOp.mirror === undefined ? undefined : Boolean(aOp.mirror), aOp.oldMirror === undefined ? undefined : Boolean(aOp.oldMirror)),
							mismatchStr("值", "getState_Value", "value", aOp.value, aOp.oldValue)
						];
						for (var mi2 = 0; mi2 < fieldMismatches.length; mi2++) if (fieldMismatches[mi2]) mismatched.push(fieldMismatches[mi2]);
						return { state: "STATE_UNKNOWN", reason: "对账失败：丝印 " + (aOp.designator || aOp.primitiveId) + " 字段与期望不符（" + (mismatched.length ? mismatched.join("；") : "无法确定各字段与期望值的关系") + "）。" };
					}
				}
			}
			if (modLines.length || createLines.length) {
				if (!eda.pcb_PrimitiveLine || typeof eda.pcb_PrimitiveLine.getAll !== "function") {
					return { state: "STATE_UNKNOWN", reason: "对账重读失败：pcb_PrimitiveLine.getAll 不可用。" };
				}
				var allLines = (await eda.pcb_PrimitiveLine.getAll()) || [];
				var byId = {};
				for (var bi = 0; bi < allLines.length; bi++) {
					var bid = String(readState(allLines[bi], "getState_PrimitiveId", "primitiveId") || "");
					if (bid) byId[bid] = allLines[bi];
				}
				var lineEnds = function (l) {
					return {
						sx: Number(readState(l, "getState_StartX", "startX")),
						sy: Number(readState(l, "getState_StartY", "startY")),
						ex: Number(readState(l, "getState_EndX", "endX")),
						ey: Number(readState(l, "getState_EndY", "endY"))
					};
				};
				for (var mi = 0; mi < modLines.length; mi++) {
					var lOp = modLines[mi];
					var curL = lOp.primitiveId ? byId[String(lOp.primitiveId)] : null;
					var ends = curL ? lineEnds(curL) : null;
					// R3-08: matchNew also requires the line width to match
					// (when the op sets one); a readable width that drifted is
					// neither new nor old.
					var widthMatchesNew = function (l) {
						if (lOp.lineWidth === undefined) return true;
						var w = readState(l, "getState_LineWidth", "lineWidth");
						if (w === undefined || w === null || !isFinite(Number(w))) return true;
						return Math.abs(Number(w) - Number(lOp.lineWidth)) <= 0.01;
					};
					// R4-01: matchOld must compare the width too, symmetric with
					// matchNew + widthMatchesNew. A width-only op whose width
					// drifted was judged "old" by endpoints alone.
					var widthMatchesOld = function (l) {
						if (lOp.lineWidth === undefined) return true;
						var w = readState(l, "getState_LineWidth", "lineWidth");
						if (w === undefined || w === null || !isFinite(Number(w))) return true;
						if (lOp.oldLineWidth !== undefined) return Math.abs(Number(w) - Number(lOp.oldLineWidth)) <= 0.01;
						return false;
					};
					var matchNew = function (e) {
						return (ptDist(e.sx, e.sy, lOp.startX, lOp.startY) <= 0.01 && ptDist(e.ex, e.ey, lOp.endX, lOp.endY) <= 0.01)
							|| (ptDist(e.sx, e.sy, lOp.endX, lOp.endY) <= 0.01 && ptDist(e.ex, e.ey, lOp.startX, lOp.startY) <= 0.01);
					};
					var matchOld = function (e) {
						return lOp.oldStartX !== undefined && lOp.oldEndX !== undefined
							&& ((ptDist(e.sx, e.sy, lOp.oldStartX, lOp.oldStartY) <= 0.01 && ptDist(e.ex, e.ey, lOp.oldEndX, lOp.oldEndY) <= 0.01)
							|| (ptDist(e.sx, e.sy, lOp.oldEndX, lOp.oldEndY) <= 0.01 && ptDist(e.ex, e.ey, lOp.oldStartX, lOp.oldStartY) <= 0.01));
					};
					if (!curL) {
						for (var gi = 0; gi < allLines.length; gi++) {
							var ge = lineEnds(allLines[gi]);
							if (matchNew(ge) || matchOld(ge)) { curL = allLines[gi]; ends = ge; break; }
						}
					}
					if (!curL) {
						return { state: "STATE_UNKNOWN", reason: "对账失败：走线 " + (lOp.primitiveId || lOp.net) + " 在画布上找不到了。" };
					}
					if (matchNew(ends) && widthMatchesNew(curL)) verdicts.push("new");
					else if (matchOld(ends) && widthMatchesOld(curL)) verdicts.push("old");
					else {
						// R4-01: name the part that actually drifted.
						var lineParts = [];
						if (!matchNew(ends) && !matchOld(ends)) lineParts.push("端点：期望新值 (" + lOp.startX + "," + lOp.startY + ")->(" + lOp.endX + "," + lOp.endY + ") / 旧值 (" + (lOp.oldStartX === undefined ? "未记录" : lOp.oldStartX) + "," + (lOp.oldStartY === undefined ? "未记录" : lOp.oldStartY) + ")->(" + (lOp.oldEndX === undefined ? "未记录" : lOp.oldEndX) + "," + (lOp.oldEndY === undefined ? "未记录" : lOp.oldEndY) + ")，实际 (" + ends.sx + "," + ends.sy + ")->(" + ends.ex + "," + ends.ey + ")");
						if (lOp.lineWidth !== undefined) {
							var lw = readState(curL, "getState_LineWidth", "lineWidth");
							if (lw !== undefined && lw !== null && isFinite(Number(lw)) && Math.abs(Number(lw) - Number(lOp.lineWidth)) > 0.01 && (lOp.oldLineWidth === undefined || Math.abs(Number(lw) - Number(lOp.oldLineWidth)) > 0.01)) {
								lineParts.push("线宽：期望新值 " + lOp.lineWidth + " / 旧值 " + (lOp.oldLineWidth === undefined ? "未记录" : lOp.oldLineWidth) + "，实际 " + lw);
							}
						}
						return { state: "STATE_UNKNOWN", reason: "对账失败：走线 " + (lOp.primitiveId || lOp.net) + " 字段与期望不符（" + (lineParts.length ? lineParts.join("；") : "无法确定各字段与期望值的关系") + "）。" };
					}
				}
				if (createLines.length) {
					var lineByKey = {};
					for (var ki = 0; ki < allLines.length; ki++) {
						var kl = allLines[ki];
						lineByKey[lineKey(readState(kl, "getState_Net", "net"), readState(kl, "getState_Layer", "layer"), readState(kl, "getState_StartX", "startX"), readState(kl, "getState_StartY", "startY"), readState(kl, "getState_EndX", "endX"), readState(kl, "getState_EndY", "endY"))] = kl;
					}
					var lineKeySet = {};
					for (var kk in lineByKey) lineKeySet[kk] = true;
					for (var cl2 = 0; cl2 < createLines.length; cl2++) {
						var co = createLines[cl2];
						var ckey = lineKey(co.net || "", co.layer, co.startX, co.startY, co.endX, co.endY);
						if (!lineKeySet[ckey]) { verdicts.push("old"); continue; }
						// R3-08: present by geometry but with a drifted width is
						// neither applied nor rolled back.
						if (co.lineWidth !== undefined) {
							var w = readState(lineByKey[ckey], "getState_LineWidth", "lineWidth");
							if (w !== undefined && w !== null && isFinite(Number(w)) && Math.abs(Number(w) - Number(co.lineWidth)) > 0.01) {
								return { state: "STATE_UNKNOWN", reason: "对账失败：新建走线线宽与期望不符（网络 " + (co.net || "") + "）。" };
							}
						}
						verdicts.push("new");
					}
				}
			}
			if (createStrs.length) {
				if (!eda.pcb_PrimitiveString || typeof eda.pcb_PrimitiveString.getAll !== "function") {
					return { state: "STATE_UNKNOWN", reason: "对账重读失败：pcb_PrimitiveString.getAll 不可用。" };
				}
				var allStrs = (await eda.pcb_PrimitiveString.getAll()) || [];
				var strByKey = {};
				for (var si2 = 0; si2 < allStrs.length; si2++) {
					var ss = allStrs[si2];
					strByKey[stringKey(readState(ss, "getState_Text", "text"), readState(ss, "getState_X", "x"), readState(ss, "getState_Y", "y"), readState(ss, "getState_Layer", "layer"))] = ss;
				}
				var strKeySet = {};
				for (var sk in strByKey) strKeySet[sk] = true;
				for (var cs2 = 0; cs2 < createStrs.length; cs2++) {
					var so = createStrs[cs2];
					var skey = stringKey(so.text || "", so.x, so.y, so.layer !== undefined ? so.layer : 3);
					if (!strKeySet[skey]) { verdicts.push("old"); continue; }
					// R3-08: present by key but with drifted fields is neither
					// applied nor rolled back.
					var curS = strByKey[skey];
					var drifted = function (getter, prop, expected) {
						if (expected === undefined) return false;
						var v = readState(curS, getter, prop);
						if (v === undefined || v === null || !isFinite(Number(v))) return false;
						return Math.abs(Number(v) - Number(expected)) > 0.01;
					};
					if (drifted("getState_FontSize", "fontSize", so.fontSize) || drifted("getState_LineWidth", "lineWidth", so.lineWidth) || drifted("getState_Rotation", "rotation", so.rotation)) {
						return { state: "STATE_UNKNOWN", reason: "对账失败：新建标脚字符串字段与期望不符（\"" + (so.text || "") + "\"）。" };
					}
					verdicts.push("new");
				}
			}
			if (!verdicts.length) return { state: "APPLIED_VERIFIED", reason: "无可比对的修改项" };
			var allNew = true;
			var allOld = true;
			for (var vi = 0; vi < verdicts.length; vi++) {
				if (verdicts[vi] !== "new") allNew = false;
				if (verdicts[vi] !== "old") allOld = false;
			}
			if (allNew) return { state: "APPLIED_VERIFIED" };
			if (allOld) return { state: "ROLLBACK_VERIFIED" };
			return { state: "STATE_UNKNOWN", reason: "对账失败：部分目标符合新值、部分符合旧值，画布处于混合状态。" };
		} catch (err) {
			return { state: "STATE_UNKNOWN", reason: "对账重读画布失败：" + errMsg(err) };
		}
	}

	async function liveNavigate(req) {
		var x = Number(req && req.x);
		var y = Number(req && req.y);
		if (!isFinite(x) || !isFinite(y)) {
			throw new Error("无效的跳转坐标");
		}
		if (!eda.pcb_Document || typeof eda.pcb_Document.navigateToCoordinates !== "function") {
			throw new Error("当前环境不支持画布坐标跳转");
		}
		var ok = await eda.pcb_Document.navigateToCoordinates(x, y);
		var canvasPt = { x: x, y: y };
		try {
			if (typeof eda.pcb_Document.convertDataOriginToCanvasOrigin === "function") {
				var c = await eda.pcb_Document.convertDataOriginToCanvasOrigin(x, y);
				if (c && isFinite(c.x) && isFinite(c.y)) canvasPt = { x: c.x, y: c.y };
			}
		} catch (_) {}
		return { ok: Boolean(ok), dataX: x, dataY: y, canvasX: canvasPt.x, canvasY: canvasPt.y };
	}

	// ---- Studio Phase 2: push canvas to Studio + bridge mailbox link ----
	// The Studio server owns POST /api/live/link/push,
	// GET /api/live/link/requests and POST /api/live/link/result. This
	// extension only pushes its current canvas and executes link requests
	// against the live canvas; it never reimplements apply — locate goes
	// through liveNavigate and apply through liveApplyCanvasOps, with
	// their outcome reported honestly (never upgraded to VERIFIED).
	var LIVE_LINK_POLL_MS = 2000;
	var LIVE_LINK_BACKOFF_MS = 10000;
	var LIVE_LINK_MAX_RESULT_ATTEMPTS = 3;
	var liveLinkPollerTimer = null;
	var liveLinkPollerBusy = false;
	var liveLinkPollerBackoffUntil = 0;
	var liveLinkPendingResults = [];

	// "推送到 Studio" re-entrancy guard: a slow push (snapshot capture
	// + upload takes seconds) invites repeated clicks, and every click
	// used to upload a fresh snapshot -- the 6-duplicate incident
	// (2026-12-10). The server now dedupes identical pushes as well;
	// this is the UX half of the fix. (The workbench button busy state
	// lives in app.js; this host copy has no DOM button to disable.)
	var pushToStudioBusy = false;

	async function pushCurrentCanvasToStudio() {
		if (pushToStudioBusy) {
			return { ok: false, error: "推送进行中，请稍候" };
		}
		pushToStudioBusy = true;
		try {
			// Reuse the existing snapshot capture path, then upload it
			// through the same /api/live/snapshot endpoint the workbench
			// uses for "当前画布（实时直连）".
			var rawPayload = await liveCaptureSnapshot();
			var snap = await liveBridgeRequest("/api/live/snapshot", "POST", rawPayload);
			var snapshotId = snap && snap.snapshot_id ? String(snap.snapshot_id) : "";
			if (!snapshotId) {
				throw new Error("快照上传未返回 snapshot_id，推送失败。");
			}
			var ctx = await liveGetContext();
			var pcbUuid = (ctx && ctx.pcbUuid) || "";
			if (!pcbUuid) {
				throw new Error("未读取到当前画布 pcb_uuid，推送失败。");
			}
			await liveBridgeRequest("/api/live/link/push", "POST", {
				snapshot_id: snapshotId,
				pcb_uuid: pcbUuid,
				project_name: (ctx && ctx.projectName) || "",
				pcb_title: (ctx && ctx.pcbName) || ""
			});
			try {
				await liveBridgeRequest("/api/live/sync/register", "POST", {
					session_id: pcbUuid,
					document_uuid: pcbUuid,
					title: (ctx && (ctx.pcbName || ctx.projectName)) || "",
					pcb_title: (ctx && ctx.pcbName) || "",
					client_version: VERSION,
					capabilities: probeLiveCapabilities()
				});
			} catch (_) {}
			startLiveSyncPoller();
			if (snap && snap.already_exists) {
				toast("该画布已在 Studio 中，无需重复推送（live:" + snapshotId + "）", "success", 5);
			} else {
				toast("已推送到 Studio，可在 Studio 中打开 live:" + snapshotId, "success", 5);
			}
			return { ok: true, snapshot_id: snapshotId, pcb_uuid: pcbUuid, already_exists: Boolean(snap && snap.already_exists) };
		} catch (err) {
			toast("推送到 Studio 失败：" + errMsg(err), "error", 5);
			return { ok: false, error: errMsg(err) };
		} finally {
			pushToStudioBusy = false;
		}
	}

	async function flushLiveLinkPendingResults() {
		while (liveLinkPendingResults.length) {
			var entry = liveLinkPendingResults[0];
			entry.attempts += 1;
			try {
				await liveBridgeRequest("/api/live/link/result", "POST", entry.payload);
				liveLinkPendingResults.shift();
			} catch (_) {
				if (entry.attempts >= LIVE_LINK_MAX_RESULT_ATTEMPTS) {
					try {
						console.warn("[LayoutPolish] Studio link result 上报失败已达 " + LIVE_LINK_MAX_RESULT_ATTEMPTS + " 次，丢弃（服务端 120s 后会重派，应用本身按 batch_id 幂等）：" + entry.payload.request_id);
					} catch (_) {}
					liveLinkPendingResults.shift();
				}
				return; // keep the rest queued; retry on the next poll tick.
			}
		}
	}

	async function liveLinkInventoryHash(obj) {
		var text = typeof canonicalJson === "function" ? canonicalJson(obj) : JSON.stringify(obj);
		try {
			if (typeof crypto !== "undefined" && crypto.subtle && typeof TextEncoder !== "undefined") {
				var buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
				return Array.prototype.map.call(new Uint8Array(buf), function (b) { return ("00" + b.toString(16)).slice(-2); }).join("");
			}
		} catch (_) {}
		var h1 = 0x811c9dc5;
		var h2 = 0x9e3779b9;
		for (var idx = 0; idx < text.length; idx++) {
			var ch = text.charCodeAt(idx);
			h1 ^= ch; h1 = Math.imul(h1, 0x01000193) >>> 0;
			h2 ^= (ch + idx) & 0xffff; h2 = Math.imul(h2, 0x85ebca6b) >>> 0;
		}
		var p1 = ("00000000" + h1.toString(16)).slice(-8);
		var p2 = ("00000000" + h2.toString(16)).slice(-8);
		return p1 + p2 + p1 + p2;
	}

	async function postLiveLinkResult(payload) {
		liveLinkPendingResults.push({ payload: payload, attempts: 0 });
		await flushLiveLinkPendingResults();
	}

	async function executeLiveLinkBatches(req) {
		var batches = req.canvas_ops_batches;
		var totalOpsSum = 0;
		for (var s = 0; s < batches.length; s++) {
			var sEntry = batches[s];
			var sOps = sEntry && sEntry.canvas_ops ? sEntry.canvas_ops : sEntry;
			totalOpsSum += Number((sOps && sOps.total_ops) || 0);
		}
		if (typeof confirm === "function") {
			var batchSummary = "Studio 请求按序分批应用到当前画布：" + (req.command || "selective-fix") +
				"，共 " + batches.length + " 批 / " + totalOpsSum + " 项操作，遇错即止。确认执行？";
			if (!confirm(batchSummary)) {
				return {
					request_id: req.request_id,
					ok: false,
					state: "FAILED",
					verified: false,
					error: "用户在插件端拒绝确认，画布未修改",
					batch_id: (req.canvas_ops && req.canvas_ops.batch_id) || undefined
				};
			}
		}
		var batchResults = [];
		var mergedCounts = { modified: 0, created: 0 };
		var finalState = "APPLIED_VERIFIED";
		var firstError = "";
		var lastBatchId = (req.canvas_ops && req.canvas_ops.batch_id) || "";
		for (var i = 0; i < batches.length; i++) {
			var entry = batches[i];
			var itemOps = entry && entry.canvas_ops ? entry.canvas_ops : entry;
			var bid = (itemOps && itemOps.batch_id) || (entry && entry.batch_id) || "";
			var fid = (entry && entry.finding_id) || null;
			if (bid) lastBatchId = bid;
			var bRes = null;
			var bErrObj = null;
			try {
				bRes = await liveApplyCanvasOps(itemOps);
			} catch (err) {
				bErrObj = err;
			}
			var bState = bErrObj ? ((bErrObj && bErrObj.liveState) || "FAILED") : ((bRes && bRes.state) || "APPLIED_UNVERIFIED");
			var bOk = !bErrObj && Boolean(bRes && bRes.state === "APPLIED_VERIFIED");
			var bErr = bErrObj ? errMsg(bErrObj) : (bRes && bRes.error ? String(bRes.error) : "");
			if (bRes && bRes.counts) {
				mergedCounts.modified += Number(bRes.counts.modified || 0);
				mergedCounts.created += Number(bRes.counts.created || 0);
			}
			var row = {
				index: i,
				batch_id: bid,
				finding_id: fid,
				ok: bOk,
				state: bState,
				verified: bOk
			};
			if (bErr) row.error = bErr;
			if (bRes && bRes.counts) row.counts = bRes.counts;
			batchResults.push(row);
			if (!bOk) {
				finalState = bState;
				firstError = bErr || ("第 " + (i + 1) + " 批未通过校验（" + bState + "），已停止后续批次");
				for (var j = i + 1; j < batches.length; j++) {
					var restEntry = batches[j];
					var restOps = restEntry && restEntry.canvas_ops ? restEntry.canvas_ops : restEntry;
					batchResults.push({
						index: j,
						batch_id: (restOps && restOps.batch_id) || (restEntry && restEntry.batch_id) || "",
						finding_id: (restEntry && restEntry.finding_id) || null,
						ok: false,
						state: "SKIPPED",
						verified: false,
						error: "前序批次失败或状态未知，已停止执行"
					});
				}
				break;
			}
		}
		var out = {
			request_id: req.request_id,
			ok: finalState === "APPLIED_VERIFIED",
			state: finalState,
			verified: finalState === "APPLIED_VERIFIED",
			counts: mergedCounts,
			batch_results: batchResults,
			batch_id: lastBatchId
		};
		if (firstError) out.error = firstError;
		if (req.snapshot_id) out.snapshot_id = req.snapshot_id;
		return out;
	}

	async function executeLiveLinkReconcile(req, pcbUuid) {
		var snap = null;
		try {
			var rawPayload = await liveCaptureSnapshot();
			snap = await liveBridgeRequest("/api/live/snapshot", "POST", rawPayload);
		} catch (err) {
			return {
				request_id: req.request_id,
				ok: false,
				state: "STATE_UNKNOWN",
				verified: false,
				error: "对账失败：无法抓取最新画布快照（" + errMsg(err) + "）"
			};
		}
		var rawList = (Array.isArray(req.canvas_ops_batches) && req.canvas_ops_batches.length)
			? req.canvas_ops_batches
			: (req.canvas_ops ? [req.canvas_ops] : []);
		if (!rawList.length) {
			var emptyInvHash = await liveLinkInventoryHash({
				pcb_uuid: pcbUuid,
				snapshot_id: (snap && snap.snapshot_id) || "",
				state: "STATE_UNKNOWN"
			});
			return {
				request_id: req.request_id,
				ok: false,
				state: "STATE_UNKNOWN",
				verified: false,
				after_snapshot_id: (snap && snap.snapshot_id) || "",
				after_fingerprint: (snap && snap.content_hash) || "",
				canvas_inventory_hash: emptyInvHash,
				confirmed_by: req.confirmed_by || "user",
				error: "reconcile 请求缺少 canvas_ops，已抓取最新快照，请在工作台人工核对"
			};
		}
		var verdicts = [];
		for (var i = 0; i < rawList.length; i++) {
			var item = rawList[i];
			var ops = item && item.canvas_ops ? item.canvas_ops : item;
			var rec = await reconcileLiveBatch(ops, {});
			verdicts.push({
				batch_id: (ops && ops.batch_id) || "",
				state: (rec && rec.state) || "STATE_UNKNOWN",
				reason: (rec && rec.reason) || ""
			});
		}
		var allApplied = verdicts.every(function (v) { return v.state === "APPLIED_VERIFIED"; });
		var allRollback = verdicts.every(function (v) { return v.state === "ROLLBACK_VERIFIED"; });
		var aggState = allApplied ? "APPLIED_VERIFIED" : (allRollback ? "ROLLBACK_VERIFIED" : "STATE_UNKNOWN");
		var reasonParts = [];
		for (var r = 0; r < verdicts.length; r++) {
			if (verdicts[r].reason) reasonParts.push(verdicts[r].reason);
		}
		var reasonText = reasonParts.join("；");
		var invHash = await liveLinkInventoryHash({
			pcb_uuid: pcbUuid,
			snapshot_id: (snap && snap.snapshot_id) || "",
			state: aggState,
			verdicts: verdicts
		});
		var verified = aggState === "APPLIED_VERIFIED" || aggState === "ROLLBACK_VERIFIED";
		var out = {
			request_id: req.request_id,
			ok: verified,
			state: aggState,
			verified: verified,
			after_snapshot_id: (snap && snap.snapshot_id) || "",
			after_fingerprint: (snap && snap.content_hash) || "",
			canvas_inventory_hash: invHash,
			confirmed_by: req.confirmed_by || "user",
			batch_results: verdicts
		};
		if (reasonText) {
			out.reason = reasonText;
			if (!verified) out.error = reasonText;
		}
		if (req.canvas_ops && req.canvas_ops.batch_id) out.batch_id = req.canvas_ops.batch_id;
		return out;
	}

	async function liveLinkPollOnce() {
		if (liveLinkPollerBusy) return;
		if (Date.now() < liveLinkPollerBackoffUntil) return;
		liveLinkPollerBusy = true;
		try {
			var ctx = await liveGetContext();
			var pcbUuid = (ctx && ctx.pcbUuid) || "";
			if (!ctx || !ctx.isPcbActive || !pcbUuid) return;
			await flushLiveLinkPendingResults();
			var data;
			try {
				data = await liveBridgeRequest("/api/live/link/requests?pcb_uuid=" + encodeURIComponent(pcbUuid), "GET");
			} catch (_) {
				// Bridge unreachable: back off silently to one attempt
				// per 10s, never spam the UI with error toasts.
				liveLinkPollerBackoffUntil = Date.now() + LIVE_LINK_BACKOFF_MS;
				return;
			}
			liveLinkPollerBackoffUntil = 0;
			var requests = (data && Array.isArray(data.requests)) ? data.requests : [];
			// One at a time, in order; never two concurrent link applies.
			for (var i = 0; i < requests.length; i++) {
				var req = requests[i];
				if (!req || req.pcb_uuid !== pcbUuid) continue; // other board: server re-queues it.
				if (req.kind === "locate") {
					var ok = false;
					var error = null;
					try {
						var nav = await liveNavigate(req);
						ok = Boolean(nav && nav.ok);
						if (!ok) error = "画布跳转未生效";
					} catch (err) {
						error = errMsg(err);
					}
					var locatePayload = { request_id: req.request_id, ok: ok, state: ok ? "APPLIED_VERIFIED" : "APPLIED_UNVERIFIED", verified: ok };
					if (error) locatePayload.error = error;
					await postLiveLinkResult(locatePayload);
				} else if (req.kind === "apply" && Array.isArray(req.canvas_ops_batches) && req.canvas_ops_batches.length > 0) {
					var batchOutcome = await executeLiveLinkBatches(req);
					await postLiveLinkResult(batchOutcome);
				} else if (req.kind === "apply") {
					if (!req.canvas_ops || typeof req.canvas_ops !== "object") {
						await postLiveLinkResult({ request_id: req.request_id, ok: false, state: "FAILED", verified: false, error: "link 请求缺少 canvas_ops" });
						continue;
					}
					// P0-6: local human confirmation before mailbox apply
					// (when a confirm dialog exists); token alone never writes.
					if (typeof confirm === "function") {
						var opsSummary = "Studio 请求应用到当前画布：" + (req.command || req.canvas_ops.command || "apply") +
							"，共 " + (req.canvas_ops.total_ops || 0) + " 项操作，ops hash " +
							String(req.canvas_ops.payload_hash || "").slice(0, 12) + "…。确认执行？";
						if (!confirm(opsSummary)) {
							await postLiveLinkResult({ request_id: req.request_id, ok: false, state: "FAILED", verified: false, error: "用户在插件端拒绝确认，画布未修改", batch_id: req.canvas_ops.batch_id });
							continue;
						}
					}
					var outcome;
					try {
						var res = await liveApplyCanvasOps(req.canvas_ops);
						outcome = {
							request_id: req.request_id,
							ok: Boolean(res && res.state === "APPLIED_VERIFIED"),
							state: (res && res.state) || "APPLIED_UNVERIFIED",
							verified: Boolean(res && res.state === "APPLIED_VERIFIED")
						};
						if (res && res.error) outcome.error = res.error;
						if (res && res.counts) outcome.counts = res.counts;
						outcome.batch_id = req.canvas_ops.batch_id;
						if (req.canvas_ops.snapshot_id) outcome.snapshot_id = req.canvas_ops.snapshot_id;
					} catch (err) {
						outcome = {
							request_id: req.request_id,
							ok: false,
							state: (err && err.liveState) || "FAILED",
							verified: false,
							error: errMsg(err),
							batch_id: req.canvas_ops.batch_id
						};
					}
					await postLiveLinkResult(outcome);
				} else if (req.kind === "reconcile") {
					var recOutcome = await executeLiveLinkReconcile(req, pcbUuid);
					await postLiveLinkResult(recOutcome);
				} else {
					// Unknown kind: report honestly instead of executing anything.
					await postLiveLinkResult({ request_id: req.request_id, ok: false, state: "FAILED", verified: false, error: "未知的 link 请求类型：" + String(req.kind) });
				}
			}
		} finally {
			liveLinkPollerBusy = false;
		}
	}

	function startLiveLinkPoller() {
		if (liveLinkPollerTimer) return; // double-start is a no-op.
		liveLinkPollerTimer = setInterval(function () { liveLinkPollOnce(); }, LIVE_LINK_POLL_MS);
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
	var liveSyncPollTimer = null;
	var liveSyncPollBusy = false;
	var liveSyncBackoffMs = 2000;
	var LIVE_SYNC_MAX_BACKOFF_MS = 30000;

	function probeLiveCapabilities() {
		return {
			rebuildAllCopperRegions: Boolean(
				eda.pcb_PrimitivePour && typeof eda.pcb_PrimitivePour.rebuildAllCopperRegions === "function"
			),
			navigateToCoordinates: Boolean(
				eda.pcb_Document && typeof eda.pcb_Document.navigateToCoordinates === "function"
			),
			beginCommandGroup: Boolean(
				eda.pcb_Document && typeof eda.pcb_Document.beginCommandGroup === "function"
			)
		};
	}

	async function executeLiveSyncCommand(cmd, sessionId) {
		var kind = cmd && cmd.kind;
		var payload = (cmd && cmd.payload) || {};
		try {
			var resPayload = {};
			var snapshotAfter = null;
			if (kind === "navigate") {
				resPayload = await liveNavigate(payload);
			} else if (kind === "capture_snapshot") {
				var pushed = await pushCurrentCanvasToStudio();
				if (!pushed || !pushed.ok) {
					throw new Error((pushed && pushed.error) || "画布抓取推送失败");
				}
				resPayload = {
					captured: true,
					snapshot_id: pushed.snapshot_id || "",
					after_project_ref: pushed.snapshot_id ? "live:" + pushed.snapshot_id : ""
				};
			} else {
				throw new Error(
					"WRITE_COMMAND_REFUSED: Live Sync 只执行只读指令，拒绝执行 " + String(kind) +
					"；画布写回只走 mailbox + 执行令牌"
				);
			}
			await liveBridgeRequest("/api/live/sync/result", "POST", {
				command_id: cmd.command_id,
				session_id: sessionId,
				ok: true,
				result: resPayload,
				snapshot_payload: snapshotAfter
			});
		} catch (cmdErr) {
			try {
				await liveBridgeRequest("/api/live/sync/result", "POST", {
					command_id: cmd.command_id,
					session_id: sessionId,
					ok: false,
					error: errMsg(cmdErr)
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
		liveSyncPollBusy = true;
		try {
			var ctx = await liveGetContext();
			var pcbUuid = (ctx && ctx.pcbUuid) || "";
			if (!ctx || !ctx.isPcbActive || !pcbUuid) {
				liveSyncPollBusy = false;
				scheduleLiveSyncPoll(3000);
				return;
			}
			var res = await liveBridgeRequest("/api/live/sync/poll", "POST", {
				session_id: pcbUuid,
				document_uuid: pcbUuid,
				title: (ctx && (ctx.pcbName || ctx.projectName)) || "",
				pcb_title: (ctx && ctx.pcbName) || "",
				client_version: VERSION,
				capabilities: probeLiveCapabilities(),
				wait_ms: 8000
			});
			liveSyncBackoffMs = 2000;
			var cmds = Array.isArray(res && res.commands) ? res.commands : [];
			for (var i = 0; i < cmds.length; i++) {
				await executeLiveSyncCommand(cmds[i], pcbUuid);
			}
			liveSyncPollBusy = false;
			scheduleLiveSyncPoll(cmds.length > 0 ? 250 : 600);
		} catch (_) {
			liveSyncPollBusy = false;
			var nextDelay = liveSyncBackoffMs;
			liveSyncBackoffMs = Math.min(LIVE_SYNC_MAX_BACKOFF_MS, Math.round(liveSyncBackoffMs * 1.8));
			scheduleLiveSyncPoll(nextDelay);
		}
	}

	function startLiveSyncPoller() {
		if (liveSyncPollTimer !== null || liveSyncPollBusy) return;
		scheduleLiveSyncPoll(400);
	}

	function stopLiveSyncPoller() {
		if (liveSyncPollTimer !== null) {
			try { clearTimeout(liveSyncPollTimer); } catch (_) {}
			liveSyncPollTimer = null;
		}
	}

	function registerLiveRpcServices() {
		if (rpcRegistered) return;
		// R3-03: registration failures used to be swallowed by an empty
		// catch, so lp_live_apply could be silently unregistered while
		// the workbench believed it was live. Warn loudly instead: an
		// unregistered RPC is unreachable from outside the iframe.
		var warnRpc = function (msg) {
			try {
				if (typeof console !== "undefined" && console && typeof console.warn === "function") {
					console.warn("[LayoutPolish] " + msg);
				}
			} catch (_) {}
		};
		try {
			if (eda.sys_MessageBus && typeof eda.sys_MessageBus.rpcService === "function") {
				eda.sys_MessageBus.rpcService(RPC_LIVE_CONTEXT, function () {
					return liveGetContext();
				});
				eda.sys_MessageBus.rpcService(RPC_LIVE_CAPTURE, function () {
					return liveCaptureSnapshot();
				});
				eda.sys_MessageBus.rpcService(RPC_LIVE_APPLY, function (payload) {
					return liveApplyCanvasOps(payload);
				});
				eda.sys_MessageBus.rpcService(RPC_LIVE_RECONCILE, function (payload) {
					var ops = payload && payload.canvas_ops ? payload.canvas_ops : payload;
					return reconcileLiveBatch(ops, payload && payload.opts);
				});
				eda.sys_MessageBus.rpcService(RPC_LIVE_NAVIGATE, function (payload) {
					return liveNavigate(payload);
				});
				rpcRegistered = true;
			} else {
				warnRpc("当前环境未提供 sys_MessageBus.rpcService，lp_live_apply 等 Live Canvas RPC 服务无法注册（从扩展 iframe 之外调用将不可达）。");
			}
		} catch (e) {
			warnRpc("注册 Live Canvas RPC 服务失败：" + errMsg(e) + "；lp_live_apply 可能不可达，请检查扩展是否已激活。");
		}
	}

	async function handshakeBridgeToken() {
		var url = "http://127.0.0.1:" + DEFAULT_PORT + "/api/auth/handshake";
		try {
			if (eda.sys_ClientUrl && typeof eda.sys_ClientUrl.request === "function") {
				var hdrs = { "Content-Type": "application/json" };
				hdrs[CLIENT_HEADER] = CLIENT_ID;
				var resp = await eda.sys_ClientUrl.request(
					url,
					"POST",
					JSON.stringify({ client: CLIENT_ID }),
					{ headers: hdrs }
				);
				if (resp && resp.status === 200) {
					var text = await resp.text();
					var data = JSON.parse(text || "{}");
					if (data && data.ok && typeof data.token === "string" && data.token) {
						try {
							if (eda.sys_Storage && typeof eda.sys_Storage.setExtensionUserConfig === "function") {
								await eda.sys_Storage.setExtensionUserConfig(TOKEN_STORAGE_KEY, {
									port: DEFAULT_PORT,
									token: data.token,
									pid: data.pid || null,
									updatedAt: Date.now()
								});
							}
						} catch (_) {}
						return data.token;
					}
				}
			}
		} catch (_) {}
		return null;
	}

	async function probeBridgeHealth() {
		var url = "http://127.0.0.1:" + DEFAULT_PORT + "/api/health";
		try {
			if (eda.sys_ClientUrl && typeof eda.sys_ClientUrl.request === "function") {
				var resp = await eda.sys_ClientUrl.request(url, "GET");
				if (resp && resp.status === 200) {
					var text = await resp.text();
					var data = JSON.parse(text || "{}");
					if (data && data.ok) {
						return {
							ok: true,
							url: url,
							version: data.version || VERSION,
							liveCanvas: Boolean(data.live_canvas_supported)
						};
					}
				}
			}
		} catch (_) {}
		return { ok: false, url: url, version: null, liveCanvas: false };
	}

	async function openOrShowPopup() {
		registerLiveRpcServices();
		handshakeBridgeToken();
		var vp = readViewportSize();
		var geom = await readWindowGeometry(vp.width, vp.height);
		if (isOpen) {
			try {
				var shown = await eda.sys_IFrame.showIFrame(WORKBENCH_ID);
				if (shown) {
					isVisible = true;
					startLiveLinkPoller();
					startLiveSyncPoller();
					return true;
				}
			} catch (_) {}
			isOpen = false;
			isVisible = false;
		}
		// Only write back a geometry that was actually restored from
		// storage. When nothing was saved yet, readWindowGeometry
		// returns the computed default; persisting it here would
		// destroy a previously saved user size on the next open.
		var baseGeom = defaultWindowGeometry(vp.width, vp.height);
		var geometryWasRestored =
			geom.width !== baseGeom.width ||
			geom.height !== baseGeom.height ||
			geom.x !== baseGeom.x ||
			geom.y !== baseGeom.y;
		if (geometryWasRestored) {
			try {
				if (eda.sys_Storage && typeof eda.sys_Storage.setExtensionUserConfig === "function") {
					await eda.sys_Storage.setExtensionUserConfig(WINDOW_GEOMETRY_KEY, geom);
				}
			} catch (_) {}
		}
		try {
			if (eda.sys_IFrame && typeof eda.sys_IFrame.openIFrame === "function") {
				var opened = await eda.sys_IFrame.openIFrame(
					"/iframe/index.html",
					geom.width,
					geom.height,
					WORKBENCH_ID,
					{
						title: "LayoutPolish Agent v0.9",
						maximizeButton: true,
						minimizeButton: true,
						minimizeStyle: "constricted",
						grayscaleMask: false,
						x: geom.x,
						y: geom.y,
						buttonCallbackFn: function (btn) {
							if (btn === "close") {
								isOpen = false;
								isVisible = false;
								stopLiveLinkPoller();
					stopLiveSyncPoller();
							}
						}
					}
				);
				if (opened) {
					isOpen = true;
					isVisible = true;
					startLiveLinkPoller();
					startLiveSyncPoller();
				}
				return Boolean(opened);
			}
		} catch (err) {
			toast("打开工作台失败: " + errMsg(err), "error", 5);
		}
		return false;
	}

	async function toggleWorkbench() {
		activate();
		if (isOpen && isVisible) {
			try {
				var hidden = await eda.sys_IFrame.hideIFrame(WORKBENCH_ID);
				if (hidden) {
					isVisible = false;
					stopLiveLinkPoller();
					stopLiveSyncPoller();
					return true;
				}
			} catch (_) {}
			isOpen = false;
			isVisible = false;
		}
		return openOrShowPopup();
	}

	async function openWorkbench() {
		activate();
		return openOrShowPopup();
	}

	async function startBridge() {
		activate();
		var cur = await probeBridgeHealth();
		if (cur.ok && cur.liveCanvas) {
			await handshakeBridgeToken();
			toast("LayoutPolish 本地桥接已在运行 (v" + cur.version + " · 支持实时直连)", "success", 3);
			return true;
		}
		var uri = (cur.ok ? "layoutpolish://restart?port=" : "layoutpolish://start?port=") + DEFAULT_PORT;
		try {
			if (eda.sys_Window && typeof eda.sys_Window.open === "function") {
				eda.sys_Window.open(uri, "_self");
			}
		} catch (_) {}
		toast(cur.ok ? "检测到旧版桥接，正在升级重启至 v" + VERSION + "..." : "正在唤醒 LayoutPolish 本地桥接...", "info", 3);
		for (var i = 0; i < 25; i++) {
			await new Promise(function (resolve) {
				setTimeout(resolve, 350);
			});
			var st = await probeBridgeHealth();
			if (st.ok && (!cur.ok || st.liveCanvas)) {
				await handshakeBridgeToken();
				toast("LayoutPolish 本地桥接已就绪 (v" + st.version + ")", "success", 4);
				return true;
			}
		}
		showDialog(
			"未能自动唤醒本地桥接",
			"请先在终端运行一次协议注册命令（仅需一次，无开机自启后台）：\n" +
				"python -m layout_polish.cli bridge register-protocol\n\n" +
				"或直接手动拉起：\npython -m layout_polish.cli bridge start"
		);
		return false;
	}

	async function checkBridge() {
		activate();
		var st = await probeBridgeHealth();
		if (st.ok) {
			await handshakeBridgeToken();
			toast("LayoutPolish 本地桥接已就绪 (v" + st.version + " · " + st.url + ")", "success", 4);
			showDialog(
				"LayoutPolish 本地桥接已连接",
				"服务状态：运行中\n版本：v" + st.version + "\n地址：" + st.url + "\n\n支持「当前画布（实时直连）」模式（云端/离线工程免关重开 + Ctrl+Z 撤销），按 Alt+Shift+L 打开工作台。"
			);
			return true;
		}
		showDialog(
			"LayoutPolish 本地桥接未启动",
			"当前未检测到运行中的本地桥接 (" + st.url + ")。\n\n" +
				"本插件采用按需轻量桥接，无开机自启常驻后台。请按需在终端运行：\n" +
				"• 后台轻量拉起：python -m layout_polish.cli bridge start\n" +
				"• 或前台运行：python -m layout_polish.cli serve\n" +
				"• 停止桥接：python -m layout_polish.cli bridge stop\n\n" +
				"同时请在「扩展管理器 -> 已安装 -> 配置」中确认已勾选「允许外部交互」。"
		);
		return false;
	}

	async function handleTabOpened(eventType, props) {
		if (eventType !== "open" || warnedOffline) return;
		var docType = props && props.documentType;
		if (docType !== 4 && docType !== 2 && docType !== 3 && docType !== "pcb" && docType !== "schematicPage") return;
		var st = await probeBridgeHealth();
		if (!st.ok) {
			warnedOffline = true;
			toast(
				"LayoutPolish 提示：如需实时直连画布体检/重排，请按需运行 `python -m layout_polish.cli bridge start`（Alt+Shift+L 打开工作台）",
				"info",
				5
			);
		}
	}

	function activate() {
		if (initialized) {
			registerLiveRpcServices();
			return;
		}
		initialized = true;
		registerLiveRpcServices();

		try {
			if (eda.sys_ShortcutKey && typeof eda.sys_ShortcutKey.registerShortcutKey === "function") {
				eda.sys_ShortcutKey.registerShortcutKey(
					["ALT", "SHIFT", "L"],
					"LayoutPolish 打开/收起工作台",
					function () {
						toggleWorkbench();
					},
					[1, 2, 4],
					[1, 2, 3, 4]
				);
			}
		} catch (_) {}

		try {
			if (eda.dmt_Event && typeof eda.dmt_Event.addEditorTabEventListener === "function") {
				eda.dmt_Event.addEditorTabEventListener(TAB_LISTENER_ID, "open", handleTabOpened);
			}
		} catch (_) {}
	}

	async function quickPcbScan() {
		activate();
		var projName = await getActiveProjectName();
		var comps = [];
		var strs = [];
		var lines = [];
		var vias = [];
		try {
			if (eda.pcb_PrimitiveComponent && typeof eda.pcb_PrimitiveComponent.getAll === "function") {
				comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
			}
			if (eda.pcb_PrimitiveString && typeof eda.pcb_PrimitiveString.getAll === "function") {
				strs = (await eda.pcb_PrimitiveString.getAll()) || [];
			}
			if (eda.pcb_PrimitiveLine && typeof eda.pcb_PrimitiveLine.getAll === "function") {
				lines = (await eda.pcb_PrimitiveLine.getAll()) || [];
			}
			if (eda.pcb_PrimitiveVia && typeof eda.pcb_PrimitiveVia.getAll === "function") {
				vias = (await eda.pcb_PrimitiveVia.getAll()) || [];
			}
		} catch (err) {
			showDialog(
				"LayoutPolish PCB 快检",
				"请先打开一个 PCB 文档后再执行快检。\n当前报错：" + errMsg(err)
			);
			return false;
		}

		var nonStdRot = 0;
		var undersized = 0;
		for (var i = 0; i < strs.length; i++) {
			var s = strs[i];
			var rot = Number(readState(s, "getState_Rotation", "rotation") || 0);
			var normRot = ((Math.round(rot) % 360) + 360) % 360;
			if (normRot !== 0 && normRot !== 90) {
				nonStdRot += 1;
			}
			var fsize = Number(readState(s, "getState_FontSize", "fontSize") || 0);
			if (fsize > 0 && fsize < 31.5) {
				undersized += 1;
			}
		}

		var summary =
			"工程：" + projName +
			"\n器件数：" + comps.length +
			" | 走线段：" + lines.length +
			" | 过孔：" + vias.length +
			" | 独立丝印：" + strs.length +
			"\n独立丝印异常：非 0°/90° 朝向 " + nonStdRot + " 处，小于 31.5 mil 字高 " + undersized + " 处" +
			"\n\n完整 M1-M5 全量体检、画布直连实时丝印重排、排针标脚、45° 倒角与红线报告：\n" +
			"点击菜单「打开 LayoutPolish 工作台」或按 Alt+Shift+L 直接操作。";
		showDialog("LayoutPolish v0.9 PCB 快检结果", summary);
		toast("PCB 图元快检完成：器件 " + comps.length + "，走线 " + lines.length, "success", 4);
		return true;
	}

	function about() {
		activate();
		showDialog(
			"关于 LayoutPolish Agent v0.9.0",
			"LayoutPolish Agent v0.9.0（画布直连实时修改模式 + 居中浮动工作台 + 按需轻量本地桥接）\n\n" +
				"• Live Canvas：直接读取并实时修改当前打开的云端/本地 PCB 画布，原子命令组支持 Ctrl+Z 一键撤销与告警坐标点击跳转\n" +
				"• M1：丝印全局无碰撞自动排版 + .esch2/AI 排针功能标脚\n" +
				"• M2：直角/锐角检测 + 安全 45° 自动倒角 + 自动重建铺铜\n" +
				"• M3：IC 去耦电容 BFS 防串接拓扑与 GND 过孔距离检测\n" +
				"• M4：隐式差分对识别（含运放去误报）与 Skew/耦合度精确核算\n" +
				"• M5：DCDC/LDO 电源回流平面、2D 跨分割与模拟/功率混排检测 + SVG/HTML 红线前后对比报告\n" +
				"• T6：支持 10 家 OpenAI 兼容大模型配置与横向兼容评测\n\n" +
				"快捷键：Alt + Shift + L 打开/收起工作台\n" +
				"按需桥接命令：python -m layout_polish.cli bridge start / bridge stop\n" +
				"权限提醒：扩展管理器需勾选「允许外部交互」"
		);
	}

	return {
		activate: activate,
		openWorkbench: openWorkbench,
		toggleWorkbench: toggleWorkbench,
		startBridge: startBridge,
		quickPcbScan: quickPcbScan,
		checkBridge: checkBridge,
		pushCurrentCanvasToStudio: pushCurrentCanvasToStudio,
		startLiveLinkPoller: startLiveLinkPoller,
		stopLiveLinkPoller: stopLiveLinkPoller,
		startLiveSyncPoller: startLiveSyncPoller,
		stopLiveSyncPoller: stopLiveSyncPoller,
		about: about
	};
})();

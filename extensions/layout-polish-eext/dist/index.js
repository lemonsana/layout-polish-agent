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

	function readWindowGeometry(vw, vh) {
		var base = defaultWindowGeometry(vw, vh);
		try {
			var saved = eda.sys_Storage.getExtensionUserConfig(WINDOW_GEOMETRY_KEY);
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

		// CONTRACT_R2 §3 step 5: replay. Compares payloadHash + pcbUuid,
		// not batch_id alone; a mismatch is BATCH_CONFLICT, never a silent
		// return of the first result.
		// R2-23: appliedLiveBatches is a Map, so "__proto__" / "constructor"
		// batch_ids cannot fake-replay via the prototype chain.
		if (appliedLiveBatches.has(batchId)) {
			var storedEntry = appliedLiveBatches.get(batchId);
			var storedResult = storedEntry && storedEntry.result !== undefined ? storedEntry.result : storedEntry;
			var storedHash = storedEntry && storedEntry.payloadHash !== undefined ? storedEntry.payloadHash : (storedResult && storedResult.payloadHash);
			var storedPcb = storedEntry && storedEntry.pcbUuid !== undefined ? storedEntry.pcbUuid : (storedResult && storedResult.pcbUuid);
			if (storedHash === payloadHash && (storedPcb || "") === (pcbUuid || "")) {
				var replayed = _deepCopy(storedResult);
				if (replayed && typeof replayed === "object") replayed.replayedFromBatch = true;
				return replayed;
			}
			var conflict = new Error("batch_id 已用于不同内容/不同板（batch_id " + batchId + " 已登记为另一份内容或另一块板），已拒绝应用。");
			conflict.liveState = "BATCH_CONFLICT";
			throw conflict;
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
		// Best-effort apply-report to Bridge (CONTRACT_R2 §3 step 7 / §7).
		// Failures never affect the returned result.
		var reportLiveApplyResult = async function (res) {
			try {
				var snapshotId = (opts && opts.snapshotId) || (ops && ops.snapshot_id) || null;
				var applyState = res && res.state ? res.state : "APPLIED_VERIFIED";
				if (opts && opts.liveState && typeof opts.liveState.recordBatch === "function") {
					await opts.liveState.recordBatch({ batchId: batchId, pcbUuid: pcbUuid, payloadHash: payloadHash, state: applyState, result: _deepCopy(res), snapshotId: snapshotId });
				} else if (typeof liveBridgeRequest === "function") {
					await liveBridgeRequest("/api/live/apply-report", "POST", { batch_id: batchId, pcb_uuid: pcbUuid, payload_hash: payloadHash, state: applyState, result: _deepCopy(res), snapshot_id: snapshotId });
				}
			} catch (_) {}
		};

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
		// LC-01: pcb_PrimitiveVia.create is NOT verified in lceda-pro doc
		// api (no reference exists anywhere in this repo). Refuse outright
		// instead of silently dropping the vias and reporting ok:true.
		// Do NOT implement via creation from a guessed signature: when doc
		// api confirms the API, add the create loop and count created_vias.
		if (createVias.length) {
			throw new Error("当前 Live Canvas 不支持实时创建过孔（本次包含 " + createVias.length + " 个 create_vias），请改用磁盘写回；已拒绝应用，未修改画布。");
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
						if (ao.oldX !== undefined && ao.oldY !== undefined) {
							var cx = Number(readState(cur, "getState_X", "x"));
							var cy = Number(readState(cur, "getState_Y", "y"));
							if (ptDist(cx, cy, ao.oldX, ao.oldY) > 0.01) {
								return { ok: false, reason: "回滚验证：丝印 " + (item.op.designator || item.id) + " 未恢复到原坐标。" };
							}
						}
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
						if (lo.oldStartX === undefined || lo.oldEndX === undefined) continue;
						var csx = Number(readState(curL, "getState_StartX", "startX"));
						var csy = Number(readState(curL, "getState_StartY", "startY"));
						var cex = Number(readState(curL, "getState_EndX", "endX"));
						var cey = Number(readState(curL, "getState_EndY", "endY"));
						var fwd = ptDist(csx, csy, lo.oldStartX, lo.oldStartY) <= 0.01 && ptDist(cex, cey, lo.oldEndX, lo.oldEndY) <= 0.01;
						var rev = ptDist(csx, csy, lo.oldEndX, lo.oldEndY) <= 0.01 && ptDist(cex, cey, lo.oldStartX, lo.oldStartY) <= 0.01;
						if (!fwd && !rev) return { ok: false, reason: "回滚验证：走线 " + (lItem.op.primitiveId || lItem.op.net) + " 未恢复到原端点。" };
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
				return { ok: true };
			} catch (err) {
				return { ok: false, reason: "回滚验证重读画布失败：" + errMsg(err) };
			}
		}

		// LC-09: post-commit verification. A commit that did not throw is
		// APPLIED_UNVERIFIED until every target is re-read and compared.
		async function verifyAppliedAfterCommit(createdStrKeys, createdLineKeys) {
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
					}
					for (var c = 0; c < createdLineKeys.length; c++) {
						if (!keySet[createdLineKeys[c]]) return { ok: false, reason: "提交后验证：新建走线在画布上找不到了。" };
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
				// R2-07/R2-08: a rebuild was attempted, so a verified geometry
				// rollback is not a verified full rollback — pour side effects
				// cannot be disproven (no pour read API exists). STATE_UNKNOWN.
				var unknown3 = new Error("画布应用失败，几何修改已回滚并验证恢复；但本次已尝试铺铜重建，其回滚状态无法确认（STATE_UNKNOWN）：请人工核对铺铜后再继续。原始错误：" + errMsg(applyErr));
				unknown3.liveState = "STATE_UNKNOWN";
				throw unknown3;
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
		// R2-09/R2-10: APPLIED_VERIFIED means geometry verified only.
		// There is no pour read API, so pours are never verified here.
		var result = {
			ok: true,
			state: "APPLIED_VERIFIED",
			verified: true,
			groupId: groupId,
			groupName: groupName,
			counts: counts,
			poursRebuilt: counts.rebuilt_pours > 0,
			poursVerified: false,
			verificationScope: "geometry-only",
			skipped: skippedOps,
			batchId: batchId,
			pcbUuid: pcbUuid,
			payloadHash: payloadHash
		};
		if (batchIdDerived) result.batchIdDerived = true;
		storeLiveBatch(result);
		await reportLiveApplyResult(result);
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
					if (report && typeof report.catch === "function") report.catch(function () {});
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
					var isNew = Math.abs(cx - Number(aOp.x)) <= 0.01 && Math.abs(cy - Number(aOp.y)) <= 0.01
						&& (aOp.rotation === undefined || Math.abs(rot - Number(aOp.rotation)) <= 0.01);
					var isOld = aOp.oldX !== undefined && aOp.oldY !== undefined && ptDist(cx, cy, aOp.oldX, aOp.oldY) <= 0.01
						&& (aOp.oldRotation === undefined || Math.abs(rot - Number(aOp.oldRotation)) <= 0.01);
					if (isNew) verdicts.push("new");
					else if (isOld) verdicts.push("old");
					else return { state: "STATE_UNKNOWN", reason: "对账失败：丝印 " + (aOp.designator || aOp.primitiveId) + " 坐标既非期望新值也非旧值。" };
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
					if (matchNew(ends)) verdicts.push("new");
					else if (matchOld(ends)) verdicts.push("old");
					else return { state: "STATE_UNKNOWN", reason: "对账失败：走线 " + (lOp.primitiveId || lOp.net) + " 端点既非期望新值也非旧值。" };
				}
				if (createLines.length) {
					var lineKeySet = {};
					for (var ki = 0; ki < allLines.length; ki++) {
						var kl = allLines[ki];
						lineKeySet[lineKey(readState(kl, "getState_Net", "net"), readState(kl, "getState_Layer", "layer"), readState(kl, "getState_StartX", "startX"), readState(kl, "getState_StartY", "startY"), readState(kl, "getState_EndX", "endX"), readState(kl, "getState_EndY", "endY"))] = true;
					}
					for (var cl2 = 0; cl2 < createLines.length; cl2++) {
						var co = createLines[cl2];
						var ckey = lineKey(co.net || "", co.layer, co.startX, co.startY, co.endX, co.endY);
						verdicts.push(lineKeySet[ckey] ? "new" : "old");
					}
				}
			}
			if (createStrs.length) {
				if (!eda.pcb_PrimitiveString || typeof eda.pcb_PrimitiveString.getAll !== "function") {
					return { state: "STATE_UNKNOWN", reason: "对账重读失败：pcb_PrimitiveString.getAll 不可用。" };
				}
				var allStrs = (await eda.pcb_PrimitiveString.getAll()) || [];
				var strKeySet = {};
				for (var si2 = 0; si2 < allStrs.length; si2++) {
					var ss = allStrs[si2];
					strKeySet[stringKey(readState(ss, "getState_Text", "text"), readState(ss, "getState_X", "x"), readState(ss, "getState_Y", "y"), readState(ss, "getState_Layer", "layer"))] = true;
				}
				for (var cs2 = 0; cs2 < createStrs.length; cs2++) {
					var so = createStrs[cs2];
					var skey = stringKey(so.text || "", so.x, so.y, so.layer !== undefined ? so.layer : 3);
					verdicts.push(strKeySet[skey] ? "new" : "old");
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

	function registerLiveRpcServices() {
		if (rpcRegistered) return;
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
			}
		} catch (_) {}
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
		var geom = readWindowGeometry(vp.width, vp.height);
		if (isOpen) {
			try {
				var shown = await eda.sys_IFrame.showIFrame(WORKBENCH_ID);
				if (shown) {
					isVisible = true;
					return true;
				}
			} catch (_) {}
			isOpen = false;
			isVisible = false;
		}
		try {
			if (eda.sys_Storage && typeof eda.sys_Storage.setExtensionUserConfig === "function") {
				await eda.sys_Storage.setExtensionUserConfig(WINDOW_GEOMETRY_KEY, geom);
			}
		} catch (_) {}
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
							}
						}
					}
				);
				if (opened) {
					isOpen = true;
					isVisible = true;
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
				"• T6：支持 12 家 OpenAI 兼容大模型配置与横向兼容评测\n\n" +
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
		about: about
	};
})();

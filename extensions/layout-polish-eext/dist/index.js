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

	var initialized = false;
	var rpcRegistered = false;
	// LC-08: batch_id -> first apply result, for exact-retry replay.
	var appliedLiveBatches = {};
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
		// LC-08: exact-retry replay. A retry of the same batch (same
		// batch_id) returns the first result without touching the canvas.
		// This MUST run before any resolution or context check: after a
		// lost response the canvas already holds the applied values, so
		// re-resolving against the old coordinates would reject the retry
		// instead of replaying it.
		var batchId = ops.batch_id ? String(ops.batch_id) : "";
		if (batchId && appliedLiveBatches[batchId]) {
			var replayed = {};
			var stored = appliedLiveBatches[batchId];
			for (var k in stored) replayed[k] = stored[k];
			replayed.replayedFromBatch = true;
			return replayed;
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
		var ctx = await liveGetContext();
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
				if (createdStringKeys.length && eda.pcb_PrimitiveString && typeof eda.pcb_PrimitiveString.getAll === "function") {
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
				if (createdStrKeys.length && eda.pcb_PrimitiveString && typeof eda.pcb_PrimitiveString.getAll === "function") {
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
		var rebuildSucceeded = false;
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
			// scan covers retries after a workbench reload).
			var existingStringKeys = null;
			if (createStrs.length && eda.pcb_PrimitiveString && typeof eda.pcb_PrimitiveString.getAll === "function") {
				try {
					var allStrs = (await eda.pcb_PrimitiveString.getAll()) || [];
					existingStringKeys = {};
					for (var si = 0; si < allStrs.length; si++) {
						var s0 = allStrs[si];
						existingStringKeys[stringKey(readState(s0, "getState_Text", "text"), readState(s0, "getState_X", "x"), readState(s0, "getState_Y", "y"), readState(s0, "getState_Layer", "layer"))] = true;
					}
				} catch (_) {
					existingStringKeys = null;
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
				} catch (_) {
					existingLineKeys = null;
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
				var poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
				counts.rebuilt_pours = Array.isArray(poured) ? poured.length : 1;
				rebuildSucceeded = true;
			}

			throwIfAborted();
			await eda.pcb_Document.commitCommandGroup(groupId);
		} catch (applyErr) {
			if (applyErr && applyErr.liveState === "CANCELLED" && !groupId) throw applyErr;
			if (!groupId) {
				throw new Error("画布应用失败（命令组未开启，无需回滚）：" + errMsg(applyErr));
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
			if (rebuildSucceeded) {
				// R-01: whether a pour rebuild is undone by rollback is
				// unverified in real EDA, so a verified geometry rollback is
				// not a verified full rollback once a rebuild already ran.
				var unknown3 = new Error("画布应用失败，几何修改已回滚并验证恢复；但本次已执行铺铜重建，其回滚状态无法确认（STATE_UNKNOWN）：请人工核对铺铜后再继续。原始错误：" + errMsg(applyErr));
				unknown3.liveState = "STATE_UNKNOWN";
				throw unknown3;
			}
			if (applyErr && applyErr.liveState === "CANCELLED") throw applyErr;
			throw new Error("画布应用失败，修改已回滚并验证恢复（" + errMsg(applyErr) + "）");
		}
		// LC-09: post-commit verification. Deliberately outside the try
		// above: a committed group must never be rolled back blindly.
		var verification = await verifyAppliedAfterCommit(createdStringKeys, createdLineKeys);
		if (!verification.ok) {
			var unknownV = new Error("画布应用已提交，但提交后验证失败，画布状态未知（STATE_UNKNOWN）：请勿继续修改，先人工核对画布。" + verification.reason);
			unknownV.liveState = "STATE_UNKNOWN";
			throw unknownV;
		}
		var result = {
			ok: true,
			state: "APPLIED_VERIFIED",
			verified: true,
			groupId: groupId,
			groupName: groupName,
			counts: counts,
			poursRebuilt: counts.rebuilt_pours > 0,
			skipped: skippedOps
		};
		if (batchId) appliedLiveBatches[batchId] = result;
		return result;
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

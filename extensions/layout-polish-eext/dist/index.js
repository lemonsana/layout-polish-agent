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

	var TOKEN_HEADER = "X-LayoutPolish-Token";
	var initialized = false;
	var rpcRegistered = false;
	var isOpen = false;
	var isVisible = false;
	var warnedOffline = false;
	var cachedBridgeToken = null;
	var fallbackSyncSessionId = "eext-" + Math.random().toString(36).slice(2, 10);
	var syncPollTimer = null;
	var syncPollingStarted = false;
	var syncPollInFlight = false;
	var pollBackoffMs = 2000;
	var MAX_POLL_BACKOFF_MS = 30000;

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
		if (candidates.length === 1) {
			return { target: candidates[0], matchedBy: "designator" };
		}
		if (candidates.length > 1) {
			if (op.parentPrimitiveId) {
				var byParent = candidates.filter(function (c) {
					return String(readState(c, "getState_ParentPrimitiveId", "parentPrimitiveId") || "") === String(op.parentPrimitiveId);
				});
				if (byParent.length === 1) return { target: byParent[0], matchedBy: "parent" };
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

	async function liveApplyCanvasOps(req) {
		var ops = req && req.canvas_ops ? req.canvas_ops : req;
		var autoRebuildPours = req && req.rebuild_pours !== undefined ? Boolean(req.rebuild_pours) : Boolean(ops && ops.rebuild_pours);
		if (!ops || typeof ops !== "object") {
			throw new Error("缺少有效的 canvas_ops 变更指令集");
		}
		var ctx = await liveGetContext();
		if (!ctx.isPcbActive) {
			throw new Error("当前激活标签页不是 PCB 画布，请先切换回目标 PCB 再应用修改。");
		}
		if (!eda.pcb_Document || typeof eda.pcb_Document.beginCommandGroup !== "function") {
			throw new Error("当前嘉立创 EDA 版本不支持 beginCommandGroup（需 V4.1.93+）");
		}

		var modAttrs = Array.isArray(ops.modify_attributes) ? ops.modify_attributes : [];
		var createStrs = Array.isArray(ops.create_strings) ? ops.create_strings : [];
		var modLines = Array.isArray(ops.modify_lines) ? ops.modify_lines : [];
		var createLines = Array.isArray(ops.create_lines) ? ops.create_lines : [];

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
				if (readState(aRes.target, "getState_PrimitiveLock", "primitiveLock") === true) {
					skippedOps.push("已跳过画布锁定丝印：" + (aOp.designator || aOp.primitiveId));
					continue;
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

		var groupName = String(ops.command_group_name || "LayoutPolish 实时画布修改");
		var grpRes = await eda.pcb_Document.beginCommandGroup(groupName);
		var groupId = grpRes && typeof grpRes === "object" ? grpRes.groupId : grpRes;
		if (!groupId) {
			throw new Error("开启画布命令组失败，已中止修改。");
		}

		var counts = {
			modified_attributes: 0,
			created_strings: 0,
			modified_lines: 0,
			created_lines: 0,
			rebuilt_pours: 0,
			fallback_matched: 0
		};

		try {
			for (var ma = 0; ma < resolvedAttrs.length; ma++) {
				var item = resolvedAttrs[ma];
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
				counts.modified_attributes += 1;
				if (item.matchedBy !== "id") counts.fallback_matched += 1;
			}

			for (var cs = 0; cs < createStrs.length; cs++) {
				var so = createStrs[cs];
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
			}

			// Shorten existing corner segments BEFORE creating 45-degree bridges to avoid unwanted line splits
			for (var ml = 0; ml < resolvedLines.length; ml++) {
				var lItem = resolvedLines[ml];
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
				counts.modified_lines += 1;
				if (lItem.matchedBy !== "id") counts.fallback_matched += 1;
			}

			for (var cl = 0; cl < createLines.length; cl++) {
				var co = createLines[cl];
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
			}

			var syncWarnings = [];
			var canRebuildPours = Boolean(
				eda.pcb_PrimitivePour && typeof eda.pcb_PrimitivePour.rebuildAllCopperRegions === "function"
			);
			var poursActuallyRebuilt = false;
			if (autoRebuildPours) {
				if (canRebuildPours) {
					var poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
					counts.rebuilt_pours = Array.isArray(poured) ? poured.length : 1;
					poursActuallyRebuilt = true;
				} else {
					var rebuildWarn = "当前嘉立创 EDA API 不支持 rebuildAllCopperRegions，已跳过自动重铺铜；请按 Shift+B 手动重建铺铜。";
					syncWarnings.push(rebuildWarn);
					skippedOps.push(rebuildWarn);
				}
			}

			await eda.pcb_Document.commitCommandGroup(groupId);
			return {
				ok: true,
				groupId: groupId,
				groupName: groupName,
				counts: counts,
				poursRebuilt: poursActuallyRebuilt,
				capabilities: { rebuildAllCopperRegions: canRebuildPours },
				warnings: syncWarnings,
				skipped: skippedOps
			};
		} catch (applyErr) {
			try {
				await eda.pcb_Document.rollbackCommandGroup(groupId);
			} catch (_) {}
			throw new Error("画布应用失败，已自动回滚全部修改（" + errMsg(applyErr) + "）");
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
						cachedBridgeToken = data.token;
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
			),
			saveProject: Boolean(
				eda.dmt_Project && typeof eda.dmt_Project.saveProject === "function"
			)
		};
	}

	async function resolveSyncSessionInfo() {
		var ctx = { projectName: "", documentUuid: "", pcbTitle: "" };
		try {
			ctx = await liveGetContext();
		} catch (_) {}
		var docUuid = String((ctx && ctx.documentUuid) || "");
		var pcbTitle = String((ctx && (ctx.pcbTitle || ctx.projectName)) || "");
		var sid = docUuid || fallbackSyncSessionId;
		return {
			session_id: sid,
			document_uuid: docUuid,
			title: pcbTitle || sid,
			pcb_title: pcbTitle,
			client_version: VERSION,
			capabilities: probeLiveCapabilities()
		};
	}

	async function bridgeRequest(path, method, payload, retryAuth) {
		if (!eda.sys_ClientUrl || typeof eda.sys_ClientUrl.request !== "function") {
			throw new Error("当前扩展环境缺少 sys_ClientUrl.request");
		}
		var token = cachedBridgeToken || (await handshakeBridgeToken());
		if (!token) {
			throw new Error("未能从本地桥接握手获取会话令牌");
		}
		var url = "http://127.0.0.1:" + DEFAULT_PORT + path;
		var hdrs = { "Content-Type": "application/json" };
		hdrs[TOKEN_HEADER] = token;
		var bodyStr = payload !== undefined && payload !== null ? JSON.stringify(payload) : undefined;
		var resp = await eda.sys_ClientUrl.request(url, method || "GET", bodyStr, { headers: hdrs });
		var text = resp && typeof resp.text === "function" ? await resp.text() : "{}";
		if (resp && resp.status === 401 && retryAuth !== false) {
			cachedBridgeToken = null;
			token = await handshakeBridgeToken();
			if (token) {
				hdrs[TOKEN_HEADER] = token;
				resp = await eda.sys_ClientUrl.request(url, method || "GET", bodyStr, { headers: hdrs });
				text = resp && typeof resp.text === "function" ? await resp.text() : "{}";
			}
		}
		var data = {};
		try {
			data = JSON.parse(text || "{}");
		} catch (_) {}
		if (!resp || resp.status >= 400 || data.ok === false) {
			throw new Error((data && data.error) || ("HTTP " + (resp ? resp.status : "ERR")));
		}
		return data;
	}

	async function executeRemoteCommand(cmd, sessionInfo) {
		var cmdId = cmd && cmd.command_id;
		var kind = cmd && cmd.kind;
		var payload = (cmd && cmd.payload) || {};
		try {
			var resPayload = {};
			var snapshotAfter = null;
			if (kind === "navigate") {
				resPayload = await liveNavigate(payload);
			} else if (kind === "capture_snapshot") {
				snapshotAfter = await liveCaptureSnapshot();
				resPayload = { captured: true, title: (snapshotAfter && snapshotAfter.active_pcb_title) || "" };
			} else if (kind === "apply_canvas_ops") {
				resPayload = await liveApplyCanvasOps({
					canvas_ops: payload.canvas_ops || {},
					groupName: payload.group_name || "LayoutPolish Studio 应用",
					rebuild_pours: Boolean(payload.auto_rebuild_pours)
				});
				if (payload.capture_after !== false) {
					try {
						snapshotAfter = await liveCaptureSnapshot();
					} catch (_) {}
				}
				var msg = "Studio 远程改动已应用（可 Ctrl+Z 撤销）";
				if (resPayload && resPayload.warnings && resPayload.warnings.length > 0) {
					toast(msg + " — " + resPayload.warnings[0], "warning", 6);
				} else {
					toast(msg, "success", 4);
				}
			} else {
				throw new Error("未知的远程指令类型：" + kind);
			}

			await bridgeRequest("/api/live/sync/result", "POST", {
				command_id: cmdId,
				session_id: sessionInfo.session_id,
				ok: true,
				result: resPayload,
				snapshot_payload: snapshotAfter
			});
		} catch (cmdErr) {
			try {
				await bridgeRequest("/api/live/sync/result", "POST", {
					command_id: cmdId,
					session_id: sessionInfo.session_id,
					ok: false,
					error: errMsg(cmdErr)
				});
			} catch (_) {}
		}
	}

	function scheduleRemotePoll(delayMs) {
		if (syncPollTimer !== null) {
			try { clearTimeout(syncPollTimer); } catch (_) {}
			syncPollTimer = null;
		}
		syncPollTimer = setTimeout(runRemotePollIteration, Math.max(200, delayMs || 500));
	}

	async function runRemotePollIteration() {
		syncPollTimer = null;
		if (syncPollInFlight) {
			scheduleRemotePoll(1500);
			return;
		}
		syncPollInFlight = true;
		try {
			var info = await resolveSyncSessionInfo();
			var body = {
				session_id: info.session_id,
				document_uuid: info.document_uuid,
				title: info.title,
				pcb_title: info.pcb_title,
				client_version: info.client_version,
				capabilities: info.capabilities,
				wait_ms: 8000
			};
			var res = await bridgeRequest("/api/live/sync/poll", "POST", body);
			pollBackoffMs = 2000;
			var cmds = Array.isArray(res && res.commands) ? res.commands : [];
			for (var i = 0; i < cmds.length; i++) {
				await executeRemoteCommand(cmds[i], info);
			}
			syncPollInFlight = false;
			scheduleRemotePoll(cmds.length > 0 ? 250 : 600);
		} catch (_) {
			syncPollInFlight = false;
			var nextDelay = pollBackoffMs;
			pollBackoffMs = Math.min(MAX_POLL_BACKOFF_MS, Math.round(pollBackoffMs * 1.8));
			scheduleRemotePoll(nextDelay);
		}
	}

	function startRemoteSyncLoop() {
		if (syncPollingStarted) return;
		syncPollingStarted = true;
		scheduleRemotePoll(400);
	}

	async function pushCanvasToStudio() {
		activate();
		startRemoteSyncLoop();
		var st = await probeBridgeHealth();
		if (!st.ok) {
			toast("未检测到运行中的本地桥接，请先启动 Studio 或运行 `bridge start`", "warning", 5);
			return false;
		}
		try {
			var snap = await liveCaptureSnapshot();
			var info = await resolveSyncSessionInfo();
			var res = await bridgeRequest("/api/live/sync/push", "POST", {
				session_id: info.session_id,
				document_uuid: info.document_uuid,
				title: info.title,
				client_version: VERSION,
				capabilities: info.capabilities,
				snapshot: snap
			});
			var ref = (res && (res.project_id || res.project_ref)) || "live";
			toast("已推送画布到 Studio（" + ref + "），已开启远程联动轮询", "success", 5);
			return res;
		} catch (err) {
			showDialog("推送画布到 Studio 失败", errMsg(err));
			return false;
		}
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
			startRemoteSyncLoop();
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
		if (st.ok) {
			startRemoteSyncLoop();
			return;
		}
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

		startRemoteSyncLoop();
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
		pushCanvasToStudio: pushCanvasToStudio,
		startBridge: startBridge,
		quickPcbScan: quickPcbScan,
		checkBridge: checkBridge,
		about: about
	};
})();

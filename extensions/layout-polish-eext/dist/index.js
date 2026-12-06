/* JLCEDA Pro Extension Entry (v0.8.0 — centered floating Claudian popup + on-demand bridge). */
var edaEsbuildExportName = (function () {
	"use strict";

	var WORKBENCH_ID = "lp_v08_workbench";
	var WINDOW_GEOMETRY_KEY = "lp_v08_window_geometry";
	var TOKEN_STORAGE_KEY = "lp_v08_session_token";
	var CLIENT_HEADER = "X-LayoutPolish-Client";
	var CLIENT_ID = "jlceda-eext";
	var MIN_WINDOW_WIDTH = 420;
	var MIN_WINDOW_HEIGHT = 360;
	var DEFAULT_PORT = 8765;
	var TAB_LISTENER_ID = "lp_v08_tab_open";

	var initialized = false;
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
						return { ok: true, url: url, version: data.version || "0.8.0" };
					}
				}
			}
		} catch (_) {}
		return { ok: false, url: url, version: null };
	}

	async function openOrShowPopup() {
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
						title: "LayoutPolish Agent v0.8",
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
						},
					}
				);
				if (opened) {
					isOpen = true;
					isVisible = true;
				}
				return Boolean(opened);
			}
		} catch (err) {
			toast("打开工作台失败: " + (err && err.message ? err.message : String(err)), "error", 5);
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
		if (cur.ok) {
			await handshakeBridgeToken();
			toast("LayoutPolish 本地桥接已在运行 (v" + cur.version + ")", "success", 3);
			return true;
		}
		try {
			if (eda.sys_Window && typeof eda.sys_Window.open === "function") {
				eda.sys_Window.open("layoutpolish://start?port=" + DEFAULT_PORT, "_self");
			}
		} catch (_) {}
		toast("正在唤醒 LayoutPolish 本地桥接...", "info", 3);
		for (var i = 0; i < 25; i++) {
			await new Promise(function (resolve) {
				setTimeout(resolve, 350);
			});
			var st = await probeBridgeHealth();
			if (st.ok) {
				await handshakeBridgeToken();
				toast("LayoutPolish 本地桥接已启动 (v" + st.version + ")", "success", 4);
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
				"服务状态：运行中\n版本：v" + st.version + "\n地址：" + st.url + "\n\n可随时点击菜单「打开 LayoutPolish 工作台」或按 Alt+Shift+L 使用完整 M1-M5 引擎与 12 家模型。"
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
		if (docType !== 4 && docType !== 2 && docType !== "pcb" && docType !== "schematicPage") return;
		var st = await probeBridgeHealth();
		if (!st.ok) {
			warnedOffline = true;
			toast(
				"LayoutPolish 提示：如需一键体检/重排写回，请按需运行 `python -m layout_polish.cli bridge start`（Alt+Shift+L 打开工作台）",
				"info",
				5
			);
		}
	}

	function activate() {
		if (initialized) return;
		initialized = true;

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
				"请先打开一个 PCB 文档后再执行快检。\n当前报错：" + (err && err.message ? err.message : String(err))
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
			"\n\n完整 M1-M5 全量体检、丝印重排、排针标脚、45° 倒角与红线报告：\n" +
			"点击菜单「打开 LayoutPolish 工作台」或按 Alt+Shift+L 直接操作。";
		showDialog("LayoutPolish v0.8 PCB 快检结果", summary);
		toast("PCB 图元快检完成：器件 " + comps.length + "，走线 " + lines.length, "success", 4);
		return true;
	}

	function about() {
		activate();
		showDialog(
			"关于 LayoutPolish Agent v0.8.0",
			"LayoutPolish Agent v0.8.0（居中浮动工作台 + 按需轻量本地桥接）\n\n" +
				"• M1：丝印全局无碰撞自动排版 + .esch2/AI 排针功能标脚写回\n" +
				"• M2：直角/锐角检测 + 安全 45° 自动倒角写回\n" +
				"• M3：IC 去耦电容 BFS 防串接拓扑与 GND 过孔距离检测\n" +
				"• M4：隐式差分对识别（含运放去误报）与 Skew 精确核算\n" +
				"• M5：DCDC/LDO 电源回流平面、2D 跨分割与模拟/功率混排检测 + SVG/HTML 红线报告\n" +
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

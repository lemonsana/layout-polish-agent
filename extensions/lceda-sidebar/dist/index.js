/* JLCEDA Pro Extension Entry (IIFE matching easyeda/pro-api-sdk esbuild contract). */
var edaEsbuildExportName = (function () {
	"use strict";

	var SIDEBAR_ID = "layout_polish_sidebar";
	var DEFAULT_PORT = 8765;
	var TOP_CHROME = 72; // Menu bar + PCB toolbar height
	var BOTTOM_CHROME = 26; // Bottom status bar height
	var RIGHT_BAR_WIDTH = 32; // Native far-right vertical tab strip (图层/过滤/显示/属性)
	var AUTO_OPEN_KEY = "lp_auto_open_on_project";
	var TAB_LISTENER_ID = "lp_editor_tab_open";

	var initialized = false;
	var isOpen = false;
	var isVisible = false;
	var warnedOffline = false;

	function getAutoOpenEnabled() {
		try {
			var v = eda.sys_Storage.getExtensionUserConfig(AUTO_OPEN_KEY);
			if (typeof v === "boolean") return v;
		} catch (_) {}
		return true;
	}

	function computeDockRect() {
		var vw = 1280;
		var vh = 800;
		try {
			var size = eda.sys_Window.getViewportSize();
			if (size && typeof size.width === "number" && size.width > 0) vw = size.width;
			if (size && typeof size.height === "number" && size.height > 0) vh = size.height;
		} catch (_) {}

		var width = Math.min(400, Math.max(340, Math.round(vw * 0.26)));
		var height = Math.max(460, vh - TOP_CHROME - BOTTOM_CHROME);
		var x = Math.max(8, vw - width - RIGHT_BAR_WIDTH);
		var y = TOP_CHROME;
		return { x: x, y: y, width: width, height: height };
	}

	function closeNativeRightPanel() {
		try {
			if (eda.sys_PanelControl && typeof eda.sys_PanelControl.closeRightPanel === "function") {
				eda.sys_PanelControl.closeRightPanel();
			}
		} catch (_) {}
	}

	async function checkBridgeHealth() {
		try {
			if (!eda.sys_ClientUrl || typeof eda.sys_ClientUrl.request !== "function") return false;
			var resp = await eda.sys_ClientUrl.request("http://127.0.0.1:" + DEFAULT_PORT + "/api/health", "GET");
			return Boolean(resp && resp.status === 200);
		} catch (_) {
			return false;
		}
	}

	async function openOrShowSidebar() {
		closeNativeRightPanel();
		var rect = computeDockRect();
		if (isOpen) {
			try {
				var shown = await eda.sys_IFrame.showIFrame(SIDEBAR_ID);
				if (shown) {
					isVisible = true;
					try {
						await eda.sys_IFrame.modifyIFrame(SIDEBAR_ID, rect);
					} catch (_) {}
					return true;
				}
			} catch (_) {}
			isOpen = false;
			isVisible = false;
		}

		var opened = await eda.sys_IFrame.openIFrame(
			"/iframe/index.html",
			rect.width,
			rect.height,
			SIDEBAR_ID,
			{
				title: "LayoutPolish 助手",
				x: rect.x,
				y: rect.y,
				minimizeButton: true,
				maximizeButton: true,
				minimizeStyle: "collapsed",
				grayscaleMask: false,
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

	async function resnapIfVisible() {
		if (!isOpen || !isVisible) return;
		var rect = computeDockRect();
		try {
			await eda.sys_IFrame.modifyIFrame(SIDEBAR_ID, rect);
		} catch (_) {}
	}

	async function handleTabOpened(eventType, props) {
		if (eventType !== "open") return;
		// Only react to PCB (4) or Schematic page (2) tabs
		var docType = props && props.documentType;
		if (docType !== 4 && docType !== 2 && docType !== "pcb" && docType !== "schematicPage") return;

		var alive = await checkBridgeHealth();
		if (alive) {
			if (getAutoOpenEnabled() && !isVisible) {
				await openOrShowSidebar();
			} else {
				await resnapIfVisible();
			}
		} else if (!warnedOffline) {
			warnedOffline = true;
			try {
				eda.sys_Message.showToastMessage(
					"LayoutPolish 本地服务未运行：运行一次 `python -m layout_polish.cli install-autostart` 后即可免终端自动连接",
					"info",
					6
				);
			} catch (_) {}
		}
	}

	function activate() {
		if (initialized) return;
		initialized = true;

		// Register Alt+Shift+L global toggle shortcut across Home / Schematic / PCB
		try {
			if (eda.sys_ShortcutKey && typeof eda.sys_ShortcutKey.registerShortcutKey === "function") {
				eda.sys_ShortcutKey.registerShortcutKey(
					["ALT", "SHIFT", "L"],
					"LayoutPolish 打开/收起右侧边栏",
					function () {
						toggleSidebar();
					},
					[1, 2, 4],
					[1, 2, 3, 4]
				);
			}
		} catch (_) {}

		// Keep sidebar flush on the right edge when EDA regains focus / resizes
		try {
			if (eda.sys_Window && typeof eda.sys_Window.addEventListener === "function") {
				eda.sys_Window.addEventListener("focus", function () {
					resnapIfVisible();
				});
			}
		} catch (_) {}

		// Auto-check local bridge and dock sidebar when opening a PCB / schematic tab
		try {
			if (eda.dmt_Event && typeof eda.dmt_Event.addEditorTabEventListener === "function") {
				eda.dmt_Event.addEditorTabEventListener(TAB_LISTENER_ID, "open", handleTabOpened);
			}
		} catch (_) {}
	}

	async function toggleSidebar() {
		activate();
		if (isOpen && isVisible) {
			try {
				var hidden = await eda.sys_IFrame.hideIFrame(SIDEBAR_ID);
				if (hidden) {
					isVisible = false;
					return;
				}
			} catch (_) {}
			isOpen = false;
			isVisible = false;
		}
		await openOrShowSidebar();
	}

	async function dockRight() {
		activate();
		if (!isOpen || !isVisible) {
			await openOrShowSidebar();
			return;
		}
		closeNativeRightPanel();
		var rect = computeDockRect();
		try {
			var ok = await eda.sys_IFrame.modifyIFrame(SIDEBAR_ID, rect);
			if (ok) return;
		} catch (_) {}
		isOpen = false;
		isVisible = false;
		await openOrShowSidebar();
	}

	async function toggleAutoOpen() {
		activate();
		var next = !getAutoOpenEnabled();
		try {
			await eda.sys_Storage.setExtensionUserConfig(AUTO_OPEN_KEY, next);
		} catch (_) {}
		try {
			eda.sys_Message.showToastMessage(
				next ? "已开启：打开工程时自动唤出 LayoutPolish 侧边栏" : "已关闭：打开工程时不自动唤出（可用 Alt+Shift+L 随时呼出）",
				"success",
				3
			);
		} catch (_) {}
	}

	function about() {
		activate();
		eda.sys_Dialog.showInformationMessage(
			"LayoutPolish Agent 右侧边栏 v0.1.0\n\n" +
				"· 免手动开终端：运行一次 python -m layout_polish.cli install-autostart 即可开机静默常驻\n" +
				"· 快捷键：Alt + Shift + L 随时展开/收起右侧边栏（最小化时折叠在右上角）\n" +
				"· 权限提醒：在「扩展管理器 -> 已安装 -> 配置」中开启「允许外部交互」",
			"关于 LayoutPolish Agent",
			"知道了"
		);
	}

	return {
		activate: activate,
		toggleSidebar: toggleSidebar,
		dockRight: dockRight,
		toggleAutoOpen: toggleAutoOpen,
		about: about,
	};
})();

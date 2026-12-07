import { useCallback, useEffect, useState } from "react";
import { UploadCloud } from "lucide-react";
import { studioApi } from "./api/client";
import { ContextDrawer } from "./components/ContextDrawer";
import { FloatingRail } from "./components/FloatingRail";
import { PcbViewport } from "./components/PcbViewport";
import { SettingsModal } from "./components/SettingsModal";
import type {
  ApplyResponse,
  BoardAudit,
  ChatMessage,
  DiffMeta,
  LayerVisibility,
  LiveSyncStatusResponse,
  ModelVendor,
  ModuleId,
  OverlayItem,
  PreviewResponse,
  ProjectEntry,
  RailTab,
  RecommendationItem,
  SnapshotItem,
  StudioGeometry,
  ThemeMode,
  ViewportMode,
} from "./types/studio";

const DEFAULT_LAYERS: LayerVisibility = {
  board: true,
  poursL2: true,
  poursInner: true,
  poursL1: true,
  tracksL2: true,
  tracksInner: true,
  tracksL1: true,
  pads: true,
  vias: true,
  footprintOutlines: true,
  silkscreen: true,
  overlays: true,
  pourOpacity: 0.24,
};

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("读取 .epro2 文件失败"));
    reader.readAsDataURL(file);
  });
}

export function App() {
  const [theme, setTheme] = useState<ThemeMode>(() => {
    try {
      const saved = localStorage.getItem("lp_studio_theme");
      return saved === "light" ? "light" : "dark";
    } catch {
      return "dark";
    }
  });
  const [activeTab, setActiveTab] = useState<RailTab>("workspace");
  const [drawerOpen, setDrawerOpen] = useState(true);

  const [bridgeOnline, setBridgeOnline] = useState(false);
  const [projects, setProjects] = useState<ProjectEntry[]>([]);
  const [selectedProject, setSelectedProject] = useState("");
  const [pcbTitles, setPcbTitles] = useState<string[]>([]);
  const [pcbIndex, setPcbIndex] = useState(0);

  const [geometry, setGeometry] = useState<StudioGeometry | null>(null);
  const [audit, setAudit] = useState<BoardAudit | null>(null);
  const [snapshots, setSnapshots] = useState<SnapshotItem[]>([]);
  const [selectedSnapshot, setSelectedSnapshot] = useState<string | null>(null);

  const [compareBefore, setCompareBefore] = useState<StudioGeometry | null>(null);
  const [compareAfter, setCompareAfter] = useState<StudioGeometry | null>(null);
  const [diffMeta, setDiffMeta] = useState<DiffMeta | null>(null);
  const [compareLabel, setCompareLabel] = useState<string>("");
  const [viewportMode, setViewportMode] = useState<ViewportMode>("inspect");

  const [optCommand, setOptCommand] = useState<"silkscreen" | "pin-labels" | "chamfer">("silkscreen");
  const [lastPreview, setLastPreview] = useState<PreviewResponse | null>(null);
  const [lastApply, setLastApply] = useState<ApplyResponse | null>(null);

  const [layers, setLayers] = useState<LayerVisibility>(DEFAULT_LAYERS);
  const [activeModule, setActiveModule] = useState<ModuleId>("ALL");
  const [selectedOverlay, setSelectedOverlay] = useState<OverlayItem | null>(null);
  const [focusTrigger, setFocusTrigger] = useState(0);

  const [models, setModels] = useState<ModelVendor[]>([]);
  const [selectedModel, setSelectedModel] = useState("rules");
  const [adviseFocus, setAdviseFocus] = useState<"M2" | "M3" | "M4" | "M5">("M3");
  const [chatHistory, setChatHistory] = useState<ChatMessage[]>([
    {
      id: "welcome",
      role: "assistant",
      content:
        "我是 LayoutPolish AI 副驾驶。可一键生成基于真实 PCB 体检数据的逐脚改板方案，或输入 `/audit`、`/silkscreen` 等命令。",
    },
  ]);

  const [settingsOpen, setSettingsOpen] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [busy, setBusy] = useState(false);
  const [liveSyncStatus, setLiveSyncStatus] = useState<LiveSyncStatusResponse | null>(null);
  const [liveSyncBusy, setLiveSyncBusy] = useState(false);
  const [bannerError, setBannerError] = useState<string | null>(null);
  const [validateNotice, setValidateNotice] = useState<string | null>(null);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
    try {
      localStorage.setItem("lp_studio_theme", theme);
    } catch {
      // ignore
    }
  }, [theme]);

  const loadModels = useCallback(async () => {
    try {
      const res = await studioApi.getModels();
      setModels(res.models || []);
      const rec = (res.models || []).find((m) => m.recommended && m.configured);
      if (rec) setSelectedModel(rec.id);
    } catch {
      // handled by health
    }
  }, []);

  const loadBoard = useCallback(
    async (projectPath: string, boardIdx = 0, snapId: string | null = null) => {
      if (!projectPath) return;
      setBusy(true);
      setBannerError(null);
      setValidateNotice(null);
      try {
        const bundle = await studioApi.getGeometry(projectPath, {
          pcbIndex: boardIdx,
          compareSnapshot: snapId,
        });
        setGeometry(bundle.geometry);
        setAudit(bundle.audit);
        setSnapshots(bundle.snapshots || []);
        setPcbTitles(bundle.pcb_titles || [bundle.geometry.pcb_title]);
        setPcbIndex(bundle.pcb_index);
        setSelectedOverlay(null);
        setLastPreview(null);
        if (snapId && bundle.compare_geometry) {
          setCompareBefore(bundle.compare_geometry);
          setCompareAfter(bundle.geometry);
          setDiffMeta(null);
          setCompareLabel(`历史快照对比：${snapId} vs 当前工程`);
          setViewportMode("split");
        } else {
          setCompareBefore(null);
          setCompareAfter(null);
          setDiffMeta(null);
          setCompareLabel("");
          setViewportMode("inspect");
        }
      } catch (err) {
        setBannerError(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(false);
      }
    },
    []
  );

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const h = await studioApi.getHealth();
        if (cancelled) return;
        setBridgeOnline(Boolean(h.ok));
        const [projRes] = await Promise.all([studioApi.getProjects(), loadModels()]);
        if (cancelled) return;
        const list = projRes.projects || [];
        setProjects(list);
        const qp = new URLSearchParams(window.location.search).get("project");
        const initial = qp || (list[0]?.path ?? "");
        if (initial) {
          setSelectedProject(initial);
          await loadBoard(initial, 0, null);
        }
      } catch (err) {
        if (!cancelled) {
          setBridgeOnline(false);
          setBannerError(err instanceof Error ? err.message : String(err));
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [loadBoard, loadModels]);

  const refreshLiveSync = useCallback(async () => {
    try {
      const st = await studioApi.getLiveSyncStatus();
      setLiveSyncStatus(st);
    } catch {
      // keep silent when offline
    }
  }, []);

  useEffect(() => {
    if (!bridgeOnline) return;
    void refreshLiveSync();
    const id = window.setInterval(() => {
      void refreshLiveSync();
    }, 5000);
    return () => window.clearInterval(id);
  }, [bridgeOnline, refreshLiveSync]);

  const handleSelectRailTab = (tab: RailTab) => {
    if (drawerOpen && activeTab === tab) {
      setDrawerOpen(false);
    } else {
      setActiveTab(tab);
      setDrawerOpen(true);
    }
  };

  const handleSelectProject = async (path: string) => {
    setSelectedProject(path);
    setSelectedSnapshot(null);
    setLastApply(null);
    await loadBoard(path, 0, null);
  };

  const handleSelectPcbIndex = async (idx: number) => {
    setPcbIndex(idx);
    setSelectedSnapshot(null);
    await loadBoard(selectedProject, idx, null);
  };

  const handleSelectSnapshot = async (snapId: string | null) => {
    setSelectedSnapshot(snapId);
    await loadBoard(selectedProject, pcbIndex, snapId);
  };

  const handleAddProjectPath = async (path: string) => {
    const res = await studioApi.addProject(path);
    const entry = res.project;
    setProjects((prev) => [entry, ...prev.filter((p) => p.path !== entry.path)]);
    await handleSelectProject(entry.path);
  };

  const handleOpenFolder = async () => {
    const nativePick = window.pywebview?.api?.pick_project_folder;
    if (nativePick) {
      try {
        const picked = await nativePick();
        if (picked.ok && picked.path) {
          await handleAddProjectPath(picked.path);
        } else if (picked.error) {
          setBannerError(picked.error);
        }
        return;
      } catch (err) {
        setBannerError(err instanceof Error ? err.message : String(err));
        return;
      }
    }
    setActiveTab("workspace");
    setDrawerOpen(true);
  };

  const importBase64Archive = async (filename: string, b64: string) => {
    setBusy(true);
    setBannerError(null);
    try {
      const res = await studioApi.importEpro2(filename, b64, false);
      const entry = res.project;
      setProjects((prev) => [entry, ...prev.filter((p) => p.path !== entry.path)]);
      setSelectedProject(entry.path);
      setSelectedSnapshot(null);
      await loadBoard(entry.path, 0, null);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  };

  const handleImportFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const file = files[0];
    try {
      const b64 = await readFileAsBase64(file);
      await importBase64Archive(file.name, b64);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleImportEpro2Click = async () => {
    const nativePick = window.pywebview?.api?.pick_epro2_file;
    if (nativePick) {
      try {
        const picked = await nativePick();
        if (picked.ok && picked.filename && picked.content_base64) {
          await importBase64Archive(picked.filename, picked.content_base64);
        } else if (picked.error) {
          setBannerError(picked.error);
        }
        return;
      } catch (err) {
        setBannerError(err instanceof Error ? err.message : String(err));
        return;
      }
    }
    const inp = document.createElement("input");
    inp.type = "file";
    inp.accept = ".epro2,.zip";
    inp.onchange = () => void handleImportFiles(inp.files);
    inp.click();
  };

  const handleRunPreview = async (
    command: "silkscreen" | "pin-labels" | "chamfer",
    options: Record<string, unknown>
  ): Promise<PreviewResponse | null> => {
    if (!selectedProject) return null;
    setBusy(true);
    setBannerError(null);
    try {
      const res = await studioApi.previewAction({
        project: selectedProject,
        command,
        options,
        model: selectedModel,
        pcb_index: pcbIndex,
      });
      setLastPreview(res);
      setCompareBefore(res.before_geometry);
      setCompareAfter(res.after_geometry);
      setDiffMeta(res.diff_meta);
      setCompareLabel(
        `Dry-Run 预演 (${command}) · 挪动 ${res.diff_meta.summary.moved_count} · 标脚 ${res.diff_meta.summary.added_strings_count} · 倒角 ${res.diff_meta.summary.added_tracks_count}`
      );
      setViewportMode("split");
      return res;
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
      return null;
    } finally {
      setBusy(false);
    }
  };

  const handleRunApply = async (
    command: "silkscreen" | "pin-labels" | "chamfer",
    options: Record<string, unknown>
  ): Promise<ApplyResponse | null> => {
    if (!selectedProject) return null;
    setBusy(true);
    setBannerError(null);
    try {
      const res = await studioApi.applyAction({
        project: selectedProject,
        command,
        options,
        model: selectedModel,
        pcb_index: pcbIndex,
      });
      setLastApply(res);
      setGeometry(res.geometry);
      setAudit(res.audit);
      setSnapshots(res.snapshots || []);
      setCompareBefore(null);
      setCompareAfter(null);
      setDiffMeta(null);
      setViewportMode("inspect");
      return res;
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
      return null;
    } finally {
      setBusy(false);
    }
  };

  const handleGenerateReport = async () => {
    if (!selectedProject) return;
    setBusy(true);
    setBannerError(null);
    try {
      const cmpPath = selectedSnapshot
        ? snapshots.find((s) => s.id === selectedSnapshot)?.path
        : undefined;
      await studioApi.generateReport(selectedProject, cmpPath, true);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSelectOverlay = (ov: OverlayItem) => {
    setSelectedOverlay(ov);
    if (ov.x !== null && ov.y !== null) {
      setFocusTrigger((n) => n + 1);
    }
  };

  const handleLoadLiveCanvas = async (projectRef: string) => {
    if (!projectRef) return;
    setSelectedProject(projectRef);
    setSelectedSnapshot(null);
    await loadBoard(projectRef, 0, null);
  };

  const handleRequestLiveCapture = async () => {
    setLiveSyncBusy(true);
    setBannerError(null);
    try {
      const res = await studioApi.liveSyncRequestCapture(
        liveSyncStatus?.active_session?.session_id,
        8000
      );
      let cmd = res.command;
      if (cmd.status === "pending" || cmd.status === "dispatched") {
        const waited = await studioApi.getLiveSyncCommand(cmd.command_id, 6000);
        cmd = waited.command;
      }
      await refreshLiveSync();
      const afterRef = String(cmd.result?.after_project_ref || "");
      if (cmd.status === "failed") {
        setBannerError(cmd.error || "嘉立创画布抓取失败");
      } else if (afterRef) {
        await handleLoadLiveCanvas(afterRef);
      }
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setLiveSyncBusy(false);
    }
  };

  const handleLocateInJlceda = async (ov: OverlayItem) => {
    if (ov.x === null || ov.y === null) return;
    setLiveSyncBusy(true);
    try {
      const res = await studioApi.liveSyncNavigate({
        x: ov.x,
        y: ov.y,
        designator: ov.title,
        label: ov.detail,
        session_id: liveSyncStatus?.active_session?.session_id,
        wait_ms: 2500,
      });
      if (res.command.status === "failed") {
        setBannerError(res.command.error || "嘉立创画布定位失败");
      }
      await refreshLiveSync();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setLiveSyncBusy(false);
    }
  };

  const handleApplyToJlceda = async (
    command: "silkscreen" | "pin-labels" | "chamfer",
    options: Record<string, unknown>
  ) => {
    if (!selectedProject) return;
    const beforeGeom = geometry;
    setLiveSyncBusy(true);
    setBannerError(null);
    try {
      const res = await studioApi.liveSyncApply({
        project: selectedProject,
        command,
        options,
        canvas_ops: lastPreview?.command === command ? lastPreview.canvas_ops : undefined,
        pcb_index: pcbIndex,
        model: selectedModel,
        auto_rebuild_pours: command === "chamfer",
        capture_after: true,
        session_id: liveSyncStatus?.active_session?.session_id,
        wait_ms: 12000,
      });
      let cmd = res.command;
      for (let i = 0; i < 3 && (cmd.status === "pending" || cmd.status === "dispatched"); i += 1) {
        const poll = await studioApi.getLiveSyncCommand(cmd.command_id, 5000);
        cmd = poll.command;
      }
      await refreshLiveSync();
      if (cmd.status === "failed") {
        setBannerError(cmd.error || "应用到嘉立创画布失败");
        return;
      }
      const afterRef = String(cmd.result?.after_project_ref || "");
      if (afterRef) {
        const bundle = await studioApi.getGeometry(afterRef, { pcbIndex: 0 });
        setSelectedProject(afterRef);
        setGeometry(bundle.geometry);
        setAudit(bundle.audit);
        setSnapshots(bundle.snapshots || []);
        if (beforeGeom) {
          setCompareBefore(beforeGeom);
          setCompareAfter(bundle.geometry);
          setDiffMeta(lastPreview?.command === command ? lastPreview.diff_meta : null);
          setCompareLabel(`嘉立创画布实时写回对比 (${command} · 可 Ctrl+Z 撤销)`);
          setViewportMode(command === "silkscreen" ? "onion" : "split");
        }
      }
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setLiveSyncBusy(false);
    }
  };

  const handleRunAdvise = async (focus: "M2" | "M3" | "M4" | "M5"): Promise<string> => {
    if (!selectedProject) return "请先选择工程";
    setBusy(true);
    try {
      const res = await studioApi.runAdvise({
        project: selectedProject,
        focus,
        model: selectedModel,
      });
      const steps = res.result?.steps || [];
      if (steps.length === 0) return res.reply;
      const lines = [res.reply, ""];
      steps.slice(0, 12).forEach((s, idx) => {
        if (typeof s === "string") {
          lines.push(`${idx + 1}. ${s}`);
        } else {
          lines.push(`${idx + 1}. ${s.target ? `[${s.target}] ` : ""}${s.action || ""} ${s.detail || ""}`);
        }
      });
      return lines.join("\n");
    } catch (err) {
      return `生成建议失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      setBusy(false);
    }
  };

  const handleAdviseInChat = async (focus: "M2" | "M3" | "M4" | "M5") => {
    if (!selectedProject || busy) return;
    setAdviseFocus(focus);
    const text = await handleRunAdvise(focus);
    const stamp = Date.now();
    setChatHistory((prev) => [
      ...prev,
      { id: `${stamp}-u`, role: "user", content: `生成 ${focus} 逐脚整改方案` },
      { id: `${stamp}-a`, role: "assistant", content: text, meta: selectedModel },
    ]);
  };

  const handleChatPrompt = async (msg: string) => {
    if (!msg.trim() || busy) return;
    const stamp = Date.now();
    setChatHistory((prev) => [...prev, { id: `${stamp}-u`, role: "user", content: msg }]);
    setBusy(true);
    let reply = "完成";
    try {
      const res = await studioApi.runChat({
        project: selectedProject || null,
        message: msg,
        model: selectedModel,
      });
      reply = res.reply || "完成";
    } catch (err) {
      reply = `执行失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      setBusy(false);
    }
    setChatHistory((prev) => [
      ...prev,
      { id: `${Date.now()}-a`, role: "assistant", content: reply, meta: selectedModel },
    ]);
  };

  const handleQuickRecommendation = async (rec: RecommendationItem) => {
    const act = rec.action;
    if (!act || typeof act !== "object" || busy || !selectedProject) return;

    if (act.kind === "run") {
      if (act.command === "silkscreen" || act.command === "pin-labels" || act.command === "chamfer") {
        setOptCommand(act.command);
        setActiveTab("optimize");
        setDrawerOpen(true);
        await handleRunPreview(act.command, act.options || {});
        return;
      }
      if (act.command === "validate") {
        setBusy(true);
        setValidateNotice(null);
        setBannerError(null);
        try {
          const res = await studioApi.runValidate(selectedProject);
          const ok = Boolean(res.result?.ok ?? true);
          const msg = String(res.result?.message || res.result?.stdout || "lceda-pro 格式校验完成");
          setValidateNotice(ok ? `格式校验通过：${msg}` : `校验告警：${msg}`);
        } catch (err) {
          setBannerError(err instanceof Error ? err.message : String(err));
        } finally {
          setBusy(false);
        }
        return;
      }
    }

    if (act.kind === "advise") {
      const focus = (act.focus || "M3").toUpperCase();
      if (focus === "M2" || focus === "M3" || focus === "M4" || focus === "M5") {
        setActiveTab("ai");
        setDrawerOpen(true);
        await handleAdviseInChat(focus);
      }
    }
  };

  const currentProjectObj = projects.find((p) => p.path === selectedProject);
  const currentProjectName = currentProjectObj?.name || "";
  const currentPcbTitle = geometry?.pcb_title || pcbTitles[pcbIndex] || "";
  const issueCount = geometry?.overlays?.length || 0;

  return (
    <div
      className="relative h-full w-full overflow-hidden bg-[#0C1017] text-zinc-900 dark:text-zinc-100"
      onDragOver={(e) => {
        e.preventDefault();
        setDragOver(true);
      }}
      onDragLeave={(e) => {
        if (e.currentTarget === e.target) setDragOver(false);
      }}
      onDrop={(e) => {
        e.preventDefault();
        setDragOver(false);
        void handleImportFiles(e.dataTransfer.files);
      }}
    >
      {/* Razor-thin top progress indicator when busy */}
      {busy && (
        <div className="pointer-events-none fixed inset-x-0 top-0 z-50 h-[2px] overflow-hidden bg-white/10">
          <div className="h-full w-1/3 animate-pulse bg-amber-400" />
        </div>
      )}

      {/* Floating error toast */}
      {bannerError && (
        <div className="studio-glass fixed left-1/2 top-3 z-50 flex max-w-lg -translate-x-1/2 items-center gap-3 rounded-xl border border-rose-500/40 px-4 py-2 text-xs text-rose-600 dark:text-rose-300">
          <span className="truncate">{bannerError}</span>
          <button
            type="button"
            onClick={() => setBannerError(null)}
            className="shrink-0 font-medium underline"
          >
            关闭
          </button>
        </div>
      )}

      {/* Full-bleed edge-to-edge PCB Canvas */}
      <PcbViewport
        geometry={geometry}
        compareBefore={compareBefore}
        compareAfter={compareAfter}
        diffMeta={diffMeta}
        compareLabel={compareLabel}
        viewportMode={viewportMode}
        onChangeViewportMode={setViewportMode}
        onExitCompare={() => {
          setSelectedSnapshot(null);
          setCompareBefore(null);
          setCompareAfter(null);
          setDiffMeta(null);
          setViewportMode("inspect");
        }}
        onRefreshAudit={() => void loadBoard(selectedProject, pcbIndex, selectedSnapshot)}
        hasProject={Boolean(selectedProject)}
        projectName={currentProjectName}
        layers={layers}
        activeModule={activeModule}
        selectedOverlay={selectedOverlay}
        onSelectOverlay={handleSelectOverlay}
        focusTrigger={focusTrigger}
        loading={busy}
        drawerOpen={drawerOpen}
      />

      {/* Unified floating frosted-glass Sidebar module (Rail + Collapse toggle + ContextDrawer) */}
      <aside className="pointer-events-auto absolute bottom-3 left-3 top-3 z-30 flex items-stretch">
        <div className="studio-glass flex h-full rounded-2xl transition-all duration-200">
          <FloatingRail
            activeTab={activeTab}
            drawerOpen={drawerOpen}
            onToggleDrawer={() => setDrawerOpen((d) => !d)}
            onSelectTab={handleSelectRailTab}
            onOpenFolder={() => void handleOpenFolder()}
            onImportEpro2={() => void handleImportEpro2Click()}
            onOpenSettings={() => setSettingsOpen(true)}
            theme={theme}
            onToggleTheme={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
            bridgeOnline={bridgeOnline}
            issueCount={issueCount}
          />

          <div
            className={`shrink-0 overflow-hidden transition-[width,opacity] duration-200 ease-out ${
              drawerOpen ? "w-[308px] opacity-100" : "w-0 opacity-0"
            }`}
          >
          <ContextDrawer
            open={drawerOpen}
            activeTab={activeTab}
            projectName={currentProjectName}
            pcbTitle={currentPcbTitle}
            projects={projects}
            selectedProject={selectedProject}
            onSelectProject={(p) => void handleSelectProject(p)}
            onOpenFolder={() => void handleOpenFolder()}
            onAddProjectPath={handleAddProjectPath}
            onImportFiles={(f) => void handleImportFiles(f)}
            snapshots={snapshots}
            selectedSnapshot={selectedSnapshot}
            onSelectSnapshot={(id) => void handleSelectSnapshot(id)}
            pcbTitles={pcbTitles}
            pcbIndex={pcbIndex}
            onSelectPcbIndex={(idx) => void handleSelectPcbIndex(idx)}
            audit={audit}
            overlays={geometry?.overlays || []}
            activeModule={activeModule}
            onChangeActiveModule={setActiveModule}
            selectedOverlay={selectedOverlay}
            onSelectOverlay={handleSelectOverlay}
            optCommand={optCommand}
            onChangeOptCommand={setOptCommand}
            onRunPreview={handleRunPreview}
            onRunApply={handleRunApply}
            lastPreview={lastPreview}
            lastApply={lastApply}
            layers={layers}
            onChangeLayers={setLayers}
            models={models}
            selectedModel={selectedModel}
            onSelectModel={setSelectedModel}
            adviseFocus={adviseFocus}
            onChangeAdviseFocus={setAdviseFocus}
            chatHistory={chatHistory}
            onAdviseInChat={handleAdviseInChat}
            onChatPrompt={handleChatPrompt}
            onGenerateReport={() => void handleGenerateReport()}
            onQuickRecommendation={(rec) => void handleQuickRecommendation(rec)}
            validateNotice={validateNotice}
            busy={busy}
            projectLoaded={Boolean(selectedProject)}
            liveSyncStatus={liveSyncStatus}
            liveSyncBusy={liveSyncBusy}
            onRefreshLiveSync={() => void refreshLiveSync()}
            onLoadLiveCanvas={(id) => void handleLoadLiveCanvas(id)}
            onRequestLiveCapture={() => void handleRequestLiveCapture()}
            onLocateInJlceda={(ov) => void handleLocateInJlceda(ov)}
            onApplyToJlceda={handleApplyToJlceda}
          />
          </div>
        </div>
      </aside>

      <SettingsModal
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        models={models}
        onRefreshModels={loadModels}
      />

      {dragOver && (
        <div className="pointer-events-none fixed inset-0 z-50 flex flex-col items-center justify-center gap-3 border-4 border-dashed border-zinc-200 bg-black/75 backdrop-blur-sm">
          <UploadCloud className="h-10 w-10 text-zinc-200" />
          <p className="text-sm font-medium text-zinc-100">
            松开以导入 `.epro2` 工程并立即开始 PCB 体检
          </p>
        </div>
      )}
    </div>
  );
}

export default App;

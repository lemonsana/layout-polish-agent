import { useCallback, useEffect, useState } from "react";
import { UploadCloud } from "lucide-react";
import { studioApi } from "./api/client";
import { LeftSidebar } from "./components/LeftSidebar";
import { PcbViewport } from "./components/PcbViewport";
import { RightInspector } from "./components/RightInspector";
import { SettingsModal } from "./components/SettingsModal";
import { TopBar } from "./components/TopBar";
import type {
  ApplyResponse,
  BoardAudit,
  DiffMeta,
  LayerVisibility,
  ModelVendor,
  ModuleId,
  OverlayItem,
  PreviewResponse,
  ProjectEntry,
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
  const [theme, setTheme] = useState<ThemeMode>("dark");
  const [bridgeOnline, setBridgeOnline] = useState(false);
  const [bridgeVersion, setBridgeVersion] = useState("0.9.0");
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

  const [lastPreview, setLastPreview] = useState<PreviewResponse | null>(null);
  const [lastApply, setLastApply] = useState<ApplyResponse | null>(null);

  const [layers, setLayers] = useState<LayerVisibility>(DEFAULT_LAYERS);
  const [activeModule, setActiveModule] = useState<ModuleId>("ALL");
  const [selectedOverlay, setSelectedOverlay] = useState<OverlayItem | null>(null);
  const [focusTrigger, setFocusTrigger] = useState(0);

  const [models, setModels] = useState<ModelVendor[]>([]);
  const [selectedModel, setSelectedModel] = useState("rules");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [busy, setBusy] = useState(false);
  const [bannerError, setBannerError] = useState<string | null>(null);

  useEffect(() => {
    const root = document.documentElement;
    root.classList.toggle("dark", theme === "dark");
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
        setBridgeVersion(h.version || "0.9.0");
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

  const handleImportFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const file = files[0];
    setBusy(true);
    setBannerError(null);
    try {
      const b64 = await readFileAsBase64(file);
      const res = await studioApi.importEpro2(file.name, b64, false);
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
        `Dry-Run 预演 (${command})：挪动 ${res.diff_meta.summary.moved_count} · 标脚 ${res.diff_meta.summary.added_strings_count} · 倒角 ${res.diff_meta.summary.added_tracks_count}`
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
        lines.push(`${idx + 1}. ${s.target ? `[${s.target}] ` : ""}${s.action || ""} ${s.detail || ""}`);
      });
      return lines.join("\n");
    } catch (err) {
      return `生成建议失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      setBusy(false);
    }
  };

  const handleSendChat = async (msg: string): Promise<string> => {
    setBusy(true);
    try {
      const res = await studioApi.runChat({
        project: selectedProject || null,
        message: msg,
        model: selectedModel,
      });
      return res.reply || "完成";
    } catch (err) {
      return `执行失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="relative flex h-full w-full flex-col bg-slate-100 text-slate-900 dark:bg-slate-950 dark:text-slate-100"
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
      <TopBar
        projects={projects}
        selectedProject={selectedProject}
        onSelectProject={(p) => void handleSelectProject(p)}
        pcbTitles={pcbTitles}
        pcbIndex={pcbIndex}
        onSelectPcbIndex={(idx) => void handleSelectPcbIndex(idx)}
        onImportClick={() => {
          const inp = document.createElement("input");
          inp.type = "file";
          inp.accept = ".epro2,.zip";
          inp.onchange = () => void handleImportFiles(inp.files);
          inp.click();
        }}
        onRefreshAudit={() => void loadBoard(selectedProject, pcbIndex, selectedSnapshot)}
        onGenerateReport={() => void handleGenerateReport()}
        onOpenSettings={() => setSettingsOpen(true)}
        theme={theme}
        onToggleTheme={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
        bridgeOnline={bridgeOnline}
        bridgeVersion={bridgeVersion}
        busy={busy}
      />

      {bannerError && (
        <div className="flex items-center justify-between border-b border-rose-500/40 bg-rose-500/15 px-4 py-1.5 text-xs text-rose-300">
          <span>{bannerError}</span>
          <button
            type="button"
            onClick={() => setBannerError(null)}
            className="text-rose-200 underline"
          >
            关闭
          </button>
        </div>
      )}

      <div className="flex min-h-0 flex-1 overflow-hidden">
        <LeftSidebar
          collapsed={sidebarCollapsed}
          onToggleCollapse={() => setSidebarCollapsed((c) => !c)}
          projects={projects}
          selectedProject={selectedProject}
          onSelectProject={(p) => void handleSelectProject(p)}
          onAddProjectPath={handleAddProjectPath}
          onImportFiles={(f) => void handleImportFiles(f)}
          snapshots={snapshots}
          selectedSnapshot={selectedSnapshot}
          onSelectSnapshot={(id) => void handleSelectSnapshot(id)}
          layers={layers}
          onChangeLayers={setLayers}
        />

        <PcbViewport
          geometry={geometry}
          compareBefore={compareBefore}
          compareAfter={compareAfter}
          diffMeta={diffMeta}
          compareLabel={compareLabel}
          viewportMode={viewportMode}
          onChangeViewportMode={setViewportMode}
          layers={layers}
          activeModule={activeModule}
          selectedOverlay={selectedOverlay}
          onSelectOverlay={handleSelectOverlay}
          focusTrigger={focusTrigger}
          loading={busy}
          onExitCompare={() => {
            setSelectedSnapshot(null);
            setCompareBefore(null);
            setCompareAfter(null);
            setDiffMeta(null);
            setViewportMode("inspect");
          }}
        />

        <RightInspector
          audit={audit}
          overlays={geometry?.overlays || []}
          activeModule={activeModule}
          onChangeActiveModule={setActiveModule}
          selectedOverlay={selectedOverlay}
          onSelectOverlay={handleSelectOverlay}
          models={models}
          selectedModel={selectedModel}
          onSelectModel={setSelectedModel}
          onRunPreview={handleRunPreview}
          onRunApply={handleRunApply}
          lastPreview={lastPreview}
          lastApply={lastApply}
          onRunAdvise={handleRunAdvise}
          onSendChat={handleSendChat}
          busy={busy}
          projectLoaded={Boolean(selectedProject)}
        />
      </div>

      <SettingsModal
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        models={models}
        onRefreshModels={loadModels}
      />

      {dragOver && (
        <div className="pointer-events-none fixed inset-0 z-50 flex flex-col items-center justify-center gap-3 border-4 border-dashed border-amber-400 bg-slate-950/80 backdrop-blur-sm">
          <UploadCloud className="h-12 w-12 text-amber-400" />
          <p className="text-base font-semibold text-amber-200">
            松开以导入 `.epro2` 工程并立即开始 PCB 体检
          </p>
        </div>
      )}
    </div>
  );
}

export default App;

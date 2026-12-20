import { useCallback, useEffect, useRef, useState } from "react";
import { UploadCloud } from "lucide-react";
import { studioApi } from "./api/client";
import { ContextDrawer } from "./components/ContextDrawer";
import { EvidenceSidebar } from "./components/EvidenceSidebar";
import { RepairDemoBar } from "./components/RepairDemoBar";
import { buildSelectiveOptions } from "./lib/repairOptions";
import { FloatingRail } from "./components/FloatingRail";
import { PcbViewport } from "./components/PcbViewport";
import { SystemPanel } from "./components/SystemPanel";
import { clamp01, useSpringDriver } from "./lib/motion";
import type {
  ApplyResponse,
  BoardAudit,
  ChatMessage,
  ChatPendingAction,
  DiffMeta,
  FindingCollectionResponse,
  FocusDiagnosis,
  LayerVisibility,
  LiveSyncStatusResponse,
  ModelVendor,
  ModuleId,
  OptCommand,
  OverlayItem,
  PreviewResponse,
  FindingItem,
  ProjectEntry,
  RepairSettings,
  RailTab,
  RecommendationItem,
  SnapshotItem,
  StudioGeometry,
  ThemeMode,
  ViewportMode,
} from "./types/studio";

const OPT_COMMAND_LABELS: Record<OptCommand, string> = {
  silkscreen: "丝印重排",
  "pin-labels": "排针标脚",
  chamfer: "45° 倒角",
  "gnd-vias": "补打地过孔",
  "selective-fix": "选择性修复",
};

const DRAWER_W = 308;
const DRAWER_OMEGA_OPEN = 16;
const DRAWER_OMEGA_CLOSE = 20;

function formatPreviewBanner(command: OptCommand, diff: DiffMeta): string {
  const s = diff.summary;
  const parts: string[] = [];
  if (s.moved_count) parts.push(`挪动 ${s.moved_count}`);
  if (s.added_strings_count) parts.push(`标脚 ${s.added_strings_count}`);
  if (s.added_vias_count) parts.push(`新增地过孔 ${s.added_vias_count}`);
  if (s.added_tracks_count) {
    parts.push(command === "gnd-vias" ? `扇出短线 ${s.added_tracks_count}` : `倒角 ${s.added_tracks_count}`);
  }
  const detail = parts.length > 0 ? parts.join(" · ") : "无改动";
  return `Dry-Run 预演 (${OPT_COMMAND_LABELS[command]}) · ${detail}`;
}

const DEFAULT_LAYERS: LayerVisibility = {
  board: true,
  copper: {},
  soloCopperLayer: null,
  tracksAndPours: true,
  pads: true,
  vias: true,
  footprintOutlines: true,
  silkscreen: true,
  overlays: true,
  pourOpacity: 0.24,
  stitchingHeat: false,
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
  const [activeExampleName, setActiveExampleName] = useState("");
  const [pcbTitles, setPcbTitles] = useState<string[]>([]);
  const [pcbIndex, setPcbIndex] = useState(0);

  const [geometry, setGeometry] = useState<StudioGeometry | null>(null);
  const [audit, setAudit] = useState<BoardAudit | null>(null);
  const [findingsCollection, setFindingsCollection] = useState<FindingCollectionResponse | null>(null);
  const [selectedFindingIds, setSelectedFindingIds] = useState<string[]>([]);
  const [snapshots, setSnapshots] = useState<SnapshotItem[]>([]);
  const [selectedSnapshot, setSelectedSnapshot] = useState<string | null>(null);

  const [compareBefore, setCompareBefore] = useState<StudioGeometry | null>(null);
  const [compareAfter, setCompareAfter] = useState<StudioGeometry | null>(null);
  const [diffMeta, setDiffMeta] = useState<DiffMeta | null>(null);
  const [compareLabel, setCompareLabel] = useState<string>("");
  const [viewportMode, setViewportMode] = useState<ViewportMode>("inspect");

  const [optCommand, setOptCommand] = useState<OptCommand>("silkscreen");
  const [lastPreview, setLastPreview] = useState<PreviewResponse | null>(null);
  const [diagnosis, setDiagnosis] = useState<FocusDiagnosis | null>(null);
  const [lastApply, setLastApply] = useState<ApplyResponse | null>(null);

  const [layers, setLayers] = useState<LayerVisibility>(DEFAULT_LAYERS);
  // A solo/hidden layer from the previous board must not blank the next
  // one (e.g. solo In3.Cu on a 6-layer board, then open a 2-layer board).
  useEffect(() => {
    const ids = new Set((geometry?.copper_layers || []).map((l) => l.id));
    if (ids.size === 0) return;
    setLayers((prev) => {
      const copper = Object.fromEntries(
        Object.entries(prev.copper).filter(([id]) => ids.has(Number(id)))
      );
      const soloCopperLayer =
        prev.soloCopperLayer !== null && ids.has(prev.soloCopperLayer)
          ? prev.soloCopperLayer
          : null;
      if (
        soloCopperLayer === prev.soloCopperLayer &&
        Object.keys(copper).length === Object.keys(prev.copper).length
      ) {
        return prev;
      }
      return { ...prev, copper, soloCopperLayer };
    });
  }, [geometry?.copper_layers]);
  const [activeModule, setActiveModule] = useState<ModuleId>("ALL");
  const [selectedOverlay, setSelectedOverlay] = useState<OverlayItem | null>(null);
  const [focusTrigger, setFocusTrigger] = useState(0);
  const [evidenceOpen, setEvidenceOpen] = useState(false);
  // Last clicked finding overlay: sidebar content survives close/reopen
  // and toolbar toggles; clicking a new finding replaces it.
  const [lastEvidenceOverlay, setLastEvidenceOverlay] =
    useState<OverlayItem | null>(null);
  const [demoOpen, setDemoOpen] = useState(false);
  const [repairSettings, setRepairSettings] = useState<RepairSettings>({
    repairMode: "auto",
    autoLevel: "conservative",
    manualSwitches: [],
    permissionMode: "authorized",
    verifyDrc: false,
  });
  const [permissionSessionId] = useState(
    () => `studio-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
  );

  const [models, setModels] = useState<ModelVendor[]>([]);
  const [selectedModel, setSelectedModel] = useState("rules");
  // P1-12: never auto-switch to a cloud model (default on, persisted).
  // A configured key is configuration, not consent to send project data.
  const [neverAutoSwitchCloud, setNeverAutoSwitchCloud] = useState<boolean>(() => {
    try {
      return localStorage.getItem("lp_studio_never_auto_switch") !== "0";
    } catch {
      return true;
    }
  });
  const handleNeverAutoSwitch = (next: boolean) => {
    setNeverAutoSwitchCloud(next);
    try {
      localStorage.setItem("lp_studio_never_auto_switch", next ? "1" : "0");
    } catch {
      // ignore
    }
  };
  const [adviseFocus, setAdviseFocus] = useState<"M2" | "M3" | "M4" | "M5">("M3");
  const [chatHistory, setChatHistory] = useState<ChatMessage[]>([
    {
      id: "welcome",
      role: "assistant",
      content:
        "这次想检查哪些问题？需要改板时，可以限定到具体位号，例如「只改 R1、C1 的丝印，不动走线」。",
    },
  ]);

  const [settingsOpen, setSettingsOpen] = useState(false);
  const [dragOver, setDragOver] = useState(false);

  const drawerRef = useRef<HTMLDivElement>(null);
  const drawerSpring = useSpringDriver(drawerOpen ? DRAWER_W : 0, DRAWER_OMEGA_OPEN, (value) => {
    const el = drawerRef.current;
    if (!el) return;
    el.style.width = `${Math.max(0, value).toFixed(2)}px`;
    el.style.opacity = String(clamp01(value / 120));
  });

  useEffect(() => {
    drawerSpring.current?.setTarget(
      drawerOpen ? DRAWER_W : 0,
      drawerOpen ? DRAWER_OMEGA_OPEN : DRAWER_OMEGA_CLOSE,
      0.8
    );
  }, [drawerOpen, drawerSpring]);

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
      // Recommendation is information only: auto-select solely when the
      // user explicitly turned "never auto-switch" off.
      let neverAuto = true;
      try {
        neverAuto = localStorage.getItem("lp_studio_never_auto_switch") !== "0";
      } catch {
        neverAuto = true;
      }
      if (!neverAuto) {
        const rec = (res.models || []).find((m) => m.recommended && m.configured);
        if (rec) setSelectedModel(rec.id);
      }
    } catch {
      // handled by health
    }
  }, []);

  const loadBoard = useCallback(
    async (projectPath: string, boardIdx: number | null = null, snapId: string | null = null) => {
      if (!projectPath) return;
      setDiagnosis(null);
      setBusy(true);
      setBannerError(null);
      setValidateNotice(null);
      try {
        // boardIdx === null means "no explicit board": omit pcb_index
        // so the server picks the default -- for a live snapshot that
        // is the snapshot's active_pcb_index, NOT pcb 0. Forcing 0 here
        // used to load pcb #0 of every multi-PCB live project (for the
        // Lin Hai audit clone that is the USB small board, whatever the
        // user actually pushed). Only the explicit PCB switcher sends
        // a pcb index.
        const bundle = await studioApi.getGeometry(projectPath, {
          pcbIndex: boardIdx === null ? undefined : boardIdx,
          compareSnapshot: snapId,
        });
        setActiveExampleName(bundle.example?.name || "");
        setGeometry(bundle.geometry);
        setAudit(bundle.audit);
        setFindingsCollection(bundle.findings ?? null);
        setSelectedFindingIds([]);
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
          await loadBoard(initial, null, null);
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
      setLiveSyncStatus(await studioApi.getLiveSyncStatus());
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

  const handleLoadLiveCanvas = async (projectRef: string) => {
    if (!projectRef) return;
    setSelectedProject(projectRef);
    setSelectedSnapshot(null);
    await loadBoard(projectRef, null, null);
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
        cmd = (await studioApi.getLiveSyncCommand(cmd.command_id, 6000)).command;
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
    await loadBoard(path, null, null);
  };

  const handleActivateExample = async (slug: string) => {
    setBusy(true);
    setBannerError(null);
    try {
      const bundle = await studioApi.activateExample(slug);
      setSelectedProject(bundle.project);
      setActiveExampleName(bundle.example.name);
      setSelectedSnapshot(null);
      setLastPreview(null);
      setLastApply(null);
      setDiagnosis(null);
      setSelectedOverlay(null);
      setSelectedFindingIds([]);
      setGeometry(bundle.geometry);
      setAudit(bundle.audit);
      setFindingsCollection(bundle.findings ?? null);
      setSnapshots([]);
      setPcbTitles(bundle.pcb_titles || [bundle.geometry.pcb_title]);
      setPcbIndex(bundle.pcb_index);
      setCompareBefore(null);
      setCompareAfter(null);
      setDiffMeta(null);
      setCompareLabel("");
      setViewportMode("inspect");
      setSettingsOpen(false);
      setActiveTab("workspace");
      setDrawerOpen(true);
      setValidateNotice(
        `已启用示例板「${bundle.example.name}」并放到画布上（只读）。存放位置：${bundle.example.design_file}`
      );
    } finally {
      setBusy(false);
    }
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

  const handleRestoreSnapshot = async (snapId: string): Promise<boolean> => {
    if (!selectedProject) return false;
    setBusy(true);
    setBannerError(null);
    try {
      const res = await studioApi.restoreSnapshot(selectedProject, snapId, pcbIndex);
      if (!res.ok) {
        setBannerError(res.error || "快照恢复被安全门禁阻止");
        return false;
      }
      setSelectedSnapshot(null);
      setLastPreview(null);
      setLastApply(null);
      setDiagnosis(null);
      setSelectedOverlay(null);
      setDiffMeta(null);
      setCompareBefore(null);
      setCompareAfter(null);
      setViewportMode("inspect");
      if (res.geometry) setGeometry(res.geometry);
      if (res.audit) setAudit(res.audit);
      if (res.findings !== undefined) setFindingsCollection(res.findings);
      if (res.snapshots) setSnapshots(res.snapshots);
      setSelectedFindingIds([]);
      setValidateNotice(
        `已安全恢复快照 ${res.snapshot_id || snapId}` +
          (res.pre_restore_backup ? `（已自动生成恢复前保护备份：${res.pre_restore_backup}）` : "")
      );
      return true;
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      setBusy(false);
    }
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
      const res = await studioApi.importEpro2(filename, b64, true);
      const entry = res.project;
      setProjects((prev) => [entry, ...prev.filter((p) => p.path !== entry.path)]);
      setSelectedProject(entry.path);
      setSelectedSnapshot(null);
      const san = (res.unpack as { sanitization?: { total?: number; tier?: string } })
        ?.sanitization;
      if (san) {
        setValidateNotice(
          `导入已脱敏（${san.tier || "local"} 层级，移除/替换 ${san.total ?? 0} 处标识字段）`
        );
      }
      await loadBoard(entry.path, null, null);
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

  const applyPreviewToCanvas = (res: PreviewResponse) => {
    setDiagnosis(null);
    setLastPreview(res);
    setCompareBefore(res.before_geometry);
    setCompareAfter(res.after_geometry);
    setDiffMeta(res.diff_meta);
    setCompareLabel(formatPreviewBanner(res.command, res.diff_meta));
    setViewportMode("split");
  };

  const handleRunPreview = async (
    command: OptCommand,
    options: Record<string, unknown>
  ): Promise<PreviewResponse | null> => {
    if (!selectedProject) return null;
    if (selectedProject.startsWith("example:")) {
      setBannerError("当前是第三方 KiCad 示例板，只支持只读查看与体检，不能预览改板。请选择自己的 .eprj3 工程。");
      return null;
    }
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
      let enriched = res;
      if (command === "selective-fix" && res.board) {
        try {
          const diffRes = await studioApi.diffAction({
            selective_board: res.board,
            findings: res.findings?.findings ?? findingsCollection?.findings ?? [],
            source_label: "selective-preview",
          });
          if (diffRes?.diff_view) {
            enriched = { ...res, diff_view: diffRes.diff_view };
          }
        } catch {
          // Keep inline diff_view returned by preview if /api/studio/diff falls back
        }
      }
      applyPreviewToCanvas(enriched);
      return enriched;
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
      return null;
    } finally {
      setBusy(false);
    }
  };

  const handleRunApply = async (
    command: OptCommand,
    options: Record<string, unknown>,
    preview: PreviewResponse | null = lastPreview
  ): Promise<ApplyResponse | null> => {
    if (!selectedProject) return null;
    if (selectedProject.startsWith("example:")) {
      setBannerError("当前是第三方 KiCad 示例板，只支持只读查看与体检，不能应用改板。请选择自己的 .eprj3 工程。");
      return null;
    }
    if (!preview || preview !== lastPreview || preview.project !== selectedProject ||
        preview.pcb_index !== pcbIndex || preview.command !== command) {
      setBannerError("当前工程或预演已更换，请重新预演后确认。");
      return null;
    }
    setBusy(true);
    setBannerError(null);
    const preFindings = findingsCollection?.findings ?? [];
    try {
      const res = await studioApi.applyAction({
        project: selectedProject,
        command,
        options,
        model: selectedModel,
        pcb_index: pcbIndex,
        execution_token: preview.execution_token ?? preview.result?.execution_token ?? null,
      });
      let enrichedApply = res;
      if (command === "selective-fix" && res.board) {
        try {
          const diffRes = await studioApi.diffAction({
            selective_board: res.board,
            findings: preFindings,
            source_label: "selective-apply",
          });
          if (diffRes?.diff_view) {
            enrichedApply = { ...res, diff_view: diffRes.diff_view };
          }
        } catch {
          // Fallback to inline diff_view on ApplyResponse
        }
      }
      setLastPreview(null);
      setLastApply(enrichedApply);
      setDiagnosis(null);
      setSelectedOverlay(null);
      setGeometry(enrichedApply.geometry);
      setAudit(enrichedApply.audit);
      if (enrichedApply.findings !== undefined) {
        setFindingsCollection(enrichedApply.findings);
      }
      setSelectedFindingIds([]);
      setSnapshots(enrichedApply.snapshots || []);
      setCompareBefore(null);
      setCompareAfter(null);
      setDiffMeta(null);
      setViewportMode("inspect");
      return enrichedApply;
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
      return null;
    } finally {
      setBusy(false);
    }
  };

  const handleGenerateReport = async () => {
    if (!selectedProject) return;
    if (selectedProject.startsWith("example:")) {
      setBannerError("当前是第三方 KiCad 示例板，只支持只读查看与体检，不能生成工程报告。请选择自己的 .eprj3 工程。");
      return;
    }
    setBusy(true);
    setBannerError(null);
    try {
      const cmpPath = selectedSnapshot
        ? snapshots.find((s) => s.id === selectedSnapshot)?.path
        : undefined;
      await studioApi.generateReport(selectedProject, cmpPath, true, selectedModel);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSelectOverlay = (ov: OverlayItem) => {
    setSelectedOverlay(ov);
    if (ov.finding_id) {
      setLastEvidenceOverlay(ov);
      setEvidenceOpen(true);
    }
    if (ov.x !== null && ov.y !== null) {
      setFocusTrigger((n) => n + 1);
    }
  };

  // Evidence sidebar finding: prefer the server-collected Finding;
  // fall back to the overlay's own semantic fields (unmatched M1/M4
  // overlays still carry verdict/evidence/limitations).
  const evidenceFinding: FindingItem | null = (() => {
    const fid = lastEvidenceOverlay?.finding_id;
    if (!fid) return null;
    const hit = (findingsCollection?.findings || []).find(
      (f) => f.finding_id === fid || f.legacy_finding_id === fid
    );
    if (hit) return hit;
    const ov = lastEvidenceOverlay;
    return {
      finding_id: fid,
      module: ov.module,
      rule: ov.kind,
      target_ids: ov.designator ? [ov.designator] : ov.net ? [ov.net] : [],
      title: ov.title,
      detail: ov.detail,
      severity: ov.severity,
      fixable: Boolean(ov.fixable),
      unfixable_reason: ov.unfixable_reason || "",
      fix_command: ov.fix_command ?? null,
      alert_class: ov.alert_class ?? "D",
      verdict: ov.verdict ?? "UNKNOWN",
      confidence: ov.confidence ?? { level: "", basis: "", source: "rules" },
      evidence: ov.evidence ?? {},
      location: ov.location ?? {},
      limitations: ov.limitations ?? [],
      requires_human_review: Boolean(ov.requires_human_review),
    };
  })();

  // Before/after record for the sidebar: this session's selective
  // preview/apply result row + diff group for the clicked finding.
  const evidenceRepairContext: Record<string, unknown> | null = (() => {
    const fid = evidenceFinding?.finding_id;
    if (!fid) return null;
    for (const src of [lastApply, lastPreview]) {
      if (!src || src.command !== "selective-fix") continue;
      const board = (src as { board?: Record<string, unknown> }).board;
      const results = (board?.results as Array<Record<string, unknown>>) || [];
      const row = results.find((r) => r.finding_id === fid);
      const group = src.diff_view?.groups.find((g) => g.finding_id === fid);
      if (row || group) {
        return {
          source_label: src === lastApply ? "selective-apply" : "selective-preview",
          ...(row || {}),
          ...(group ? { diff_group: group } : {}),
        };
      }
    }
    return null;
  })();

  const handleToggleFindingId = (fid: string) => {
    setSelectedFindingIds((prev) =>
      prev.includes(fid) ? prev.filter((id) => id !== fid) : [...prev, fid]
    );
  };

  const handleSelectAllFixableFindings = () => {
    const ids = new Set<string>();
    for (const f of findingsCollection?.findings || []) {
      if (f.fixable && f.finding_id) ids.add(f.finding_id);
    }
    if (ids.size === 0) {
      for (const ov of geometry?.overlays || []) {
        if (ov.fixable && ov.finding_id) ids.add(ov.finding_id);
      }
    }
    setSelectedFindingIds(Array.from(ids));
  };

  const handleClearFindingIds = () => {
    setSelectedFindingIds([]);
  };

  const selectiveDemoOptions = (ids: string[]) =>
    buildSelectiveOptions(repairSettings, permissionSessionId, ids);

  /** One-click demo entry: select fixable + dry-run preview only.
   * Write-back always needs the demo bar's explicit confirm click. */
  const handleStartDemo = async () => {
    setDemoOpen(true);
    setActiveTab("audit");
    setDrawerOpen(true);
    let ids = selectedFindingIds;
    const { candidatePool } = selectiveDemoOptions(ids);
    if (ids.length === 0 && !candidatePool) {
      const fixable = new Set<string>();
      for (const f of findingsCollection?.findings || []) {
        if (f.fixable && f.finding_id) fixable.add(f.finding_id);
      }
      if (fixable.size === 0) {
        for (const ov of geometry?.overlays || []) {
          if (ov.fixable && ov.finding_id) fixable.add(ov.finding_id);
        }
      }
      ids = Array.from(fixable);
      setSelectedFindingIds(ids);
    }
    if (ids.length > 0 || candidatePool) {
      await handleRunPreview(
        "selective-fix",
        selectiveDemoOptions(ids).options
      );
    }
  };

  const handleDemoPreview = async () => {
    await handleRunPreview(
      "selective-fix",
      selectiveDemoOptions(selectedFindingIds).options
    );
  };

  const handleDemoApply = async () => {
    await handleRunApply(
      "selective-fix",
      selectiveDemoOptions(selectedFindingIds).options
    );
  };

  const handleRunAdvise = async (focus: "M2" | "M3" | "M4" | "M5"): Promise<string> => {
    if (!selectedProject) return "请先选择工程";
    if (selectedProject.startsWith("example:")) {
      return "当前是第三方 KiCad 示例板，只支持在画布上只读查看与离线体检；逐脚整改方案需要选择自己的 .eprj3 工程。";
    }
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
    setDiagnosis(null);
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
    if (selectedProject.startsWith("example:")) {
      const stamp = Date.now();
      setChatHistory((prev) => [
        ...prev,
        { id: `${stamp}-u`, role: "user", content: msg },
        {
          id: `${stamp}-a`,
          role: "assistant",
          content:
            "当前画布上是第三方 KiCad 示例板，只支持只读查看与离线体检；聊天改板、预览和写回需要先选择自己的 .eprj3 工程。",
          meta: "只读示例板",
        },
      ]);
      return;
    }
    const context = diagnosis?.context;
    setDiagnosis(null);
    setSelectedOverlay(null);
    setLastPreview(null);
    setCompareBefore(null);
    setCompareAfter(null);
    setDiffMeta(null);
    setViewportMode("inspect");
    const stamp = Date.now();
    setChatHistory((prev) => [...prev, { id: `${stamp}-u`, role: "user", content: msg }]);
    setBusy(true);
    let reply = "完成";
    let pendingAction: ChatPendingAction | undefined;
    let resultDiagnosis: FocusDiagnosis | undefined;
    try {
      const res = await studioApi.runChat({
        project: selectedProject || null,
        message: msg,
        diagnosis_context: context,
        model: selectedModel,
        include_studio_preview: Boolean(selectedProject),
        pcb_index: pcbIndex,
      });
      reply = res.reply || "完成";
      resultDiagnosis = res.diagnosis;
      setDiagnosis(resultDiagnosis ?? null);
      const sp = res.studio_preview;
      if (
        sp &&
        (sp.command === "silkscreen" ||
          sp.command === "pin-labels" ||
          sp.command === "chamfer" ||
          sp.command === "gnd-vias")
      ) {
        setOptCommand(sp.command);
        applyPreviewToCanvas(sp);
        pendingAction = {
          command: sp.command,
          label: OPT_COMMAND_LABELS[sp.command],
          options: sp.options || res.options || {},
          hasChanges: Boolean(sp.has_changes),
          applied: false,
          preview: sp,
        };
      }
    } catch (err) {
      reply = `执行失败：${err instanceof Error ? err.message : String(err)}`;
    } finally {
      setBusy(false);
    }
    setChatHistory((prev) => [
      ...prev,
      {
        id: `${Date.now()}-a`,
        role: "assistant",
        content: reply,
        meta: resultDiagnosis ? "本地只读诊断" : pendingAction?.preview?.write_scope ? "本地范围检查" : selectedModel,
        diagnosis: resultDiagnosis,
        pendingAction,
      },
    ]);
  };

  const handleApplyFromChat = async (messageId: string, action: ChatPendingAction) => {
    if (!selectedProject || busy) return;
    const res = await handleRunApply(action.command, action.options, action.preview ?? null);
    if (!res) return;
    setChatHistory((prev) => [
      ...prev.map((m) =>
        m.id === messageId && m.pendingAction
          ? {
              ...m,
              pendingAction: {
                ...m.pendingAction,
                applied: true,
                applyWarnings: res.warnings || [],
              },
            }
          : m
      ),
      {
        id: `${Date.now()}-apply`,
        role: "assistant",
        content:
          `已完成「${action.label}」安全写回（已自动备份 .epcb2.bak 快照并刷新画布，耗时 ${res.elapsed_ms}ms）。` +
          (res.warnings && res.warnings.length > 0 ? `\n提醒：${res.warnings.join("；")}` : ""),
        meta: "安全写回",
      },
    ]);
  };

  const handleQuickRecommendation = async (rec: RecommendationItem) => {
    const act = rec.action;
    if (!act || typeof act !== "object" || busy || !selectedProject) return;

    if (act.kind === "run") {
      if (
        act.command === "silkscreen" ||
        act.command === "pin-labels" ||
        act.command === "chamfer" ||
        act.command === "gnd-vias"
      ) {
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
  const currentProjectName = activeExampleName || currentProjectObj?.name || "";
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
          <div className="lp-busy-bar h-full w-1/3 bg-amber-400" />
        </div>
      )}

      {/* Floating error toast */}
      {bannerError && (
        <div className="pointer-events-none fixed inset-x-0 top-3 z-50 flex justify-center px-4">
          <div className="studio-glass lp-toast pointer-events-auto flex max-w-2xl items-start gap-3 rounded-xl border border-rose-500/40 px-4 py-2 text-xs text-rose-600 dark:text-rose-300">
            <span className="max-h-32 overflow-y-auto break-all" title={bannerError}>{bannerError}</span>
            <button
              type="button"
              onClick={() => setBannerError(null)}
              className="shrink-0 font-medium underline"
            >
              关闭
            </button>
          </div>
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
        stitchingEvents={audit?.M6_multilayer?.stitching?.events || []}
        drawerOpen={drawerOpen}
        evidenceOpen={evidenceOpen}
        onToggleEvidence={() => setEvidenceOpen((o) => !o)}
      />

      {/* Unified floating frosted-glass Sidebar module (Rail + Collapse toggle + ContextDrawer) */}
      <aside className="pointer-events-auto absolute bottom-3 left-3 top-3 z-30 flex items-stretch">
        <div className="studio-glass flex h-full rounded-2xl">
          <FloatingRail
            activeTab={activeTab}
            drawerOpen={drawerOpen}
            onToggleDrawer={() => setDrawerOpen((d) => !d)}
            onSelectTab={handleSelectRailTab}
            onOpenFolder={() => void handleOpenFolder()}
            onImportEpro2={() => void handleImportEpro2Click()}
            theme={theme}
            onToggleTheme={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
            issueCount={issueCount}
          />

          <div ref={drawerRef} className="shrink-0 overflow-hidden">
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
            onRestoreSnapshot={handleRestoreSnapshot}
            pcbTitles={pcbTitles}
            pcbIndex={pcbIndex}
            onSelectPcbIndex={(idx) => void handleSelectPcbIndex(idx)}
            audit={audit}
            findings={findingsCollection}
            selectedFindingIds={selectedFindingIds}
            onToggleFindingId={handleToggleFindingId}
            onSelectAllFixableFindings={handleSelectAllFixableFindings}
            onClearFindingIds={handleClearFindingIds}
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
            copperLayers={geometry?.copper_layers || []}
            layers={layers}
            onChangeLayers={setLayers}
            models={models}
            selectedModel={selectedModel}
            onSelectModel={setSelectedModel}
            neverAutoSwitchCloud={neverAutoSwitchCloud}
            onChangeNeverAutoSwitchCloud={handleNeverAutoSwitch}
            adviseFocus={adviseFocus}
            onChangeAdviseFocus={setAdviseFocus}
            chatHistory={chatHistory}
            diagnosis={diagnosis}
            onAdviseInChat={handleAdviseInChat}
            onChatPrompt={handleChatPrompt}
            onApplyChatAction={handleApplyFromChat}
            onShowChatPreview={applyPreviewToCanvas}
            onGenerateReport={() => void handleGenerateReport()}
            onQuickRecommendation={(rec) => void handleQuickRecommendation(rec)}
            validateNotice={validateNotice}
            busy={busy}
            projectLoaded={Boolean(selectedProject)}
            onStartDemo={() => void handleStartDemo()}
            repairSettings={repairSettings}
            onChangeRepairSettings={setRepairSettings}
            permissionSessionId={permissionSessionId}
            liveSyncStatus={liveSyncStatus}
            liveSyncBusy={liveSyncBusy}
            onRefreshLiveSync={() => void refreshLiveSync()}
            onLoadLiveCanvas={(id) => void handleLoadLiveCanvas(id)}
            onRequestLiveCapture={() => void handleRequestLiveCapture()}
          />
          </div>
        </div>
      </aside>

      {demoOpen && (
        <RepairDemoBar
          state={{
            selectedCount: selectedFindingIds.length,
            candidatePool: selectiveDemoOptions(selectedFindingIds).candidatePool,
            previewReady: lastPreview?.command === "selective-fix",
            previewOps:
              lastPreview?.command === "selective-fix"
                ? Number(lastPreview.summary?.total_ops ?? NaN) || null
                : null,
            applied: lastApply?.command === "selective-fix",
            appliedSummary:
              lastApply?.command === "selective-fix"
                ? `已写回 · ${lastApply.elapsed_ms}ms`
                : null,
            drcGate:
              lastApply?.result?.drc_gate ?? lastPreview?.result?.drc_gate ?? null,
            verifyDrc: repairSettings.verifyDrc,
            readOnly: repairSettings.permissionMode === "read_only",
            isLiveOrExample:
              selectedProject.startsWith("live:") ||
              selectedProject.startsWith("example:"),
            busy,
          }}
          onPreview={() => void handleDemoPreview()}
          onApply={() => void handleDemoApply()}
          onOpenAuditLog={() => {
            setActiveTab("auditlog");
            setDrawerOpen(true);
          }}
          onClose={() => setDemoOpen(false)}
        />
      )}

      <EvidenceSidebar
        open={evidenceOpen}
        finding={evidenceFinding}
        project={selectedProject}
        pcbIndex={pcbIndex}
        model={selectedModel}
        repairContext={evidenceRepairContext}
        onClose={() => setEvidenceOpen(false)}
      />

      <SystemPanel
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        models={models}
        onRefreshModels={loadModels}
        bridgeOnline={bridgeOnline}
        onActivateExample={handleActivateExample}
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

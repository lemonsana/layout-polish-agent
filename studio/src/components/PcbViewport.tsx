import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Columns2,
  Crosshair,
  Eye,
  FlipHorizontal2,
  Layers2,
  Maximize2,
  MoveHorizontal,
  RefreshCw,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import type {
  DiffMeta,
  LayerVisibility,
  ModuleId,
  OverlayItem,
  StitchingEvent,
  StudioGeometry,
  ViewportMode,
} from "../types/studio";
import { copperLayerLabel } from "../lib/copperLayers";
import { clamp01, FLUID_MORPH, morphShape, useSpringDriver } from "../lib/motion";
import { PanelToggleIcon } from "./PanelToggleIcon";
import { SpatialPicker } from "../viewport/spatialPick";
import {
  drawOverlayCanvas2D,
  RendererState,
  ViewBox,
  WebGLPcbRenderer,
} from "../viewport/webglRenderer";

interface PcbViewportProps {
  geometry: StudioGeometry | null;
  compareBefore: StudioGeometry | null;
  compareAfter: StudioGeometry | null;
  diffMeta: DiffMeta | null;
  compareLabel?: string;
  viewportMode: ViewportMode;
  onChangeViewportMode?: (mode: ViewportMode) => void;
  onExitCompare?: () => void;
  onRefreshAudit?: () => void;
  hasProject?: boolean;
  projectName?: string;
  layers: LayerVisibility;
  activeModule: ModuleId;
  selectedOverlay: OverlayItem | null;
  onSelectOverlay: (ov: OverlayItem) => void;
  focusTrigger: number;
  loading: boolean;
  stitchingEvents?: StitchingEvent[];
  drawerOpen?: boolean;
  evidenceOpen?: boolean;
  onToggleEvidence?: () => void;
}

function fitMeetViewBox(vb: ViewBox, paneW: number, paneH: number): ViewBox {
  const aspect = Math.max(1, paneW) / Math.max(1, paneH);
  const vbAspect = vb.w / Math.max(1e-6, vb.h);
  if (aspect > vbAspect) {
    const nw = vb.h * aspect;
    return { x: vb.x - (nw - vb.w) * 0.5, y: vb.y, w: nw, h: vb.h };
  }
  const nh = vb.w / aspect;
  return { x: vb.x, y: vb.y - (nh - vb.h) * 0.5, w: vb.w, h: nh };
}

export const PcbViewport: React.FC<PcbViewportProps> = ({
  geometry,
  compareBefore,
  compareAfter,
  diffMeta,
  compareLabel,
  viewportMode,
  onChangeViewportMode,
  onExitCompare,
  onRefreshAudit,
  hasProject,
  projectName,
  layers,
  activeModule,
  selectedOverlay,
  onSelectOverlay,
  focusTrigger,
  loading,
  stitchingEvents = [],
  drawerOpen = true,
  evidenceOpen = false,
  onToggleEvidence,
}) => {
  const containerRef = useRef<HTMLDivElement>(null);
  const glCanvasRef = useRef<HTMLCanvasElement>(null);
  const overlayCanvasRef = useRef<HTMLCanvasElement>(null);
  const splitLineRef = useRef<HTMLDivElement>(null);
  const coordRef = useRef<HTMLDivElement>(null);
  const zoomTextRef = useRef<HTMLSpanElement>(null);
  const hoverTextRef = useRef<HTMLDivElement>(null);

  const rendererRef = useRef<WebGLPcbRenderer | null>(null);
  const rafRef = useRef<number | null>(null);
  const canvasSizeRef = useRef<{ w: number; h: number }>({ w: 1200, h: 800 });

  // Camera state lives purely in refs so pan/zoom/hover cause ZERO React re-renders.
  const viewBoxRef = useRef<ViewBox>({ x: -100, y: -900, w: 1000, h: 1000 });
  const splitPctRef = useRef<number>(50);
  const panRef = useRef<{ startX: number; startY: number; origBox: ViewBox; moved: boolean } | null>(null);
  const draggingSplitRef = useRef<boolean>(false);
  const interactingRef = useRef<boolean>(false);
  const [bottomMirrored, setBottomMirrored] = useState(false);
  const [isInteracting, setIsInteracting] = useState(false);
  const [rendererState, setRendererState] = useState<RendererState | null>(null);

  const primaryGeom = compareAfter || geometry;
  const hasCompare = Boolean(compareBefore && compareAfter);
  const effectiveMode: ViewportMode = hasCompare ? viewportMode : "inspect";

  const baseViewBox = useMemo<ViewBox>(() => {
    const vb = primaryGeom?.bounds?.svg_viewbox;
    if (!vb) return { x: -100, y: -900, w: 1000, h: 1000 };
    return { x: vb[0], y: vb[1], w: vb[2], h: vb[3] };
  }, [primaryGeom]);

  const mirrorCx = baseViewBox.x + baseViewBox.w * 0.5;

  const onionVectors = useMemo(() => {
    if (!compareBefore || !compareAfter) return [];
    if (diffMeta && diffMeta.moved_designators.length > 0) {
      return diffMeta.moved_designators;
    }
    const afterByKey = new Map<string, (typeof compareAfter.silkscreen.designators)[number]>();
    for (const d of compareAfter.silkscreen.designators) {
      afterByKey.set(d.attr_id || d.designator, d);
    }
    const vectors: DiffMeta["moved_designators"] = [];
    for (const b of compareBefore.silkscreen.designators) {
      const a = afterByKey.get(b.attr_id || b.designator);
      if (!a) continue;
      const fromCx = (b.bbox[0] + b.bbox[2]) * 0.5;
      const fromCy = (b.bbox[1] + b.bbox[3]) * 0.5;
      const toCx = (a.bbox[0] + a.bbox[2]) * 0.5;
      const toCy = (a.bbox[1] + a.bbox[3]) * 0.5;
      if (Math.hypot(toCx - fromCx, toCy - fromCy) > 1.0) {
        vectors.push({
          designator: b.designator,
          attr_id: b.attr_id,
          from_cx: fromCx,
          from_cy: fromCy,
          to_cx: toCx,
          to_cy: toCy,
          from_angle: b.angle,
          to_angle: a.angle,
          old_bbox: b.bbox,
          new_bbox: a.bbox,
        });
      }
    }
    return vectors;
  }, [compareBefore, compareAfter, diffMeta]);

  const picker = useMemo(() => {
    if (!primaryGeom) return null;
    const copperLayers = primaryGeom.copper_layers || [];
    const copperVisible = (lid: number) =>
      layers.soloCopperLayer !== null
        ? lid === layers.soloCopperLayer
        : layers.copper[String(lid)] !== false;
    const visibleOv = layers.overlays
      ? primaryGeom.overlays.filter((o) => {
          if (activeModule !== "ALL" && o.module !== activeModule) return false;
          if (o.layer_id != null && !copperVisible(o.layer_id)) return false;
          return true;
        })
      : [];
    // Visible copper layer set over every layer id the picker can encounter,
    // so solo/hidden layers are not hover-reported (stage-4 audit P2).
    const universe = new Set<number>(copperLayers.map((l) => l.id));
    for (const t of primaryGeom.tracks) universe.add(t.layer_id);
    for (const p of primaryGeom.pads) {
      universe.add(p.layer_id);
      for (const lid of p.layer_ids || []) universe.add(lid);
    }
    for (const v of primaryGeom.vias) {
      for (const lid of v.layer_ids || [1]) universe.add(lid);
    }
    const visibleCopperLayers = new Set([...universe].filter((lid) => copperVisible(lid)));
    return new SpatialPicker(primaryGeom, visibleOv, (lid) => copperLayerLabel(copperLayers, lid), {
      visibleCopperLayers,
      soloCopperLayer: layers.soloCopperLayer,
      showTracks: layers.tracksAndPours,
      showPads: layers.pads,
      showVias: layers.vias,
      showSilkscreen: layers.silkscreen,
    });
  }, [
    primaryGeom,
    layers.overlays,
    layers.copper,
    layers.soloCopperLayer,
    layers.tracksAndPours,
    layers.pads,
    layers.vias,
    layers.silkscreen,
    activeModule,
  ]);

  const renderStateRef = useRef({
    primaryGeom,
    compareBefore,
    compareAfter,
    effectiveMode,
    bottomMirrored,
    mirrorCx,
    layers,
    activeModule,
    selectedOverlay,
    onionVectors,
    baseViewBox,
    stitchingEvents,
  });
  renderStateRef.current = {
    primaryGeom,
    compareBefore,
    compareAfter,
    effectiveMode,
    bottomMirrored,
    mirrorCx,
    layers,
    activeModule,
    selectedOverlay,
    onionVectors,
    baseViewBox,
    stitchingEvents,
  };

  const renderFrame = useCallback(() => {
    rafRef.current = null;
    const s = renderStateRef.current;
    const renderer = rendererRef.current;
    const ovCanvas = overlayCanvasRef.current;
    const { w, h } = canvasSizeRef.current;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const vb = viewBoxRef.current;

    if (zoomTextRef.current) {
      const pct = Math.round((s.baseViewBox.w / Math.max(1, vb.w)) * 100);
      zoomTextRef.current.textContent = `${pct}%`;
    }
    if (splitLineRef.current) {
      splitLineRef.current.style.left = `${splitPctRef.current}%`;
    }

    if (!renderer || !ovCanvas) return;
    renderer.clearFrame(w, h, dpr);

    const ovW = Math.max(1, Math.round(w * dpr));
    const ovH = Math.max(1, Math.round(h * dpr));
    if (ovCanvas.width !== ovW || ovCanvas.height !== ovH) {
      ovCanvas.width = ovW;
      ovCanvas.height = ovH;
    }
    const ovCtx = ovCanvas.getContext("2d");
    if (ovCtx) {
      ovCtx.setTransform(1, 0, 0, 1, 0, 0);
      ovCtx.clearRect(0, 0, ovW, ovH);
    }

    if (!s.primaryGeom) return;

    const baseParams = {
      vb,
      mirrored: s.bottomMirrored,
      mirrorCx: s.mirrorCx,
      layers: s.layers,
      activeModule: s.activeModule,
      selectedOverlay: s.selectedOverlay,
    };

    if (s.effectiveMode === "side-by-side" && s.compareBefore && s.compareAfter) {
      const halfW = w * 0.5;
      const pLeft = { ...baseParams, paneX: 0, paneY: 0, paneW: halfW, paneH: h, scissor: [0, 0, halfW, h] as [number, number, number, number] };
      const pRight = { ...baseParams, paneX: halfW, paneY: 0, paneW: halfW, paneH: h, scissor: [halfW, 0, halfW, h] as [number, number, number, number] };
      renderer.renderPane(s.compareBefore, pLeft, dpr);
      renderer.renderPane(s.compareAfter, pRight, dpr);
      if (ovCtx) {
        drawOverlayCanvas2D(ovCtx, s.compareBefore, pLeft, dpr);
        drawOverlayCanvas2D(ovCtx, s.compareAfter, pRight, dpr, { heatEvents: s.stitchingEvents });
        ovCtx.save();
        ovCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ovCtx.strokeStyle = "#27272a";
        ovCtx.lineWidth = 1;
        ovCtx.beginPath();
        ovCtx.moveTo(halfW, 0);
        ovCtx.lineTo(halfW, h);
        ovCtx.stroke();
        ovCtx.restore();
      }
    } else if (s.effectiveMode === "split" && s.compareBefore && s.compareAfter) {
      const splitX = (splitPctRef.current / 100) * w;
      const pAfter = { ...baseParams, paneX: 0, paneY: 0, paneW: w, paneH: h };
      const pBefore = { ...baseParams, paneX: 0, paneY: 0, paneW: w, paneH: h, scissor: [0, 0, splitX, h] as [number, number, number, number] };
      renderer.renderPane(s.compareAfter, pAfter, dpr);
      renderer.renderPane(s.compareBefore, pBefore, dpr);
      if (ovCtx) {
        const pAfterClip = { ...pAfter, scissor: [splitX, 0, w - splitX, h] as [number, number, number, number] };
        drawOverlayCanvas2D(ovCtx, s.compareAfter, pAfterClip, dpr, { heatEvents: s.stitchingEvents });
        drawOverlayCanvas2D(ovCtx, s.compareBefore, pBefore, dpr);
      }
    } else if (s.effectiveMode === "onion" && s.compareBefore && s.compareAfter) {
      const pOnion = {
        ...baseParams,
        paneX: 0,
        paneY: 0,
        paneW: w,
        paneH: h,
        pourOpacityOverride: Math.min(s.layers.pourOpacity, 0.14),
        hideSilk: true,
      };
      renderer.renderPane(s.compareAfter, pOnion, dpr);
      if (ovCtx) {
        drawOverlayCanvas2D(ovCtx, s.compareAfter, pOnion, dpr, {
          compareBefore: s.compareBefore,
          onionVectors: s.onionVectors,
          heatEvents: s.stitchingEvents,
        });
      }
    } else {
      const pMain = { ...baseParams, paneX: 0, paneY: 0, paneW: w, paneH: h };
      renderer.renderPane(s.primaryGeom, pMain, dpr);
      if (ovCtx) {
        drawOverlayCanvas2D(ovCtx, s.primaryGeom, pMain, dpr, { heatEvents: s.stitchingEvents });
      }
    }
  }, []);

  const scheduleRender = useCallback(() => {
    if (rafRef.current === null) {
      rafRef.current = window.requestAnimationFrame(renderFrame);
    }
  }, [renderFrame]);

  // Init & dispose WebGL2 renderer
  useEffect(() => {
    const canvas = glCanvasRef.current;
    if (!canvas) return;
    const renderer = new WebGLPcbRenderer(canvas, (state) => {
      setRendererState(state);
      scheduleRender(); // context restored: redraw with recompiled scenes
    });
    rendererRef.current = renderer;
    setRendererState({
      isWebGL: renderer.isWebGL,
      error: renderer.renderError,
      contextLost: renderer.contextLost,
    });
    scheduleRender();
    return () => {
      if (rafRef.current !== null) {
        window.cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      renderer.dispose();
      rendererRef.current = null;
    };
  }, [scheduleRender]);

  // Track container size via ResizeObserver
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const update = () => {
      canvasSizeRef.current = { w: el.clientWidth || 1200, h: el.clientHeight || 800 };
      scheduleRender();
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [scheduleRender]);

  // Reset camera when switching boards
  useEffect(() => {
    viewBoxRef.current = { ...baseViewBox };
    scheduleRender();
  }, [primaryGeom?.pcb_title, baseViewBox.x, baseViewBox.y, baseViewBox.w, baseViewBox.h, scheduleRender]);

  // Focus selected overlay on explicit focusTrigger
  useEffect(() => {
    if (!selectedOverlay || selectedOverlay.x === null || selectedOverlay.y === null || focusTrigger === 0) return;
    const spanW = Math.min(baseViewBox.w * 0.35, Math.max(420, baseViewBox.w * 0.22));
    const aspect = baseViewBox.h / Math.max(1, baseViewBox.w);
    const spanH = spanW * aspect;
    const targetX = bottomMirrored ? 2 * mirrorCx - selectedOverlay.x : selectedOverlay.x;
    viewBoxRef.current = {
      x: targetX - spanW * 0.5,
      y: -selectedOverlay.y - spanH * 0.5,
      w: spanW,
      h: spanH,
    };
    scheduleRender();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusTrigger]);

  // Re-render whenever React display props change
  useEffect(() => {
    scheduleRender();
  }, [
    primaryGeom,
    compareBefore,
    compareAfter,
    effectiveMode,
    bottomMirrored,
    layers,
    activeModule,
    selectedOverlay,
    onionVectors,
    stitchingEvents,
    scheduleRender,
  ]);

  const setDefaultHoverText = useCallback(() => {
    if (!hoverTextRef.current) return;
    if (!primaryGeom) {
      hoverTextRef.current.textContent = "就绪";
      hoverTextRef.current.className = "";
      return;
    }
    hoverTextRef.current.className = "";
    hoverTextRef.current.textContent =
      `${projectName ? `${projectName} · ` : ""}${primaryGeom.pcb_title} · ` +
      `${primaryGeom.stats.components} 器件 · ` +
      `${primaryGeom.stats.copper_layers ? `${primaryGeom.stats.copper_layers} 层 · ` : ""}` +
      `${primaryGeom.stats.tracks} 走线` +
      `${primaryGeom.stats.arcs ? ` + ${primaryGeom.stats.arcs} 弧线` : ""} · ` +
      `${primaryGeom.pads.length} 焊盘 · ${primaryGeom.stats.vias} 过孔`;
  }, [primaryGeom, projectName]);

  useEffect(() => {
    setDefaultHoverText();
  }, [setDefaultHoverText]);

  const getWorldCoordFromClient = useCallback((clientX: number, clientY: number): { wx: number; wy: number; unitsPerPx: number } | null => {
    const el = containerRef.current;
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    const s = renderStateRef.current;
    const paneCount = s.effectiveMode === "side-by-side" ? 2 : 1;
    const paneW = Math.max(1, rect.width / paneCount);
    const paneH = Math.max(1, rect.height);
    let localX = clientX - rect.left;
    if (paneCount === 2 && localX >= paneW) localX -= paneW;
    const localY = clientY - rect.top;
    const vb = fitMeetViewBox(viewBoxRef.current, paneW, paneH);
    const screenWx = vb.x + (localX / paneW) * vb.w;
    const wx = s.bottomMirrored ? 2 * s.mirrorCx - screenWx : screenWx;
    const wy = -(vb.y + (localY / paneH) * vb.h);
    return { wx, wy, unitsPerPx: vb.w / paneW };
  }, []);

  const fitView = useCallback(() => {
    viewBoxRef.current = { ...renderStateRef.current.baseViewBox };
    scheduleRender();
  }, [scheduleRender]);

  const zoomBy = useCallback((factor: number) => {
    const prev = viewBoxRef.current;
    const base = renderStateRef.current.baseViewBox;
    const nw = Math.max(80, Math.min(base.w * 4, prev.w * factor));
    const nh = Math.max(80, Math.min(base.h * 4, prev.h * factor));
    viewBoxRef.current = {
      x: prev.x + (prev.w - nw) * 0.5,
      y: prev.y + (prev.h - nh) * 0.5,
      w: nw,
      h: nh,
    };
    scheduleRender();
  }, [scheduleRender]);

  const handleWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    e.preventDefault();
    const el = containerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const s = renderStateRef.current;
    const paneCount = s.effectiveMode === "side-by-side" ? 2 : 1;
    const paneW = Math.max(1, rect.width / paneCount);
    const paneH = Math.max(1, rect.height);
    let localX = e.clientX - rect.left;
    if (paneCount === 2 && localX >= paneW) localX -= paneW;
    const localY = e.clientY - rect.top;
    const relX = Math.max(0, Math.min(1, localX / paneW));
    const relY = Math.max(0, Math.min(1, localY / paneH));
    const factor = e.deltaY < 0 ? 0.84 : 1.19;

    const prev = viewBoxRef.current;
    const base = s.baseViewBox;
    const nw = Math.max(80, Math.min(base.w * 4, prev.w * factor));
    const nh = Math.max(80, Math.min(base.h * 4, prev.h * factor));
    const wx = prev.x + relX * prev.w;
    const wy = prev.y + relY * prev.h;
    viewBoxRef.current = {
      x: wx - relX * nw,
      y: wy - relY * nh,
      w: nw,
      h: nh,
    };
    scheduleRender();
  };

  const handleMouseMove = (e: React.MouseEvent<HTMLDivElement>) => {
    const el = containerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();

    if (draggingSplitRef.current) {
      const pct = ((e.clientX - rect.left) / Math.max(1, rect.width)) * 100;
      splitPctRef.current = Math.max(8, Math.min(92, pct));
      scheduleRender();
      return;
    }

    if (panRef.current) {
      const s = renderStateRef.current;
      const paneCount = s.effectiveMode === "side-by-side" ? 2 : 1;
      const paneW = Math.max(1, rect.width / paneCount);
      const paneH = Math.max(1, rect.height);
      const met = fitMeetViewBox(panRef.current.origBox, paneW, paneH);
      const dxPx = e.clientX - panRef.current.startX;
      const dyPx = e.clientY - panRef.current.startY;
      if (Math.abs(dxPx) > 2 || Math.abs(dyPx) > 2) panRef.current.moved = true;
      viewBoxRef.current = {
        ...panRef.current.origBox,
        x: panRef.current.origBox.x - (dxPx / paneW) * met.w,
        y: panRef.current.origBox.y - (dyPx / paneH) * met.h,
      };
      scheduleRender();
    }

    const coord = getWorldCoordFromClient(e.clientX, e.clientY);
    if (!coord) return;
    if (coordRef.current) {
      coordRef.current.textContent = `X:${coord.wx.toFixed(1)} Y:${coord.wy.toFixed(1)} mil (${(
        coord.wx * 0.0254
      ).toFixed(2)}, ${(coord.wy * 0.0254).toFixed(2)} mm)`;
    }
    if (!panRef.current && picker && hoverTextRef.current) {
      const hit = picker.pick(coord.wx, coord.wy, coord.unitsPerPx);
      if (hit) {
        hoverTextRef.current.textContent = hit.label;
        hoverTextRef.current.className = "font-medium text-amber-300";
      } else {
        setDefaultHoverText();
      }
    }
  };

  const handleMouseDown = (e: React.MouseEvent<HTMLDivElement>) => {
    if (e.button !== 0 || draggingSplitRef.current) return;
    panRef.current = {
      startX: e.clientX,
      startY: e.clientY,
      origBox: { ...viewBoxRef.current },
      moved: false,
    };
    if (!interactingRef.current) {
      interactingRef.current = true;
      setIsInteracting(true);
    }
  };

  const handleMouseUp = (e: React.MouseEvent<HTMLDivElement>) => {
    const pan = panRef.current;
    panRef.current = null;
    draggingSplitRef.current = false;
    if (interactingRef.current) {
      interactingRef.current = false;
      setIsInteracting(false);
    }
    if (pan && !pan.moved && picker) {
      const coord = getWorldCoordFromClient(e.clientX, e.clientY);
      if (coord) {
        const hit = picker.pick(coord.wx, coord.wy, coord.unitsPerPx);
        if (hit?.overlay) {
          onSelectOverlay(hit.overlay);
        }
      }
    }
  };

  // Whole-toolbar linkage + sidebar-segment fusion: when the evidence
  // sidebar morphs open, the entire top-right toolbar flows with it on
  // the same FLUID_MORPH spring -- sliding left clear of the panel and
  // easing its radius 12 -> 16 to match the panel. The 侧边栏 segment
  // itself does not stay behind as an independent highlighted button
  // outside the panel: it fluidly collapses (width on the panel shell's
  // width shaping, opacity fading early) as the panel shell expands
  // from the same top-right corner, landing as the panel header's own
  // open/close glyph; on close it flows back into the toolbar. The
  // other toolbar icons keep their leftward slide. Flat material
  // throughout; the spring driver is the only writer of these styles.
  const toolbarRef = useRef<HTMLDivElement>(null);
  const evidenceSegRef = useRef<HTMLDivElement>(null);
  const applyToolbarMorph = useCallback((t: number) => {
    const bar = toolbarRef.current;
    if (!bar) return;
    const panelW = Math.min(340, Math.floor(window.innerWidth * 0.86));
    const desired = panelW + 12;
    const room = Math.max(0, window.innerWidth - 24 - bar.offsetWidth);
    const shift = Math.min(desired, room) * morphShape(t, 0.82);
    bar.style.transform = `translateX(${(-shift).toFixed(2)}px)`;
    bar.style.borderRadius = `${(12 + 4 * morphShape(t, 0.55)).toFixed(2)}px`;
    const seg = evidenceSegRef.current;
    if (seg) {
      if (t === 0) {
        // At rest closed, hand sizing back to layout entirely: no
        // measured pixel width may linger as empty toolbar space.
        seg.style.width = "";
        seg.style.opacity = "";
        seg.style.pointerEvents = "";
        return;
      }
      // Measure the natural width from the children, never from
      // seg.scrollWidth: scrollWidth is max(clientWidth, content),
      // so during the close overshoot (t < 0, remain > 1) the width
      // just written reads back as the "natural" width and compounds
      // frame over frame, leaving a growing empty gap in the toolbar
      // after every expand/collapse cycle. Child offsetWidths are
      // independent of the segment's own squeezed/stretched width.
      let natural = 0;
      for (const child of Array.from(seg.children) as HTMLElement[]) {
        const style = window.getComputedStyle(child);
        natural +=
          child.offsetWidth +
          (parseFloat(style.marginLeft) || 0) +
          (parseFloat(style.marginRight) || 0);
      }
      const remain = Math.max(0, 1 - morphShape(t, 1.18));
      seg.style.width = `${(natural * remain).toFixed(2)}px`;
      seg.style.opacity = String(1 - clamp01(t / 0.35));
      seg.style.pointerEvents = t > 0.05 ? "none" : "auto";
    }
  }, []);
  const toolbarDriver = useSpringDriver(
    evidenceOpen ? 1 : 0,
    FLUID_MORPH.omegaOpen,
    applyToolbarMorph
  );
  useEffect(() => {
    toolbarDriver.current?.setTarget(
      evidenceOpen ? 1 : 0,
      evidenceOpen ? FLUID_MORPH.omegaOpen : FLUID_MORPH.omegaClose,
      FLUID_MORPH.zeta
    );
  }, [evidenceOpen, toolbarDriver]);
  useEffect(() => {
    const onResize = () => applyToolbarMorph(toolbarDriver.current?.read() ?? 0);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [applyToolbarMorph, toolbarDriver]);

  const hudGlass = isInteracting
    ? "border border-white/15 bg-zinc-950/90 shadow-lg"
    : "studio-hud-glass";

  return (
    <main className="relative flex h-full w-full flex-col overflow-hidden bg-[#0C1017]">
      {bottomMirrored && (
        <div
          data-badge="bottom-mirrored"
          className={`pointer-events-none fixed top-3 z-20 inline-flex items-center gap-1.5 rounded-lg border border-sky-400/50 bg-sky-950/90 px-2.5 py-1 font-mono text-[11px] font-bold tracking-wide text-sky-200 shadow-lg transition-all duration-200 ${
            drawerOpen ? "left-[392px]" : "left-[76px]"
          }`}
        >
          <FlipHorizontal2 className="h-3.5 w-3.5 text-sky-400" />
          BOTTOM VIEW (MIRRORED)
        </div>
      )}

      {hasCompare && (
        <div className="pointer-events-auto absolute left-1/2 top-3 z-20 flex -translate-x-1/2 flex-col items-center gap-1.5">
          <div className={`${hudGlass} flex items-center gap-1 rounded-xl p-1`}>
            <button
              type="button"
              onClick={() => onChangeViewportMode?.("inspect")}
              className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
                effectiveMode === "inspect"
                  ? "bg-white text-zinc-950 shadow-sm"
                  : "text-zinc-300 hover:bg-white/10 hover:text-white"
              }`}
            >
              <Eye className="h-3 w-3" />
              红线体检
            </button>
            <button
              type="button"
              onClick={() => onChangeViewportMode?.("split")}
              className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
                effectiveMode === "split"
                  ? "bg-white text-zinc-950 shadow-sm"
                  : "text-zinc-300 hover:bg-white/10 hover:text-white"
              }`}
            >
              <MoveHorizontal className="h-3 w-3" />
              拉杆对比
            </button>
            <button
              type="button"
              onClick={() => onChangeViewportMode?.("side-by-side")}
              className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
                effectiveMode === "side-by-side"
                  ? "bg-white text-zinc-950 shadow-sm"
                  : "text-zinc-300 hover:bg-white/10 hover:text-white"
              }`}
            >
              <Columns2 className="h-3 w-3" />
              双栏对比
            </button>
            <button
              type="button"
              onClick={() => onChangeViewportMode?.("onion")}
              className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
                effectiveMode === "onion"
                  ? "bg-lime-300 text-zinc-950 shadow-sm"
                  : "text-zinc-300 hover:bg-white/10 hover:text-white"
              }`}
            >
              <Layers2 className="h-3 w-3" />
              洋葱皮
            </button>
            <button
              type="button"
              onClick={() => onExitCompare?.()}
              className="rounded-lg px-2 py-1 text-[11px] text-zinc-400 transition hover:bg-white/10 hover:text-rose-400"
            >
              退出
            </button>
          </div>
          {compareLabel && (
            <div className="pointer-events-none rounded-lg border border-emerald-500/30 bg-zinc-950/85 px-2.5 py-0.5 text-[11px] font-medium text-emerald-300">
              {compareLabel}
            </div>
          )}
        </div>
      )}

      <div
        ref={toolbarRef}
        data-viewport-toolbar="true"
        style={{ willChange: "transform, border-radius" }}
        className={`${hudGlass} pointer-events-auto absolute right-3 top-3 z-20 flex items-center gap-0.5 rounded-xl px-1.5 py-1`}
      >
        <button
          type="button"
          onClick={() => setBottomMirrored((m) => !m)}
          title="底面水平镜像翻转 (Bottom View Mirrored)"
          className={`inline-flex items-center gap-1 rounded-lg px-1.5 py-1 text-[11px] font-medium transition ${
            bottomMirrored
              ? "bg-sky-500 text-white shadow-sm"
              : "text-zinc-300 hover:bg-white/10 hover:text-white"
          }`}
        >
          <FlipHorizontal2 className="h-3.5 w-3.5" />
          <span>底面镜像</span>
        </button>
        <div className="mx-0.5 h-3.5 w-px bg-white/15" />
        {onRefreshAudit && (
          <>
            <button
              type="button"
              disabled={!hasProject || loading}
              onClick={onRefreshAudit}
              title="重新扫描 M1–M5"
              className="rounded-lg p-1 text-zinc-300 transition hover:bg-white/10 hover:text-white disabled:opacity-40"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            </button>
            <div className="mx-0.5 h-3.5 w-px bg-white/15" />
          </>
        )}
        <button
          type="button"
          onClick={() => zoomBy(0.8)}
          className="rounded-lg p-1 text-zinc-300 transition hover:bg-white/10 hover:text-white"
          title="放大"
        >
          <ZoomIn className="h-3.5 w-3.5" />
        </button>
        <span ref={zoomTextRef} className="min-w-[42px] text-center font-mono text-[11px] text-zinc-200">
          100%
        </span>
        <button
          type="button"
          onClick={() => zoomBy(1.25)}
          className="rounded-lg p-1 text-zinc-300 transition hover:bg-white/10 hover:text-white"
          title="缩小"
        >
          <ZoomOut className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          onClick={fitView}
          className="rounded-lg p-1 text-zinc-300 transition hover:bg-white/10 hover:text-white"
          title="适配全板"
        >
          <Maximize2 className="h-3.5 w-3.5" />
        </button>
        {onToggleEvidence && (
          <div
            ref={evidenceSegRef}
            aria-hidden={evidenceOpen}
            style={{ willChange: "width, opacity" }}
            className="flex shrink-0 items-center overflow-hidden"
          >
            <div className="mx-0.5 h-3.5 w-px shrink-0 bg-white/15" />
            <button
              type="button"
              onClick={onToggleEvidence}
              tabIndex={evidenceOpen ? -1 : 0}
              aria-label="证据侧边栏"
              aria-pressed={evidenceOpen}
              title="证据侧边栏（上次点击的问题 + 追问）"
              className="inline-flex shrink-0 items-center gap-1 rounded-lg px-1.5 py-1 text-[11px] font-medium text-zinc-300 transition hover:bg-white/10 hover:text-white"
            >
              <PanelToggleIcon open={evidenceOpen} side="right" className="h-[18px] w-[18px]" />
              <span>侧边栏</span>
            </button>
          </div>
        )}
      </div>

      <div
        ref={containerRef}
        onWheel={handleWheel}
        onMouseDown={handleMouseDown}
        onMouseMove={handleMouseMove}
        onMouseUp={handleMouseUp}
        onMouseLeave={() => {
          panRef.current = null;
          draggingSplitRef.current = false;
          if (interactingRef.current) {
            interactingRef.current = false;
            setIsInteracting(false);
          }
          setDefaultHoverText();
        }}
        className={`relative flex-1 select-none overflow-hidden ${isInteracting ? "cursor-grabbing" : "cursor-grab"}`}
        data-mirrored={bottomMirrored ? "true" : "false"}
      >
        <canvas ref={glCanvasRef} className="absolute inset-0 h-full w-full block" />
        <canvas ref={overlayCanvasRef} className="pointer-events-none absolute inset-0 h-full w-full block" />

        {rendererState?.error ? (
          <div
            data-renderer-error="true"
            className="pointer-events-none absolute bottom-12 left-3 z-20 max-w-[70%] rounded-lg border border-rose-400/50 bg-rose-950/90 px-2.5 py-1.5 text-[11px] font-medium leading-snug text-rose-200 shadow-lg"
          >
            {rendererState.error}
          </div>
        ) : rendererState && !rendererState.isWebGL ? (
          <div
            data-renderer-fallback="canvas2d"
            className="pointer-events-none absolute bottom-12 left-3 z-20 rounded-lg border border-amber-400/40 bg-amber-950/85 px-2.5 py-1 text-[11px] font-medium text-amber-200 shadow-lg"
          >
            Canvas2D 降级渲染（WebGL2 不可用，保真度与帧率下降）
          </div>
        ) : null}

        {!primaryGeom && (
          <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center gap-2 text-zinc-400">
            <Crosshair className="h-7 w-7 text-zinc-500" />
            <p className="text-xs font-medium">
              {loading ? "正在加载 PCB 几何与体检数据..." : "请在左侧工作区选择工程或拖入 .epro2"}
            </p>
          </div>
        )}

        {effectiveMode === "side-by-side" && compareBefore && compareAfter && (
          <>
            <div className="pointer-events-none absolute bottom-3 left-3 z-10 rounded-md bg-zinc-950/85 px-2 py-0.5 text-[11px] font-medium text-rose-300">
              Before（改造前）
            </div>
            <div className="pointer-events-none absolute bottom-3 left-[calc(50%+12px)] z-10 rounded-md bg-zinc-950/85 px-2 py-0.5 text-[11px] font-medium text-emerald-300">
              After（改造后）
            </div>
          </>
        )}

        {effectiveMode === "onion" && compareBefore && compareAfter && (
          <div
            data-onion-layer="onion-arrow"
            className={`pointer-events-none fixed bottom-3 z-20 rounded-lg border border-lime-400/35 bg-zinc-950/85 px-2.5 py-1 text-[11px] font-medium text-lime-200 transition-all duration-200 ${
              drawerOpen ? "left-[392px]" : "left-[76px]"
            }`}
          >
            洋葱皮对比 · 旧丝印 (红灰) → 新丝印 (黄绿) · 位移矢量箭头 ({onionVectors.length} 处)
          </div>
        )}

        {layers.stitchingHeat && stitchingEvents.length > 0 && (
          <div
            data-stitching-heat="true"
            className="pointer-events-none absolute bottom-3 left-3 z-10 rounded-lg border border-amber-400/35 bg-zinc-950/85 px-2.5 py-1 text-[11px] font-medium text-amber-200"
          >
            M6c 换层热力 · {stitchingEvents.length} 事件 ·{" "}
            <span className="text-teal-300">A 完整</span>{" "}
            {stitchingEvents.filter((e) => e.verdict === "A").length} ·{" "}
            <span className="text-amber-300">B 潜在风险</span>{" "}
            {stitchingEvents.filter((e) => e.verdict === "B").length} ·{" "}
            <span className="text-violet-300">C 无法判定</span>{" "}
            {stitchingEvents.filter((e) => e.verdict === "C").length}
          </div>
        )}

        {effectiveMode === "split" && compareBefore && compareAfter && (
          <div
            ref={splitLineRef}
            role="separator"
            aria-orientation="vertical"
            onMouseDown={(e) => {
              e.stopPropagation();
              draggingSplitRef.current = true;
              if (!interactingRef.current) {
                interactingRef.current = true;
                setIsInteracting(true);
              }
            }}
            style={{ left: `${splitPctRef.current}%` }}
            className="absolute inset-y-0 z-10 w-0.5 -translate-x-1/2 cursor-ew-resize bg-emerald-400 shadow-[0_0_12px_rgba(52,211,153,0.75)]"
          >
            <div className="absolute left-1/2 top-1/2 flex h-7 w-7 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border border-emerald-300 bg-zinc-950 text-emerald-300 shadow">
              <MoveHorizontal className="h-3.5 w-3.5" />
            </div>
          </div>
        )}
      </div>

      <div className={`${hudGlass} pointer-events-none absolute bottom-3 right-3 z-20 flex max-w-[60vw] items-center gap-3 rounded-xl px-3 py-1.5 text-[11px] text-zinc-300`}>
        <div ref={hoverTextRef} className="truncate">
          就绪
        </div>
        <span className="h-3 w-px shrink-0 bg-white/15" />
        <div ref={coordRef} className="shrink-0 font-mono text-[10px] text-zinc-400">
          滚轮缩放 · 拖拽平移
        </div>
      </div>
    </main>
  );
};

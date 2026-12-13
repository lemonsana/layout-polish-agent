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
  StudioArc,
  StudioGeometry,
  ViewportMode,
} from "../types/studio";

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
  drawerOpen?: boolean;
}

interface ViewBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

function ptsToD(pts: [number, number][], close = true): string {
  if (pts.length < 2) return "";
  const parts = [`M${pts[0][0].toFixed(1)},${(-pts[0][1]).toFixed(1)}`];
  for (let i = 1; i < pts.length; i++) {
    parts.push(`L${pts[i][0].toFixed(1)},${(-pts[i][1]).toFixed(1)}`);
  }
  if (close) parts.push("Z");
  return parts.join(" ");
}

function arcToD(arc: StudioArc): string {
  if (arc.points && arc.points.length >= 2) {
    return ptsToD(arc.points, false);
  }
  return `M${arc.x1.toFixed(1)},${(-arc.y1).toFixed(1)} L${arc.x2.toFixed(1)},${(-arc.y2).toFixed(1)}`;
}

function trackColor(layerId: number): string {
  if (layerId === 1) return "#ef4444";
  if (layerId === 2) return "#3b82f6";
  const palette: Record<number, string> = {
    15: "#eab308",
    16: "#22c55e",
    17: "#06b6d4",
    18: "#a855f7",
  };
  return palette[layerId] || "#10b981";
}

function pourColor(net: string, layerId: number): string {
  const up = (net || "").toUpperCase();
  if (["AGND", "GNDA", "VSSA"].includes(up)) return "#0ea5e9";
  if (["DGND", "GNDD", "VSSD"].includes(up)) return "#3b82f6";
  if (["PGND", "GNDP"].includes(up)) return "#f97316";
  if (layerId === 2) return "#1d4ed8";
  if (layerId === 1) return "#b91c1c";
  return "#10b981";
}

interface SvgLayerProps {
  geom: StudioGeometry;
  viewBox: ViewBox;
  unitsPerPx: number;
  layers: LayerVisibility;
  activeModule: ModuleId;
  selectedOverlay: OverlayItem | null;
  onSelectOverlay: (ov: OverlayItem) => void;
  onHoverInfo: (info: string | null) => void;
  diffMeta?: DiffMeta | null;
  showDiffHighlights?: boolean;
  mirrored?: boolean;
}

const BoardSvgContent: React.FC<SvgLayerProps> = React.memo(
  ({
    geom,
    viewBox,
    unitsPerPx,
    layers,
    activeModule,
    selectedOverlay,
    onSelectOverlay,
    onHoverInfo,
    diffMeta,
    showDiffHighlights,
    mirrored = false,
  }) => {
    const strokeScale = Math.max(1, Math.min(8, Math.max(viewBox.w, viewBox.h) / 500));
    const focusedNets = useMemo(() => {
      if (!layers.overlays || !selectedOverlay || (activeModule !== "ALL" && activeModule !== selectedOverlay.module)) return [];
      if (selectedOverlay.module === "M4") return selectedOverlay.related_nets ?? [];
      return selectedOverlay.ref_layer_id != null && selectedOverlay.net ? [selectedOverlay.net] : [];
    }, [selectedOverlay, layers.overlays, activeModule]);
    const netColor = (net: string, fallback: string) =>
      net === focusedNets[0] ? "#ffda58" : net === focusedNets[1] ? "#55e5ff" : fallback;

    const visibleOverlays = useMemo(() => {
      if (!layers.overlays) return [];
      if (activeModule === "ALL") return geom.overlays;
      return geom.overlays.filter((o) => o.module === activeModule);
    }, [geom.overlays, layers.overlays, activeModule]);

    const groupedTracks = useMemo(() => {
      const l1 = geom.tracks.filter((t) => t.layer_id === 1);
      const l2 = geom.tracks.filter((t) => t.layer_id === 2);
      const inner = geom.tracks.filter((t) => t.layer_id >= 15 && t.layer_id <= 46);
      return { l1, l2, inner };
    }, [geom.tracks]);

    const groupedArcs = useMemo(() => {
      const l1 = geom.arcs.filter((a) => a.layer_id === 1);
      const l2 = geom.arcs.filter((a) => a.layer_id === 2);
      const inner = geom.arcs.filter((a) => a.layer_id >= 15 && a.layer_id <= 46);
      return { l1, l2, inner };
    }, [geom.arcs]);

    return (
      <>
        {layers.board && (
          <g>
            {geom.outlines.map((poly, i) => (
              <path
                key={`out-${i}`}
                d={ptsToD(poly, true)}
                fill="#0b1512"
                stroke="#94a3b8"
                strokeWidth={2.4 * strokeScale}
                strokeLinejoin="round"
              />
            ))}
            {geom.cutouts.map((poly, i) => (
              <path
                key={`cut-${i}`}
                d={ptsToD(poly, true)}
                fill="#070b12"
                stroke="#64748b"
                strokeWidth={1.6 * strokeScale}
              />
            ))}
            {geom.keepouts.map((kr, idx) =>
              kr.polygons.map((poly, j) => (
                <path
                  key={`ko-${idx}-${j}`}
                  d={ptsToD(poly, true)}
                  fill="#f59e0b"
                  fillOpacity={0.1}
                  stroke="#f59e0b"
                  strokeWidth={1.5 * strokeScale}
                  strokeDasharray={`${6 * strokeScale},${4 * strokeScale}`}
                />
              ))
            )}
          </g>
        )}

        <g>
          {geom.pours.map((pour, idx) => {
            const isL1 = pour.layer_id === 1;
            const isL2 = pour.layer_id === 2;
            const visible = isL1
              ? layers.poursL1
              : isL2
                ? layers.poursL2
                : layers.poursInner;
            if (!visible) return null;
            const dParts = [ptsToD(pour.outer, true)];
            for (const h of pour.holes) dParts.push(ptsToD(h, true));
            const c = pourColor(pour.net, pour.layer_id);
            return (
              <path
                key={`pour-${idx}`}
                d={dParts.join(" ")}
                fill={c}
                fillOpacity={layers.pourOpacity}
                fillRule="evenodd"
                stroke={c}
                strokeOpacity={0.45}
                strokeWidth={0.8 * strokeScale}
              />
            );
          })}
          {(geom.pour_spokes || []).map((sp, idx) => {
            const isL1 = sp.layer_id === 1;
            const isL2 = sp.layer_id === 2;
            const visible = isL1
              ? layers.poursL1
              : isL2
                ? layers.poursL2
                : layers.poursInner;
            if (!visible || sp.points.length < 2) return null;
            const c = pourColor(sp.net, sp.layer_id);
            return (
              <path
                key={`pour-spoke-${idx}`}
                d={ptsToD(sp.points, false)}
                fill="none"
                stroke={c}
                strokeWidth={sp.w}
                strokeLinecap="butt"
                strokeOpacity={Math.min(0.9, Math.max(0.55, layers.pourOpacity * 2.4))}
              />
            );
          })}
        </g>

        {[
          { show: layers.tracksL2, trs: groupedTracks.l2, arcs: groupedArcs.l2 },
          { show: layers.tracksInner, trs: groupedTracks.inner, arcs: groupedArcs.inner },
          { show: layers.tracksL1, trs: groupedTracks.l1, arcs: groupedArcs.l1 },
        ].map(
          (grp, gIdx) =>
            grp.show && (
              <g key={`trgrp-${gIdx}`}>
                {grp.trs.map((t) => {
                  const diffFlag = geom.diff_nets[t.net];
                  const col = trackColor(t.layer_id);
                  return (
                    <g key={t.id}>
                      {diffFlag && (
                        <line
                          x1={t.x1}
                          y1={-t.y1}
                          x2={t.x2}
                          y2={-t.y2}
                          stroke={diffFlag === "WARN" ? "#fb923c" : "#22d3ee"}
                          strokeWidth={Math.max(8, t.w + 5)}
                          strokeOpacity={diffFlag === "WARN" ? 0.5 : 0.3}
                          strokeLinecap="round"
                        />
                      )}
                      <line
                        x1={t.x1}
                        y1={-t.y1}
                        x2={t.x2}
                        y2={-t.y2}
                        stroke={t.is_new ? "#4ade80" : netColor(t.net, col)}
                        strokeWidth={t.is_new ? Math.max(4, t.w + 2) : t.w}
                        strokeLinecap="round"
                        strokeOpacity={0.9}
                        onMouseEnter={() =>
                          onHoverInfo(`走线 ${t.net || "NO_NET"} · L${t.layer_id} · ${t.w} mil`)
                        }
                        onMouseLeave={() => onHoverInfo(null)}
                      />
                    </g>
                  );
                })}
                {grp.arcs.map((a) => (
                  <path
                    key={a.id}
                    d={arcToD(a)}
                    fill="none"
                    stroke={netColor(a.net, trackColor(a.layer_id))}
                    strokeWidth={a.w}
                    strokeLinecap="round"
                    strokeOpacity={0.9}
                  />
                ))}
              </g>
            )
        )}

        {layers.pads && (
          <g>
            {geom.pads.map((p) => {
              const col = p.tht ? "#eab308" : p.layer_id === 2 ? "#60a5fa" : "#f87171";
              const sx = p.x;
              const sy = -p.y;
              const rot = Math.abs(p.angle) > 0.1 ? `rotate(${-p.angle} ${sx} ${sy})` : undefined;
              return (
                <g
                  key={p.id}
                  onMouseEnter={() =>
                    onHoverInfo(`焊盘 ${p.designator}.${p.pad_num} [${p.net || "NC"}]`)
                  }
                  onMouseLeave={() => onHoverInfo(null)}
                >
                  <rect
                    x={sx - p.w * 0.5}
                    y={sy - p.h * 0.5}
                    width={p.w}
                    height={p.h}
                    rx={Math.min(p.w, p.h) * 0.18}
                    fill={netColor(p.net, col)}
                    fillOpacity={0.92}
                    transform={rot}
                  />
                  {p.tht && (
                    <circle
                      cx={sx}
                      cy={sy}
                      r={Math.max(2, Math.min(p.w, p.h) * 0.28)}
                      fill="#070b12"
                    />
                  )}
                </g>
              );
            })}
          </g>
        )}

        {layers.vias && (
          <g>
            {geom.vias.map((v) => (
              <g
                key={v.id}
                onMouseEnter={() =>
                  onHoverInfo(`${v.is_new ? "新增过孔" : "过孔"} [${v.net || "NO_NET"}] Ø${v.d} mil`)
                }
                onMouseLeave={() => onHoverInfo(null)}
              >
                <circle
                  cx={v.x}
                  cy={-v.y}
                  r={v.d * 0.5}
                  fill={v.is_new ? "#4ade80" : "#34d399"}
                  fillOpacity={v.is_new ? 1 : 0.85}
                />
                <circle cx={v.x} cy={-v.y} r={v.hole_d * 0.5} fill="#070b12" />
              </g>
            ))}
          </g>
        )}

        {layers.footprintOutlines && (
          <g>
            {geom.footprint_outlines.map((gfx, idx) => (
              <path
                key={`fp-${idx}`}
                d={ptsToD(gfx.points, gfx.closed)}
                fill="none"
                stroke={gfx.layer_id === 3 ? "#cbd5e1" : "#38bdf8"}
                strokeWidth={gfx.w}
                strokeOpacity={0.34}
                strokeLinejoin="round"
                strokeLinecap="round"
              />
            ))}
          </g>
        )}

        {layers.silkscreen && (
          <g>
            {geom.silkscreen.designators.map((sk) => {
              const cx = (sk.bbox[0] + sk.bbox[2]) * 0.5;
              const cy = -((sk.bbox[1] + sk.bbox[3]) * 0.5);
              const fs = Math.max(14, sk.font_size * 0.92);
              const col = sk.is_modified ? "#34d399" : sk.layer_id === 3 ? "#f8fafc" : "#38bdf8";
              const rot = mirrored
                ? `translate(${cx.toFixed(1)} ${cy.toFixed(1)}) scale(-1 1) rotate(${sk.angle}) translate(${(-cx).toFixed(1)} ${(-cy).toFixed(1)})`
                : Math.abs(sk.angle) > 0.1
                  ? `rotate(${-sk.angle} ${cx} ${cy})`
                  : undefined;
              return (
                <text
                  key={sk.attr_id || sk.designator}
                  x={cx}
                  y={cy}
                  fill={col}
                  fontSize={fs}
                  fontFamily="monospace"
                  fontWeight={sk.is_modified ? "700" : "500"}
                  textAnchor="middle"
                  dominantBaseline="central"
                  fillOpacity={0.94}
                  data-upright-mirrored={mirrored ? "true" : undefined}
                  transform={rot}
                  onMouseEnter={() =>
                    onHoverInfo(`丝印 ${sk.designator} (${sk.angle}° · ${sk.font_size} mil)`)
                  }
                  onMouseLeave={() => onHoverInfo(null)}
                >
                  {sk.designator}
                </text>
              );
            })}
            {geom.silkscreen.strings.map((st) => {
              const cx = (st.bbox[0] + st.bbox[2]) * 0.5;
              const cy = -((st.bbox[1] + st.bbox[3]) * 0.5);
              const fs = Math.max(14, st.font_size * 0.92);
              const col = st.is_new ? "#22d3ee" : "#fde047";
              const rot = mirrored
                ? `translate(${cx.toFixed(1)} ${cy.toFixed(1)}) scale(-1 1) rotate(${st.angle}) translate(${(-cx).toFixed(1)} ${(-cy).toFixed(1)})`
                : Math.abs(st.angle) > 0.1
                  ? `rotate(${-st.angle} ${cx} ${cy})`
                  : undefined;
              return (
                <text
                  key={st.string_id}
                  x={cx}
                  y={cy}
                  fill={col}
                  fontSize={fs}
                  fontFamily="monospace"
                  fontWeight={st.is_new ? "700" : "500"}
                  textAnchor="middle"
                  dominantBaseline="central"
                  fillOpacity={0.95}
                  data-upright-mirrored={mirrored ? "true" : undefined}
                  transform={rot}
                >
                  {st.text}
                </text>
              );
            })}
          </g>
        )}

        {layers.overlays && (
          <g>
            {geom.analog_zone && (activeModule === "ALL" || activeModule === "M5") && (
              <rect
                x={geom.analog_zone.bbox[0] - 16}
                y={-geom.analog_zone.bbox[3] - 16}
                width={geom.analog_zone.bbox[2] - geom.analog_zone.bbox[0] + 32}
                height={geom.analog_zone.bbox[3] - geom.analog_zone.bbox[1] + 32}
                fill="#a855f7"
                fillOpacity={0.06}
                stroke="#c084fc"
                strokeWidth={2 * strokeScale}
                strokeDasharray={`${10 * strokeScale},${6 * strokeScale}`}
              />
            )}

            {visibleOverlays.map((ov) => {
              const isSelected = selectedOverlay?.id === ov.id;
              const col =
                ov.severity === "ERROR"
                  ? "#fb7185"
                  : ov.severity === "WARN"
                    ? "#f59e0b"
                    : "#38bdf8";

              return (
                <g
                  key={ov.id}
                  className="cursor-pointer"
                  onClick={(e) => {
                    e.stopPropagation();
                    onSelectOverlay(ov);
                  }}
                  onMouseEnter={() => onHoverInfo(`[${ov.module}] ${ov.title}`)}
                  onMouseLeave={() => onHoverInfo(null)}
                >
                  {ov.bbox && ov.bbox.length === 4 && (
                    <rect
                      x={ov.bbox[0] - 5}
                      y={-ov.bbox[3] - 5}
                      width={Math.max(10, ov.bbox[2] - ov.bbox[0] + 10)}
                      height={Math.max(10, ov.bbox[3] - ov.bbox[1] + 10)}
                      fill={col}
                      fillOpacity={isSelected ? 0.3 : 0.15}
                      stroke={col}
                      strokeWidth={(isSelected ? 2.4 : 1.5) * unitsPerPx}
                      strokeDasharray={`${5 * unitsPerPx},${3 * unitsPerPx}`}
                    />
                  )}
                  {ov.points && ov.points.length >= 2 && (
                    <path
                      d={ptsToD(ov.points, false)}
                      fill="none"
                      stroke={col}
                      strokeWidth={2 * unitsPerPx}
                      strokeDasharray={`${6 * unitsPerPx},${4 * unitsPerPx}`}
                    />
                  )}
                  {ov.x !== null && ov.y !== null && (
                    <>
                      <circle
                        cx={ov.x}
                        cy={-ov.y}
                        r={(isSelected ? 10 : ov.severity === "ERROR" ? 7 : 4) * unitsPerPx}
                        fill="none"
                        stroke="#0C1017"
                        strokeOpacity={0.9}
                        strokeWidth={4.5 * unitsPerPx}
                      />
                      <circle
                        cx={ov.x}
                        cy={-ov.y}
                        r={(isSelected ? 10 : ov.severity === "ERROR" ? 7 : 4) * unitsPerPx}
                        fill={col}
                        fillOpacity={isSelected ? 0.32 : ov.severity === "ERROR" ? 0.22 : 0.12}
                        stroke={col}
                        strokeOpacity={ov.severity === "ERROR" || isSelected ? 1 : 0.7}
                        strokeWidth={1.8 * unitsPerPx}
                      />
                    </>
                  )}
                </g>
              );
            })}

            {selectedOverlay &&
              selectedOverlay.x !== null &&
              selectedOverlay.y !== null && (
                <circle
                  cx={selectedOverlay.x}
                  cy={-selectedOverlay.y}
                  r={18 * unitsPerPx}
                  fill="none"
                  stroke="#FFCC00"
                  strokeWidth={2.2 * unitsPerPx}
                  className="focus-pulse pointer-events-none"
                />
              )}
          </g>
        )}

        {showDiffHighlights && diffMeta && (
          <g className="pointer-events-none">
            {diffMeta.moved_designators.map((mv) => (
              <g key={`diff-mv-${mv.attr_id || mv.designator}`}>
                <line
                  x1={mv.from_cx}
                  y1={-mv.from_cy}
                  x2={mv.to_cx}
                  y2={-mv.to_cy}
                  stroke="#34d399"
                  strokeWidth={2 * strokeScale}
                  strokeDasharray={`${4 * strokeScale},${3 * strokeScale}`}
                />
                <rect
                  x={mv.new_bbox[0] - 3}
                  y={-mv.new_bbox[3] - 3}
                  width={Math.max(8, mv.new_bbox[2] - mv.new_bbox[0] + 6)}
                  height={Math.max(8, mv.new_bbox[3] - mv.new_bbox[1] + 6)}
                  fill="#10b981"
                  fillOpacity={0.2}
                  stroke="#34d399"
                  strokeWidth={2 * strokeScale}
                />
              </g>
            ))}
            {diffMeta.added_strings.map((st, idx) => (
              <rect
                key={`diff-st-${idx}`}
                x={st.bbox[0] - 3}
                y={-st.bbox[3] - 3}
                width={Math.max(8, st.bbox[2] - st.bbox[0] + 6)}
                height={Math.max(8, st.bbox[3] - st.bbox[1] + 6)}
                fill="#06b6d4"
                fillOpacity={0.22}
                stroke="#22d3ee"
                strokeWidth={2 * strokeScale}
              />
            ))}
            {diffMeta.added_tracks.map((tr, idx) => (
              <line
                key={`diff-tr-${idx}`}
                x1={tr.x1}
                y1={-tr.y1}
                x2={tr.x2}
                y2={-tr.y2}
                stroke="#4ade80"
                strokeWidth={Math.max(8, tr.w + 5)}
                strokeLinecap="round"
              />
            ))}
            {(diffMeta.added_vias || []).map((v, idx) => (
              <g key={`diff-via-${v.id || idx}`}>
                <circle
                  cx={v.x}
                  cy={-v.y}
                  r={v.d * 0.5 + 10 * unitsPerPx}
                  fill="#4ade80"
                  fillOpacity={0.18}
                  stroke="#4ade80"
                  strokeWidth={2.2 * unitsPerPx}
                  strokeDasharray={`${4 * unitsPerPx},${3 * unitsPerPx}`}
                />
                <circle
                  cx={v.x}
                  cy={-v.y}
                  r={v.d * 0.5 + 2.5 * unitsPerPx}
                  fill="none"
                  stroke="#bbf7d0"
                  strokeWidth={1.6 * unitsPerPx}
                />
              </g>
            ))}
          </g>
        )}
      </>
    );
  }
);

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
  drawerOpen = true,
}) => {
  const containerRef = useRef<HTMLDivElement>(null);
  const [viewBox, setViewBox] = useState<ViewBox>({ x: -100, y: -900, w: 1000, h: 1000 });
  const [splitPct, setSplitPct] = useState(50);
  const [draggingSplit, setDraggingSplit] = useState(false);
  const [bottomMirrored, setBottomMirrored] = useState(false);
  const [panState, setPanState] = useState<{
    startX: number;
    startY: number;
    origBox: ViewBox;
  } | null>(null);
  const [cursorCoord, setCursorCoord] = useState<{ x: number; y: number } | null>(null);
  const [hoverInfo, setHoverInfo] = useState<string | null>(null);
  const [canvasPx, setCanvasPx] = useState<{ w: number; h: number }>({ w: 1200, h: 800 });

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const update = () => setCanvasPx({ w: el.clientWidth || 1200, h: el.clientHeight || 800 });
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const primaryGeom = compareAfter || geometry;
  const baseViewBox = useMemo<ViewBox>(() => {
    const vb = primaryGeom?.bounds?.svg_viewbox;
    if (!vb) return { x: -100, y: -900, w: 1000, h: 1000 };
    return { x: vb[0], y: vb[1], w: vb[2], h: vb[3] };
  }, [primaryGeom]);

  const mirrorCx = baseViewBox.x + baseViewBox.w * 0.5;
  const mirrorTransform = bottomMirrored
    ? `translate(${(2 * mirrorCx).toFixed(1)} 0) scale(-1 1)`
    : undefined;

  const fitView = useCallback(() => {
    setViewBox(baseViewBox);
  }, [baseViewBox]);

  useEffect(() => {
    setViewBox(baseViewBox);
  }, [primaryGeom?.pcb_title, baseViewBox.x, baseViewBox.y, baseViewBox.w, baseViewBox.h]);

  useEffect(() => {
    if (!selectedOverlay || selectedOverlay.x === null || selectedOverlay.y === null) return;
    if (focusTrigger === 0) return;
    const spanW = Math.min(baseViewBox.w * 0.35, Math.max(420, baseViewBox.w * 0.22));
    const aspect = baseViewBox.h / Math.max(1, baseViewBox.w);
    const spanH = spanW * aspect;
    const targetX = bottomMirrored ? 2 * mirrorCx - selectedOverlay.x : selectedOverlay.x;
    setViewBox({
      x: targetX - spanW * 0.5,
      y: -selectedOverlay.y - spanH * 0.5,
      w: spanW,
      h: spanH,
    });
  }, [focusTrigger]);

  const handleWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    e.preventDefault();
    const el = containerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const relX = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width)));
    const relY = Math.max(0, Math.min(1, (e.clientY - rect.top) / Math.max(1, rect.height)));
    const factor = e.deltaY < 0 ? 0.84 : 1.19;
    setViewBox((prev) => {
      const nw = Math.max(80, Math.min(baseViewBox.w * 4, prev.w * factor));
      const nh = Math.max(80, Math.min(baseViewBox.h * 4, prev.h * factor));
      const wx = prev.x + relX * prev.w;
      const wy = prev.y + relY * prev.h;
      return {
        x: wx - relX * nw,
        y: wy - relY * nh,
        w: nw,
        h: nh,
      };
    });
  };

  const handleMouseMove = (e: React.MouseEvent<HTMLDivElement>) => {
    const el = containerRef.current;
    if (el) {
      const rect = el.getBoundingClientRect();
      if (draggingSplit) {
        const pct = ((e.clientX - rect.left) / Math.max(1, rect.width)) * 100;
        setSplitPct(Math.max(8, Math.min(92, pct)));
      }
      const rx = (e.clientX - rect.left) / Math.max(1, rect.width);
      const ry = (e.clientY - rect.top) / Math.max(1, rect.height);
      const screenWx = viewBox.x + rx * viewBox.w;
      const wx = bottomMirrored ? 2 * mirrorCx - screenWx : screenWx;
      const wy = -(viewBox.y + ry * viewBox.h);
      setCursorCoord({ x: wx, y: wy });

      if (panState) {
        const dx = ((e.clientX - panState.startX) / Math.max(1, rect.width)) * panState.origBox.w;
        const dy = ((e.clientY - panState.startY) / Math.max(1, rect.height)) * panState.origBox.h;
        setViewBox({
          ...panState.origBox,
          x: panState.origBox.x - dx,
          y: panState.origBox.y - dy,
        });
      }
    }
  };

  const handleMouseDown = (e: React.MouseEvent<HTMLDivElement>) => {
    if (e.button !== 0 || draggingSplit) return;
    setPanState({ startX: e.clientX, startY: e.clientY, origBox: viewBox });
  };

  const handleMouseUp = () => {
    setPanState(null);
    setDraggingSplit(false);
  };

  const zoomBy = (factor: number) => {
    setViewBox((prev) => {
      const nw = Math.max(80, Math.min(baseViewBox.w * 4, prev.w * factor));
      const nh = Math.max(80, Math.min(baseViewBox.h * 4, prev.h * factor));
      return {
        x: prev.x + (prev.w - nw) * 0.5,
        y: prev.y + (prev.h - nh) * 0.5,
        w: nw,
        h: nh,
      };
    });
  };

  const hasCompare = Boolean(compareBefore && compareAfter);
  const effectiveMode: ViewportMode = hasCompare ? viewportMode : "inspect";
  const vbStr = `${viewBox.x.toFixed(1)} ${viewBox.y.toFixed(1)} ${viewBox.w.toFixed(1)} ${viewBox.h.toFixed(1)}`;
  const zoomPct = Math.round((baseViewBox.w / Math.max(1, viewBox.w)) * 100);
  // Side-by-side renders two SVGs inside one container, so each pane is half as wide.
  const paneCount = effectiveMode === "side-by-side" ? 2 : 1;
  const unitsPerPx = Math.max(
    viewBox.w / Math.max(1, canvasPx.w / paneCount),
    viewBox.h / Math.max(1, canvasPx.h)
  );

  const onionVectors = useMemo(() => {
    if (!compareBefore || !compareAfter) return [];
    if (diffMeta && diffMeta.moved_designators.length > 0) {
      return diffMeta.moved_designators;
    }
    const afterByKey = new Map<string, typeof compareAfter.silkscreen.designators[number]>();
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

  const strokeScale = Math.max(1, Math.min(8, Math.max(viewBox.w, viewBox.h) / 500));

  return (
    <main className="relative flex h-full w-full flex-col overflow-hidden bg-[#0C1017]">
      {bottomMirrored && (
        <div
          data-badge="bottom-mirrored"
          className={`pointer-events-none fixed top-3 z-20 inline-flex items-center gap-1.5 rounded-lg border border-sky-400/50 bg-sky-950/90 px-2.5 py-1 font-mono text-[11px] font-bold tracking-wide text-sky-200 shadow-lg backdrop-blur-xl transition-all duration-200 ${
            drawerOpen ? "left-[392px]" : "left-[76px]"
          }`}
        >
          <FlipHorizontal2 className="h-3.5 w-3.5 text-sky-400" />
          BOTTOM VIEW (MIRRORED)
        </div>
      )}

      {/* Top-center floating frosted-glass compare pill (only visible when comparing) */}
      {hasCompare && (
        <div className="pointer-events-auto absolute left-1/2 top-3 z-20 flex -translate-x-1/2 flex-col items-center gap-1.5">
          <div className="studio-hud-glass flex items-center gap-1 rounded-xl p-1">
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
            <div className="pointer-events-none rounded-lg border border-emerald-500/30 bg-zinc-950/75 px-2.5 py-0.5 text-[11px] font-medium text-emerald-300 backdrop-blur-xl">
              {compareLabel}
            </div>
          )}
        </div>
      )}

      {/* Top-right floating frosted-glass control capsule (Refresh + Zoom) */}
      <div className="studio-hud-glass pointer-events-auto absolute right-3 top-3 z-20 flex items-center gap-0.5 rounded-xl px-1.5 py-1">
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
        <span className="min-w-[42px] text-center font-mono text-[11px] text-zinc-200">
          {zoomPct}%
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
      </div>

      {/* Full-bleed CAD SVG Canvas */}
      <div
        ref={containerRef}
        onWheel={handleWheel}
        onMouseDown={handleMouseDown}
        onMouseMove={handleMouseMove}
        onMouseUp={handleMouseUp}
        onMouseLeave={handleMouseUp}
        className={`relative flex-1 select-none overflow-hidden ${
          panState ? "cursor-grabbing" : "cursor-grab"
        }`}
        style={{
          backgroundImage:
            "radial-gradient(circle at 1px 1px, rgba(161,161,170,0.12) 1px, transparent 0)",
          backgroundSize: "24px 24px",
        }}
      >
        {!primaryGeom ? (
          <div className="flex h-full flex-col items-center justify-center gap-2 text-zinc-400">
            <Crosshair className="h-7 w-7 text-zinc-500" />
            <p className="text-xs font-medium">
              {loading ? "正在加载 PCB 几何与体检数据..." : "请在左侧工作区选择工程或拖入 .epro2"}
            </p>
          </div>
        ) : effectiveMode === "side-by-side" && compareBefore && compareAfter ? (
          <div className="grid h-full w-full grid-cols-2 divide-x divide-zinc-800">
            <div className="relative h-full w-full">
              <div className="pointer-events-none absolute bottom-3 left-3 z-10 rounded-md bg-zinc-950/85 px-2 py-0.5 text-[11px] font-medium text-rose-300">
                Before（改造前）
              </div>
              <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
                <g transform={mirrorTransform} data-mirrored={bottomMirrored ? "true" : "false"}>
                  <BoardSvgContent
                    geom={compareBefore}
                    viewBox={viewBox}
                    unitsPerPx={unitsPerPx}
                    layers={layers}
                    activeModule={activeModule}
                    selectedOverlay={selectedOverlay}
                    onSelectOverlay={onSelectOverlay}
                    onHoverInfo={setHoverInfo}
                    mirrored={bottomMirrored}
                  />
                </g>
              </svg>
            </div>
            <div className="relative h-full w-full">
              <div className="pointer-events-none absolute bottom-3 left-3 z-10 rounded-md bg-zinc-950/85 px-2 py-0.5 text-[11px] font-medium text-emerald-300">
                After（改造后）
              </div>
              <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
                <g transform={mirrorTransform} data-mirrored={bottomMirrored ? "true" : "false"}>
                  <BoardSvgContent
                    geom={compareAfter}
                    viewBox={viewBox}
                    unitsPerPx={unitsPerPx}
                    layers={layers}
                    activeModule={activeModule}
                    selectedOverlay={selectedOverlay}
                    onSelectOverlay={onSelectOverlay}
                    onHoverInfo={setHoverInfo}
                    diffMeta={diffMeta}
                    showDiffHighlights
                    mirrored={bottomMirrored}
                  />
                </g>
              </svg>
            </div>
          </div>
        ) : effectiveMode === "onion" && compareBefore && compareAfter ? (
          <div className="relative h-full w-full">
            <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
              <defs>
                <marker
                  id="onion-arrow"
                  viewBox="0 0 10 10"
                  refX="8"
                  refY="5"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#a3e635" />
                </marker>
              </defs>
              <g transform={mirrorTransform} data-mirrored={bottomMirrored ? "true" : "false"}>
                <BoardSvgContent
                  geom={compareAfter}
                  viewBox={viewBox}
                  unitsPerPx={unitsPerPx}
                  layers={{
                    ...layers,
                    silkscreen: false,
                    pourOpacity: Math.min(layers.pourOpacity, 0.14),
                  }}
                  activeModule={activeModule}
                  selectedOverlay={selectedOverlay}
                  onSelectOverlay={onSelectOverlay}
                  onHoverInfo={setHoverInfo}
                  diffMeta={diffMeta}
                  showDiffHighlights
                  mirrored={bottomMirrored}
                />
                {/* Onion Diff Layer 1: Old silkscreen (translucent red-gray) */}
                <g data-layer="onion-old-silkscreen">
                  {compareBefore.silkscreen.designators.map((sk) => {
                    const cx = (sk.bbox[0] + sk.bbox[2]) * 0.5;
                    const cy = -((sk.bbox[1] + sk.bbox[3]) * 0.5);
                    const fs = Math.max(14, sk.font_size * 0.92);
                    const rot = bottomMirrored
                      ? `translate(${cx.toFixed(1)} ${cy.toFixed(1)}) scale(-1 1) rotate(${sk.angle}) translate(${(-cx).toFixed(1)} ${(-cy).toFixed(1)})`
                      : Math.abs(sk.angle) > 0.1
                        ? `rotate(${-sk.angle} ${cx} ${cy})`
                        : undefined;
                    return (
                      <g key={`old-${sk.attr_id || sk.designator}`}>
                        <rect
                          x={sk.bbox[0]}
                          y={-sk.bbox[3]}
                          width={Math.max(4, sk.bbox[2] - sk.bbox[0])}
                          height={Math.max(4, sk.bbox[3] - sk.bbox[1])}
                          fill="#ef4444"
                          fillOpacity={0.12}
                          stroke="#9ca3af"
                          strokeWidth={1.2 * strokeScale}
                          strokeDasharray={`${3 * strokeScale},${2 * strokeScale}`}
                        />
                        <text
                          x={cx}
                          y={cy}
                          fill="#f87171"
                          fillOpacity={0.48}
                          fontSize={fs}
                          fontFamily="monospace"
                          textAnchor="middle"
                          dominantBaseline="central"
                          data-upright-mirrored={bottomMirrored ? "true" : undefined}
                          transform={rot}
                        >
                          {sk.designator}
                        </text>
                      </g>
                    );
                  })}
                </g>
                {/* Onion Diff Layer 2: Displacement vector arrows */}
                <g data-layer="onion-vectors">
                  {onionVectors.map((mv, idx) => (
                    <g key={`vec-${mv.designator}-${idx}`}>
                      <circle cx={mv.from_cx} cy={-mv.from_cy} r={3.2 * strokeScale} fill="#f87171" fillOpacity={0.85} />
                      <line
                        x1={mv.from_cx}
                        y1={-mv.from_cy}
                        x2={mv.to_cx}
                        y2={-mv.to_cy}
                        stroke="#a3e635"
                        strokeWidth={2.2 * strokeScale}
                        strokeOpacity={0.92}
                        markerEnd="url(#onion-arrow)"
                      />
                    </g>
                  ))}
                </g>
                {/* Onion Diff Layer 3: New silkscreen (bright yellow-green) */}
                <g data-layer="onion-new-silkscreen">
                  {compareAfter.silkscreen.designators.map((sk) => {
                    const cx = (sk.bbox[0] + sk.bbox[2]) * 0.5;
                    const cy = -((sk.bbox[1] + sk.bbox[3]) * 0.5);
                    const fs = Math.max(14, sk.font_size * 0.92);
                    const rot = bottomMirrored
                      ? `translate(${cx.toFixed(1)} ${cy.toFixed(1)}) scale(-1 1) rotate(${sk.angle}) translate(${(-cx).toFixed(1)} ${(-cy).toFixed(1)})`
                      : Math.abs(sk.angle) > 0.1
                        ? `rotate(${-sk.angle} ${cx} ${cy})`
                        : undefined;
                    return (
                      <text
                        key={`new-${sk.attr_id || sk.designator}`}
                        x={cx}
                        y={cy}
                        fill="#bef264"
                        fillOpacity={0.96}
                        fontSize={fs}
                        fontFamily="monospace"
                        fontWeight="700"
                        textAnchor="middle"
                        dominantBaseline="central"
                        data-upright-mirrored={bottomMirrored ? "true" : undefined}
                        transform={rot}
                        onMouseEnter={() =>
                          setHoverInfo(`新丝印 ${sk.designator} (${sk.angle}° · ${sk.font_size} mil)`)
                        }
                        onMouseLeave={() => setHoverInfo(null)}
                      >
                        {sk.designator}
                      </text>
                    );
                  })}
                  {compareAfter.silkscreen.strings.map((st) => {
                    const cx = (st.bbox[0] + st.bbox[2]) * 0.5;
                    const cy = -((st.bbox[1] + st.bbox[3]) * 0.5);
                    const fs = Math.max(14, st.font_size * 0.92);
                    const rot = bottomMirrored
                      ? `translate(${cx.toFixed(1)} ${cy.toFixed(1)}) scale(-1 1) rotate(${st.angle}) translate(${(-cx).toFixed(1)} ${(-cy).toFixed(1)})`
                      : Math.abs(st.angle) > 0.1
                        ? `rotate(${-st.angle} ${cx} ${cy})`
                        : undefined;
                    return (
                      <text
                        key={`new-str-${st.string_id}`}
                        x={cx}
                        y={cy}
                        fill={st.is_new ? "#bef264" : "#fde047"}
                        fillOpacity={0.95}
                        fontSize={fs}
                        fontFamily="monospace"
                        fontWeight={st.is_new ? "700" : "500"}
                        textAnchor="middle"
                        dominantBaseline="central"
                        data-upright-mirrored={bottomMirrored ? "true" : undefined}
                        transform={rot}
                      >
                        {st.text}
                      </text>
                    );
                  })}
                </g>
              </g>
            </svg>
            <div
              className={`pointer-events-none fixed bottom-3 z-20 rounded-lg border border-lime-400/35 bg-zinc-950/85 px-2.5 py-1 text-[11px] font-medium text-lime-200 backdrop-blur-xl transition-all duration-200 ${
                drawerOpen ? "left-[392px]" : "left-[76px]"
              }`}
            >
              洋葱皮对比 · 旧丝印 (红灰) → 新丝印 (黄绿) · 位移矢量箭头 ({onionVectors.length} 处)
            </div>
          </div>
        ) : effectiveMode === "split" && compareBefore && compareAfter ? (
          <div className="relative h-full w-full">
            <svg className="absolute inset-0 h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
              <g transform={mirrorTransform} data-mirrored={bottomMirrored ? "true" : "false"}>
                <BoardSvgContent
                  geom={compareAfter}
                  viewBox={viewBox}
                  unitsPerPx={unitsPerPx}
                  layers={layers}
                  activeModule={activeModule}
                  selectedOverlay={selectedOverlay}
                  onSelectOverlay={onSelectOverlay}
                  onHoverInfo={setHoverInfo}
                  diffMeta={diffMeta}
                  showDiffHighlights
                  mirrored={bottomMirrored}
                />
              </g>
            </svg>
            <div
              className="pointer-events-none absolute inset-0"
              style={{ clipPath: `inset(0 ${100 - splitPct}% 0 0)` }}
            >
              <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
                <g transform={mirrorTransform} data-mirrored={bottomMirrored ? "true" : "false"}>
                  <BoardSvgContent
                    geom={compareBefore}
                    viewBox={viewBox}
                    unitsPerPx={unitsPerPx}
                    layers={layers}
                    activeModule={activeModule}
                    selectedOverlay={selectedOverlay}
                    onSelectOverlay={onSelectOverlay}
                    onHoverInfo={setHoverInfo}
                    mirrored={bottomMirrored}
                  />
                </g>
              </svg>
            </div>
            <div className="pointer-events-none absolute bottom-3 right-3 hidden rounded-md bg-zinc-950/85 px-2 py-0.5 text-[11px] font-medium text-emerald-300" />
            <div
              role="separator"
              aria-orientation="vertical"
              onMouseDown={(e) => {
                e.stopPropagation();
                setDraggingSplit(true);
              }}
              style={{ left: `${splitPct}%` }}
              className="absolute inset-y-0 z-10 w-0.5 -translate-x-1/2 cursor-ew-resize bg-emerald-400 shadow-[0_0_12px_rgba(52,211,153,0.75)]"
            >
              <div className="absolute left-1/2 top-1/2 flex h-7 w-7 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border border-emerald-300 bg-zinc-950 text-emerald-300 shadow">
                <MoveHorizontal className="h-3.5 w-3.5" />
              </div>
            </div>
          </div>
        ) : (
          <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
            <g transform={mirrorTransform} data-mirrored={bottomMirrored ? "true" : "false"}>
              <BoardSvgContent
                geom={primaryGeom}
                viewBox={viewBox}
                unitsPerPx={unitsPerPx}
                layers={layers}
                activeModule={activeModule}
                selectedOverlay={selectedOverlay}
                onSelectOverlay={onSelectOverlay}
                onHoverInfo={setHoverInfo}
                mirrored={bottomMirrored}
              />
            </g>
          </svg>
        )}
      </div>

      {/* Bottom-right floating frosted-glass HUD pill (never collides with left glass sidebar) */}
      <div className="studio-hud-glass pointer-events-none absolute bottom-3 right-3 z-20 flex max-w-[60vw] items-center gap-3 rounded-xl px-3 py-1.5 text-[11px] text-zinc-300">
        <div className="truncate">
          {hoverInfo ? (
            <span className="font-medium text-amber-300">{hoverInfo}</span>
          ) : primaryGeom ? (
            <span>
              {projectName ? `${projectName} · ` : ""}
              {primaryGeom.pcb_title} · {primaryGeom.stats.components} 器件 ·{" "}
              {primaryGeom.stats.tracks} 走线 · {primaryGeom.stats.vias} 过孔
            </span>
          ) : (
            <span>就绪</span>
          )}
        </div>
        <span className="h-3 w-px shrink-0 bg-white/15" />
        <div className="shrink-0 font-mono text-[10px] text-zinc-400">
          {cursorCoord
            ? `X:${cursorCoord.x.toFixed(1)} Y:${cursorCoord.y.toFixed(1)} mil (${(
                cursorCoord.x * 0.0254
              ).toFixed(2)}, ${(cursorCoord.y * 0.0254).toFixed(2)} mm)`
            : "滚轮缩放 · 拖拽平移"}
        </div>
      </div>
    </main>
  );
};

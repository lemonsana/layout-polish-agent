import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Columns2,
  Crosshair,
  Eye,
  Maximize2,
  MoveHorizontal,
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
  onChangeViewportMode: (mode: ViewportMode) => void;
  layers: LayerVisibility;
  activeModule: ModuleId;
  selectedOverlay: OverlayItem | null;
  onSelectOverlay: (ov: OverlayItem) => void;
  focusTrigger: number;
  loading: boolean;
  onExitCompare: () => void;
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
  layers: LayerVisibility;
  activeModule: ModuleId;
  selectedOverlay: OverlayItem | null;
  onSelectOverlay: (ov: OverlayItem) => void;
  onHoverInfo: (info: string | null) => void;
  diffMeta?: DiffMeta | null;
  showDiffHighlights?: boolean;
}

const BoardSvgContent: React.FC<SvgLayerProps> = React.memo(
  ({
    geom,
    viewBox,
    layers,
    activeModule,
    selectedOverlay,
    onSelectOverlay,
    onHoverInfo,
    diffMeta,
    showDiffHighlights,
  }) => {
    const strokeScale = Math.max(1, Math.min(8, Math.max(viewBox.w, viewBox.h) / 500));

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
        {/* 1. Board outline, cutouts, keepouts */}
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

        {/* 2. Copper pours */}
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
        </g>

        {/* 3. Tracks & arcs */}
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
                        stroke={t.is_new ? "#4ade80" : col}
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
                    stroke={trackColor(a.layer_id)}
                    strokeWidth={a.w}
                    strokeLinecap="round"
                    strokeOpacity={0.9}
                  />
                ))}
              </g>
            )
        )}

        {/* 4. Pads */}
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
                    fill={col}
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

        {/* 5. Vias */}
        {layers.vias && (
          <g>
            {geom.vias.map((v) => (
              <g
                key={v.id}
                onMouseEnter={() => onHoverInfo(`过孔 [${v.net || "NO_NET"}] Ø${v.d} mil`)}
                onMouseLeave={() => onHoverInfo(null)}
              >
                <circle cx={v.x} cy={-v.y} r={v.d * 0.5} fill="#34d399" fillOpacity={0.85} />
                <circle cx={v.x} cy={-v.y} r={v.hole_d * 0.5} fill="#070b12" />
              </g>
            ))}
          </g>
        )}

        {/* 6. Footprint outlines */}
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

        {/* 7. Silkscreen */}
        {layers.silkscreen && (
          <g>
            {geom.silkscreen.designators.map((sk) => {
              const cx = (sk.bbox[0] + sk.bbox[2]) * 0.5;
              const cy = -((sk.bbox[1] + sk.bbox[3]) * 0.5);
              const fs = Math.max(14, sk.font_size * 0.92);
              const col = sk.is_modified ? "#34d399" : sk.layer_id === 3 ? "#f8fafc" : "#38bdf8";
              const rot = Math.abs(sk.angle) > 0.1 ? `rotate(${-sk.angle} ${cx} ${cy})` : undefined;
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
              const rot = Math.abs(st.angle) > 0.1 ? `rotate(${-st.angle} ${cx} ${cy})` : undefined;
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
                  transform={rot}
                >
                  {st.text}
                </text>
              );
            })}
          </g>
        )}

        {/* 8. M1-M5 diagnostic overlays */}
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
                      strokeWidth={(isSelected ? 3.2 : 2) * strokeScale}
                      strokeDasharray={`${5 * strokeScale},${3 * strokeScale}`}
                    />
                  )}
                  {ov.segment && ov.segment.length === 4 && (
                    <line
                      x1={ov.segment[0]}
                      y1={-ov.segment[1]}
                      x2={ov.segment[2]}
                      y2={-ov.segment[3]}
                      stroke={col}
                      strokeWidth={3.6 * strokeScale}
                      strokeLinecap="round"
                    />
                  )}
                  {ov.points && ov.points.length >= 2 && (
                    <path
                      d={ptsToD(ov.points, false)}
                      fill="none"
                      stroke="#f43f5e"
                      strokeWidth={4 * strokeScale}
                      strokeDasharray={`${7 * strokeScale},${4 * strokeScale}`}
                    />
                  )}
                  {ov.x !== null && ov.y !== null && (
                    <circle
                      cx={ov.x}
                      cy={-ov.y}
                      r={(isSelected ? 14 : 9) * strokeScale}
                      fill={col}
                      fillOpacity={0.2}
                      stroke={col}
                      strokeWidth={2 * strokeScale}
                    />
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
                  r={22 * strokeScale}
                  fill="none"
                  stroke="#FFCC00"
                  strokeWidth={2.6 * strokeScale}
                  className="focus-pulse pointer-events-none"
                />
              )}
          </g>
        )}

        {/* 9. Diff highlights (when previewing or comparing snapshots) */}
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
  layers,
  activeModule,
  selectedOverlay,
  onSelectOverlay,
  focusTrigger,
  loading,
  onExitCompare,
}) => {
  const containerRef = useRef<HTMLDivElement>(null);
  const [viewBox, setViewBox] = useState<ViewBox>({ x: -100, y: -900, w: 1000, h: 1000 });
  const [splitPct, setSplitPct] = useState(50);
  const [draggingSplit, setDraggingSplit] = useState(false);
  const [panState, setPanState] = useState<{
    startX: number;
    startY: number;
    origBox: ViewBox;
  } | null>(null);
  const [cursorCoord, setCursorCoord] = useState<{ x: number; y: number } | null>(null);
  const [hoverInfo, setHoverInfo] = useState<string | null>(null);

  const primaryGeom = compareAfter || geometry;
  const baseViewBox = useMemo<ViewBox>(() => {
    const vb = primaryGeom?.bounds?.svg_viewbox;
    if (!vb) return { x: -100, y: -900, w: 1000, h: 1000 };
    return { x: vb[0], y: vb[1], w: vb[2], h: vb[3] };
  }, [primaryGeom]);

  const fitView = useCallback(() => {
    setViewBox(baseViewBox);
  }, [baseViewBox]);

  useEffect(() => {
    setViewBox(baseViewBox);
  }, [primaryGeom?.pcb_title, baseViewBox.x, baseViewBox.y, baseViewBox.w, baseViewBox.h]);

  // Smooth zoom to selected overlay coordinate
  useEffect(() => {
    if (!selectedOverlay || selectedOverlay.x === null || selectedOverlay.y === null) return;
    if (focusTrigger === 0) return;
    const spanW = Math.min(baseViewBox.w * 0.35, Math.max(420, baseViewBox.w * 0.22));
    const aspect = baseViewBox.h / Math.max(1, baseViewBox.w);
    const spanH = spanW * aspect;
    setViewBox({
      x: selectedOverlay.x - spanW * 0.5,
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
      const wx = viewBox.x + rx * viewBox.w;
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

  return (
    <section className="relative flex flex-1 flex-col overflow-hidden bg-[#070B12]">
      {/* Floating top viewport controls */}
      <div className="pointer-events-none absolute inset-x-3 top-3 z-20 flex flex-wrap items-center justify-between gap-2">
        {/* Mode switcher */}
        <div className="pointer-events-auto flex items-center gap-1 rounded-xl border border-slate-800 bg-slate-950/90 p-1 shadow-lg backdrop-blur">
          <button
            type="button"
            onClick={() => onChangeViewportMode("inspect")}
            className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium transition ${
              effectiveMode === "inspect"
                ? "bg-amber-400 text-slate-950"
                : "text-slate-300 hover:bg-slate-800"
            }`}
          >
            <Eye className="h-3.5 w-3.5" />
            红线体检
          </button>
          <button
            type="button"
            disabled={!hasCompare}
            onClick={() => onChangeViewportMode("split")}
            className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium transition disabled:opacity-40 ${
              effectiveMode === "split"
                ? "bg-emerald-400 text-slate-950"
                : "text-slate-300 hover:bg-slate-800"
            }`}
            title={hasCompare ? "拖动中线对比优化前后效果" : "请先运行预演或选择快照"}
          >
            <MoveHorizontal className="h-3.5 w-3.5" />
            拉杆对比
          </button>
          <button
            type="button"
            disabled={!hasCompare}
            onClick={() => onChangeViewportMode("side-by-side")}
            className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium transition disabled:opacity-40 ${
              effectiveMode === "side-by-side"
                ? "bg-emerald-400 text-slate-950"
                : "text-slate-300 hover:bg-slate-800"
            }`}
            title={hasCompare ? "同步缩放双栏对比" : "请先运行预演或选择快照"}
          >
            <Columns2 className="h-3.5 w-3.5" />
            双栏对比
          </button>

          {hasCompare && (
            <button
              type="button"
              onClick={onExitCompare}
              className="ml-1 rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-300 hover:border-rose-400 hover:text-rose-300"
            >
              结束对比
            </button>
          )}
        </div>

        {/* Zoom controls */}
        <div className="pointer-events-auto flex items-center gap-1 rounded-xl border border-slate-800 bg-slate-950/90 px-2 py-1 shadow-lg backdrop-blur">
          <button
            type="button"
            onClick={() => zoomBy(0.8)}
            className="rounded p-1 text-slate-300 hover:bg-slate-800"
            title="放大"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </button>
          <span className="min-w-[44px] text-center font-mono text-[11px] text-slate-300">
            {zoomPct}%
          </span>
          <button
            type="button"
            onClick={() => zoomBy(1.25)}
            className="rounded p-1 text-slate-300 hover:bg-slate-800"
            title="缩小"
          >
            <ZoomOut className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={fitView}
            className="rounded p-1 text-slate-300 hover:bg-slate-800"
            title="适配全板"
          >
            <Maximize2 className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* Compare banner */}
      {hasCompare && compareLabel && (
        <div className="pointer-events-none absolute left-1/2 top-14 z-20 -translate-x-1/2 rounded-full border border-emerald-500/40 bg-slate-950/90 px-3 py-1 text-[11px] font-medium text-emerald-300 shadow">
          {compareLabel}
        </div>
      )}

      {/* Main CAD stage */}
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
            "radial-gradient(circle at 1px 1px, rgba(148,163,184,0.12) 1px, transparent 0)",
          backgroundSize: "24px 24px",
        }}
      >
        {!primaryGeom ? (
          <div className="flex h-full flex-col items-center justify-center gap-2 text-slate-400">
            <Crosshair className="h-8 w-8 text-amber-400/70" />
            <p className="text-sm font-medium">
              {loading ? "正在解析 .eprj3 几何与体检数据..." : "请在左上角选择工程或拖入 .epro2 文件"}
            </p>
          </div>
        ) : effectiveMode === "side-by-side" && compareBefore && compareAfter ? (
          <div className="grid h-full w-full grid-cols-2 divide-x divide-slate-800">
            <div className="relative h-full w-full">
              <div className="pointer-events-none absolute left-3 bottom-12 z-10 rounded bg-slate-900/90 px-2 py-0.5 text-[11px] font-semibold text-rose-300">
                Before（改造前）
              </div>
              <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
                <BoardSvgContent
                  geom={compareBefore}
                  viewBox={viewBox}
                  layers={layers}
                  activeModule={activeModule}
                  selectedOverlay={selectedOverlay}
                  onSelectOverlay={onSelectOverlay}
                  onHoverInfo={setHoverInfo}
                />
              </svg>
            </div>
            <div className="relative h-full w-full">
              <div className="pointer-events-none absolute left-3 bottom-12 z-10 rounded bg-slate-900/90 px-2 py-0.5 text-[11px] font-semibold text-emerald-300">
                After（改造后）
              </div>
              <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
                <BoardSvgContent
                  geom={compareAfter}
                  viewBox={viewBox}
                  layers={layers}
                  activeModule={activeModule}
                  selectedOverlay={selectedOverlay}
                  onSelectOverlay={onSelectOverlay}
                  onHoverInfo={setHoverInfo}
                  diffMeta={diffMeta}
                  showDiffHighlights
                />
              </svg>
            </div>
          </div>
        ) : effectiveMode === "split" && compareBefore && compareAfter ? (
          <div className="relative h-full w-full">
            {/* Base After layer */}
            <svg className="absolute inset-0 h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
              <BoardSvgContent
                geom={compareAfter}
                viewBox={viewBox}
                layers={layers}
                activeModule={activeModule}
                selectedOverlay={selectedOverlay}
                onSelectOverlay={onSelectOverlay}
                onHoverInfo={setHoverInfo}
                diffMeta={diffMeta}
                showDiffHighlights
              />
            </svg>
            {/* Clipped Before layer */}
            <div
              className="pointer-events-none absolute inset-0"
              style={{ clipPath: `inset(0 ${100 - splitPct}% 0 0)` }}
            >
              <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
                <BoardSvgContent
                  geom={compareBefore}
                  viewBox={viewBox}
                  layers={layers}
                  activeModule={activeModule}
                  selectedOverlay={selectedOverlay}
                  onSelectOverlay={onSelectOverlay}
                  onHoverInfo={setHoverInfo}
                />
              </svg>
            </div>
            {/* Labels */}
            <div className="pointer-events-none absolute bottom-12 left-3 rounded bg-slate-950/90 px-2 py-0.5 text-[11px] font-semibold text-rose-300">
              Before（改造前）
            </div>
            <div className="pointer-events-none absolute bottom-12 right-3 rounded bg-slate-950/90 px-2 py-0.5 text-[11px] font-semibold text-emerald-300">
              After（改造后）
            </div>
            {/* Draggable divider */}
            <div
              role="separator"
              aria-orientation="vertical"
              onMouseDown={(e) => {
                e.stopPropagation();
                setDraggingSplit(true);
              }}
              style={{ left: `${splitPct}%` }}
              className="absolute inset-y-0 z-10 w-0.5 -translate-x-1/2 cursor-ew-resize bg-emerald-400 shadow-[0_0_12px_rgba(52,211,153,0.8)]"
            >
              <div className="absolute top-1/2 left-1/2 flex h-8 w-8 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border border-emerald-300 bg-slate-950 text-emerald-300 shadow-lg">
                <MoveHorizontal className="h-4 w-4" />
              </div>
            </div>
          </div>
        ) : (
          <svg className="h-full w-full" viewBox={vbStr} preserveAspectRatio="xMidYMid meet">
            <BoardSvgContent
              geom={primaryGeom}
              viewBox={viewBox}
              layers={layers}
              activeModule={activeModule}
              selectedOverlay={selectedOverlay}
              onSelectOverlay={onSelectOverlay}
              onHoverInfo={setHoverInfo}
            />
          </svg>
        )}
      </div>

      {/* Bottom HUD status bar */}
      <footer className="flex h-8 shrink-0 items-center justify-between border-t border-slate-800/90 bg-slate-950/95 px-3 text-[11px] text-slate-400">
        <div className="flex items-center gap-3 truncate">
          {hoverInfo ? (
            <span className="truncate font-medium text-amber-300">{hoverInfo}</span>
          ) : (
            <span className="truncate">
              {primaryGeom
                ? `${primaryGeom.pcb_title} · ${primaryGeom.stats.components} 器件 · ${primaryGeom.stats.tracks} 走线 · ${primaryGeom.stats.vias} 过孔`
                : "就绪"}
            </span>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-3 font-mono text-[11px]">
          {cursorCoord ? (
            <span>
              X:{cursorCoord.x.toFixed(1)} Y:{cursorCoord.y.toFixed(1)} mil (
              {(cursorCoord.x * 0.0254).toFixed(2)}, {(cursorCoord.y * 0.0254).toFixed(2)} mm)
            </span>
          ) : (
            <span>滚轮缩放 · 左键拖拽</span>
          )}
        </div>
      </footer>
    </section>
  );
};

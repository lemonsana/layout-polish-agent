import type { OverlayItem, StudioDesignatorSilk, StudioGeometry, StudioPad, StudioTrack, StudioVia } from "../types/studio";

export interface PickHit {
  label: string;
  overlay?: OverlayItem;
}

interface GridEntry<T> {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  item: T;
}

class UniformGrid2D<T> {
  private readonly invCell: number;
  private readonly cells = new Map<string, GridEntry<T>[]>();

  constructor(cellSize = 120) {
    this.invCell = 1 / cellSize;
  }

  insert(x1: number, y1: number, x2: number, y2: number, item: T): void {
    const entry: GridEntry<T> = { x1, y1, x2, y2, item };
    const cx1 = Math.floor(x1 * this.invCell);
    const cy1 = Math.floor(y1 * this.invCell);
    const cx2 = Math.floor(x2 * this.invCell);
    const cy2 = Math.floor(y2 * this.invCell);
    // Avoid huge tracks spanning too many cells from bloating memory
    if ((cx2 - cx1 + 1) * (cy2 - cy1 + 1) > 64) {
      const b = this.cells.get("__big__") || [];
      b.push(entry);
      this.cells.set("__big__", b);
      return;
    }
    for (let gx = cx1; gx <= cx2; gx++) {
      for (let gy = cy1; gy <= cy2; gy++) {
        const key = `${gx},${gy}`;
        let b = this.cells.get(key);
        if (!b) {
          b = [];
          this.cells.set(key, b);
        }
        b.push(entry);
      }
    }
  }

  queryPoint(x: number, y: number, tol = 0): T[] {
    const out: T[] = [];
    const seen = new Set<T>();
    const cx1 = Math.floor((x - tol) * this.invCell);
    const cy1 = Math.floor((y - tol) * this.invCell);
    const cx2 = Math.floor((x + tol) * this.invCell);
    const cy2 = Math.floor((y + tol) * this.invCell);
    const scan = (b: GridEntry<T>[] | undefined) => {
      if (!b) return;
      for (let i = 0; i < b.length; i++) {
        const e = b[i];
        if (x >= e.x1 - tol && x <= e.x2 + tol && y >= e.y1 - tol && y <= e.y2 + tol) {
          if (!seen.has(e.item)) {
            seen.add(e.item);
            out.push(e.item);
          }
        }
      }
    };
    for (let gx = cx1; gx <= cx2; gx++) {
      for (let gy = cy1; gy <= cy2; gy++) {
        scan(this.cells.get(`${gx},${gy}`));
      }
    }
    scan(this.cells.get("__big__"));
    return out;
  }
}

function pointToSegDist(px: number, py: number, x1: number, y1: number, x2: number, y2: number): number {
  const dx = x2 - x1;
  const dy = y2 - y1;
  const lenSq = dx * dx + dy * dy;
  if (lenSq <= 1e-6) return Math.hypot(px - x1, py - y1);
  const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / lenSq));
  return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
}

/**
 * What the renderer actually shows; the picker must not report hidden
 * geometry (solo/hidden copper layer, object toggles off). Caller computes
 * `visibleCopperLayers` from the layer panel state. Omitted = all visible.
 */
export interface PickerVisibility {
  visibleCopperLayers?: ReadonlySet<number> | null;
  /** Solo layer id, for silkscreen side visibility (3=top→copper 1, 4=bottom→copper 2),
   * mirroring the renderer's outerVisible rule. */
  soloCopperLayer?: number | null;
  showTracks?: boolean;
  showPads?: boolean;
  showVias?: boolean;
  showSilkscreen?: boolean;
}

export class SpatialPicker {
  private readonly pads = new UniformGrid2D<StudioPad>(120);
  private readonly vias = new UniformGrid2D<StudioVia>(120);
  private readonly tracks = new UniformGrid2D<StudioTrack>(150);
  private readonly silks = new UniformGrid2D<StudioDesignatorSilk>(120);
  private readonly overlays = new UniformGrid2D<OverlayItem>(150);
  private readonly layerLabel: (lid: number) => string;

  constructor(
    geom: StudioGeometry,
    visibleOverlays: OverlayItem[],
    layerLabel: (lid: number) => string,
    visibility?: PickerVisibility
  ) {
    this.layerLabel = layerLabel;
    const visible = visibility?.visibleCopperLayers ?? null;
    const copperVisible = (lid: number) => visible === null || visible.has(lid);
    const anyVisible = (lids: number[]) => lids.some((id) => copperVisible(id));
    const solo = visibility?.soloCopperLayer ?? null;
    const silkSideVisible = (gfxLid: number) =>
      solo === null || solo === (gfxLid === 4 ? 2 : 1);
    if (visibility?.showPads !== false) {
      for (const p of geom.pads) {
        const lids = p.layer_ids && p.layer_ids.length > 0 ? p.layer_ids : [p.layer_id];
        if (!anyVisible(lids)) continue;
        const r = Math.max(p.w, p.h) * 0.5 + 2;
        this.pads.insert(p.x - r, p.y - r, p.x + r, p.y + r, p);
      }
    }
    if (visibility?.showVias !== false) {
      for (const v of geom.vias) {
        const lids = v.layer_ids && v.layer_ids.length > 0 ? v.layer_ids : [1];
        if (!anyVisible(lids)) continue;
        const r = v.d * 0.5 + 2;
        this.vias.insert(v.x - r, v.y - r, v.x + r, v.y + r, v);
      }
    }
    if (visibility?.showTracks !== false) {
      for (const t of geom.tracks) {
        if (!copperVisible(t.layer_id)) continue;
        const hw = t.w * 0.5 + 2;
        this.tracks.insert(
          Math.min(t.x1, t.x2) - hw,
          Math.min(t.y1, t.y2) - hw,
          Math.max(t.x1, t.x2) + hw,
          Math.max(t.y1, t.y2) + hw,
          t
        );
      }
    }
    if (visibility?.showSilkscreen !== false) {
      for (const s of geom.silkscreen.designators) {
        if (!silkSideVisible(s.layer_id)) continue;
        this.silks.insert(s.bbox[0], s.bbox[1], s.bbox[2], s.bbox[3], s);
      }
    }
    for (const o of visibleOverlays) {
      if (o.bbox && o.bbox.length === 4) {
        this.overlays.insert(o.bbox[0] - 8, o.bbox[1] - 8, o.bbox[2] + 8, o.bbox[3] + 8, o);
      } else if (o.x !== null && o.y !== null) {
        this.overlays.insert(o.x - 28, o.y - 28, o.x + 28, o.y + 28, o);
      }
    }
  }

  pick(wx: number, wy: number, unitsPerPx: number): PickHit | null {
    const tol = Math.max(4, unitsPerPx * 8);
    // 1. Overlays take click/hover priority
    const ovHits = this.overlays.queryPoint(wx, wy, tol);
    if (ovHits.length > 0) {
      let best = ovHits[0];
      let bestD = Infinity;
      for (const o of ovHits) {
        const ox = o.x ?? (o.bbox ? (o.bbox[0] + o.bbox[2]) * 0.5 : wx);
        const oy = o.y ?? (o.bbox ? (o.bbox[1] + o.bbox[3]) * 0.5 : wy);
        const d = Math.hypot(wx - ox, wy - oy);
        if (d < bestD) {
          bestD = d;
          best = o;
        }
      }
      return { label: `[${best.module}] ${best.title}`, overlay: best };
    }
    // 2. Pads
    for (const p of this.pads.queryPoint(wx, wy, Math.min(tol, 12))) {
      const dx = wx - p.x;
      const dy = wy - p.y;
      const rad = (-p.angle * Math.PI) / 180;
      const lx = dx * Math.cos(rad) - dy * Math.sin(rad);
      const ly = dx * Math.sin(rad) + dy * Math.cos(rad);
      if (Math.abs(lx) <= p.w * 0.5 + 3 && Math.abs(ly) <= p.h * 0.5 + 3) {
        return { label: `焊盘 ${p.designator}.${p.pad_num} [${p.net || "NC"}] · ${this.layerLabel(p.layer_id)}` };
      }
    }
    // 3. Vias
    for (const v of this.vias.queryPoint(wx, wy, Math.min(tol, 10))) {
      if (Math.hypot(wx - v.x, wy - v.y) <= v.d * 0.5 + 3) {
        return { label: `${v.is_new ? "新增过孔" : "过孔"} [${v.net || "NO_NET"}] Ø${v.d} mil` };
      }
    }
    // 4. Silkscreen
    for (const s of this.silks.queryPoint(wx, wy, 2)) {
      if (wx >= s.bbox[0] && wx <= s.bbox[2] && wy >= s.bbox[1] && wy <= s.bbox[3]) {
        return { label: `丝印 ${s.designator} (${s.angle}° · ${s.font_size} mil)` };
      }
    }
    // 5. Tracks
    for (const t of this.tracks.queryPoint(wx, wy, Math.min(tol, 10))) {
      if (pointToSegDist(wx, wy, t.x1, t.y1, t.x2, t.y2) <= t.w * 0.5 + Math.min(tol, 8)) {
        return { label: `走线 ${t.net || "NO_NET"} · ${this.layerLabel(t.layer_id)} · ${t.w} mil` };
      }
    }
    return null;
  }
}

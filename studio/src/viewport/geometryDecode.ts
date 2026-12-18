import type {
  GeometryBundleResponse,
  StudioArc,
  StudioFootprintOutline,
  StudioGeometry,
  StudioKeepout,
  StudioPour,
  StudioPourSpoke,
  StudioTrack,
} from "../types/studio";

const LPGB_MAGIC = "LPGB";

interface BinPolyRef {
  0: number;
  1: number;
}

interface GeomBinMeta {
  outlines?: BinPolyRef[];
  cutouts?: BinPolyRef[];
  keepouts?: Array<{ layer_id: number; prohibit_types: string[]; polygons: BinPolyRef[] }>;
  pours?: Array<{ layer_id: number; net: string; outer: BinPolyRef; holes: BinPolyRef[] }>;
  pour_spokes?: Array<[number, string, number, number, number]>;
  tracks?: {
    offset: number;
    count: number;
    stride: number;
    nets: string[];
    ids: string[];
  };
  arcs?: Array<{
    id: string;
    net: string;
    layer_id: number;
    x1: number;
    y1: number;
    x2: number;
    y2: number;
    angle: number;
    w: number;
    length: number;
    pts: BinPolyRef;
  }>;
  footprint_outlines?: Array<[string, number, number, number, number, number]>;
}

function readPoly(floats: Float32Array, ref: BinPolyRef): [number, number][] {
  const off = ref[0];
  const cnt = ref[1];
  const pts: [number, number][] = new Array(cnt);
  for (let i = 0; i < cnt; i++) {
    const idx = off + i * 2;
    pts[i] = [floats[idx], floats[idx + 1]];
  }
  return pts;
}

function hydrateGeometry(raw: StudioGeometry & { _bin?: GeomBinMeta }, floats: Float32Array): StudioGeometry {
  const bin = raw._bin;
  if (!bin) return raw;
  delete raw._bin;

  if (bin.outlines) {
    raw.outlines = bin.outlines.map((r) => readPoly(floats, r));
  }
  if (bin.cutouts) {
    raw.cutouts = bin.cutouts.map((r) => readPoly(floats, r));
  }
  if (bin.keepouts) {
    const kos: StudioKeepout[] = bin.keepouts.map((k) => ({
      layer_id: k.layer_id,
      prohibit_types: k.prohibit_types,
      polygons: k.polygons.map((r) => readPoly(floats, r)),
    }));
    raw.keepouts = kos;
  }
  if (bin.pours) {
    const pours: StudioPour[] = bin.pours.map((p) => ({
      layer_id: p.layer_id,
      net: p.net,
      outer: readPoly(floats, p.outer),
      holes: p.holes.map((h) => readPoly(floats, h)),
    }));
    raw.pours = pours;
  }
  if (bin.pour_spokes) {
    const spokes: StudioPourSpoke[] = bin.pour_spokes.map((s) => ({
      layer_id: s[0],
      net: s[1],
      w: s[2],
      points: readPoly(floats, [s[3], s[4]]),
    }));
    raw.pour_spokes = spokes;
  }
  if (bin.tracks) {
    const { offset, count, stride, nets, ids } = bin.tracks;
    const tracks: StudioTrack[] = new Array(count);
    for (let i = 0; i < count; i++) {
      const b = offset + i * stride;
      const flags = floats[b + 7] | 0;
      tracks[i] = {
        id: ids[i] || "",
        net: nets[floats[b + 6] | 0] || "",
        layer_id: floats[b + 5] | 0,
        x1: floats[b],
        y1: floats[b + 1],
        x2: floats[b + 2],
        y2: floats[b + 3],
        w: floats[b + 4],
        locked: (flags & 1) !== 0,
        is_modified: (flags & 2) !== 0,
        is_new: (flags & 4) !== 0,
      };
    }
    raw.tracks = tracks;
  }
  if (bin.arcs) {
    const arcs: StudioArc[] = bin.arcs.map((a) => ({
      id: a.id,
      net: a.net,
      layer_id: a.layer_id,
      x1: a.x1,
      y1: a.y1,
      x2: a.x2,
      y2: a.y2,
      angle: a.angle,
      w: a.w,
      length: a.length,
      points: readPoly(floats, a.pts),
    }));
    raw.arcs = arcs;
  }
  if (bin.footprint_outlines) {
    const fps: StudioFootprintOutline[] = bin.footprint_outlines.map((g) => ({
      designator: g[0],
      layer_id: g[1],
      closed: g[2] !== 0,
      w: g[3],
      points: readPoly(floats, [g[4], g[5]]),
    }));
    raw.footprint_outlines = fps;
  }
  return raw;
}

/** Decode an `LPGB` v1 ArrayBuffer into a standard `GeometryBundleResponse`. */
export function decodeGeometryBundleBin(buffer: ArrayBuffer): GeometryBundleResponse {
  if (buffer.byteLength < 12) {
    throw new Error("LPGB 缓冲区过短");
  }
  const magic = String.fromCharCode(...new Uint8Array(buffer, 0, 4));
  if (magic !== LPGB_MAGIC) {
    throw new Error(`无效的 LPGB 魔数: ${magic}`);
  }
  const view = new DataView(buffer);
  const version = view.getUint32(4, true);
  if (version !== 1) {
    throw new Error(`不支持的 LPGB 版本: ${version}`);
  }
  const metaLen = view.getUint32(8, true);
  const metaEnd = 12 + metaLen;
  const alignedStart = (metaEnd + 3) & ~3;
  if (alignedStart > buffer.byteLength) {
    throw new Error("LPGB 元数据越界");
  }
  const decoder = new TextDecoder("utf-8");
  const jsonText = decoder.decode(new Uint8Array(buffer, 12, metaLen));
  const bundle = JSON.parse(jsonText) as GeometryBundleResponse;
  const floatCount = Math.floor((buffer.byteLength - alignedStart) / 4);
  const floats = floatCount > 0 ? new Float32Array(buffer, alignedStart, floatCount) : new Float32Array(0);
  if (bundle.geometry) {
    bundle.geometry = hydrateGeometry(bundle.geometry as StudioGeometry & { _bin?: GeomBinMeta }, floats);
  }
  if (bundle.compare_geometry) {
    bundle.compare_geometry = hydrateGeometry(
      bundle.compare_geometry as StudioGeometry & { _bin?: GeomBinMeta },
      floats
    );
  }
  return bundle;
}

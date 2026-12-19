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
const LPGB_VERSION = 1;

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

// Strict validation: a truncated/corrupt LPGB payload must throw here so the
// caller can fall back to the JSON endpoint, never silently yield undefined /
// NaN coordinates that render as wrong geometry (stage-4 audit P1).

function fail(what: string): never {
  throw new Error(`LPGB 解码失败: ${what}`);
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function checkInt(v: unknown, what: string): number {
  if (typeof v !== "number" || !Number.isInteger(v) || v < 0) {
    fail(`${what} 不是非负整数: ${String(v)}`);
  }
  return v as number;
}

function checkFinite(v: unknown, what: string): number {
  if (typeof v !== "number" || !Number.isFinite(v)) {
    fail(`${what} 不是有限数: ${String(v)}`);
  }
  return v as number;
}

function checkArray<T>(v: unknown, what: string): T[] {
  if (!Array.isArray(v)) fail(`${what} 不是数组`);
  return v as T[];
}

/** Validate a [floatOffset, pointCount] ref against the payload length. */
function checkPolyRef(floats: Float32Array, ref: unknown, what: string): [number, number] {
  if (!Array.isArray(ref) || ref.length < 2) fail(`${what} 引用畸形`);
  const off = checkInt(ref[0], `${what} offset`);
  const cnt = checkInt(ref[1], `${what} count`);
  // cnt*2 / off+... in JS doubles cannot wrap (unlike 32-bit bitwise math),
  // so an oversized ref simply fails this comparison.
  if (off + cnt * 2 > floats.length) {
    fail(`${what} 越界/载荷截断: 需要 ${off + cnt * 2} floats，载荷仅 ${floats.length}`);
  }
  return [off, cnt];
}

function readPoly(floats: Float32Array, ref: unknown, what: string): [number, number][] {
  const [off, cnt] = checkPolyRef(floats, ref, what);
  const pts: [number, number][] = new Array(cnt);
  for (let i = 0; i < cnt; i++) {
    const idx = off + i * 2;
    const x = floats[idx];
    const y = floats[idx + 1];
    if (!Number.isFinite(x) || !Number.isFinite(y)) {
      fail(`${what}[${i}] 坐标非有限数 (${x}, ${y})`);
    }
    pts[i] = [x, y];
  }
  return pts;
}

function hydrateGeometry(raw: StudioGeometry & { _bin?: GeomBinMeta }, floats: Float32Array): StudioGeometry {
  const bin = raw._bin;
  if (bin === undefined || bin === null) return raw;
  if (!isRecord(bin)) fail("_bin 元数据畸形");
  delete raw._bin;

  if (bin.outlines !== undefined) {
    raw.outlines = checkArray(bin.outlines, "outlines").map((r, i) => readPoly(floats, r, `outlines[${i}]`));
  }
  if (bin.cutouts !== undefined) {
    raw.cutouts = checkArray(bin.cutouts, "cutouts").map((r, i) => readPoly(floats, r, `cutouts[${i}]`));
  }
  if (bin.keepouts !== undefined) {
    const kos: StudioKeepout[] = checkArray<NonNullable<GeomBinMeta["keepouts"]>[number]>(bin.keepouts, "keepouts").map((k, i) => {
      if (!isRecord(k)) fail(`keepouts[${i}] 畸形`);
      return {
        layer_id: checkFinite(k.layer_id, `keepouts[${i}].layer_id`),
        prohibit_types: checkArray<string>(k.prohibit_types ?? [], `keepouts[${i}].prohibit_types`),
        polygons: checkArray(k.polygons, `keepouts[${i}].polygons`).map((r, j) =>
          readPoly(floats, r, `keepouts[${i}].polygons[${j}]`)
        ),
      };
    });
    raw.keepouts = kos;
  }
  if (bin.pours !== undefined) {
    const pours: StudioPour[] = checkArray<NonNullable<GeomBinMeta["pours"]>[number]>(bin.pours, "pours").map((p, i) => {
      if (!isRecord(p)) fail(`pours[${i}] 畸形`);
      return {
        layer_id: checkFinite(p.layer_id, `pours[${i}].layer_id`),
        net: typeof p.net === "string" ? p.net : fail(`pours[${i}].net 不是字符串`),
        outer: readPoly(floats, p.outer, `pours[${i}].outer`),
        holes: checkArray(p.holes ?? [], `pours[${i}].holes`).map((h, j) =>
          readPoly(floats, h, `pours[${i}].holes[${j}]`)
        ),
      };
    });
    raw.pours = pours;
  }
  if (bin.pour_spokes !== undefined) {
    const spokes: StudioPourSpoke[] = checkArray<unknown[]>(bin.pour_spokes, "pour_spokes").map((s, i) => {
      if (!Array.isArray(s) || s.length < 5) fail(`pour_spokes[${i}] 畸形`);
      return {
        layer_id: checkFinite(s[0], `pour_spokes[${i}].layer_id`),
        net: typeof s[1] === "string" ? s[1] : fail(`pour_spokes[${i}].net 不是字符串`),
        w: checkFinite(s[2], `pour_spokes[${i}].w`),
        points: readPoly(floats, [s[3], s[4]], `pour_spokes[${i}].points`),
      };
    });
    raw.pour_spokes = spokes;
  }
  if (bin.tracks !== undefined) {
    const t = bin.tracks;
    if (!isRecord(t)) fail("tracks 元数据畸形");
    const offset = checkInt(t.offset, "tracks.offset");
    const count = checkInt(t.count, "tracks.count");
    const stride = checkInt(t.stride, "tracks.stride");
    if (stride < 8) fail(`tracks.stride=${stride} 小于 v1 记录宽度 8`);
    if (offset + count * stride > floats.length) {
      fail(
        `tracks 越界/载荷截断: 需要 ${offset + count * stride} floats，载荷仅 ${floats.length}`
      );
    }
    const nets = checkArray<string>(t.nets, "tracks.nets");
    const ids = checkArray<string>(t.ids, "tracks.ids");
    const tracks: StudioTrack[] = new Array(count);
    for (let i = 0; i < count; i++) {
      const b = offset + i * stride;
      for (let k = 0; k < 8; k++) {
        if (!Number.isFinite(floats[b + k])) fail(`tracks[${i}] 字段 ${k} 非有限数`);
      }
      const netIdx = floats[b + 6];
      if (!Number.isInteger(netIdx) || netIdx < 0 || netIdx >= nets.length) {
        fail(`tracks[${i}] net 索引 ${netIdx} 越界 (nets=${nets.length})`);
      }
      const flags = floats[b + 7] | 0;
      tracks[i] = {
        id: typeof ids[i] === "string" ? ids[i] : "",
        net: nets[netIdx],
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
  if (bin.arcs !== undefined) {
    const arcs: StudioArc[] = checkArray<NonNullable<GeomBinMeta["arcs"]>[number]>(bin.arcs, "arcs").map((a, i) => {
      if (!isRecord(a)) fail(`arcs[${i}] 畸形`);
      return {
        id: typeof a.id === "string" ? a.id : "",
        net: typeof a.net === "string" ? a.net : fail(`arcs[${i}].net 不是字符串`),
        layer_id: checkFinite(a.layer_id, `arcs[${i}].layer_id`),
        x1: checkFinite(a.x1, `arcs[${i}].x1`),
        y1: checkFinite(a.y1, `arcs[${i}].y1`),
        x2: checkFinite(a.x2, `arcs[${i}].x2`),
        y2: checkFinite(a.y2, `arcs[${i}].y2`),
        angle: checkFinite(a.angle, `arcs[${i}].angle`),
        w: checkFinite(a.w, `arcs[${i}].w`),
        length: checkFinite(a.length, `arcs[${i}].length`),
        points: readPoly(floats, a.pts, `arcs[${i}].pts`),
      };
    });
    raw.arcs = arcs;
  }
  if (bin.footprint_outlines !== undefined) {
    const fps: StudioFootprintOutline[] = checkArray<unknown[]>(
      bin.footprint_outlines,
      "footprint_outlines"
    ).map((g, i) => {
      if (!Array.isArray(g) || g.length < 6) fail(`footprint_outlines[${i}] 畸形`);
      return {
        designator: typeof g[0] === "string" ? g[0] : "",
        layer_id: checkFinite(g[1], `footprint_outlines[${i}].layer_id`),
        closed: g[2] !== 0,
        w: checkFinite(g[3], `footprint_outlines[${i}].w`),
        points: readPoly(floats, [g[4], g[5]], `footprint_outlines[${i}].points`),
      };
    });
    raw.footprint_outlines = fps;
  }
  return raw;
}

/**
 * Decode an `LPGB` v1 ArrayBuffer into a standard `GeometryBundleResponse`.
 * Throws on any structural problem (bad magic/version, metaLen overflow,
 * truncated or out-of-bounds float payload, corrupt JSON header) so callers
 * can fall back to the JSON geometry endpoint instead of drawing garbage.
 */
export function decodeGeometryBundleBin(buffer: ArrayBuffer): GeometryBundleResponse {
  if (buffer.byteLength < 12) {
    fail(`缓冲区过短 (${buffer.byteLength} bytes)`);
  }
  const magic = String.fromCharCode(...new Uint8Array(buffer, 0, 4));
  if (magic !== LPGB_MAGIC) {
    fail(`无效的魔数: ${magic}`);
  }
  const view = new DataView(buffer);
  const version = view.getUint32(4, true);
  if (version !== LPGB_VERSION) {
    fail(`不支持的版本: ${version} (本前端仅支持 v${LPGB_VERSION})`);
  }
  const metaLen = view.getUint32(8, true);
  // Compare before adding: 12 + 0xffffffff with 32-bit bitwise alignment used
  // to wrap around and bypass the bounds check (stage-4 audit). JS doubles
  // hold these values exactly, so plain arithmetic is safe here.
  if (metaLen > buffer.byteLength - 12) {
    fail(`元数据长度 ${metaLen} 超出缓冲区 ${buffer.byteLength} bytes`);
  }
  const metaEnd = 12 + metaLen;
  const alignedStart = metaEnd + ((4 - (metaEnd % 4)) % 4);
  if (alignedStart > buffer.byteLength) {
    fail("元数据对齐填充被截断");
  }
  const payloadBytes = buffer.byteLength - alignedStart;
  if (payloadBytes % 4 !== 0) {
    fail(`float 载荷被截断: ${payloadBytes} bytes 不是 4 的倍数`);
  }
  let jsonText: string;
  try {
    jsonText = new TextDecoder("utf-8", { fatal: true }).decode(new Uint8Array(buffer, 12, metaLen));
  } catch {
    fail("元数据不是合法 UTF-8");
  }
  let bundle: GeometryBundleResponse;
  try {
    bundle = JSON.parse(jsonText!) as GeometryBundleResponse;
  } catch (e) {
    fail(`元数据 JSON 损坏: ${e instanceof Error ? e.message : String(e)}`);
  }
  if (!isRecord(bundle)) fail("元数据根节点不是对象");
  const floatCount = payloadBytes / 4;
  const floats = floatCount > 0 ? new Float32Array(buffer, alignedStart, floatCount) : new Float32Array(0);
  if (bundle!.geometry !== undefined && bundle!.geometry !== null) {
    if (!isRecord(bundle!.geometry)) fail("geometry 不是对象");
    bundle!.geometry = hydrateGeometry(bundle!.geometry as StudioGeometry & { _bin?: GeomBinMeta }, floats);
  }
  if (bundle!.compare_geometry !== undefined && bundle!.compare_geometry !== null) {
    if (!isRecord(bundle!.compare_geometry)) fail("compare_geometry 不是对象");
    bundle!.compare_geometry = hydrateGeometry(
      bundle!.compare_geometry as StudioGeometry & { _bin?: GeomBinMeta },
      floats
    );
  }
  return bundle!;
}

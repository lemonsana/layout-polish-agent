/**
 * WebGL2 GPU PCB Renderer (+ automatic Canvas 2D fallback) for LayoutPolish Studio.
 * Zero external dependencies. Draws 100k+ tracks, pads, vias, and triangulated
 * copper pours with holes in a handful of instanced draw calls at 60-120 FPS.
 */

import { copperColorMap, copperLayerColor } from "../lib/copperLayers";
import type {
  DiffMeta,
  LayerVisibility,
  ModuleId,
  OverlayItem,
  StitchingEvent,
  StudioCopperLayer,
  StudioGeometry,
} from "../types/studio";
import { triangulatePolygonWithHoles } from "./triangulate";

export interface ViewBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface RenderParams {
  vb: ViewBox;
  paneX: number;
  paneY: number;
  paneW: number;
  paneH: number;
  mirrored: boolean;
  mirrorCx: number;
  layers: LayerVisibility;
  activeModule: ModuleId;
  selectedOverlay: OverlayItem | null;
  pourOpacityOverride?: number;
  hideSilk?: boolean;
  scissor?: [number, number, number, number]; // CSS px relative to canvas top-left: [x, y, w, h]
}

function hexToRgba(hex: string, alpha: number): [number, number, number, number] {
  const h = hex.replace("#", "");
  const full = h.length === 3 ? h[0] + h[0] + h[1] + h[1] + h[2] + h[2] : h;
  const n = parseInt(full, 16);
  if (!Number.isFinite(n)) return [0.6, 0.7, 0.8, alpha];
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255, alpha];
}

function pourHexColor(net: string, fallback: string): string {
  const up = (net || "").toUpperCase();
  if (up === "AGND" || up === "GNDA" || up === "VSSA") return "#0ea5e9";
  if (up === "DGND" || up === "GNDD" || up === "VSSD") return "#3b82f6";
  if (up === "PGND" || up === "GNDP") return "#f97316";
  return fallback;
}

function meetViewBox(vb: ViewBox, paneW: number, paneH: number): ViewBox {
  const aspect = Math.max(1, paneW) / Math.max(1, paneH);
  const vbAspect = vb.w / Math.max(1e-6, vb.h);
  if (aspect > vbAspect) {
    const nw = vb.h * aspect;
    return { x: vb.x - (nw - vb.w) * 0.5, y: vb.y, w: nw, h: vb.h };
  }
  const nh = vb.w / aspect;
  return { x: vb.x, y: vb.y - (nh - vb.h) * 0.5, w: vb.w, h: nh };
}

function compileShader(gl: WebGL2RenderingContext, type: number, src: string): WebGLShader {
  const sh = gl.createShader(type);
  if (!sh) throw new Error("WebGL2 createShader failed");
  gl.shaderSource(sh, src);
  gl.compileShader(sh);
  if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
    const log = gl.getShaderInfoLog(sh) || "unknown shader error";
    gl.deleteShader(sh);
    throw new Error(log);
  }
  return sh;
}

function createProgram(gl: WebGL2RenderingContext, vsSrc: string, fsSrc: string): WebGLProgram {
  const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
  const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
  const prog = gl.createProgram();
  if (!prog) throw new Error("WebGL2 createProgram failed");
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  gl.deleteShader(vs);
  gl.deleteShader(fs);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    const log = gl.getProgramInfoLog(prog) || "unknown link error";
    gl.deleteProgram(prog);
    throw new Error(log);
  }
  return prog;
}

// ---- GLSL ES 3.00 Shaders -------------------------------------------------

const TRI_VS = `#version 300 es
precision highp float;
layout(location = 0) in vec2 a_pos;
uniform vec4 u_vb;
uniform float u_mirror;
uniform float u_mirrorCx;
void main() {
  vec2 sp = vec2(a_pos.x, -a_pos.y);
  if (u_mirror > 0.5) sp.x = 2.0 * u_mirrorCx - sp.x;
  float nx = (sp.x - u_vb.x) / u_vb.z * 2.0 - 1.0;
  float ny = 1.0 - (sp.y - u_vb.y) / u_vb.w * 2.0;
  gl_Position = vec4(nx, ny, 0.0, 1.0);
}`;

const TRI_FS = `#version 300 es
precision highp float;
uniform vec4 u_color;
out vec4 outColor;
void main() {
  outColor = u_color;
}`;

// Instanced capsule / butt-cap line segment shader
// Per-instance: a_seg = (x1, y1, x2, y2), a_meta = (width, flags), a_color = rgba
// flags bit0: 0 = round cap, 1 = butt cap
const SEG_VS = `#version 300 es
precision highp float;
layout(location = 0) in vec2 a_quad;     // x in [0,1], y in [-1,1]
layout(location = 1) in vec4 a_seg;      // x1, y1, x2, y2 (PCB Y-up)
layout(location = 2) in vec2 a_meta;     // width, capMode (0=round, 1=butt)
layout(location = 3) in vec4 a_color;    // rgba
layout(location = 4) in float a_netIdx;  // 0 = never focus-highlighted, else net index+1
uniform vec4 u_vb;
uniform float u_mirror;
uniform float u_mirrorCx;
uniform float u_minPxWidth;
uniform float u_unitsPerPx;
uniform vec2 u_focusNet;                 // focused net indices, -1 = none
uniform vec4 u_focusColor0;
uniform vec4 u_focusColor1;
out vec2 v_local;
out float v_len;
out float v_halfW;
out float v_butt;
out vec4 v_color;
void main() {
  vec2 p1 = a_seg.xy;
  vec2 p2 = a_seg.zw;
  vec2 d = p2 - p1;
  float len = length(d);
  vec2 dir = len > 1e-4 ? d / len : vec2(1.0, 0.0);
  vec2 nrm = vec2(-dir.y, dir.x);
  float w = max(a_meta.x, u_minPxWidth * u_unitsPerPx);
  float hw = w * 0.5;
  float ext = a_meta.y > 0.5 ? 0.0 : hw;
  float along = mix(-ext, len + ext, a_quad.x);
  float across = a_quad.y * (hw + u_unitsPerPx * 0.75);
  vec2 wp = p1 + dir * along + nrm * across;
  vec2 sp = vec2(wp.x, -wp.y);
  if (u_mirror > 0.5) sp.x = 2.0 * u_mirrorCx - sp.x;
  float nx = (sp.x - u_vb.x) / u_vb.z * 2.0 - 1.0;
  float ny = 1.0 - (sp.y - u_vb.y) / u_vb.w * 2.0;
  gl_Position = vec4(nx, ny, 0.0, 1.0);
  v_local = vec2(along, across);
  v_len = len;
  v_halfW = hw;
  v_butt = a_meta.y;
  vec4 col = a_color;
  if (a_netIdx > 0.5 && a_netIdx == u_focusNet.x) col = vec4(u_focusColor0.rgb, a_color.a);
  else if (a_netIdx > 0.5 && a_netIdx == u_focusNet.y) col = vec4(u_focusColor1.rgb, a_color.a);
  v_color = col;
}`;

const SEG_FS = `#version 300 es
precision highp float;
in vec2 v_local;
in float v_len;
in float v_halfW;
in float v_butt;
in vec4 v_color;
uniform float u_unitsPerPx;
out vec4 outColor;
void main() {
  float dist;
  if (v_butt > 0.5) {
    dist = abs(v_local.y) - v_halfW;
  } else {
    float cx = clamp(v_local.x, 0.0, v_len);
    dist = length(vec2(v_local.x - cx, v_local.y)) - v_halfW;
  }
  float aa = max(u_unitsPerPx * 0.75, 1e-4);
  float cov = clamp(0.5 - dist / aa, 0.0, 1.0);
  if (cov <= 0.004) discard;
  outColor = vec4(v_color.rgb, v_color.a * cov);
}`;

// Instanced Pad SDF shader (rect / roundrect / circle / oval + rotation + inner hole)
// a_posRot = (x, y, w, h)
// a_extra  = (angleDeg, holeW, holeH, shapeCode: 0=rect, 1=roundrect, 2=circle/oval)
// a_color  = rgba
const PAD_VS = `#version 300 es
precision highp float;
layout(location = 0) in vec2 a_quad;     // [-1, 1]
layout(location = 1) in vec4 a_posRot;   // x, y, w, h
layout(location = 2) in vec4 a_extra;    // angleDeg, holeW, holeH, shapeCode
layout(location = 3) in vec4 a_color;
layout(location = 4) in float a_netIdx;  // 0 = never focus-highlighted, else net index+1
uniform vec4 u_vb;
uniform float u_mirror;
uniform float u_mirrorCx;
uniform float u_unitsPerPx;
uniform vec2 u_focusNet;
uniform vec4 u_focusColor0;
uniform vec4 u_focusColor1;
out vec2 v_local;
out vec2 v_half;
out vec2 v_holeHalf;
out float v_shape;
out vec4 v_color;
void main() {
  float aaPad = u_unitsPerPx * 1.2;
  vec2 halfSize = max(a_posRot.zw * 0.5, vec2(0.5));
  vec2 ext = halfSize + vec2(aaPad);
  vec2 lp = a_quad * ext;
  float rad = radians(a_extra.x);
  float c = cos(rad);
  float s = sin(rad);
  vec2 wp = a_posRot.xy + vec2(lp.x * c - lp.y * s, lp.x * s + lp.y * c);
  vec2 sp = vec2(wp.x, -wp.y);
  if (u_mirror > 0.5) sp.x = 2.0 * u_mirrorCx - sp.x;
  float nx = (sp.x - u_vb.x) / u_vb.z * 2.0 - 1.0;
  float ny = 1.0 - (sp.y - u_vb.y) / u_vb.w * 2.0;
  gl_Position = vec4(nx, ny, 0.0, 1.0);
  v_local = lp;
  v_half = halfSize;
  v_holeHalf = a_extra.yz * 0.5;
  v_shape = a_extra.w;
  vec4 col = a_color;
  if (a_netIdx > 0.5 && a_netIdx == u_focusNet.x) col = vec4(u_focusColor0.rgb, a_color.a);
  else if (a_netIdx > 0.5 && a_netIdx == u_focusNet.y) col = vec4(u_focusColor1.rgb, a_color.a);
  v_color = col;
}`;

const PAD_FS = `#version 300 es
precision highp float;
in vec2 v_local;
in vec2 v_half;
in vec2 v_holeHalf;
in float v_shape;
in vec4 v_color;
uniform float u_unitsPerPx;
out vec4 outColor;
void main() {
  float dist;
  if (v_shape > 1.5) {
    // ellipse / circle SDF approx
    vec2 q = v_local / max(v_half, vec2(1e-3));
    float k0 = length(q);
    float k1 = length(q / max(v_half, vec2(1e-3)));
    dist = k1 > 1e-6 ? k0 * (k0 - 1.0) / k1 : -min(v_half.x, v_half.y);
  } else {
    float r = v_shape > 0.5 ? min(v_half.x, v_half.y) * 0.5 : min(v_half.x, v_half.y) * 0.16;
    vec2 q = abs(v_local) - (v_half - vec2(r));
    dist = length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - r;
  }
  float aa = max(u_unitsPerPx * 0.75, 1e-4);
  float cov = clamp(0.5 - dist / aa, 0.0, 1.0);
  if (cov <= 0.004) discard;
  vec3 col = v_color.rgb;
  float a = v_color.a * cov;
  if (v_holeHalf.x > 0.25 && v_holeHalf.y > 0.25) {
    vec2 hq = v_local / v_holeHalf;
    float hk0 = length(hq);
    float hk1 = length(hq / v_holeHalf);
    float hdist = hk1 > 1e-6 ? hk0 * (hk0 - 1.0) / hk1 : -1.0;
    float hcov = clamp(0.5 - hdist / aa, 0.0, 1.0);
    col = mix(col, vec3(0.027, 0.043, 0.071), hcov);
    a = max(a, hcov);
  }
  outColor = vec4(col, a);
}`;

// ---- GPU Geometry Batch Types --------------------------------------------

interface TriBatch {
  vao: WebGLVertexArrayObject;
  vbo: WebGLBuffer;
  vertCount: number;
  colorHex: string;
  alpha: number;
  layerId?: number;
}

interface SegBatch {
  vao: WebGLVertexArrayObject;
  vbo: WebGLBuffer;
  instanceCount: number;
  layerId?: number;
  isOutline?: boolean;
  isSpoke?: boolean;
  isTrack?: boolean;
  isSilkSide?: number;
  fixedPxMin: number;
}

interface PadBatch {
  vao: WebGLVertexArrayObject;
  vbo: WebGLBuffer;
  instanceCount: number;
  layerIds: number[];
  isVia?: boolean;
}

interface CompiledScene {
  geom: StudioGeometry;
  copperLayers: StudioCopperLayer[];
  outlineTris: TriBatch[];
  outlineStrokes: SegBatch[];
  cutoutTris: TriBatch[];
  cutoutStrokes: SegBatch[];
  keepoutTris: TriBatch[];
  keepoutStrokes: SegBatch[];
  pourTris: TriBatch[];
  pourStrokes: SegBatch[];
  spokes: SegBatch[];
  trackBatches: SegBatch[];
  fpOutlines: SegBatch[];
  padBatches: PadBatch[];
  viaBatches: PadBatch[];
  /** net name -> instance a_netIdx value (index+1); focus highlight is a
   * uniform lookup against this, so selecting a finding never recompiles. */
  netIndex: Map<string, number>;
  disposed: boolean;
}

const triCache = new WeakMap<StudioGeometry, {
  outlines: Float32Array[];
  cutouts: Float32Array[];
  keepouts: Float32Array[];
  pours: Array<{ layer_id: number; net: string; verts: Float32Array }>;
}>();

function getCachedTriangles(geom: StudioGeometry) {
  let hit = triCache.get(geom);
  if (hit) return hit;
  hit = {
    outlines: geom.outlines.map((p) => triangulatePolygonWithHoles(p)),
    cutouts: geom.cutouts.map((p) => triangulatePolygonWithHoles(p)),
    keepouts: geom.keepouts.flatMap((k) => k.polygons.map((p) => triangulatePolygonWithHoles(p))),
    pours: geom.pours.map((pr) => ({
      layer_id: pr.layer_id,
      net: pr.net,
      verts: triangulatePolygonWithHoles(pr.outer, pr.holes),
    })),
  };
  triCache.set(geom, hit);
  return hit;
}

function appendPolyEdges(out: number[], poly: [number, number][], w: number, col: [number, number, number, number], closed = true, capButt = 0, netIdx = 0): void {
  const n = poly.length;
  if (n < 2) return;
  const end = closed ? n : n - 1;
  for (let i = 0; i < end; i++) {
    const a = poly[i];
    const b = poly[(i + 1) % n];
    out.push(a[0], a[1], b[0], b[1], w, capButt, col[0], col[1], col[2], col[3], netIdx);
  }
}

const FOCUS_COLOR0 = hexToRgba("#ffda58", 1.0);
const FOCUS_COLOR1 = hexToRgba("#55e5ff", 1.0);

export interface RendererState {
  isWebGL: boolean;
  /** Non-null when the board cannot be drawn (shader failure on a canvas
   * already bound to WebGL2, context lost, or no 2D fallback either). */
  error: string | null;
  contextLost: boolean;
}

export class WebGLPcbRenderer {
  private readonly canvas: HTMLCanvasElement;
  private gl: WebGL2RenderingContext | null = null;
  private ctx2d: CanvasRenderingContext2D | null = null;
  private triProg: WebGLProgram | null = null;
  private segProg: WebGLProgram | null = null;
  private padProg: WebGLProgram | null = null;
  private segQuadBuf: WebGLBuffer | null = null;
  private padQuadBuf: WebGLBuffer | null = null;
  private scenes = new WeakMap<StudioGeometry, CompiledScene>();
  private triUniforms: Record<string, WebGLUniformLocation | null> = {};
  private segUniforms: Record<string, WebGLUniformLocation | null> = {};
  private padUniforms: Record<string, WebGLUniformLocation | null> = {};
  private allScenes: CompiledScene[] = [];
  private readonly onStateChange?: (state: RendererState) => void;
  isWebGL = false;
  renderError: string | null = null;
  contextLost = false;

  constructor(canvas: HTMLCanvasElement, onStateChange?: (state: RendererState) => void) {
    this.canvas = canvas;
    this.onStateChange = onStateChange;
    canvas.addEventListener("webglcontextlost", this.handleContextLost);
    canvas.addEventListener("webglcontextrestored", this.handleContextRestored);
    let gl: WebGL2RenderingContext | null = null;
    try {
      gl = canvas.getContext("webgl2", {
        alpha: false,
        antialias: true,
        preserveDrawingBuffer: false,
        powerPreference: "high-performance",
      });
    } catch (e) {
      console.warn("WebGL2 getContext 抛错，尝试 Canvas2D 回退:", e);
      gl = null;
    }
    if (gl) {
      // The canvas is now bound to WebGL2 mode: getContext("2d") would
      // return null, so a shader failure here has NO Canvas2D fallback.
      // Surface an explicit error state instead of a silent white screen
      // (stage-4 audit P1); the UI shows renderError as a badge.
      this.gl = gl;
      try {
        this.initGlPrograms(gl);
        this.isWebGL = true;
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e);
        this.isWebGL = false;
        this.renderError =
          `WebGL2 初始化失败（${msg}）。该画布已绑定 WebGL2、无法回退 Canvas2D，` +
          "板图无法显示——请重启 Studio；若反复出现请更新显卡驱动。";
        console.error(this.renderError);
      }
      return;
    }
    // No WebGL2 context was created, so the canvas is still free for 2D.
    this.ctx2d = canvas.getContext("2d");
    this.isWebGL = false;
    if (this.ctx2d) {
      console.warn("WebGL2 不可用，降级 Canvas2D 渲染（保真度与帧率下降）");
    } else {
      this.renderError = "WebGL2 与 Canvas2D 均不可用，板图无法显示——请重启 Studio。";
      console.error(this.renderError);
    }
  }

  private notifyState(): void {
    this.onStateChange?.({
      isWebGL: this.isWebGL,
      error: this.renderError,
      contextLost: this.contextLost,
    });
  }

  private handleContextLost = (e: Event): void => {
    // preventDefault opts in to a later webglcontextrestored event.
    e.preventDefault();
    this.contextLost = true;
    this.renderError =
      "WebGL2 上下文丢失（GPU 重置/驱动崩溃），等待恢复中…若画面长时间不恢复请重启 Studio。";
    console.error(this.renderError);
    this.notifyState();
  };

  private handleContextRestored = (): void => {
    this.contextLost = false;
    // Every GL object from the lost context is invalid; drop scene handles
    // without deleting and rebuild programs/buffers from scratch. Scenes
    // recompile lazily on the next renderPane.
    for (const sc of this.allScenes) sc.disposed = true;
    this.allScenes = [];
    this.scenes = new WeakMap();
    this.triProg = this.segProg = this.padProg = null;
    this.segQuadBuf = this.padQuadBuf = null;
    try {
      if (!this.gl) throw new Error("恢复时无 WebGL2 上下文");
      this.initGlPrograms(this.gl);
      this.isWebGL = true;
      this.renderError = null;
      console.warn("WebGL2 上下文已恢复，场景将重新编译");
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      this.isWebGL = false;
      this.renderError = `WebGL2 上下文恢复失败（${msg}），板图无法显示——请重启 Studio。`;
      console.error(this.renderError);
    }
    this.notifyState();
  };

  private initGlPrograms(gl: WebGL2RenderingContext): void {
    this.triProg = createProgram(gl, TRI_VS, TRI_FS);
    this.segProg = createProgram(gl, SEG_VS, SEG_FS);
    this.padProg = createProgram(gl, PAD_VS, PAD_FS);

    this.triUniforms = {
      u_vb: gl.getUniformLocation(this.triProg, "u_vb"),
      u_mirror: gl.getUniformLocation(this.triProg, "u_mirror"),
      u_mirrorCx: gl.getUniformLocation(this.triProg, "u_mirrorCx"),
      u_color: gl.getUniformLocation(this.triProg, "u_color"),
    };
    this.segUniforms = {
      u_vb: gl.getUniformLocation(this.segProg, "u_vb"),
      u_mirror: gl.getUniformLocation(this.segProg, "u_mirror"),
      u_mirrorCx: gl.getUniformLocation(this.segProg, "u_mirrorCx"),
      u_minPxWidth: gl.getUniformLocation(this.segProg, "u_minPxWidth"),
      u_unitsPerPx: gl.getUniformLocation(this.segProg, "u_unitsPerPx"),
      u_focusNet: gl.getUniformLocation(this.segProg, "u_focusNet"),
      u_focusColor0: gl.getUniformLocation(this.segProg, "u_focusColor0"),
      u_focusColor1: gl.getUniformLocation(this.segProg, "u_focusColor1"),
    };
    this.padUniforms = {
      u_vb: gl.getUniformLocation(this.padProg, "u_vb"),
      u_mirror: gl.getUniformLocation(this.padProg, "u_mirror"),
      u_mirrorCx: gl.getUniformLocation(this.padProg, "u_mirrorCx"),
      u_unitsPerPx: gl.getUniformLocation(this.padProg, "u_unitsPerPx"),
      u_focusNet: gl.getUniformLocation(this.padProg, "u_focusNet"),
      u_focusColor0: gl.getUniformLocation(this.padProg, "u_focusColor0"),
      u_focusColor1: gl.getUniformLocation(this.padProg, "u_focusColor1"),
    };

    this.segQuadBuf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, this.segQuadBuf);
    gl.bufferData(
      gl.ARRAY_BUFFER,
      new Float32Array([0, -1, 1, -1, 0, 1, 0, 1, 1, -1, 1, 1]),
      gl.STATIC_DRAW
    );
    this.padQuadBuf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, this.padQuadBuf);
    gl.bufferData(
      gl.ARRAY_BUFFER,
      new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]),
      gl.STATIC_DRAW
    );
    gl.enable(gl.BLEND);
    gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
  }

  private buildTriBatch(verts: Float32Array, colorHex: string, alpha: number, layerId?: number): TriBatch | null {
    const gl = this.gl;
    if (!gl || verts.length < 6) return null;
    const vao = gl.createVertexArray();
    const vbo = gl.createBuffer();
    if (!vao || !vbo) return null;
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, verts, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    gl.bindVertexArray(null);
    return { vao, vbo, vertCount: verts.length / 2, colorHex, alpha, layerId };
  }

  private buildSegBatch(
    data: number[],
    opts: { layerId?: number; isOutline?: boolean; isSpoke?: boolean; isTrack?: boolean; isSilkSide?: number; fixedPxMin?: number }
  ): SegBatch | null {
    const gl = this.gl;
    if (!gl || data.length < 11 || !this.segQuadBuf) return null;
    const vao = gl.createVertexArray();
    const vbo = gl.createBuffer();
    if (!vao || !vbo) return null;
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.segQuadBuf);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);
    const stride = 11 * 4;
    gl.enableVertexAttribArray(1);
    gl.vertexAttribPointer(1, 4, gl.FLOAT, false, stride, 0);
    gl.vertexAttribDivisor(1, 1);
    gl.enableVertexAttribArray(2);
    gl.vertexAttribPointer(2, 2, gl.FLOAT, false, stride, 16);
    gl.vertexAttribDivisor(2, 1);
    gl.enableVertexAttribArray(3);
    gl.vertexAttribPointer(3, 4, gl.FLOAT, false, stride, 24);
    gl.vertexAttribDivisor(3, 1);
    gl.enableVertexAttribArray(4);
    gl.vertexAttribPointer(4, 1, gl.FLOAT, false, stride, 40);
    gl.vertexAttribDivisor(4, 1);
    gl.bindVertexArray(null);
    return {
      vao,
      vbo,
      instanceCount: data.length / 11,
      fixedPxMin: opts.fixedPxMin ?? 0,
      ...opts,
    };
  }

  private buildPadBatch(data: number[], layerIds: number[], isVia = false): PadBatch | null {
    const gl = this.gl;
    if (!gl || data.length < 13 || !this.padQuadBuf) return null;
    const vao = gl.createVertexArray();
    const vbo = gl.createBuffer();
    if (!vao || !vbo) return null;
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.padQuadBuf);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);
    const stride = 13 * 4;
    gl.enableVertexAttribArray(1);
    gl.vertexAttribPointer(1, 4, gl.FLOAT, false, stride, 0);
    gl.vertexAttribDivisor(1, 1);
    gl.enableVertexAttribArray(2);
    gl.vertexAttribPointer(2, 4, gl.FLOAT, false, stride, 16);
    gl.vertexAttribDivisor(2, 1);
    gl.enableVertexAttribArray(3);
    gl.vertexAttribPointer(3, 4, gl.FLOAT, false, stride, 32);
    gl.vertexAttribDivisor(3, 1);
    gl.enableVertexAttribArray(4);
    gl.vertexAttribPointer(4, 1, gl.FLOAT, false, stride, 48);
    gl.vertexAttribDivisor(4, 1);
    gl.bindVertexArray(null);
    return { vao, vbo, instanceCount: data.length / 13, layerIds, isVia };
  }

  private deleteScene(sc: CompiledScene): void {
    const idx = this.allScenes.indexOf(sc);
    if (idx >= 0) this.allScenes.splice(idx, 1);
    if (sc.disposed) return;
    sc.disposed = true;
    const gl = this.gl;
    if (!gl) return;
    for (const b of [...sc.outlineTris, ...sc.cutoutTris, ...sc.keepoutTris, ...sc.pourTris]) {
      gl.deleteBuffer(b.vbo);
      gl.deleteVertexArray(b.vao);
    }
    for (const b of [...sc.outlineStrokes, ...sc.cutoutStrokes, ...sc.keepoutStrokes, ...sc.pourStrokes, ...sc.spokes, ...sc.trackBatches, ...sc.fpOutlines]) {
      gl.deleteBuffer(b.vbo);
      gl.deleteVertexArray(b.vao);
    }
    for (const b of [...sc.padBatches, ...sc.viaBatches]) {
      gl.deleteBuffer(b.vbo);
      gl.deleteVertexArray(b.vao);
    }
  }

  private getOrCompileScene(geom: StudioGeometry): CompiledScene {
    const existing = this.scenes.get(geom);
    if (existing && !existing.disposed) {
      return existing;
    }
    if (existing) {
      this.deleteScene(existing);
    }

    const copperLayers = geom.copper_layers || [];
    const colorByLayer = copperColorMap(copperLayers);
    const layerColor = (lid: number) =>
      colorByLayer.get(lid) || copperLayerColor(undefined, lid, copperLayers.length);
    // Focus highlight is resolved in-shader from a_netIdx + u_focusNet, so
    // instance colors stay focus-independent and selecting a finding does
    // not recompile the scene (stage-4 audit P1).
    const netIndex = new Map<string, number>();
    const netIdxOf = (net: string): number => {
      let i = netIndex.get(net);
      if (i === undefined) {
        i = netIndex.size + 1;
        netIndex.set(net, i);
      }
      return i;
    };

    const tris = getCachedTriangles(geom);

    const outlineTris: TriBatch[] = [];
    const outlineStrokeData: number[] = [];
    const outlineCol = hexToRgba("#94a3b8", 1.0);
    for (let i = 0; i < geom.outlines.length; i++) {
      const tb = this.buildTriBatch(tris.outlines[i], "#0b1512", 1.0);
      if (tb) outlineTris.push(tb);
      appendPolyEdges(outlineStrokeData, geom.outlines[i], 2.5, outlineCol, true);
    }
    const outlineStrokes = outlineStrokeData.length ? [this.buildSegBatch(outlineStrokeData, { isOutline: true, fixedPxMin: 1.5 })!].filter(Boolean) : [];

    const cutoutTris: TriBatch[] = [];
    const cutoutStrokeData: number[] = [];
    const cutoutCol = hexToRgba("#64748b", 1.0);
    for (let i = 0; i < geom.cutouts.length; i++) {
      const tb = this.buildTriBatch(tris.cutouts[i], "#070b12", 1.0);
      if (tb) cutoutTris.push(tb);
      appendPolyEdges(cutoutStrokeData, geom.cutouts[i], 1.8, cutoutCol, true);
    }
    const cutoutStrokes = cutoutStrokeData.length ? [this.buildSegBatch(cutoutStrokeData, { isOutline: true, fixedPxMin: 1.0 })!].filter(Boolean) : [];

    const keepoutTris: TriBatch[] = [];
    const keepoutStrokeData: number[] = [];
    const koCol = hexToRgba("#f59e0b", 0.9);
    let koIdx = 0;
    for (const kr of geom.keepouts) {
      for (const poly of kr.polygons) {
        const tb = this.buildTriBatch(tris.keepouts[koIdx++], "#f59e0b", 0.10);
        if (tb) keepoutTris.push(tb);
        appendPolyEdges(keepoutStrokeData, poly, 1.8, koCol, true);
      }
    }
    const keepoutStrokes = keepoutStrokeData.length ? [this.buildSegBatch(keepoutStrokeData, { isOutline: true, fixedPxMin: 1.0 })!].filter(Boolean) : [];

    // Merge pour triangles per (layer_id, color) to minimize draw calls
    const pourTriBuckets = new Map<string, { layerId: number; color: string; parts: Float32Array[]; total: number }>();
    const pourStrokeBuckets = new Map<number, number[]>();
    for (let i = 0; i < geom.pours.length; i++) {
      const pr = geom.pours[i];
      const hex = pourHexColor(pr.net, layerColor(pr.layer_id));
      const verts = tris.pours[i].verts;
      if (verts.length >= 6) {
        const bk = `${pr.layer_id}|${hex}`;
        let b = pourTriBuckets.get(bk);
        if (!b) {
          b = { layerId: pr.layer_id, color: hex, parts: [], total: 0 };
          pourTriBuckets.set(bk, b);
        }
        b.parts.push(verts);
        b.total += verts.length;
      }
      let sd = pourStrokeBuckets.get(pr.layer_id);
      if (!sd) {
        sd = [];
        pourStrokeBuckets.set(pr.layer_id, sd);
      }
      const edgeCol = hexToRgba(hex, 0.42);
      appendPolyEdges(sd, pr.outer, 0.9, edgeCol, true);
      for (const hole of pr.holes) appendPolyEdges(sd, hole, 0.9, edgeCol, true);
    }

    const pourTris: TriBatch[] = [];
    for (const b of pourTriBuckets.values()) {
      const merged = new Float32Array(b.total);
      let off = 0;
      for (const part of b.parts) {
        merged.set(part, off);
        off += part.length;
      }
      const tb = this.buildTriBatch(merged, b.color, 1.0, b.layerId);
      if (tb) pourTris.push(tb);
    }
    const pourStrokes: SegBatch[] = [];
    for (const [lid, sd] of pourStrokeBuckets.entries()) {
      const sb = this.buildSegBatch(sd, { layerId: lid, fixedPxMin: 0.5 });
      if (sb) pourStrokes.push(sb);
    }

    // Pour thermal-relief spokes grouped by layer
    const spokeBuckets = new Map<number, number[]>();
    for (const sp of geom.pour_spokes || []) {
      if (sp.points.length < 2) continue;
      let sd = spokeBuckets.get(sp.layer_id);
      if (!sd) {
        sd = [];
        spokeBuckets.set(sp.layer_id, sd);
      }
      const col = hexToRgba(pourHexColor(sp.net, layerColor(sp.layer_id)), 0.72);
      appendPolyEdges(sd, sp.points, sp.w, col, false, 1);
    }
    const spokes: SegBatch[] = [];
    for (const [lid, sd] of spokeBuckets.entries()) {
      const sb = this.buildSegBatch(sd, { layerId: lid, isSpoke: true });
      if (sb) spokes.push(sb);
    }

    // Tracks + arcs ordered bottom-to-top per physical copper layer
    const order = copperLayers.length > 0
      ? [...copperLayers].reverse().map((l) => l.id)
      : [2, ...Array.from({ length: 32 }, (_, i) => 46 - i), 1];
    const seen = new Set(order);
    const extra = [...new Set([...geom.tracks, ...geom.arcs].map((t) => t.layer_id))].filter((lid) => !seen.has(lid));
    const layerOrder = [...extra, ...order];
    const trByLayer = new Map<number, number[]>();
    for (const t of geom.tracks) {
      let arr = trByLayer.get(t.layer_id);
      if (!arr) {
        arr = [];
        trByLayer.set(t.layer_id, arr);
      }
      const diffFlag = geom.diff_nets[t.net];
      if (diffFlag) {
        const hc = hexToRgba(diffFlag === "WARN" ? "#fb923c" : "#22d3ee", diffFlag === "WARN" ? 0.5 : 0.3);
        arr.push(t.x1, t.y1, t.x2, t.y2, Math.max(8, t.w + 5), 0, hc[0], hc[1], hc[2], hc[3], 0);
      }
      const col = hexToRgba(t.is_new ? "#4ade80" : layerColor(t.layer_id), 0.9);
      // is_new green wins over focus highlight, as before: netIdx 0.
      arr.push(t.x1, t.y1, t.x2, t.y2, t.is_new ? Math.max(4, t.w + 2) : t.w, 0, col[0], col[1], col[2], col[3], t.is_new ? 0 : netIdxOf(t.net));
    }
    for (const a of geom.arcs) {
      let arr = trByLayer.get(a.layer_id);
      if (!arr) {
        arr = [];
        trByLayer.set(a.layer_id, arr);
      }
      const col = hexToRgba(layerColor(a.layer_id), 0.9);
      if (a.points && a.points.length >= 2) {
        appendPolyEdges(arr, a.points, a.w, col, false, 0, netIdxOf(a.net));
      } else {
        arr.push(a.x1, a.y1, a.x2, a.y2, a.w, 0, col[0], col[1], col[2], col[3], netIdxOf(a.net));
      }
    }
    const trackBatches: SegBatch[] = [];
    for (const lid of layerOrder) {
      const arr = trByLayer.get(lid);
      if (arr && arr.length) {
        const sb = this.buildSegBatch(arr, { layerId: lid, isTrack: true, fixedPxMin: 1.0 });
        if (sb) trackBatches.push(sb);
      }
    }

    // Footprint outlines grouped by side (3 = top, 4 = bottom)
    const fpBuckets = new Map<number, number[]>();
    for (const gfx of geom.footprint_outlines) {
      let arr = fpBuckets.get(gfx.layer_id);
      if (!arr) {
        arr = [];
        fpBuckets.set(gfx.layer_id, arr);
      }
      const col = hexToRgba(gfx.layer_id === 3 ? "#cbd5e1" : "#38bdf8", 0.34);
      appendPolyEdges(arr, gfx.points, Math.max(0.8, gfx.w), col, gfx.closed, 0);
    }
    const fpOutlines: SegBatch[] = [];
    for (const [lid, arr] of fpBuckets.entries()) {
      const sb = this.buildSegBatch(arr, { isSilkSide: lid, fixedPxMin: 0.7 });
      if (sb) fpOutlines.push(sb);
    }

    // Pads grouped by their layer visibility signature
    const padBuckets = new Map<string, { layerIds: number[]; data: number[] }>();
    for (const p of geom.pads) {
      const lids = p.layer_ids && p.layer_ids.length > 0 ? p.layer_ids : [p.layer_id];
      const key = lids.join(",");
      let b = padBuckets.get(key);
      if (!b) {
        b = { layerIds: lids, data: [] };
        padBuckets.set(key, b);
      }
      const hex = p.tht ? "#eab308" : layerColor(p.layer_id);
      const col = hexToRgba(hex, 0.92);
      const shape = (p.shape || "rect").toLowerCase();
      const shapeCode = shape === "circle" || shape === "oval" ? 2 : shape === "roundrect" ? 1 : 0;
      const holeW = p.hole_w && p.hole_w > 0 ? p.hole_w : p.tht ? Math.min(p.w, p.h) * 0.56 : 0;
      const holeH = p.hole_h && p.hole_h > 0 ? p.hole_h : holeW;
      b.data.push(p.x, p.y, p.w, p.h, p.angle, holeW, holeH, shapeCode, col[0], col[1], col[2], col[3], netIdxOf(p.net));
    }
    const padBatches: PadBatch[] = [];
    for (const b of padBuckets.values()) {
      const pb = this.buildPadBatch(b.data, b.layerIds, false);
      if (pb) padBatches.push(pb);
    }

    // Vias grouped by layer_ids span
    const viaBuckets = new Map<string, { layerIds: number[]; data: number[] }>();
    for (const v of geom.vias) {
      const lids = v.layer_ids && v.layer_ids.length > 0 ? v.layer_ids : [1];
      const key = lids.join(",");
      let b = viaBuckets.get(key);
      if (!b) {
        b = { layerIds: lids, data: [] };
        viaBuckets.set(key, b);
      }
      const col = hexToRgba(v.is_new ? "#4ade80" : "#34d399", v.is_new ? 1.0 : 0.85);
      b.data.push(v.x, v.y, v.d, v.d, 0, v.hole_d, v.hole_d, 2, col[0], col[1], col[2], col[3], 0);
    }
    const viaBatches: PadBatch[] = [];
    for (const b of viaBuckets.values()) {
      const vb = this.buildPadBatch(b.data, b.layerIds, true);
      if (vb) viaBatches.push(vb);
    }

    const scene: CompiledScene = {
      geom,
      copperLayers,
      outlineTris,
      outlineStrokes,
      cutoutTris,
      cutoutStrokes,
      keepoutTris,
      keepoutStrokes,
      pourTris,
      pourStrokes,
      spokes,
      trackBatches,
      fpOutlines,
      padBatches,
      viaBatches,
      netIndex,
      disposed: false,
    };
    this.scenes.set(geom, scene);
    this.allScenes.push(scene);
    // Cap GPU scene cache gently to avoid unbounded VRAM growth across dozens
    // of boards. deleteScene removes the victim from allScenes, so disposed
    // scenes never occupy slots or evict live compare/current scenes.
    while (this.allScenes.length > 6) {
      const old = this.allScenes[0];
      if (old === scene) break;
      this.deleteScene(old);
    }
    return scene;
  }

  clearFrame(widthCss: number, heightCss: number, dpr: number): void {
    const targetW = Math.max(1, Math.round(widthCss * dpr));
    const targetH = Math.max(1, Math.round(heightCss * dpr));
    if (this.canvas.width !== targetW || this.canvas.height !== targetH) {
      this.canvas.width = targetW;
      this.canvas.height = targetH;
    }
    if (this.contextLost) return;
    if (this.gl) {
      const gl = this.gl;
      gl.disable(gl.SCISSOR_TEST);
      gl.viewport(0, 0, targetW, targetH);
      gl.clearColor(0.047, 0.063, 0.090, 1.0); // #0C1017
      gl.clear(gl.COLOR_BUFFER_BIT);
    } else if (this.ctx2d) {
      this.ctx2d.setTransform(dpr, 0, 0, dpr, 0, 0);
      this.ctx2d.fillStyle = "#0C1017";
      this.ctx2d.fillRect(0, 0, widthCss, heightCss);
    }
  }

  renderPane(geom: StudioGeometry, params: RenderParams, dpr: number): void {
    const focusedNets = computeFocusedNets(params.layers, params.activeModule, params.selectedOverlay);
    const vb = meetViewBox(params.vb, params.paneW, params.paneH);
    const unitsPerPx = vb.w / Math.max(1, params.paneW);

    if (this.contextLost) return; // badge explains; restored event re-renders
    if (!this.gl || !this.triProg || !this.segProg || !this.padProg) {
      // Canvas2D fallback only when a 2d context exists; shader-failure on a
      // WebGL2-bound canvas has ctx2d=null and renderError set (no white-screen
      // silence: PcbViewport shows the error badge).
      this.renderPaneCanvas2D(geom, params, vb, focusedNets, dpr);
      return;
    }

    const gl = this.gl;
    const sc = this.getOrCompileScene(geom);
    const focusIdx: [number, number] = [
      focusedNets[0] !== undefined ? sc.netIndex.get(focusedNets[0]) ?? -1 : -1,
      focusedNets[1] !== undefined ? sc.netIndex.get(focusedNets[1]) ?? -1 : -1,
    ];
    const canvasH = this.canvas.height;
    const vpX = Math.round(params.paneX * dpr);
    const vpY = Math.round(canvasH - (params.paneY + params.paneH) * dpr);
    const vpW = Math.max(1, Math.round(params.paneW * dpr));
    const vpH = Math.max(1, Math.round(params.paneH * dpr));
    gl.viewport(vpX, vpY, vpW, vpH);

    if (params.scissor) {
      const [sx, sy, sw, sh] = params.scissor;
      gl.enable(gl.SCISSOR_TEST);
      gl.scissor(
        Math.round(sx * dpr),
        Math.round(canvasH - (sy + sh) * dpr),
        Math.max(0, Math.round(sw * dpr)),
        Math.max(0, Math.round(sh * dpr))
      );
    } else {
      gl.disable(gl.SCISSOR_TEST);
    }

    const mirrorF = params.mirrored ? 1.0 : 0.0;
    const copperVisible = (lid: number) =>
      params.layers.soloCopperLayer !== null
        ? lid === params.layers.soloCopperLayer
        : params.layers.copper[String(lid)] !== false;
    const anyCopperVisible = (lids: number[]) => lids.some((id) => copperVisible(id));
    const outerVisible = (gfxLid: number) =>
      params.layers.soloCopperLayer === null ||
      params.layers.soloCopperLayer === (gfxLid === 4 ? 2 : 1);

    const drawTris = (batches: TriBatch[], alphaOverride?: number) => {
      gl.useProgram(this.triProg);
      gl.uniform4f(this.triUniforms.u_vb, vb.x, vb.y, vb.w, vb.h);
      gl.uniform1f(this.triUniforms.u_mirror, mirrorF);
      gl.uniform1f(this.triUniforms.u_mirrorCx, params.mirrorCx);
      for (const b of batches) {
        if (b.layerId !== undefined && (!params.layers.tracksAndPours || !copperVisible(b.layerId))) continue;
        const c = hexToRgba(b.colorHex, alphaOverride !== undefined ? alphaOverride : b.alpha);
        gl.uniform4f(this.triUniforms.u_color, c[0], c[1], c[2], c[3]);
        gl.bindVertexArray(b.vao);
        gl.drawArrays(gl.TRIANGLES, 0, b.vertCount);
      }
    };

    const drawSegs = (batches: SegBatch[]) => {
      gl.useProgram(this.segProg);
      gl.uniform4f(this.segUniforms.u_vb, vb.x, vb.y, vb.w, vb.h);
      gl.uniform1f(this.segUniforms.u_mirror, mirrorF);
      gl.uniform1f(this.segUniforms.u_mirrorCx, params.mirrorCx);
      gl.uniform1f(this.segUniforms.u_unitsPerPx, unitsPerPx);
      gl.uniform2f(this.segUniforms.u_focusNet, focusIdx[0], focusIdx[1]);
      gl.uniform4f(this.segUniforms.u_focusColor0, FOCUS_COLOR0[0], FOCUS_COLOR0[1], FOCUS_COLOR0[2], FOCUS_COLOR0[3]);
      gl.uniform4f(this.segUniforms.u_focusColor1, FOCUS_COLOR1[0], FOCUS_COLOR1[1], FOCUS_COLOR1[2], FOCUS_COLOR1[3]);
      for (const b of batches) {
        if (b.isTrack && (!params.layers.tracksAndPours || (b.layerId !== undefined && !copperVisible(b.layerId)))) continue;
        if (b.isSpoke && (!params.layers.tracksAndPours || (b.layerId !== undefined && !copperVisible(b.layerId)))) continue;
        if (!b.isTrack && !b.isSpoke && !b.isOutline && b.layerId !== undefined && (!params.layers.tracksAndPours || !copperVisible(b.layerId))) continue;
        if (b.isSilkSide !== undefined && (!params.layers.footprintOutlines || !outerVisible(b.isSilkSide))) continue;
        gl.uniform1f(this.segUniforms.u_minPxWidth, b.fixedPxMin);
        gl.bindVertexArray(b.vao);
        gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, b.instanceCount);
      }
    };

    const drawPads = (batches: PadBatch[], enabled: boolean) => {
      if (!enabled || !batches.length) return;
      gl.useProgram(this.padProg);
      gl.uniform4f(this.padUniforms.u_vb, vb.x, vb.y, vb.w, vb.h);
      gl.uniform1f(this.padUniforms.u_mirror, mirrorF);
      gl.uniform1f(this.padUniforms.u_mirrorCx, params.mirrorCx);
      gl.uniform1f(this.padUniforms.u_unitsPerPx, unitsPerPx);
      gl.uniform2f(this.padUniforms.u_focusNet, focusIdx[0], focusIdx[1]);
      gl.uniform4f(this.padUniforms.u_focusColor0, FOCUS_COLOR0[0], FOCUS_COLOR0[1], FOCUS_COLOR0[2], FOCUS_COLOR0[3]);
      gl.uniform4f(this.padUniforms.u_focusColor1, FOCUS_COLOR1[0], FOCUS_COLOR1[1], FOCUS_COLOR1[2], FOCUS_COLOR1[3]);
      for (const b of batches) {
        if (!anyCopperVisible(b.layerIds)) continue;
        gl.bindVertexArray(b.vao);
        gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, b.instanceCount);
      }
    };

    if (params.layers.board) {
      drawTris(sc.outlineTris);
      drawSegs(sc.outlineStrokes);
      drawTris(sc.cutoutTris);
      drawSegs(sc.cutoutStrokes);
      drawTris(sc.keepoutTris);
      drawSegs(sc.keepoutStrokes);
    }

    const pourAlpha = params.pourOpacityOverride ?? params.layers.pourOpacity;
    if (params.layers.tracksAndPours) {
      drawTris(sc.pourTris, pourAlpha);
      drawSegs(sc.pourStrokes);
      drawSegs(sc.spokes);
      drawSegs(sc.trackBatches);
    }

    drawPads(sc.padBatches, params.layers.pads);
    drawPads(sc.viaBatches, params.layers.vias);
    if (params.layers.footprintOutlines) {
      drawSegs(sc.fpOutlines);
    }
    gl.bindVertexArray(null);
    gl.disable(gl.SCISSOR_TEST);
  }

  private renderPaneCanvas2D(
    geom: StudioGeometry,
    params: RenderParams,
    vb: ViewBox,
    focusedNets: string[],
    dpr: number
  ): void {
    const ctx = this.ctx2d;
    if (!ctx) return;
    const copperLayers = geom.copper_layers || [];
    const colorByLayer = copperColorMap(copperLayers);
    const layerColor = (lid: number) =>
      colorByLayer.get(lid) || copperLayerColor(undefined, lid, copperLayers.length);
    const copperVisible = (lid: number) =>
      params.layers.soloCopperLayer !== null
        ? lid === params.layers.soloCopperLayer
        : params.layers.copper[String(lid)] !== false;

    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (params.scissor) {
      const [sx, sy, sw, sh] = params.scissor;
      ctx.beginPath();
      ctx.rect(sx, sy, sw, sh);
      ctx.clip();
    }
    const sx = params.paneW / vb.w;
    const sy = params.paneH / vb.h;
    ctx.translate(params.paneX, params.paneY);
    ctx.scale(sx, sy);
    ctx.translate(-vb.x, -vb.y);
    if (params.mirrored) {
      ctx.translate(2 * params.mirrorCx, 0);
      ctx.scale(-1, 1);
    }
    if (params.layers.board) {
      ctx.fillStyle = "#0b1512";
      ctx.strokeStyle = "#94a3b8";
      ctx.lineWidth = Math.max(1.5, vb.w / 600);
      for (const poly of geom.outlines) {
        if (poly.length < 2) continue;
        ctx.beginPath();
        ctx.moveTo(poly[0][0], -poly[0][1]);
        for (let i = 1; i < poly.length; i++) ctx.lineTo(poly[i][0], -poly[i][1]);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      }
    }
    if (params.layers.tracksAndPours) {
      const pourAlpha = params.pourOpacityOverride ?? params.layers.pourOpacity;
      for (const pr of geom.pours) {
        if (!copperVisible(pr.layer_id)) continue;
        ctx.beginPath();
        if (pr.outer.length >= 3) {
          ctx.moveTo(pr.outer[0][0], -pr.outer[0][1]);
          for (let i = 1; i < pr.outer.length; i++) ctx.lineTo(pr.outer[i][0], -pr.outer[i][1]);
          ctx.closePath();
        }
        for (const h of pr.holes) {
          if (h.length < 3) continue;
          ctx.moveTo(h[0][0], -h[0][1]);
          for (let i = 1; i < h.length; i++) ctx.lineTo(h[i][0], -h[i][1]);
          ctx.closePath();
        }
        ctx.globalAlpha = pourAlpha;
        ctx.fillStyle = pourHexColor(pr.net, layerColor(pr.layer_id));
        ctx.fill("evenodd");
      }
      ctx.globalAlpha = 0.9;
      ctx.lineCap = "round";
      for (const t of geom.tracks) {
        if (!copperVisible(t.layer_id)) continue;
        ctx.strokeStyle = t.is_new
          ? "#4ade80"
          : t.net === focusedNets[0]
            ? "#ffda58"
            : t.net === focusedNets[1]
              ? "#55e5ff"
              : layerColor(t.layer_id);
        ctx.lineWidth = Math.max(t.w, vb.w / 1000);
        ctx.beginPath();
        ctx.moveTo(t.x1, -t.y1);
        ctx.lineTo(t.x2, -t.y2);
        ctx.stroke();
      }
    }
    ctx.globalAlpha = 1.0;
    if (params.layers.pads) {
      for (const p of geom.pads) {
        const lids = p.layer_ids && p.layer_ids.length > 0 ? p.layer_ids : [p.layer_id];
        if (!lids.some((id) => copperVisible(id))) continue;
        ctx.save();
        ctx.translate(p.x, -p.y);
        if (p.angle) ctx.rotate((-p.angle * Math.PI) / 180);
        ctx.fillStyle =
          p.net === focusedNets[0]
            ? "#ffda58"
            : p.net === focusedNets[1]
              ? "#55e5ff"
              : p.tht
                ? "#eab308"
                : layerColor(p.layer_id);
        ctx.fillRect(-p.w * 0.5, -p.h * 0.5, p.w, p.h);
        ctx.restore();
      }
    }
    if (params.layers.vias) {
      for (const v of geom.vias) {
        ctx.fillStyle = "#34d399";
        ctx.beginPath();
        ctx.arc(v.x, -v.y, v.d * 0.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "#070b12";
        ctx.beginPath();
        ctx.arc(v.x, -v.y, v.hole_d * 0.5, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    ctx.restore();
  }

  dispose(): void {
    this.canvas.removeEventListener("webglcontextlost", this.handleContextLost);
    this.canvas.removeEventListener("webglcontextrestored", this.handleContextRestored);
    const gl = this.gl;
    if (!gl) return;
    for (const sc of [...this.allScenes]) this.deleteScene(sc);
    this.allScenes = [];
    if (this.segQuadBuf) gl.deleteBuffer(this.segQuadBuf);
    if (this.padQuadBuf) gl.deleteBuffer(this.padQuadBuf);
    if (this.triProg) gl.deleteProgram(this.triProg);
    if (this.segProg) gl.deleteProgram(this.segProg);
    if (this.padProg) gl.deleteProgram(this.padProg);
    this.gl = null;
  }
}

export function computeFocusedNets(
  layers: LayerVisibility,
  activeModule: ModuleId,
  selectedOverlay: OverlayItem | null
): string[] {
  if (!layers.overlays || !selectedOverlay || (activeModule !== "ALL" && activeModule !== selectedOverlay.module)) {
    return [];
  }
  if (selectedOverlay.module === "M4") return selectedOverlay.related_nets ?? [];
  return selectedOverlay.ref_layer_id != null && selectedOverlay.net ? [selectedOverlay.net] : [];
}

/**
 * Render crisp viewport-culled silkscreen labels, diagnostic overlays, analog zone,
 * and optional onion-skin diff arrows onto a synced transparent 2D overlay canvas.
 */
export function drawOverlayCanvas2D(
  ctx: CanvasRenderingContext2D,
  geom: StudioGeometry,
  params: RenderParams,
  dpr: number,
  extra?: {
    compareBefore?: StudioGeometry | null;
    onionVectors?: DiffMeta["moved_designators"];
    /** M6c layer-change events for the heat layer (stage 6). */
    heatEvents?: StitchingEvent[];
  }
): void {
  const vb = meetViewBox(params.vb, params.paneW, params.paneH);
  const scaleX = params.paneW / vb.w;
  const scaleY = params.paneH / vb.h;
  const unitsPerPx = vb.w / Math.max(1, params.paneW);
  const strokeScale = Math.max(1, Math.min(8, Math.max(vb.w, vb.h) / 500));

  const worldToScreen = (wx: number, wy: number): [number, number] => {
    const sx = params.mirrored ? 2 * params.mirrorCx - wx : wx;
    const sy = -wy;
    return [params.paneX + (sx - vb.x) * scaleX, params.paneY + (sy - vb.y) * scaleY];
  };

  // Visible world bounds (for fast frustum culling of off-screen labels)
  const wxMinRaw = vb.x - 100;
  const wxMaxRaw = vb.x + vb.w + 100;
  const wyMin = -(vb.y + vb.h + 100);
  const wyMax = -(vb.y - 100);
  const wxMin = params.mirrored ? 2 * params.mirrorCx - wxMaxRaw : wxMinRaw;
  const wxMax = params.mirrored ? 2 * params.mirrorCx - wxMinRaw : wxMaxRaw;

  const copperVisible = (lid: number) =>
    params.layers.soloCopperLayer !== null
      ? lid === params.layers.soloCopperLayer
      : params.layers.copper[String(lid)] !== false;
  const outerVisible = (gfxLid: number) =>
    params.layers.soloCopperLayer === null ||
    params.layers.soloCopperLayer === (gfxLid === 4 ? 2 : 1);

  ctx.save();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  if (params.scissor) {
    const [sx, sy, sw, sh] = params.scissor;
    ctx.beginPath();
    ctx.rect(sx, sy, sw, sh);
    ctx.clip();
  }

  // 1. Analog zone box
  if (params.layers.overlays && geom.analog_zone && (params.activeModule === "ALL" || params.activeModule === "M5")) {
    const [bx1, by1, bx2, by2] = geom.analog_zone.bbox;
    const [p1x, p1y] = worldToScreen(bx1 - 16, by2 + 16);
    const [p2x, p2y] = worldToScreen(bx2 + 16, by1 - 16);
    ctx.save();
    ctx.fillStyle = "rgba(168, 85, 247, 0.06)";
    ctx.strokeStyle = "#c084fc";
    ctx.lineWidth = Math.max(1, 2 * strokeScale * scaleX);
    ctx.setLineDash([8, 5]);
    ctx.fillRect(Math.min(p1x, p2x), Math.min(p1y, p2y), Math.abs(p2x - p1x), Math.abs(p2y - p1y));
    ctx.strokeRect(Math.min(p1x, p2x), Math.min(p1y, p2y), Math.abs(p2x - p1x), Math.abs(p2y - p1y));
    ctx.restore();
  }

  // 2. Helper for drawing upright readable silkscreen text
  const drawSilkLabel = (
    text: string,
    bbox: [number, number, number, number],
    angle: number,
    fontSize: number,
    color: string,
    alpha: number,
    bold: boolean
  ) => {
    if (bbox[2] < wxMin || bbox[0] > wxMax || bbox[3] < wyMin || bbox[1] > wyMax) return;
    const fsPx = Math.max(14, fontSize * 0.92) * scaleX;
    if (fsPx < 3.5) return; // skip sub-pixel unreadable labels while zoomed way out
    const [cx, cy] = worldToScreen((bbox[0] + bbox[2]) * 0.5, (bbox[1] + bbox[3]) * 0.5);
    ctx.save();
    ctx.translate(cx, cy);
    if (Math.abs(angle) > 0.1) {
      ctx.rotate(((params.mirrored ? angle : -angle) * Math.PI) / 180);
    }
    ctx.globalAlpha = alpha;
    ctx.fillStyle = color;
    ctx.font = `${bold ? "700" : "500"} ${fsPx.toFixed(1)}px ui-monospace, SFMono-Regular, Menlo, monospace`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(text, 0, 0);
    ctx.restore();
  };

  // 3. Regular silkscreen
  if (params.layers.silkscreen && !params.hideSilk) {
    for (const sk of geom.silkscreen.designators) {
      if (!outerVisible(sk.layer_id)) continue;
      const col = sk.is_modified ? "#34d399" : sk.layer_id === 3 ? "#f8fafc" : "#38bdf8";
      drawSilkLabel(sk.designator, sk.bbox, sk.angle, sk.font_size, col, 0.94, Boolean(sk.is_modified));
    }
    for (const st of geom.silkscreen.strings) {
      if (!outerVisible(st.layer_id)) continue;
      drawSilkLabel(st.text, st.bbox, st.angle, st.font_size, st.is_new ? "#22d3ee" : "#fde047", 0.95, Boolean(st.is_new));
    }
  }

  // 4. Onion-skin diff layer
  if (extra?.compareBefore) {
    for (const sk of extra.compareBefore.silkscreen.designators) {
      if (sk.bbox[2] >= wxMin && sk.bbox[0] <= wxMax && sk.bbox[3] >= wyMin && sk.bbox[1] <= wyMax) {
        const [x1, y1] = worldToScreen(sk.bbox[0], sk.bbox[3]);
        const [x2, y2] = worldToScreen(sk.bbox[2], sk.bbox[1]);
        ctx.save();
        ctx.fillStyle = "rgba(239, 68, 68, 0.12)";
        ctx.strokeStyle = "#9ca3af";
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 2]);
        ctx.fillRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
        ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
        ctx.restore();
      }
      drawSilkLabel(sk.designator, sk.bbox, sk.angle, sk.font_size, "#f87171", 0.50, false);
    }
    if (extra.onionVectors) {
      ctx.save();
      ctx.strokeStyle = "#a3e635";
      ctx.fillStyle = "#a3e635";
      ctx.lineWidth = 2;
      for (const mv of extra.onionVectors) {
        const [fx, fy] = worldToScreen(mv.from_cx, mv.from_cy);
        const [tx, ty] = worldToScreen(mv.to_cx, mv.to_cy);
        ctx.fillStyle = "#f87171";
        ctx.beginPath();
        ctx.arc(fx, fy, 3.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.beginPath();
        ctx.moveTo(fx, fy);
        ctx.lineTo(tx, ty);
        ctx.stroke();
        const ang = Math.atan2(ty - fy, tx - fx);
        ctx.fillStyle = "#a3e635";
        ctx.beginPath();
        ctx.moveTo(tx, ty);
        ctx.lineTo(tx - 8 * Math.cos(ang - 0.45), ty - 8 * Math.sin(ang - 0.45));
        ctx.lineTo(tx - 8 * Math.cos(ang + 0.45), ty - 8 * Math.sin(ang + 0.45));
        ctx.closePath();
        ctx.fill();
      }
      ctx.restore();
    }
    for (const sk of geom.silkscreen.designators) {
      drawSilkLabel(sk.designator, sk.bbox, sk.angle, sk.font_size, "#bef264", 0.96, true);
    }
    for (const st of geom.silkscreen.strings) {
      drawSilkLabel(st.text, st.bbox, st.angle, st.font_size, st.is_new ? "#bef264" : "#fde047", 0.95, Boolean(st.is_new));
    }
  }

  // 5. Diagnostic M1-M5 overlays / redlines
  if (params.layers.overlays) {
    for (const ov of geom.overlays) {
      if (params.activeModule !== "ALL" && ov.module !== params.activeModule) continue;
      if (ov.layer_id != null && !copperVisible(ov.layer_id)) continue;
      const isSelected = params.selectedOverlay?.id === ov.id;
      const col = ov.severity === "ERROR" ? "#fb7185" : ov.severity === "WARN" ? "#f59e0b" : "#38bdf8";

      if (ov.segment && ov.segment.length === 4) {
        const [x1, y1] = worldToScreen(ov.segment[0], ov.segment[1]);
        const [x2, y2] = worldToScreen(ov.segment[2], ov.segment[3]);
        ctx.save();
        ctx.strokeStyle = col;
        ctx.lineWidth = isSelected ? 4 : 2.5;
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.lineTo(x2, y2);
        ctx.stroke();
        ctx.restore();
      }
      if (ov.bbox && ov.bbox.length === 4) {
        const [x1, y1] = worldToScreen(ov.bbox[0], ov.bbox[3]);
        const [x2, y2] = worldToScreen(ov.bbox[2], ov.bbox[1]);
        ctx.save();
        ctx.strokeStyle = col;
        ctx.lineWidth = isSelected ? 2.5 : 1.5;
        ctx.fillStyle = isSelected ? "rgba(251, 113, 133, 0.22)" : "rgba(245, 158, 11, 0.08)";
        ctx.fillRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
        ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
        ctx.restore();
      }
      if (ov.x !== null && ov.y !== null) {
        const [sx, sy] = worldToScreen(ov.x, ov.y);
        const r = Math.max(isSelected ? 10 : 5, (isSelected ? 18 : 11) / Math.max(0.5, Math.sqrt(unitsPerPx)));
        ctx.save();
        if (isSelected) {
          ctx.strokeStyle = "#ffffff";
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.arc(sx, sy, r + 5, 0, Math.PI * 2);
          ctx.stroke();
        }
        ctx.fillStyle = col;
        ctx.globalAlpha = isSelected ? 0.95 : 0.72;
        ctx.beginPath();
        ctx.arc(sx, sy, Math.min(14, r), 0, Math.PI * 2);
        ctx.fill();
        ctx.lineWidth = 1.5;
        ctx.strokeStyle = "#090d14";
        ctx.stroke();
        ctx.restore();
      }
    }
  }

  // 6. M6c layer-change heat layer: screen-space density bins over
  // stitching events.  Colour = dominant verdict in the bin
  // (A intact teal / B potential-risk amber / C unjudgeable violet);
  // radius/alpha grow with weighted count.  Density is a display
  // aggregate only -- per-event verdicts stay in findings/audit.
  if (params.layers.stitchingHeat && extra?.heatEvents?.length) {
    const BIN = 26;
    const bins = new Map<string, {
      sx: number; sy: number; w: number; a: number; b: number; c: number;
    }>();
    for (const ev of extra.heatEvents) {
      if (ev.x < wxMin || ev.x > wxMax || ev.y < wyMin || ev.y > wyMax) continue;
      const [sx, sy] = worldToScreen(ev.x, ev.y);
      const key = `${Math.floor(sx / BIN)}:${Math.floor(sy / BIN)}`;
      let bin = bins.get(key);
      if (!bin) {
        bin = { sx: 0, sy: 0, w: 0, a: 0, b: 0, c: 0 };
        bins.set(key, bin);
      }
      const weight = ev.verdict === "B" ? 1 : ev.verdict === "C" ? 0.7 : 0.35;
      bin.sx += sx * weight;
      bin.sy += sy * weight;
      bin.w += weight;
      if (ev.verdict === "B") bin.b += 1;
      else if (ev.verdict === "C") bin.c += 1;
      else bin.a += 1;
    }
    ctx.save();
    ctx.globalCompositeOperation = "lighter";
    for (const bin of bins.values()) {
      const cx = bin.sx / bin.w;
      const cy = bin.sy / bin.w;
      const radius = Math.min(64, 14 + 10 * Math.sqrt(bin.w));
      const rgb = bin.b >= bin.c && bin.b >= bin.a
        ? "245,158,11"
        : bin.c >= bin.a
          ? "167,139,250"
          : "45,212,191";
      const alpha = Math.min(0.55, 0.16 + 0.09 * Math.sqrt(bin.w));
      const grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, radius);
      grad.addColorStop(0, `rgba(${rgb},${alpha.toFixed(3)})`);
      grad.addColorStop(1, `rgba(${rgb},0)`);
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.arc(cx, cy, radius, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
    // Event dots on top so density never hides individual events.
    ctx.save();
    for (const ev of extra.heatEvents) {
      if (ev.x < wxMin || ev.x > wxMax || ev.y < wyMin || ev.y > wyMax) continue;
      const [sx, sy] = worldToScreen(ev.x, ev.y);
      ctx.fillStyle = ev.verdict === "B" ? "#f59e0b"
        : ev.verdict === "C" ? "#a78bfa" : "#2dd4bf";
      ctx.globalAlpha = ev.verdict === "A" ? 0.55 : 0.95;
      ctx.beginPath();
      ctx.arc(sx, sy, ev.verdict === "A" ? 1.8 : 2.6, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  ctx.restore();
}

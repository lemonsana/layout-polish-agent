#!/usr/bin/env node
/* Third-round Live Canvas regression suite (D-R3-01..D-R3-08) plus
 * fourth-round D-R4-01 (reconcile isOld full-field comparison) and R4-02
 * (verifyRollback full-field comparison against the recheck snapshot).
 *
 * Code under test: byte-identical excerpts of the FIXED shipped code
 * (extract_live_apply_fix3.py) from ~/workspace/live-canvas-fix3:
 *   - extensions/layout-polish-eext/dist/index.js :: liveApplyCanvasOps
 *   - src/layout_polish/server/static/app.js     :: LiveCanvasBridge.applyCanvasOps
 * `eda` is a fake JLCEDA API. The fake models an EDA command group as an
 * UNDO GROUP (ADR-012's own "Ctrl+Z" semantics): edits apply to the live
 * canvas immediately and are grouped for undo; commit closes the group;
 * rollback replays recorded inverses.
 *
 * The fake ALSO models the real-EDA native split (audit D-R3-01,
 * 2026-12-09): when a created line crosses an existing same-net line,
 * EDA splits the existing line AND the created line into fragments with
 * NEW primitive ids. Those fragments are not part of the command group's
 * inverse list, so rollbackCommandGroup returns true while the canvas
 * keeps the fragments and loses the original segment. That is exactly
 * what the new split guard (reject before begin) and the full-state
 * rollback verification (segment multiset comparison) must catch.
 *
 * Run:  python3 tests/extract_live_apply_fix3.py && node tests/test_live_canvas_fix3.js
 * Writes: tests/test_live_canvas_fix3_results.json
 */
'use strict';
const fs = require('fs');
const path = require('path');

const RESULTS = [];
function record(id, copy, name, passed, evidence) {
  RESULTS.push({ id, copy, name, passed, evidence });
  console.log(`[${passed ? 'PASS' : 'FAIL'}] ${copy} ${id} :: ${name}`);
  console.log(`       ${evidence}`);
}
function deepClone(o) { return JSON.parse(JSON.stringify(o)); }
const tick = () => new Promise((r) => setImmediate(r));

// ---------------------------------------------------------------- Geometry (fake EDA side)
function orient(ax, ay, bx, by, cx, cy) { return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax); }
function onSeg(ax, ay, bx, by, px, py, eps) {
  return px >= Math.min(ax, bx) - eps && px <= Math.max(ax, bx) + eps && py >= Math.min(ay, by) - eps && py <= Math.max(ay, by) + eps;
}
// Intersection point of segments a and b, or null. Covers proper crossings,
// T-junctions (endpoint on interior) and collinear overlaps (midpoint of overlap).
function segIntersection(a, b) {
  const eps = 0.01;
  const d1 = orient(b.sx, b.sy, b.ex, b.ey, a.sx, a.sy);
  const d2 = orient(b.sx, b.sy, b.ex, b.ey, a.ex, a.ey);
  const d3 = orient(a.sx, a.sy, a.ex, a.ey, b.sx, b.sy);
  const d4 = orient(a.sx, a.sy, a.ex, a.ey, b.ex, b.ey);
  if (((d1 > 0 && d2 < 0) || (d1 < 0 && d2 > 0)) && ((d3 > 0 && d4 < 0) || (d3 < 0 && d4 > 0))) {
    const den = (a.sx - a.ex) * (b.sy - b.ey) - (a.sy - a.ey) * (b.sx - b.ex);
    const t = ((a.sx - b.sx) * (b.sy - b.ey) - (a.sy - b.sy) * (b.sx - b.ex)) / den;
    return { x: a.sx + t * (a.ex - a.sx), y: a.sy + t * (a.ey - a.sy) };
  }
  const pts = [[a.sx, a.sy], [a.ex, a.ey], [b.sx, b.sy], [b.ex, b.ey]];
  for (const [px, py] of pts) {
    const onA = Math.abs(orient(a.sx, a.sy, a.ex, a.ey, px, py)) <= eps * Math.max(1, Math.hypot(a.ex - a.sx, a.ey - a.sy)) && onSeg(a.sx, a.sy, a.ex, a.ey, px, py, eps);
    const onB = Math.abs(orient(b.sx, b.sy, b.ex, b.ey, px, py)) <= eps * Math.max(1, Math.hypot(b.ex - b.sx, b.ey - b.sy)) && onSeg(b.sx, b.sy, b.ex, b.ey, px, py, eps);
    if (onA && onB) {
      const sharedA = (Math.hypot(px - a.sx, py - a.sy) <= eps || Math.hypot(px - a.ex, py - a.ey) <= eps);
      const sharedB = (Math.hypot(px - b.sx, py - b.sy) <= eps || Math.hypot(px - b.ex, py - b.ey) <= eps);
      if (!(sharedA && sharedB)) return { x: px, y: py };
    }
  }
  return null;
}
function splitAt(seg, pt) {
  return [
    { sx: seg.sx, sy: seg.sy, ex: pt.x, ey: pt.y },
    { sx: pt.x, sy: pt.y, ex: seg.ex, ey: seg.ey },
  ];
}

// ---------------------------------------------------------------- Fake EDA
function makeAttr(id, designator, x, y, extra = {}) {
  return Object.assign({ primitiveId: id, key: 'Designator', value: designator, layer: 3, x, y, rotation: 0, fontSize: 35, lineWidth: 6, primitiveLock: false, parentPrimitiveId: 'comp-' + designator }, extra);
}
function makeLine(id, net, sx, sy, ex, ey, extra = {}) {
  return Object.assign({ primitiveId: id, net, layer: 1, startX: sx, startY: sy, endX: ex, endY: ey, lineWidth: 10, primitiveLock: false }, extra);
}
function baseCanvas(pcbUuid) {
  return {
    pcbUuid,
    attrs: [makeAttr('attr-1', 'R1', 100, 100), makeAttr('attr-2', 'R2', 200, 100), makeAttr('attr-3', 'C1', 300, 100)],
    lines: [makeLine('line-1', 'NET1', 0, 0, 100, 0)],
    strings: [],
    pours: {
      defs: [
        { primitiveId: 'pour-1', net: 'GND', layer: 1, polygon: ['R', 0, 0, 1000, 1000, 0, 0] },
        { primitiveId: 'pour-2', net: 'GND', layer: 2, polygon: ['R', 0, 0, 1000, 1000, 0, 0] },
      ],
      poured: [
        { pourPrimitiveId: 'pour-1', pourFills: new Array(5).fill([0, 0, 10, 10]) },
        { pourPrimitiveId: 'pour-2', pourFills: new Array(3).fill([0, 0, 10, 10]) },
      ],
    },
  };
}

class FakeEda {
  constructor(opts = {}, pcbUuid = 'pcb-uuid-1') {
    this.opts = opts;
    this.canvas = baseCanvas(pcbUuid);
    this.calls = [];
    this.beginCount = 0;
    this.commitCount = 0;
    this.rollbackCount = 0;
    this.splitCount = 0;
    this.committed = false;
    this.groupOpen = null;
    this.strSeq = 0;
    this.lineSeq = 100;
    this.pourSeq = 0;
    const self = this;
    this.eda = {
      dmt_Project: { getCurrentProjectInfo: async () => ({ friendlyName: 'P', name: 'P', uuid: 'proj-1' }) },
      dmt_Pcb: { getCurrentPcbInfo: async () => ({ name: 'PCB1', uuid: self.canvas.pcbUuid }) },
      dmt_SelectControl: { getCurrentDocumentInfo: async () => ({ documentType: 3, uuid: self.canvas.pcbUuid }) },
      pcb_Document: {
        getCanvasOrigin: async () => ({ offsetX: 0, offsetY: 0 }),
        beginCommandGroup: async (name) => self._begin(name),
        commitCommandGroup: async (id) => self._commit(id),
        rollbackCommandGroup: async (id) => self._rollback(id),
        navigateToCoordinates: async () => true,
        convertDataOriginToCanvasOrigin: async (x, y) => ({ x, y }),
      },
      pcb_PrimitiveAttribute: {
        getAll: async () => deepClone(self.canvas.attrs),
        modify: async (id, prop) => self._modifyAttr(id, prop),
      },
      pcb_PrimitiveString: {
        getAll: async () => deepClone(self.canvas.strings),
        create: async (...a) => self._createString(...a),
      },
      pcb_PrimitiveLine: {
        getAll: async () => deepClone(self.canvas.lines),
        modify: async (id, prop) => self._modifyLine(id, prop),
        create: async (...a) => self._createLine(...a),
      },
      pcb_PrimitivePour: {
        getAll: async () => deepClone(self.canvas.pours.defs),
        rebuildAllCopperRegions: async () => self._rebuild(),
      },
      pcb_PrimitivePoured: {
        getAll: async () => deepClone(self.canvas.pours.poured),
      },
      pcb_PrimitiveVia: { getAll: async () => [] },
      sys_MessageBus: {
        rpcService: () => {},
        rpcCall: async (topic) => {
          if (self.opts.rpcRejectUndefined) throw undefined;
          if (self.opts.rpcResolveUndefined) return undefined;
          throw new Error('rpcCall not stubbed for ' + topic);
        },
      },
    };
    if (opts.noBeginCommandGroup) delete this.eda.pcb_Document.beginCommandGroup;
    if (opts.noPoured) delete this.eda.pcb_PrimitivePoured;
    if (opts.noPourRead) { delete this.eda.pcb_PrimitivePour.getAll; delete this.eda.pcb_PrimitivePoured; }
  }
  _log(call) { this.calls.push(call); }
  _begin(name) {
    this._log('beginCommandGroup');
    this.beginCount++;
    const id = 'g-' + this.beginCount;
    this.groupOpen = { id, inverses: [] };
    return { groupId: id };
  }
  _commit(id) {
    this._log('commitCommandGroup');
    this.commitCount++;
    if (this.opts.commitThrows) throw new Error('commit transport failure (injected)');
    this.committed = true;
    this.groupOpen = null;
    return true;
  }
  _rollback(id) {
    this._log('rollbackCommandGroup');
    this.rollbackCount++;
    if (this.opts.rollbackFails) throw new Error('rollback failed (injected)');
    if (this.groupOpen) {
      for (const inv of this.groupOpen.inverses.reverse()) inv();
      this.groupOpen = null;
    }
    this.committed = false;
    return true;
  }
  _inverse(fn) { if (this.groupOpen) this.groupOpen.inverses.push(fn); }
  _modifyAttr(id, prop) {
    this._log('modify:attr:' + id);
    const t = this.canvas.attrs.find((a) => a.primitiveId === id);
    if (!t) throw new Error('attribute not found: ' + id);
    const prev = deepClone(t);
    // R4-02: a partial rollback model — the inverse restores everything
    // except the fontSize, i.e. EDA rolled the coordinates back but left
    // a drifted fontSize behind. verifyRollback must catch it.
    this._inverse(() => { const i = this.canvas.attrs.findIndex((a) => a.primitiveId === id); if (i >= 0) { const kept = this.opts.rollbackLeavesAttrFontSize ? this.canvas.attrs[i].fontSize : undefined; this.canvas.attrs[i] = prev; if (kept !== undefined) this.canvas.attrs[i].fontSize = kept; } });
    Object.assign(t, { x: prop.x, y: prop.y, rotation: prop.rotation });
    if (prop.fontSize !== undefined) t.fontSize = this.opts.driftFontSizeTo !== undefined ? this.opts.driftFontSizeTo : prop.fontSize;
    if (prop.lineWidth !== undefined) t.lineWidth = prop.lineWidth;
    if (prop.layer !== undefined) t.layer = prop.layer;
    if (prop.mirror !== undefined) t.mirror = prop.mirror;
    if (prop.value !== undefined) t.value = prop.value;
    if (prop.valueVisible !== undefined) t.valueVisible = prop.valueVisible;
    if (prop.primitiveLock !== undefined) t.primitiveLock = prop.primitiveLock;
    if (this.opts.lockAfterModify) t.primitiveLock = true;
    return true;
  }
  _createString(layer, x, y, text, fontFamily, fontSize, lineWidth, alignMode, rotation, reverse, expansion, mirror, primitiveLock) {
    this._log('create:string:' + text);
    const rec = { primitiveId: 'str-' + (++this.strSeq), layer, x, y, text, fontFamily, fontSize: this.opts.driftFontSizeTo !== undefined ? this.opts.driftFontSizeTo : fontSize, lineWidth, alignMode, rotation };
    this._inverse(() => { const i = this.canvas.strings.indexOf(rec); if (i >= 0) this.canvas.strings.splice(i, 1); });
    this.canvas.strings.push(rec);
    return rec;
  }
  _modifyLine(id, prop) {
    this._log('modify:line:' + id);
    const t = this.canvas.lines.find((l) => l.primitiveId === id);
    if (!t) throw new Error('line not found: ' + id);
    const prev = deepClone(t);
    // R4-02: partial rollback model for lines — the inverse restores the
    // endpoints but leaves a drifted lineWidth behind.
    this._inverse(() => { const i = this.canvas.lines.findIndex((l) => l.primitiveId === id); if (i >= 0) { const kept = this.opts.rollbackLeavesLineWidth ? this.canvas.lines[i].lineWidth : undefined; this.canvas.lines[i] = prev; if (kept !== undefined) this.canvas.lines[i].lineWidth = kept; } });
    Object.assign(t, { startX: prop.startX, startY: prop.startY, endX: prop.endX, endY: prop.endY });
    if (prop.lineWidth !== undefined) t.lineWidth = prop.lineWidth;
    if (prop.primitiveLock !== undefined) t.primitiveLock = prop.primitiveLock;
    return true;
  }
  _createLine(net, layer, sx, sy, ex, ey, w, primitiveLock) {
    this._log('create:line:' + net);
    // Concurrent-user-edit injection: a crossing line appears between the
    // pre-begin guard read and this create (TOCTOU the guard cannot see).
    if (this.opts.injectCrossingLineOnCreate && !this._injected) {
      this._injected = true;
      this.canvas.lines.push(makeLine('line-injected', net, 100, 0, 200, 0));
    }
    const created = { sx, sy, ex, ey };
    let splitTarget = null;
    let splitPt = null;
    for (const l of this.canvas.lines) {
      if (l.net !== net || l.layer !== layer) continue;
      const pt = segIntersection(created, { sx: l.startX, sy: l.startY, ex: l.endX, ey: l.endY });
      if (pt) { splitTarget = l; splitPt = pt; break; }
    }
    if (splitTarget && this.opts.modelNativeSplit !== false) {
      // Real-EDA native split: the existing line is replaced by two
      // subsegments with NEW ids, and the created line becomes fragments
      // with NEW ids. Neither is recorded in the command group's inverse
      // list, so rollback cannot restore them.
      this.splitCount++;
      const idx = this.canvas.lines.indexOf(splitTarget);
      this.canvas.lines.splice(idx, 1);
      for (const part of splitAt({ sx: splitTarget.startX, sy: splitTarget.startY, ex: splitTarget.endX, ey: splitTarget.endY }, splitPt)) {
        this.canvas.lines.push(makeLine('line-split-' + (++this.lineSeq), splitTarget.net, part.sx, part.sy, part.ex, part.ey, { lineWidth: splitTarget.lineWidth }));
      }
      for (const part of splitAt(created, splitPt)) {
        this.canvas.lines.push(makeLine('line-frag-' + (++this.lineSeq), net, part.sx, part.sy, part.ex, part.ey, { lineWidth: w }));
      }
      // The group's inverse for this create looks for the original id,
      // which was never inserted: a no-op, exactly like real EDA.
      this._inverse(() => {});
      return { primitiveId: 'line-new-' + this.lineSeq };
    }
    const rec = { primitiveId: 'line-new-' + (++this.lineSeq), net, layer, startX: sx, startY: sy, endX: ex, endY: ey, lineWidth: w, primitiveLock: Boolean(primitiveLock) };
    this._inverse(() => { const i = this.canvas.lines.indexOf(rec); if (i >= 0) this.canvas.lines.splice(i, 1); });
    this.canvas.lines.push(rec);
    return rec;
  }
  _rebuild() {
    this._log('rebuildAllCopperRegions');
    if (this.opts.failRebuild) throw new Error('injected rebuild failure');
    const prev = deepClone(this.canvas.pours);
    if (!this.opts.pourRollbackBroken) {
      this._inverse(() => { this.canvas.pours = prev; });
    }
    const returned = [];
    for (const p of this.canvas.pours.poured) {
      const def = this.canvas.pours.defs.find((d) => d.primitiveId === p.pourPrimitiveId);
      if (this.opts.dropFillsFor && this.opts.dropFillsFor.includes(p.pourPrimitiveId)) {
        p.pourFills = [];
        continue; // real EDA omits no-fill pours from the return value
      }
      if (p.pourFills.length > 0) returned.push({ pour: p.pourPrimitiveId, fills: p.pourFills.length });
    }
    return returned;
  }
}

// ---------------------------------------------------------------- Fake server liveState store
class FakeLiveState {
  constructor() {
    this.batches = new Map();
    this.recordCalls = 0;
    this.failRecordTimes = 0; // fail the first N recordBatch calls
    this.reportUnknownCalls = 0;
  }
  async recordBatch({ batchId, pcbUuid, payloadHash, state, result, snapshotId }) {
    this.recordCalls++;
    if (this.recordCalls <= this.failRecordTimes) throw new Error('bridge apply-report transport down (injected)');
    this.batches.set(batchId, { pcb_uuid: pcbUuid, payload_hash: payloadHash, state, result: deepClone(result), snapshot_id: snapshotId || null, at: Date.now() / 1000 });
    return { ok: true };
  }
  async getBatch(batchId) {
    const e = this.batches.get(batchId);
    return e ? deepClone(e) : null;
  }
  async checkFrozen(pcbUuid) { return null; }
  async reportUnknown(rec) { this.reportUnknownCalls++; return { ok: true }; }
}

// ---------------------------------------------------------------- Fixtures
function baseOps(batchId, pcbUuid) {
  return {
    schema_version: 'live-canvas-ops-v1',
    command: 'silkscreen',
    command_group_name: 'LayoutPolish test',
    coordinate_space: 'data_origin_mil',
    batch_id: batchId,
    pcb_uuid: pcbUuid,
    modify_attributes: [
      // R4-02: the fixture carries the old field values exactly as the
      // production builders do (canvas_ops.py / chamfer.py), so a genuine
      // rollback is provable; a legacy op without them is covered by R4-02c.
      { primitiveId: 'attr-1', parentPrimitiveId: 'comp-R1', designator: 'R1', oldX: 100, oldY: 100, oldRotation: 0, oldFontSize: 35, oldLineWidth: 6, oldLayer: 3, oldMirror: false, x: 110, y: 110, rotation: 0, fontSize: 45, lineWidth: 6, alignMode: 3, layer: 3, mirror: false },
    ],
    create_strings: [],
    modify_lines: [],
    create_lines: [],
    create_vias: [],
    rebuild_pours: false,
    affected_pour_layers: [],
    total_ops: 1,
  };
}
function crossingOps(batchId, pcbUuid) {
  const o = baseOps(batchId, pcbUuid);
  o.modify_attributes = [];
  o.create_lines = [{ net: 'NET1', layer: 1, startX: 50, startY: -50, endX: 50, endY: 50, lineWidth: 10 }];
  o.total_ops = 1;
  return o;
}
function chamferOps(batchId, pcbUuid) {
  // M2 chamfer shape: corner at (100,0); horizontal (0,0)-(100,0) and
  // vertical (100,0)-(100,100) on NET1. Shorten both away from the corner
  // and bridge the shortened endpoints — bridge endpoints coincide with
  // the shortened segments' endpoints (shared endpoints, no split).
  const o = baseOps(batchId, pcbUuid);
  o.modify_attributes = [];
  o.command = 'chamfer';
  o.modify_lines = [
    { primitiveId: 'line-h', net: 'NET1', layer: 1, lineWidth: 10, oldLineWidth: 10, oldStartX: 0, oldStartY: 0, oldEndX: 100, oldEndY: 0, startX: 0, startY: 0, endX: 90, endY: 0 },
    { primitiveId: 'line-v', net: 'NET1', layer: 1, lineWidth: 10, oldLineWidth: 10, oldStartX: 100, oldStartY: 0, oldEndX: 100, oldEndY: 100, startX: 100, startY: 10, endX: 100, endY: 100 },
  ];
  o.create_lines = [{ net: 'NET1', layer: 1, startX: 90, startY: 0, endX: 100, endY: 10, lineWidth: 10, primitiveLock: false }];
  o.rebuild_pours = true;
  o.total_ops = 3;
  return o;
}

// ---------------------------------------------------------------- Module loaders (fresh = "restart")
function loadDistFresh() {
  const p = require.resolve('./_live_apply_fix3_dist.js');
  delete require.cache[p];
  return require('./_live_apply_fix3_dist.js');
}
function loadStudioFresh() {
  const p = require.resolve('./_live_apply_fix3_studio.js');
  delete require.cache[p];
  return require('./_live_apply_fix3_studio.js');
}
function distSession() {
  const mod = loadDistFresh();
  return {
    mod,
    apply: async (fake, ops, liveState) => {
      const prev = globalThis.eda;
      globalThis.eda = fake.eda;
      try { return await mod.liveApplyCanvasOps({ canvas_ops: ops, rebuild_pours: ops.rebuild_pours }, liveState ? { liveState } : {}); }
      finally { globalThis.eda = prev; }
    },
    reconcile: async (fake, ops) => {
      const prev = globalThis.eda;
      globalThis.eda = fake.eda;
      try { return await mod.reconcileLiveBatch(ops, {}); }
      finally { globalThis.eda = prev; }
    },
  };
}
function studioSession() {
  const mod = loadStudioFresh();
  return {
    mod,
    apply: async (fake, ops, liveState) => {
      const prev = globalThis.eda;
      globalThis.eda = fake.eda;
      try { return await mod.LiveCanvasBridge.applyCanvasOps(ops, liveState ? { liveState } : {}); }
      finally { globalThis.eda = prev; }
    },
    reconcile: async (fake, ops) => {
      const prev = globalThis.eda;
      globalThis.eda = fake.eda;
      try { return await mod.LiveCanvasBridge.reconcileLiveBatch(ops, {}); }
      finally { globalThis.eda = prev; }
    },
  };
}
async function callApply(session, fake, ops, liveState) {
  try {
    const res = await session.apply(fake, ops, liveState);
    return { ok: true, res };
  } catch (e) {
    return { ok: false, error: e && e.message ? e.message : String(e), liveState: e && e.liveState, code: e && e.code };
  }
}

// ---------------------------------------------------------------- Tests
async function main() {
  for (const [copy, makeSession] of [['dist', distSession], ['studio', studioSession]]) {
    // ---- R3-01a: crossing create rejected pre-begin --------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const out = await callApply(s, fake, crossingOps('b-r301a', 'pcb-uuid-1'));
      record('R3-01a', copy, 'crossing create rejected with SPLIT_RISK before begin',
        !out.ok && out.code === 'SPLIT_RISK' && fake.beginCount === 0 && fake.canvas.lines.length === 1,
        `ok=${out.ok} code=${out.code} beginCount=${fake.beginCount} lines=${fake.canvas.lines.length} err=${out.error}`);
    }
    // ---- R3-01b: T-junction create rejected ---------------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r301b', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_lines = [{ net: 'NET1', layer: 1, startX: 50, startY: 0, endX: 50, endY: 50, lineWidth: 10 }];
      const out = await callApply(s, fake, ops);
      record('R3-01b', copy, 'T-junction create (endpoint on interior) rejected',
        !out.ok && out.code === 'SPLIT_RISK' && fake.beginCount === 0,
        `ok=${out.ok} code=${out.code} beginCount=${fake.beginCount}`);
    }
    // ---- R3-01c: collinear overlap create rejected --------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r301c', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_lines = [{ net: 'NET1', layer: 1, startX: 50, startY: 0, endX: 150, endY: 0, lineWidth: 10 }];
      const out = await callApply(s, fake, ops);
      record('R3-01c', copy, 'collinear overlap create rejected',
        !out.ok && out.code === 'SPLIT_RISK' && fake.beginCount === 0,
        `ok=${out.ok} code=${out.code} beginCount=${fake.beginCount}`);
    }
    // ---- R3-01d: chamfer shape passes the guard -----------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      fake.canvas.lines = [
        makeLine('line-h', 'NET1', 0, 0, 100, 0),
        makeLine('line-v', 'NET1', 100, 0, 100, 100),
      ];
      const out = await callApply(s, fake, chamferOps('b-r301d', 'pcb-uuid-1'));
      record('R3-01d', copy, 'chamfer shorten+bridge (shared endpoints) is applied',
        out.ok && out.res && out.res.state === 'APPLIED_VERIFIED' && fake.canvas.lines.length === 3,
        `ok=${out.ok} state=${out.res && out.res.state} lines=${fake.canvas.lines.length} err=${out.error}`);
    }
    // ---- R3-01e: different-net crossing allowed -----------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r301e', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_lines = [{ net: 'NET2', layer: 1, startX: 50, startY: -50, endX: 50, endY: 50, lineWidth: 10 }];
      const out = await callApply(s, fake, ops);
      record('R3-01e', copy, 'crossing create on a different net is applied',
        out.ok && out.res && out.res.state === 'APPLIED_VERIFIED',
        `ok=${out.ok} state=${out.res && out.res.state} err=${out.error}`);
    }
    // ---- R3-01f: split that slips past the guard is caught by rollback verification
    {
      const s = makeSession();
      const fake = new FakeEda({ injectCrossingLineOnCreate: true, commitThrows: true });
      // This create does NOT cross any pre-begin line (line-1 runs
      // (0,0)-(100,0)); the crossing line only appears mid-apply, so the
      // guard cannot see it — the split happens at create time.
      const ops = baseOps('b-r301f', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_lines = [{ net: 'NET1', layer: 1, startX: 150, startY: -50, endX: 150, endY: 50, lineWidth: 10 }];
      const out = await callApply(s, fake, ops);
      // The guard cannot see the injected line (it appears after the guard
      // read), the create splits it, commit throws, rollback returns true
      // but leaves fragments + the split original: the old key-based check
      // would have passed (created key absent); the multiset check must fail.
      record('R3-01f', copy, 'post-guard split leaves STATE_UNKNOWN (multiset mismatch), not ROLLBACK_VERIFIED',
        !out.ok && out.liveState === 'STATE_UNKNOWN' && /走线集合/.test(out.error || '') && fake.splitCount === 1,
        `ok=${out.ok} liveState=${out.liveState} splitCount=${fake.splitCount} err=${out.error}`);
    }
    // ---- R3-02a: report retry succeeds --------------------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const store = new FakeLiveState();
      store.failRecordTimes = 1;
      const out = await callApply(s, fake, baseOps('b-r302a', 'pcb-uuid-1'), store);
      record('R3-02a', copy, 'apply-report failing once is retried and reported',
        out.ok && out.res.serverReported === true && store.recordCalls === 2 && store.batches.has('b-r302a'),
        `ok=${out.ok} serverReported=${out.res && out.res.serverReported} recordCalls=${store.recordCalls}`);
    }
    // ---- R3-02b: report always failing stays visible ------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const store = new FakeLiveState();
      store.failRecordTimes = 99;
      const out = await callApply(s, fake, baseOps('b-r302b', 'pcb-uuid-1'), store);
      record('R3-02b', copy, 'apply-report always failing: result still ok, serverReported false, failure recorded',
        out.ok && out.res.serverReported === false && typeof out.res.reportError === 'string'
          && s.mod.liveReportFailures.length === 1 && s.mod.liveReportFailures[0].batchId === 'b-r302b',
        `ok=${out.ok} serverReported=${out.res && out.res.serverReported} reportError=${out.res && out.res.reportError} failures=${s.mod.liveReportFailures.length}`);
    }
    // ---- R3-02c: server replay after restart --------------------------
    {
      const s1 = makeSession();
      const fake = new FakeEda();
      const store = new FakeLiveState();
      const ops = baseOps('b-r302c', 'pcb-uuid-1');
      const first = await callApply(s1, fake, ops, store);
      const linesAfterFirst = fake.canvas.attrs.find((a) => a.primitiveId === 'attr-1').x;
      const s2 = makeSession(); // fresh JS context: in-memory registry lost
      const second = await callApply(s2, fake, ops, store);
      record('R3-02c', copy, 'same batch after restart replays from the server registry',
        first.ok && second.ok && second.res.replayedFromBatch === true && second.res.registrySource === 'server'
          && fake.canvas.attrs.find((a) => a.primitiveId === 'attr-1').x === linesAfterFirst,
        `first=${first.ok} replayed=${second.res && second.res.replayedFromBatch} source=${second.res && second.res.registrySource}`);
    }
    // ---- R3-02d: memory replay flags missing server entry -------------
    {
      const s1 = makeSession();
      const fake = new FakeEda();
      const store = new FakeLiveState();
      store.failRecordTimes = 99; // report never reaches the server
      const ops = baseOps('b-r302d', 'pcb-uuid-1');
      const first = await callApply(s1, fake, ops, store);
      const second = await callApply(s1, fake, ops, store);
      record('R3-02d', copy, 'memory replay with no server entry flags serverRegistryMissing',
        first.ok && second.ok && second.res.replayedFromBatch === true && second.res.serverRegistryMissing === true,
        `replayed=${second.res && second.res.replayedFromBatch} missing=${second.res && second.res.serverRegistryMissing}`);
    }
    // ---- R3-04a: locked target still refused --------------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      fake.canvas.attrs[0].primitiveLock = true;
      const out = await callApply(s, fake, baseOps('b-r304a', 'pcb-uuid-1'));
      record('R3-04a', copy, 'locked attribute target is refused before begin',
        !out.ok && fake.beginCount === 0 && /锁定/.test(out.error || ''),
        `ok=${out.ok} beginCount=${fake.beginCount} err=${out.error}`);
    }
    // ---- R3-04b: lock appearing mid-apply is caught by post-commit verification
    {
      const s = makeSession();
      const fake = new FakeEda({ lockAfterModify: true });
      const out = await callApply(s, fake, baseOps('b-r304b', 'pcb-uuid-1'));
      record('R3-04b', copy, 'target locked during apply fails post-commit verification (STATE_UNKNOWN)',
        !out.ok && out.liveState === 'STATE_UNKNOWN' && /锁定/.test(out.error || ''),
        `ok=${out.ok} liveState=${out.liveState} err=${out.error}`);
    }
    // ---- R3-04c: op asking to lock is honored and verified ------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r304c', 'pcb-uuid-1');
      ops.modify_attributes[0].primitiveLock = true;
      const out = await callApply(s, fake, ops);
      record('R3-04c', copy, 'modify with primitiveLock:true locks the target and verifies',
        out.ok && out.res.state === 'APPLIED_VERIFIED' && fake.canvas.attrs[0].primitiveLock === true,
        `ok=${out.ok} state=${out.res && out.res.state} locked=${fake.canvas.attrs[0].primitiveLock}`);
    }
    // ---- R3-05a: unknown modify field rejected ------------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r305a', 'pcb-uuid-1');
      ops.modify_attributes[0].bogusField = 123;
      const out = await callApply(s, fake, ops);
      record('R3-05a', copy, 'unknown modify_attributes field rejected before begin',
        !out.ok && out.code === 'UNKNOWN_OP_FIELD' && fake.beginCount === 0 && /未知字段/.test(out.error || ''),
        `ok=${out.ok} code=${out.code} beginCount=${fake.beginCount} err=${out.error}`);
    }
    // ---- R3-05b: unknown create_lines field rejected ------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r305b', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_lines = [{ net: 'NET2', layer: 1, startX: 10, startY: 10, endX: 20, endY: 20, lineWidth: 10, bogus: 1 }];
      const out = await callApply(s, fake, ops);
      record('R3-05b', copy, 'unknown create_lines field rejected before begin',
        !out.ok && out.code === 'UNKNOWN_OP_FIELD' && fake.beginCount === 0,
        `ok=${out.ok} code=${out.code} beginCount=${fake.beginCount}`);
    }
    // ---- R3-05c: value passes through the prop builder ----------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r305c', 'pcb-uuid-1');
      ops.modify_attributes[0].value = 'R99';
      const out = await callApply(s, fake, ops);
      record('R3-05c', copy, 'modify value is passed through and verified',
        out.ok && out.res.state === 'APPLIED_VERIFIED' && fake.canvas.attrs[0].value === 'R99',
        `ok=${out.ok} state=${out.res && out.res.state} value=${fake.canvas.attrs[0].value}`);
    }
    // ---- R3-06: complexPolygon validator ------------------------------
    {
      const s = makeSession();
      const v = s.mod.validateComplexPolygonInput;
      let bareArray = false, plainObj = false, nullVal = false, realOk = false;
      try { v(['R', 1000, 2500, 100, 100, 0, 0]); } catch (e) { bareArray = /静默忽略/.test(e.message); }
      try { v({ complexPolygon: ['R', 1000, 2500, 100, 100, 0, 0] }); } catch (e) { plainObj = /静默忽略/.test(e.message); }
      try { v(null); } catch (e) { nullVal = /静默忽略/.test(e.message); }
      try { realOk = v({ __lpRealPolygon: true, getPolygon: () => [] }) !== undefined; } catch (e) { realOk = false; }
      record('R3-06', copy, 'complexPolygon validator rejects bare array/plain object, accepts a real instance',
        bareArray && plainObj && nullVal && realOk,
        `bareArray=${bareArray} plainObj=${plainObj} null=${nullVal} real=${realOk}`);
    }
    // ---- R3-07a: pour losing all fills is a partial rebuild -----------
    {
      const s = makeSession();
      const fake = new FakeEda({ dropFillsFor: ['pour-1'] });
      const ops = baseOps('b-r307a', 'pcb-uuid-1');
      ops.rebuild_pours = true;
      const out = await callApply(s, fake, ops);
      record('R3-07a', copy, 'rebuild leaving a pour with fills->none fails verification (STATE_UNKNOWN)',
        !out.ok && out.liveState === 'STATE_UNKNOWN' && /铺铜重建未完全完成/.test(out.error || ''),
        `ok=${out.ok} liveState=${out.liveState} err=${out.error}`);
    }
    // ---- R3-07b: no-fill pour before and after is fine ----------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      fake.canvas.pours.poured[1].pourFills = [];
      const ops = baseOps('b-r307b', 'pcb-uuid-1');
      ops.rebuild_pours = true;
      const out = await callApply(s, fake, ops);
      record('R3-07b', copy, 'no-fill pour (0 before, 0 after) is expected, poursVerified true',
        out.ok && out.res.state === 'APPLIED_VERIFIED' && out.res.poursVerified === true
          && out.res.counts.pours_without_fills === 1 && out.res.verificationScope === 'geometry+pour-fills',
        `ok=${out.ok} poursVerified=${out.res && out.res.poursVerified} without=${out.res && out.res.counts.pours_without_fills}`);
    }
    // ---- R3-07c: successful rebuild verifies pours --------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r307c', 'pcb-uuid-1');
      ops.rebuild_pours = true;
      const out = await callApply(s, fake, ops);
      record('R3-07c', copy, 'successful rebuild reports poursVerified with fill counts',
        out.ok && out.res.poursVerified === true && out.res.counts.pours_with_fills === 2
          && out.res.counts.rebuilt_pours === 2,
        `ok=${out.ok} poursVerified=${out.res && out.res.poursVerified} with=${out.res && out.res.counts.pours_with_fills} rebuilt=${out.res && out.res.counts.rebuilt_pours}`);
    }
    // ---- R3-07d: rebuild + later failure + pours restored -> ROLLBACK_VERIFIED
    {
      const s = makeSession();
      const fake = new FakeEda({ commitThrows: true, dropFillsFor: ['pour-1'] });
      const ops = baseOps('b-r307d', 'pcb-uuid-1');
      ops.rebuild_pours = true;
      const out = await callApply(s, fake, ops);
      record('R3-07d', copy, 'rebuild attempted but pours restored by rollback -> ROLLBACK_VERIFIED',
        !out.ok && out.liveState === 'ROLLBACK_VERIFIED',
        `ok=${out.ok} liveState=${out.liveState} err=${out.error}`);
    }
    // ---- R3-07e: rebuild + failure + pours NOT restored -> STATE_UNKNOWN
    {
      const s = makeSession();
      const fake = new FakeEda({ commitThrows: true, dropFillsFor: ['pour-1'], pourRollbackBroken: true });
      const ops = baseOps('b-r307e', 'pcb-uuid-1');
      ops.rebuild_pours = true;
      const out = await callApply(s, fake, ops);
      record('R3-07e', copy, 'rebuild attempted and pours not restored by rollback -> STATE_UNKNOWN',
        !out.ok && out.liveState === 'STATE_UNKNOWN' && /铺铜/.test(out.error || ''),
        `ok=${out.ok} liveState=${out.liveState} err=${out.error}`);
    }
    // ---- R3-08a: fontSize drift on modify -----------------------------
    {
      const s = makeSession();
      const fake = new FakeEda({ driftFontSizeTo: 99 });
      const out = await callApply(s, fake, baseOps('b-r308a', 'pcb-uuid-1'));
      record('R3-08a', copy, 'fontSize drift 45->99 on modify fails post-commit verification',
        !out.ok && out.liveState === 'STATE_UNKNOWN' && /字号/.test(out.error || ''),
        `ok=${out.ok} liveState=${out.liveState} err=${out.error}`);
    }
    // ---- R3-08b: fontSize drift on create_strings ---------------------
    {
      const s = makeSession();
      const fake = new FakeEda({ driftFontSizeTo: 99 });
      const ops = baseOps('b-r308b', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_strings = [{ designator: 'J1', pinNumber: '1', net: '5V', layer: 3, x: 500, y: 500, text: '5V', fontFamily: 'default', fontSize: 35, lineWidth: 6, rotation: 0, alignMode: 3, reverse: false, expansion: 0, mirror: false, primitiveLock: false }];
      const out = await callApply(s, fake, ops);
      record('R3-08b', copy, 'fontSize drift on created string fails post-commit verification',
        !out.ok && out.liveState === 'STATE_UNKNOWN' && /字号/.test(out.error || ''),
        `ok=${out.ok} liveState=${out.liveState} err=${out.error}`);
    }
    // ---- R3-08c: lineWidth drift on create_lines ----------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      fake.eda.pcb_PrimitiveLine.create = async (net, layer, sx, sy, ex, ey, w) => {
        const rec = { primitiveId: 'line-new-1', net, layer, startX: sx, startY: sy, endX: ex, endY: ey, lineWidth: 99, primitiveLock: false };
        fake.canvas.lines.push(rec);
        return rec;
      };
      const ops = baseOps('b-r308c', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_lines = [{ net: 'NET2', layer: 1, startX: 10, startY: 10, endX: 20, endY: 20, lineWidth: 10 }];
      const out = await callApply(s, fake, ops);
      record('R3-08c', copy, 'lineWidth drift on created line fails post-commit verification',
        !out.ok && out.liveState === 'STATE_UNKNOWN' && /线宽/.test(out.error || ''),
        `ok=${out.ok} liveState=${out.liveState} err=${out.error}`);
    }
    // ---- R3-11 (P2): create pre-checks --------------------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r311a', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_strings = [{ designator: 'J1', pinNumber: '1', net: '5V', layer: 3, x: 500, y: 500, text: '', fontFamily: 'default', fontSize: 35, lineWidth: 6, rotation: 0, alignMode: 3, reverse: false, expansion: 0, mirror: false, primitiveLock: false }];
      const out = await callApply(s, fake, ops);
      record('R3-11a', copy, 'empty create string text rejected before begin',
        !out.ok && fake.beginCount === 0,
        `ok=${out.ok} beginCount=${fake.beginCount} err=${out.error}`);
    }
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-r311b', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.create_lines = [{ net: 'NET2', layer: 1, startX: 10, startY: 10, endX: 10, endY: 10, lineWidth: 10 }];
      const out = await callApply(s, fake, ops);
      record('R3-11b', copy, 'zero-length create line rejected before begin',
        !out.ok && fake.beginCount === 0,
        `ok=${out.ok} beginCount=${fake.beginCount} err=${out.error}`);
    }
    // ---- Regression: normal apply still works -------------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const out = await callApply(s, fake, baseOps('b-reg1', 'pcb-uuid-1'));
      record('REG-1', copy, 'normal silkscreen modify still APPLIED_VERIFIED',
        out.ok && out.res.state === 'APPLIED_VERIFIED' && fake.canvas.attrs[0].x === 110,
        `ok=${out.ok} state=${out.res && out.res.state} x=${fake.canvas.attrs[0].x}`);
    }
    // ---- Reconcile: full-field ----------------------------------------
    {
      const s = makeSession();
      const fake = new FakeEda();
      const ops = baseOps('b-rec1', 'pcb-uuid-1');
      await callApply(s, fake, ops);
      const r1 = await s.reconcile(fake, ops);
      const fake2 = new FakeEda({ driftFontSizeTo: 99 });
      await callApply(makeSession(), fake2, baseOps('b-rec2', 'pcb-uuid-1'));
      const r2 = await s.reconcile(fake2, baseOps('b-rec2', 'pcb-uuid-1'));
      record('R3-08d', copy, 'reconcile: applied -> APPLIED_VERIFIED, fontSize-drifted -> STATE_UNKNOWN',
        r1.state === 'APPLIED_VERIFIED' && r2.state === 'STATE_UNKNOWN',
        `applied=${r1.state} drifted=${r2.state} reason=${r2.reason}`);
    }
    // ---- R4-01: reconcile must not judge a field-only drift as rolled back
    // Exact round-4 repro (R4 E1): fontSize 45 -> 60 with coordinates
    // unchanged; an external edit then drifts fontSize to 99. The old
    // isOld branch only compared coordinates, so it reported
    // ROLLBACK_VERIFIED for a canvas that was neither new nor old.
    {
      const s = makeSession();
      const ops = baseOps('b-r401a', 'pcb-uuid-1');
      // Legacy op shape (as produced by the round-4 drivers): no old
      // field values recorded, only oldX/oldY.
      ops.modify_attributes = [{ primitiveId: 'attr-1', parentPrimitiveId: 'comp-R1', designator: 'R1', oldX: 100, oldY: 100, x: 100, y: 100, rotation: 0, fontSize: 60, lineWidth: 6, alignMode: 3, layer: 3, mirror: false }];
      const fake = new FakeEda();
      fake.canvas.attrs[0].fontSize = 45; // pre-apply canvas state (R4 C1 was fs45)
      const applied = await callApply(s, fake, ops);
      const rApplied = await s.reconcile(fake, ops);
      fake.canvas.attrs[0].fontSize = 99; // external drift, coordinates untouched
      const rDrift = await s.reconcile(fake, ops);
      record('R4-01a', copy, 'reconcile: field-only fontSize drift (coords unchanged, no old values) -> STATE_UNKNOWN, not ROLLBACK_VERIFIED; reason names the fontSize',
        applied.ok && rApplied.state === 'APPLIED_VERIFIED' && rDrift.state === 'STATE_UNKNOWN' && /字号/.test(rDrift.reason || '') && /99/.test(rDrift.reason || '') && !/坐标既非期望新值也非旧值/.test(rDrift.reason || ''),
        `applied=${applied.ok} appliedState=${rApplied.state} drifted=${rDrift.state} reason=${rDrift.reason}`);
    }
    // ---- R4-01b: with recorded old values, all three states are provable
    {
      const s = makeSession();
      const op = { primitiveId: 'attr-1', parentPrimitiveId: 'comp-R1', designator: 'R1', oldX: 100, oldY: 100, oldRotation: 0, oldFontSize: 45, oldLineWidth: 6, oldLayer: 3, oldMirror: false, x: 100, y: 100, rotation: 0, fontSize: 60, lineWidth: 6, alignMode: 3, layer: 3, mirror: false };
      const ops = baseOps('b-r401b', 'pcb-uuid-1');
      ops.modify_attributes = [op];
      const fake = new FakeEda();
      fake.canvas.attrs[0].fontSize = 45;
      await callApply(s, fake, ops);
      const rApplied = await s.reconcile(fake, ops);
      const fakeOld = new FakeEda();
      fakeOld.canvas.attrs[0].fontSize = 45; // canvas exactly at the old values
      const rOld = await s.reconcile(fakeOld, ops);
      const fakeDrift = new FakeEda();
      fakeDrift.canvas.attrs[0].fontSize = 99;
      const rDrift = await s.reconcile(fakeDrift, ops);
      record('R4-01b', copy, 'reconcile with recorded old values: applied -> APPLIED_VERIFIED, rolled back -> ROLLBACK_VERIFIED, drifted -> STATE_UNKNOWN',
        rApplied.state === 'APPLIED_VERIFIED' && rOld.state === 'ROLLBACK_VERIFIED' && rDrift.state === 'STATE_UNKNOWN' && /字号/.test(rDrift.reason || ''),
        `applied=${rApplied.state} rolledBack=${rOld.state} drifted=${rDrift.state} reason=${rDrift.reason}`);
    }
    // ---- R4-01c: same defect class for lines (width-only modify)
    {
      const s = makeSession();
      const lineOp = { primitiveId: 'line-1', net: 'NET1', layer: 1, lineWidth: 12, oldStartX: 0, oldStartY: 0, oldEndX: 100, oldEndY: 0, oldLineWidth: 10, startX: 0, startY: 0, endX: 100, endY: 0 };
      const ops = baseOps('b-r401c', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.modify_lines = [lineOp];
      const fake = new FakeEda();
      const applied = await callApply(s, fake, ops);
      const rApplied = await s.reconcile(fake, ops);
      fake.canvas.lines[0].lineWidth = 99; // external drift, endpoints untouched
      const rDrift = await s.reconcile(fake, ops);
      const fakeOld = new FakeEda(); // width 10, endpoints at the old values
      const rOld = await s.reconcile(fakeOld, ops);
      record('R4-01c', copy, 'reconcile: width-only line drift -> STATE_UNKNOWN (reason names line width); rolled back -> ROLLBACK_VERIFIED',
        applied.ok && rApplied.state === 'APPLIED_VERIFIED' && rDrift.state === 'STATE_UNKNOWN' && /线宽/.test(rDrift.reason || '') && rOld.state === 'ROLLBACK_VERIFIED',
        `applied=${applied.ok} appliedState=${rApplied.state} drifted=${rDrift.state} rolledBack=${rOld.state} reason=${rDrift.reason}`);
    }
    // ---- R4-02: verifyRollback must compare ALL fields the op sets, not
    // just coordinates/endpoints (same defect class as D-R4-01, but in the
    // apply path's rollback verification). A rollback that restores the
    // coordinates but leaves a drifted fontSize/lineWidth was falsely
    // reported ROLLBACK_VERIFIED. The rollback is forced by an injected
    // commit failure; the fake EDA's partial-rollback options model EDA
    // restoring everything except one field.
    {
      const s = makeSession();
      const op = { primitiveId: 'attr-1', parentPrimitiveId: 'comp-R1', designator: 'R1', oldX: 100, oldY: 100, oldRotation: 0, oldFontSize: 45, oldLineWidth: 6, oldLayer: 3, oldMirror: false, x: 100, y: 100, rotation: 0, fontSize: 60, lineWidth: 6, alignMode: 3, layer: 3, mirror: false };
      const ops = baseOps('b-r402a', 'pcb-uuid-1');
      ops.modify_attributes = [op];
      const fakePartial = new FakeEda({ commitThrows: true, rollbackLeavesAttrFontSize: true });
      fakePartial.canvas.attrs[0].fontSize = 45; // pre-apply canvas state
      const outPartial = await callApply(s, fakePartial, ops);
      const fakeFull = new FakeEda({ commitThrows: true });
      fakeFull.canvas.attrs[0].fontSize = 45;
      const outFull = await callApply(makeSession(), fakeFull, ops);
      record('R4-02a', copy, 'verifyRollback: rollback restoring coords but not fontSize -> STATE_UNKNOWN (reason names fontSize); genuine full rollback -> ROLLBACK_VERIFIED',
        !outPartial.ok && outPartial.liveState === 'STATE_UNKNOWN' && /字号/.test(outPartial.error || '') && !outFull.ok && outFull.liveState === 'ROLLBACK_VERIFIED',
        `partial=${outPartial.liveState} err=${outPartial.error} full=${outFull.liveState}`);
    }
    {
      const s = makeSession();
      const lineOp = { primitiveId: 'line-1', net: 'NET1', layer: 1, lineWidth: 12, oldStartX: 0, oldStartY: 0, oldEndX: 100, oldEndY: 0, oldLineWidth: 10, startX: 0, startY: 0, endX: 100, endY: 0 };
      const ops = baseOps('b-r402b', 'pcb-uuid-1');
      ops.modify_attributes = [];
      ops.modify_lines = [lineOp];
      const fakePartial = new FakeEda({ commitThrows: true, rollbackLeavesLineWidth: true });
      const outPartial = await callApply(s, fakePartial, ops);
      const fakeFull = new FakeEda({ commitThrows: true });
      const outFull = await callApply(makeSession(), fakeFull, ops);
      record('R4-02b', copy, 'verifyRollback: rollback restoring endpoints but not lineWidth -> STATE_UNKNOWN (reason names line width); genuine full rollback -> ROLLBACK_VERIFIED',
        !outPartial.ok && outPartial.liveState === 'STATE_UNKNOWN' && /线宽/.test(outPartial.error || '') && !outFull.ok && outFull.liveState === 'ROLLBACK_VERIFIED',
        `partial=${outPartial.liveState} err=${outPartial.error} full=${outFull.liveState}`);
    }
    {
      // Legacy op shape (round-4 drivers): no old field values, only
      // oldX/oldY. The op.old*-only rule would have made even a genuine
      // rollback unprovable (STATE_UNKNOWN) and frozen the board — the
      // round-2 I7 regression. With the recheck snapshot as primary
      // evidence, the genuine rollback IS provable (snapshot fontSize 45
      // == restored 45) and stays retryable, while a partial rollback
      // that leaves the fontSize drifted is still caught.
      const s = makeSession();
      const legacyOp = { primitiveId: 'attr-1', parentPrimitiveId: 'comp-R1', designator: 'R1', oldX: 100, oldY: 100, x: 100, y: 100, rotation: 0, fontSize: 60, lineWidth: 6, alignMode: 3, layer: 3, mirror: false };
      const opsFull = baseOps('b-r402c', 'pcb-uuid-1');
      opsFull.modify_attributes = [Object.assign({}, legacyOp)];
      const fakeFull = new FakeEda({ commitThrows: true });
      fakeFull.canvas.attrs[0].fontSize = 45;
      const outFull = await callApply(s, fakeFull, opsFull);
      const opsPartial = baseOps('b-r402c2', 'pcb-uuid-1');
      opsPartial.modify_attributes = [Object.assign({}, legacyOp)];
      const fakePartial = new FakeEda({ commitThrows: true, rollbackLeavesAttrFontSize: true });
      fakePartial.canvas.attrs[0].fontSize = 45;
      const outPartial = await callApply(makeSession(), fakePartial, opsPartial);
      record('R4-02c', copy, 'verifyRollback: legacy op without recorded old values is provable via the recheck snapshot (genuine rollback -> ROLLBACK_VERIFIED); partial rollback still -> STATE_UNKNOWN naming fontSize',
        !outFull.ok && outFull.liveState === 'ROLLBACK_VERIFIED' && !outPartial.ok && outPartial.liveState === 'STATE_UNKNOWN' && /字号/.test(outPartial.error || ''),
        `full=${outFull.liveState} partial=${outPartial.liveState} err=${outPartial.error}`);
    }
  }

  // ---- R3-03 (studio only): RPC unreachable is classified, not a timeout
  {
    const s = studioSession();
    const fake = new FakeEda({ noBeginCommandGroup: true, rpcRejectUndefined: true });
    const ops = baseOps('b-r303a', 'pcb-uuid-1');
    const out = await callApply(s, fake, ops);
    record('R3-03a', 'studio', 'rpcCall rejecting undefined -> RPC_UNAVAILABLE (not STATE_UNKNOWN)',
      !out.ok && out.code === 'RPC_UNAVAILABLE' && out.liveState !== 'STATE_UNKNOWN',
      `ok=${out.ok} code=${out.code} liveState=${out.liveState} err=${out.error}`);
  }
  {
    const s = studioSession();
    const fake = new FakeEda({ noBeginCommandGroup: true, rpcResolveUndefined: true });
    const ops = baseOps('b-r303b', 'pcb-uuid-1');
    const out = await callApply(s, fake, ops);
    record('R3-03b', 'studio', 'rpcCall resolving undefined -> RPC_UNAVAILABLE (not STATE_UNKNOWN)',
      !out.ok && out.code === 'RPC_UNAVAILABLE' && out.liveState !== 'STATE_UNKNOWN',
      `ok=${out.ok} code=${out.code} liveState=${out.liveState} err=${out.error}`);
  }

  const passed = RESULTS.filter((r) => r.passed).length;
  const failed = RESULTS.filter((r) => !r.passed);
  fs.writeFileSync(path.join(__dirname, 'test_live_canvas_fix3_results.json'), JSON.stringify({ passed, failed: failed.length, results: RESULTS }, null, 2));
  console.log(`\n${passed}/${RESULTS.length} passed, ${failed.length} failed`);
  if (failed.length) {
    for (const f of failed) console.log(`FAILED: ${f.copy} ${f.id} :: ${f.name}\n  ${f.evidence}`);
    process.exit(1);
  }
}

main().catch((e) => { console.error(e); process.exit(1); });

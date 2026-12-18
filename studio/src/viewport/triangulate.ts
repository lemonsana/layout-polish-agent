/**
 * Pure TypeScript polygon-with-holes triangulator (adapted Earcut algorithm).
 * Zero external dependencies. Converts PCB copper pours (`outer` + `holes`)
 * into flat Float32Array triangle vertex pairs `[x0, y0, x1, y1, x2, y2, ...]`
 * suitable for direct WebGL2 VBO upload.
 */

interface EarNode {
  i: number;
  x: number;
  y: number;
  prev: EarNode | null;
  next: EarNode | null;
  z: number;
  prevZ: EarNode | null;
  nextZ: EarNode | null;
  steiner: boolean;
}

function createNode(i: number, x: number, y: number): EarNode {
  return { i, x, y, prev: null, next: null, z: 0, prevZ: null, nextZ: null, steiner: false };
}

function area2(p: EarNode, q: EarNode, r: EarNode): number {
  return (q.y - p.y) * (r.x - q.x) - (q.x - p.x) * (r.y - q.y);
}

function equalsNode(p1: EarNode, p2: EarNode): boolean {
  return p1.x === p2.x && p1.y === p2.y;
}

function signedRingArea(ring: [number, number][]): number {
  let sum = 0;
  for (let i = 0, len = ring.length, j = len - 1; i < len; j = i++) {
    sum += (ring[j][0] - ring[i][0]) * (ring[i][1] + ring[j][1]);
  }
  return sum;
}

function insertNode(i: number, x: number, y: number, last: EarNode | null): EarNode {
  const p = createNode(i, x, y);
  if (!last) {
    p.prev = p;
    p.next = p;
  } else {
    p.next = last.next;
    p.prev = last;
    if (last.next) last.next.prev = p;
    last.next = p;
  }
  return p;
}

function removeNode(p: EarNode): void {
  if (p.next) p.next.prev = p.prev;
  if (p.prev) p.prev.next = p.next;
  if (p.prevZ) p.prevZ.nextZ = p.nextZ;
  if (p.nextZ) p.nextZ.prevZ = p.prevZ;
}

function filterPoints(start: EarNode | null, end?: EarNode | null): EarNode | null {
  if (!start) return start;
  let stop = end || start;
  let p = start;
  let again: boolean;
  do {
    again = false;
    if (!p.steiner && p.next && p.prev && (equalsNode(p, p.next) || area2(p.prev, p, p.next) === 0)) {
      removeNode(p);
      p = stop = p.prev;
      if (p === p.next) break;
      again = true;
    } else {
      if (!p.next) break;
      p = p.next;
    }
  } while (again || p !== stop);
  return stop;
}

function linkedList(ring: [number, number][], startIdx: number, clockwise: boolean): EarNode | null {
  const len = ring.length;
  if (len < 3) return null;
  let last: EarNode | null = null;
  if (clockwise === signedRingArea(ring) > 0) {
    for (let i = 0; i < len; i++) {
      last = insertNode(startIdx + i, ring[i][0], ring[i][1], last);
    }
  } else {
    for (let i = len - 1; i >= 0; i--) {
      last = insertNode(startIdx + i, ring[i][0], ring[i][1], last);
    }
  }
  if (last && last.next && equalsNode(last, last.next)) {
    removeNode(last);
    last = last.next;
  }
  return last;
}

function pointInTriangle(
  ax: number, ay: number,
  bx: number, by: number,
  cx: number, cy: number,
  px: number, py: number
): boolean {
  return (
    (cx - px) * (ay - py) >= (ax - px) * (cy - py) &&
    (ax - px) * (by - py) >= (bx - px) * (ay - py) &&
    (bx - px) * (cy - py) >= (cx - px) * (by - py)
  );
}

function pointInTriangleExceptFirst(a: EarNode, b: EarNode, c: EarNode, p: EarNode): boolean {
  return (
    !equalsNode(a, p) &&
    !equalsNode(b, p) &&
    !equalsNode(c, p) &&
    pointInTriangle(a.x, a.y, b.x, b.y, c.x, c.y, p.x, p.y)
  );
}

function zOrder(x: number, y: number, minX: number, minY: number, invSize: number): number {
  let xi = ((x - minX) * invSize) | 0;
  let yi = ((y - minY) * invSize) | 0;
  xi = Math.max(0, Math.min(32767, xi));
  yi = Math.max(0, Math.min(32767, yi));
  xi = (xi | (xi << 8)) & 0x00ff00ff;
  xi = (xi | (xi << 4)) & 0x0f0f0f0f;
  xi = (xi | (xi << 2)) & 0x33333333;
  xi = (xi | (xi << 1)) & 0x55555555;
  yi = (yi | (yi << 8)) & 0x00ff00ff;
  yi = (yi | (yi << 4)) & 0x0f0f0f0f;
  yi = (yi | (yi << 2)) & 0x33333333;
  yi = (yi | (yi << 1)) & 0x55555555;
  return xi | (yi << 1);
}

function sortLinkedZ(list: EarNode | null): EarNode | null {
  let inSize = 1;
  let head = list;
  let numMerges: number;
  do {
    let p = head;
    head = null;
    let tail: EarNode | null = null;
    numMerges = 0;
    while (p) {
      numMerges++;
      let q: EarNode | null = p;
      let pSize = 0;
      for (let i = 0; i < inSize; i++) {
        pSize++;
        q = q.nextZ;
        if (!q) break;
      }
      let qSize = inSize;
      while (pSize > 0 || (qSize > 0 && q)) {
        let e: EarNode;
        if (pSize !== 0 && (qSize === 0 || !q || p!.z <= q.z)) {
          e = p!;
          p = p!.nextZ;
          pSize--;
        } else {
          e = q!;
          q = q!.nextZ;
          qSize--;
        }
        if (tail) tail.nextZ = e;
        else head = e;
        e.prevZ = tail;
        tail = e;
      }
      p = q;
    }
    if (tail) tail.nextZ = null;
    inSize *= 2;
  } while (numMerges > 1);
  return head;
}

function indexCurve(start: EarNode, minX: number, minY: number, invSize: number): void {
  let p = start;
  do {
    if (p.z === 0) p.z = zOrder(p.x, p.y, minX, minY, invSize);
    p.prevZ = p.prev;
    p.nextZ = p.next;
    p = p.next!;
  } while (p !== start);
  if (p.prevZ) p.prevZ.nextZ = null;
  p.prevZ = null;
  sortLinkedZ(p);
}

function isEarHashed(ear: EarNode, minX: number, minY: number, invSize: number): boolean {
  const a = ear.prev!;
  const b = ear;
  const c = ear.next!;
  if (area2(a, b, c) >= 0) return false;
  const x0 = Math.min(a.x, b.x, c.x);
  const y0 = Math.min(a.y, b.y, c.y);
  const x1 = Math.max(a.x, b.x, c.x);
  const y1 = Math.max(a.y, b.y, c.y);
  const minZ = zOrder(x0, y0, minX, minY, invSize);
  const maxZ = zOrder(x1, y1, minX, minY, invSize);
  let p = ear.prevZ;
  let n = ear.nextZ;
  while (p && p.z >= minZ && n && n.z <= maxZ) {
    if (p.i !== a.i && p.i !== c.i && pointInTriangleExceptFirst(a, b, c, p) && area2(p.prev!, p, p.next!) >= 0) {
      return false;
    }
    p = p.prevZ;
    if (n.i !== a.i && n.i !== c.i && pointInTriangleExceptFirst(a, b, c, n) && area2(n.prev!, n, n.next!) >= 0) {
      return false;
    }
    n = n.nextZ;
  }
  while (p && p.z >= minZ) {
    if (p.i !== a.i && p.i !== c.i && pointInTriangleExceptFirst(a, b, c, p) && area2(p.prev!, p, p.next!) >= 0) {
      return false;
    }
    p = p.prevZ;
  }
  while (n && n.z <= maxZ) {
    if (n.i !== a.i && n.i !== c.i && pointInTriangleExceptFirst(a, b, c, n) && area2(n.prev!, n, n.next!) >= 0) {
      return false;
    }
    n = n.nextZ;
  }
  return true;
}

function isEar(ear: EarNode): boolean {
  const a = ear.prev!;
  const b = ear;
  const c = ear.next!;
  if (area2(a, b, c) >= 0) return false;
  let p = c.next!;
  while (p !== a) {
    if (pointInTriangleExceptFirst(a, b, c, p) && area2(p.prev!, p, p.next!) >= 0) {
      return false;
    }
    p = p.next!;
  }
  return true;
}

function getLeftmost(start: EarNode): EarNode {
  let p = start;
  let leftmost = start;
  do {
    if (p.x < leftmost.x || (p.x === leftmost.x && p.y < leftmost.y)) leftmost = p;
    p = p.next!;
  } while (p !== start);
  return leftmost;
}

function sectorContainsSector(m: EarNode, p: EarNode): boolean {
  return area2(m.prev!, m, p.prev!) < 0 && area2(p.next!, m, m.next!) < 0;
}

function locallyInside(a: EarNode, b: EarNode): boolean {
  return area2(a.prev!, a, a.next!) < 0
    ? area2(a, b, a.next!) >= 0 && area2(a, a.prev!, b) >= 0
    : area2(a, b, a.prev!) < 0 || area2(a, a.next!, b) < 0;
}

function findHoleBridge(hole: EarNode, outerNode: EarNode): EarNode | null {
  let p = outerNode;
  const hx = hole.x;
  const hy = hole.y;
  let qx = -Infinity;
  let m: EarNode | null = null;
  do {
    const pn = p.next!;
    if (hy <= p.y && hy >= pn.y && pn.y !== p.y) {
      const x = p.x + ((hy - p.y) * (pn.x - p.x)) / (pn.y - p.y);
      if (x <= hx && x > qx) {
        qx = x;
        m = p.x < pn.x ? p : pn;
        if (x === hx) return m;
      }
    }
    p = pn;
  } while (p !== outerNode);
  if (!m) return null;

  const stop = m;
  const mx = m.x;
  const my = m.y;
  let tanMin = Infinity;
  p = m;
  do {
    if (
      hx >= p.x && p.x >= mx && hx !== p.x &&
      pointInTriangle(hy < my ? hx : qx, hy, mx, my, hy < my ? qx : hx, hy, p.x, p.y)
    ) {
      const tan = Math.abs(hy - p.y) / (hx - p.x);
      if (locallyInside(p, hole) && (tan < tanMin || (tan === tanMin && (p.x > m.x || (p.x === m.x && sectorContainsSector(m, p)))))) {
        m = p;
        tanMin = tan;
      }
    }
    p = p.next!;
  } while (p !== stop);
  return m;
}

function splitPolygon(a: EarNode, b: EarNode): EarNode {
  const a2 = createNode(a.i, a.x, a.y);
  const b2 = createNode(b.i, b.x, b.y);
  const an = a.next!;
  const bp = b.prev!;
  a.next = b;
  b.prev = a;
  a2.next = an;
  an.prev = a2;
  b2.next = a2;
  a2.prev = b2;
  bp.next = b2;
  b2.prev = bp;
  return b2;
}

function eliminateHole(hole: EarNode, outerNode: EarNode): EarNode {
  const bridge = findHoleBridge(hole, outerNode);
  if (!bridge) return outerNode;
  const bridgeReverse = splitPolygon(bridge, hole);
  filterPoints(bridgeReverse, bridgeReverse.next);
  return filterPoints(bridge, bridge.next) || outerNode;
}

function eliminateHoles(outerNode: EarNode, holes: [number, number][][], coords: number[]): EarNode {
  const queue: EarNode[] = [];
  for (const h of holes) {
    if (h.length < 3) continue;
    const startIdx = coords.length >> 1;
    for (const pt of h) {
      coords.push(pt[0], pt[1]);
    }
    let list = linkedList(h, startIdx, false);
    if (!list) continue;
    if (list === list.next) list.steiner = true;
    queue.push(getLeftmost(list));
  }
  queue.sort((a, b) => a.x - b.x || a.y - b.y);
  let outer = outerNode;
  for (const h of queue) {
    outer = eliminateHole(h, outer);
  }
  return outer;
}

function intersectsSeg(p1: EarNode, q1: EarNode, p2: EarNode, q2: EarNode): boolean {
  const o1 = Math.sign(area2(p1, q1, p2));
  const o2 = Math.sign(area2(p1, q1, q2));
  const o3 = Math.sign(area2(p2, q2, p1));
  const o4 = Math.sign(area2(p2, q2, q1));
  return o1 !== o2 && o3 !== o4;
}

function cureLocalIntersections(start: EarNode, out: number[]): EarNode {
  let p = start;
  do {
    const a = p.prev!;
    const b = p.next!.next!;
    if (!equalsNode(a, b) && intersectsSeg(a, p, p.next!, b) && locallyInside(a, b) && locallyInside(b, a)) {
      out.push(a.i, p.i, b.i);
      removeNode(p);
      removeNode(p.next!);
      p = start = b;
    }
    p = p.next!;
  } while (p !== start);
  return filterPoints(p) || p;
}

function earcutLinked(
  ear: EarNode | null,
  out: number[],
  minX: number,
  minY: number,
  invSize: number,
  pass: number
): void {
  if (!ear) return;
  if (!pass && invSize > 0) indexCurve(ear, minX, minY, invSize);
  let stop = ear;
  let guard = 0;
  const maxIter = 200000;
  while (ear && ear.prev !== ear.next && guard++ < maxIter) {
    const prev: EarNode = ear.prev!;
    const next: EarNode = ear.next!;
    if (invSize > 0 ? isEarHashed(ear, minX, minY, invSize) : isEar(ear)) {
      out.push(prev.i, ear.i, next.i);
      removeNode(ear);
      ear = next.next!;
      stop = next.next!;
      continue;
    }
    ear = next;
    if (ear === stop) {
      if (!pass) {
        earcutLinked(filterPoints(ear), out, minX, minY, invSize, 1);
      } else if (pass === 1) {
        ear = cureLocalIntersections(filterPoints(ear)!, out);
        earcutLinked(ear, out, minX, minY, invSize, 2);
      }
      break;
    }
  }
}

/**
 * Triangulate one polygon with optional holes into a flat world-space triangle
 * vertex buffer `[x0, y0, x1, y1, ...]` (PCB Y-up mil; shader flips Y).
 */
export function triangulatePolygonWithHoles(
  outer: [number, number][],
  holes: [number, number][][] = []
): Float32Array {
  if (!outer || outer.length < 3) return new Float32Array(0);
  const coords: number[] = [];
  for (const pt of outer) coords.push(pt[0], pt[1]);

  let outerNode = linkedList(outer, 0, true);
  if (!outerNode || outerNode.next === outerNode.prev) return new Float32Array(0);

  if (holes.length > 0) {
    outerNode = eliminateHoles(outerNode, holes, coords);
  }

  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  const useHash = (coords.length >> 1) > 80;
  let invSize = 0;
  if (useHash) {
    for (let i = 0; i < outer.length; i++) {
      const x = outer[i][0];
      const y = outer[i][1];
      if (x < minX) minX = x;
      if (y < minY) minY = y;
      if (x > maxX) maxX = x;
      if (y > maxY) maxY = y;
    }
    const span = Math.max(maxX - minX, maxY - minY);
    invSize = span > 0 ? 32767 / span : 0;
  }

  const indices: number[] = [];
  earcutLinked(outerNode, indices, minX, minY, invSize, 0);

  const verts = new Float32Array(indices.length * 2);
  for (let i = 0; i < indices.length; i++) {
    const ci = indices[i] * 2;
    verts[i * 2] = coords[ci];
    verts[i * 2 + 1] = coords[ci + 1];
  }
  return verts;
}

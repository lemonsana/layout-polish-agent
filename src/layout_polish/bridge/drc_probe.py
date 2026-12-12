"""Native DRC probe script + payload parsing for bridge.drc_gate.

The JS runs inside an isolated headless session on a temporary project
copy (see drc_gate.capture_drc_snapshot); it only reads DRC state and
optionally rebuilds pours in that copy.  It never touches a GUI session.
"""
from __future__ import annotations

from typing import Any

_PROBE_DRC_JS_TEMPLATE = """
const cfg = __DRC_CFG_JSON__;
const targetNames = Array.isArray(cfg.pcbNames) ? cfg.pcbNames.map((s) => String(s)) : null;
const rebuildPours = Boolean(cfg.rebuildPours);
const waitMs = Number(cfg.waitTimeoutMs || 20000);
const deadline = Date.now() + waitMs;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let ready = false;
let pcbs = [];
while (Date.now() < deadline) {
  try {
    ready = Boolean(await eda.dmt_Project.waitForReady(undefined, 2000));
  } catch (_e) {
    ready = false;
  }
  try {
    const list = await eda.dmt_Pcb.getAllPcbsInfo();
    if (Array.isArray(list) && list.length > 0) {
      pcbs = list;
      if (ready) break;
    }
  } catch (_e) {}
  await sleep(300);
}

if (!pcbs.length) {
  return { ok: false, error: "PROJECT_NO_PCBS_OR_NOT_READY", boards: [] };
}

const filtered = targetNames && targetNames.length
  ? pcbs.filter((p) => targetNames.includes(String(p.name || "")))
  : pcbs;
const runList = filtered.length ? filtered : pcbs;

const boards = [];
for (const pcb of runList) {
  const boardName = String(pcb.name || pcb.uuid || "PCB");
  const tabId = await eda.dmt_EditorControl.openDocument(pcb.uuid);
  const docDeadline = Date.now() + waitMs;
  while (Date.now() < docDeadline) {
    try {
      const docReady = await eda.dmt_EditorControl.waitForDocumentReady(tabId || pcb.uuid, 2000);
      if (docReady) break;
    } catch (_e) {}
    await sleep(250);
  }
  await sleep(150);
  if (
    rebuildPours &&
    eda.pcb_PrimitivePour &&
    typeof eda.pcb_PrimitivePour.rebuildAllCopperRegions === "function"
  ) {
    await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
    await sleep(150);
  }
  try {
    const drc = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
    boards.push({
      pcbName: boardName,
      pcbUuid: String(pcb.uuid || ""),
      state: String(drc?.state || "unknown"),
      totalCount: Number(drc?.totalCount || 0),
      failedItems: Number(drc?.failedItems || 0),
      checkedAt: drc?.checkedAt ?? null,
      groups: Array.isArray(drc?.groups) ? drc.groups : [],
      violations: Array.isArray(drc?.violations) ? drc.violations : [],
    });
  } catch (err) {
    boards.push({
      pcbName: boardName,
      pcbUuid: String(pcb.uuid || ""),
      state: "incomplete",
      totalCount: 0,
      failedItems: 1,
      groups: [],
      violations: [],
      error: String(err && err.message ? err.message : err),
    });
  }
}

return { ok: true, boards };
""".strip()



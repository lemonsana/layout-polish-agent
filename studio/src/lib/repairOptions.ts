import type { RepairSettings } from "../types/studio";

/** Shared selective-fix options builder (drawer + demo chain).
 * Auto-review / full-access with nothing ticked uses the whole
 * fixable set as candidate pool; ticked items stay explicit
 * per-item human approvals. */
export function buildSelectiveOptions(
  settings: RepairSettings,
  permissionSessionId: string,
  selectedFindingIds: string[]
): { options: Record<string, unknown>; candidatePool: boolean } {
  const candidatePool =
    selectedFindingIds.length === 0 &&
    (settings.permissionMode === "auto_review" ||
      settings.permissionMode === "full_access");
  return {
    candidatePool,
    options: {
      ...(candidatePool
        ? { select_all_fixable: true }
        : { finding_ids: selectedFindingIds }),
      include_m6: true,
      repair_mode: settings.repairMode,
      auto_level: settings.autoLevel,
      manual_switches: settings.manualSwitches,
      permission_mode: settings.permissionMode,
      permission_session_id: permissionSessionId,
      verify_drc: settings.verifyDrc,
    },
  };
}

import type { OverlayItem, RecommendationItem } from "./types/studio";

export function groupCrossings(items: OverlayItem[]): OverlayItem[][] {
  const groups = new Map<string, OverlayItem[]>();
  for (const item of items) {
    const key = item.module === "M5" && item.ref_layer_id != null && item.net
      ? JSON.stringify([item.net, item.layer_id, item.ref_layer_id, item.kind,
          item.from_ground, item.to_ground, item.signal_class])
      : item.id;
    const group = groups.get(key);
    if (group) group.push(item);
    else groups.set(key, [item]);
  }
  return Array.from(groups.values());
}

export function evidenceFor(rec: RecommendationItem, items: OverlayItem[]): OverlayItem[] {
  return items.filter((item) => {
    if (item.module !== rec.module || item.severity === "INFO") return false;
    switch (rec.id) {
      case "advise_m4_diff_pair": return item.kind === "DIFF_WARN";
      case "advise_m4_unrouted": return item.kind === "DIFF_UNROUTED";
      case "advise_m4_coupling": return item.kind === "DECOUPLED_SPLIT";
      case "fix_m3_gnd_vias": return ["MISSING_GND_VIA", "GND_VIA_TOO_FAR"].includes(item.kind);
      case "fix_m2_chamfer": return item.auto_chamferable === true;
      case "advise_m2_angles": return !item.auto_chamferable;
      default: return true;
    }
  });
}

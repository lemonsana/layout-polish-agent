import type { StudioCopperLayer } from "../types/studio";

/**
 * Copper colours by PHYSICAL position in the stack (F, In1, ..., B), not by the
 * model layer id. Model ids are 1 (top), 15.. (inner), 2 (bottom), so
 * colouring by id made every inner layer past In4 fall back to one green
 * and gave the layer panel no way to tell L2/L3/L4/L5 apart on a 6/8-layer
 * board. Top stays red and bottom stays blue at any layer count.
 */
const INNER_PALETTE = [
  "#eab308", // yellow
  "#22c55e", // green
  "#06b6d4", // cyan
  "#a855f7", // purple
  "#f97316", // orange
  "#ec4899", // pink
  "#84cc16", // lime
  "#14b8a6", // teal
];

export function copperLayerColor(
  layer: StudioCopperLayer | undefined,
  layerId: number,
  totalLayers: number
): string {
  if (layer) {
    if (layer.position === "top" || layer.physical_index === 1) return "#ef4444";
    if (layer.position === "bottom" || layer.physical_index === totalLayers) return "#3b82f6";
    return INNER_PALETTE[(layer.physical_index - 2) % INNER_PALETTE.length];
  }
  if (layerId === 1) return "#ef4444";
  if (layerId === 2) return "#3b82f6";
  if (layerId >= 15) return INNER_PALETTE[(layerId - 15) % INNER_PALETTE.length];
  return "#10b981";
}

export function copperColorMap(
  copperLayers: StudioCopperLayer[] | undefined
): Map<number, string> {
  const map = new Map<number, string>();
  const layers = copperLayers || [];
  for (const layer of layers) {
    map.set(layer.id, copperLayerColor(layer, layer.id, layers.length));
  }
  return map;
}

export function copperLayerDisplayName(layer: StudioCopperLayer): string {
  const name = (layer.name || layer.label || "").trim();
  if (/^F\.Cu$/i.test(name) || /^Top(Layer)?$/i.test(name)) return "F";
  if (/^B\.Cu$/i.test(name) || /^Bottom(Layer)?$/i.test(name)) return "B";
  const inner = name.match(/^(?:In|Inner)(\d+)(?:\.Cu)?$/i);
  if (inner) return `In${inner[1]}`;
  return name.replace(/\.Cu$/i, "") || layer.label;
}

export function copperLayerLabel(
  copperLayers: StudioCopperLayer[] | undefined,
  layerId: number
): string {
  const layer = (copperLayers || []).find((l) => l.id === layerId);
  if (layer) return copperLayerDisplayName(layer);
  if (layerId === 1) return "F";
  if (layerId === 2) return "B";
  if (layerId >= 15) return `In${layerId - 14}`;
  return String(layerId);
}

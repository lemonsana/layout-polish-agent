export type ThemeMode = "dark" | "light";
export type ViewportMode = "inspect" | "split" | "side-by-side" | "onion";
export type ModuleId = "ALL" | "M1" | "M2" | "M3" | "M4" | "M5";
export type RailTab = "workspace" | "audit" | "optimize" | "layers" | "ai" | "t7" | "report";

export interface ProjectEntry {
  name: string;
  path: string;
  source: string;
  pcb_count?: number;
}

export interface SnapshotItem {
  id: string;
  label: string;
  path: string;
  pcb_name: string;
  size_bytes: number;
  mtime: number;
  mtime_iso: string;
}

export interface StudioBounds {
  min_x: number;
  min_y: number;
  max_x: number;
  max_y: number;
  width: number;
  height: number;
  svg_viewbox: [number, number, number, number];
}

export interface StudioPour {
  layer_id: number;
  net: string;
  outer: [number, number][];
  holes: [number, number][][];
}

export interface StudioPourSpoke {
  layer_id: number;
  net: string;
  w: number;
  points: [number, number][];
}

export interface StudioKeepout {
  layer_id: number;
  prohibit_types: string[];
  polygons: [number, number][][];
}

export interface StudioTrack {
  id: string;
  net: string;
  layer_id: number;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  w: number;
  locked?: boolean;
  is_modified?: boolean;
  is_new?: boolean;
}

export interface StudioArc {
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
  points: [number, number][];
}

export interface StudioPad {
  id: string;
  comp_id: string;
  designator: string;
  pad_num: string;
  net: string;
  layer_id: number;
  x: number;
  y: number;
  w: number;
  h: number;
  angle: number;
  tht: boolean;
}

export interface StudioVia {
  id: string;
  net: string;
  x: number;
  y: number;
  d: number;
  hole_d: number;
}

export interface StudioFootprintOutline {
  designator: string;
  layer_id: number;
  closed: boolean;
  w: number;
  points: [number, number][];
}

export interface StudioDesignatorSilk {
  attr_id: string;
  comp_id: string;
  designator: string;
  layer_id: number;
  x: number;
  y: number;
  angle: number;
  font_size: number;
  stroke_width: number;
  origin: string;
  mirror: boolean;
  locked: boolean;
  bbox: [number, number, number, number];
  is_modified?: boolean;
}

export interface StudioStringSilk {
  string_id: string;
  text: string;
  layer_id: number;
  x: number;
  y: number;
  angle: number;
  font_size: number;
  stroke_width: number;
  origin: string;
  mirror: boolean;
  locked: boolean;
  bbox: [number, number, number, number];
  is_new?: boolean;
}

export interface OverlayItem {
  id: string;
  module: "M1" | "M2" | "M3" | "M4" | "M5";
  severity: "ERROR" | "WARN" | "INFO";
  kind: string;
  title: string;
  detail: string;
  x: number | null;
  y: number | null;
  bbox?: [number, number, number, number] | null;
  segment?: [number, number, number, number] | null;
  points?: [number, number][] | null;
  net?: string;
  designator?: string;
  layer_id?: number | null;
  auto_chamferable?: boolean;
}

export interface StudioGeometry {
  schema_version: string;
  pcb_title: string;
  bounds: StudioBounds;
  stats: {
    components: number;
    tracks: number;
    arcs: number;
    vias: number;
    pours: number;
    nets: number;
    silkscreen_designators: number;
    silkscreen_strings: number;
  };
  layers: { id: string; label: string }[];
  outlines: [number, number][][];
  cutouts: [number, number][][];
  keepouts: StudioKeepout[];
  pours: StudioPour[];
  pour_spokes?: StudioPourSpoke[];
  tracks: StudioTrack[];
  arcs: StudioArc[];
  pads: StudioPad[];
  vias: StudioVia[];
  footprint_outlines: StudioFootprintOutline[];
  silkscreen: {
    designators: StudioDesignatorSilk[];
    strings: StudioStringSilk[];
  };
  diff_nets: Record<string, "OK" | "WARN">;
  analog_zone: { bbox: [number, number, number, number]; count: number; designators: string[] } | null;
  overlays: OverlayItem[];
}

export interface RecommendationAction {
  kind: "run" | "advise" | string;
  command?: "silkscreen" | "pin-labels" | "chamfer" | "validate" | string;
  focus?: "M2" | "M3" | "M4" | "M5" | string;
  options?: Record<string, unknown>;
  dry_run?: boolean;
  button_label?: string;
}

export interface RecommendationItem {
  id?: string;
  priority: string;
  module: string;
  mode?: string;
  title?: string;
  reason: string;
  action?: string | RecommendationAction;
}

export interface BoardAudit {
  pcb_title: string;
  stats: Record<string, number>;
  M1_silkscreen_audit: {
    total_visible_designators: number;
    pad_overlap_count: number;
    silk_overlap_count: number;
    out_of_board_count: number;
    total_conflict_count: number;
    non_standard_angle_count: number;
    undersized_text_count: number;
    total_issue_count: number;
  };
  M2_right_acute_angles: {
    total: number;
    acute_count: number;
    right_angle_count: number;
    chamferable_count: number;
    branch_acute_count: number;
  };
  M3_decoupling_audit: {
    issue_count: number;
    checked_ic_pins: number;
    checked_caps: number;
    counts_by_type: Record<string, number>;
  };
  M4_diff_pairs: Array<{
    protocol: string;
    pos_net: string;
    neg_net: string;
    pos_length_mm: number;
    neg_length_mm: number;
    skew_mm: number;
    status: string;
    source: string;
  }>;
  M4_diff_pair_audit: {
    pair_count: number;
    implicit_pair_count: number;
    warn_count: number;
    coupling_warn_count: number;
    excluded_analog_count: number;
  };
  M5_ground_system: {
    ground_topology: string;
    power_module_count: number;
    split_crossing_count: number;
    domain_mixing_count: number;
    issue_count: number;
    error_count: number;
    warnings: string[];
  };
  recommendations: RecommendationItem[];
}

export interface GeometryBundleResponse {
  ok: boolean;
  project: string;
  project_name: string;
  pcb_count: number;
  pcb_index: number;
  pcb_titles: string[];
  geometry: StudioGeometry;
  audit: BoardAudit;
  schematic_stats: Record<string, unknown> | null;
  snapshots: SnapshotItem[];
  compare_geometry: StudioGeometry | null;
  notices: string[];
}

export interface DiffMeta {
  moved_designators: Array<{
    designator: string;
    attr_id: string;
    from_cx: number;
    from_cy: number;
    to_cx: number;
    to_cy: number;
    from_angle: number;
    to_angle: number;
    old_bbox: [number, number, number, number];
    new_bbox: [number, number, number, number];
  }>;
  added_strings: Array<{
    designator: string;
    pin_number: string;
    text: string;
    x: number;
    y: number;
    bbox: [number, number, number, number];
  }>;
  modified_tracks: Array<{
    id: string;
    old: [number, number, number, number];
    new: [number, number, number, number];
  }>;
  added_tracks: Array<{
    x1: number;
    y1: number;
    x2: number;
    y2: number;
    w: number;
    layer_id: number;
    net: string;
  }>;
  summary: {
    moved_count: number;
    added_strings_count: number;
    modified_tracks_count: number;
    added_tracks_count: number;
  };
}

export interface PreviewResponse {
  ok: boolean;
  command: "silkscreen" | "pin-labels" | "chamfer";
  project: string;
  pcb_index: number;
  summary: Record<string, unknown>;
  canvas_ops?: Record<string, unknown>;
  before_geometry: StudioGeometry;
  after_geometry: StudioGeometry;
  diff_meta: DiffMeta;
  elapsed_ms: number;
  notices: string[];
}

export interface ApplyResponse {
  ok: boolean;
  command: "silkscreen" | "pin-labels" | "chamfer";
  project: string;
  pcb_index: number;
  summary: Record<string, unknown>;
  geometry: StudioGeometry;
  audit: BoardAudit;
  snapshots: SnapshotItem[];
  warnings: string[];
  notices: string[];
  elapsed_ms: number;
}

export interface ModelVendor {
  id: string;
  label: string;
  model: string;
  default_model?: string;
  base_url?: string;
  default_base_url?: string;
  configured: boolean;
  ready: boolean;
  is_local: boolean;
  pending_env?: string | null;
  reason?: string;
  recommended?: boolean;
  env?: string;
}

export interface LayerVisibility {
  board: boolean;
  poursL2: boolean;
  poursInner: boolean;
  poursL1: boolean;
  tracksL2: boolean;
  tracksInner: boolean;
  tracksL1: boolean;
  pads: boolean;
  vias: boolean;
  footprintOutlines: boolean;
  silkscreen: boolean;
  overlays: boolean;
  pourOpacity: number;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  meta?: string;
}

export interface SmtBasicPart {
  category: "R" | "C";
  package: "0402" | "0603" | "0805";
  value_label: string;
  lcsc_part: string;
  mpn: string;
  spec: string;
  tolerance_pct: number;
  voltage_v?: number | null;
  dielectric?: string;
}

export interface SmtReplacementGroup {
  group_key: string;
  category: "R" | "C";
  package: string;
  value_label: string;
  current_lcsc: string;
  current_mpn: string;
  current_spec: string;
  recommended_basic: SmtBasicPart;
  match_kind: "EXACT" | "PRECISION_REVIEW" | "VOLTAGE_DOWNGRADE" | "NEAR_VALUE";
  designators: string[];
  quantity: number;
  savings_cny: number;
  warning?: string | null;
}

export interface SmtCostResponse {
  ok: boolean;
  project: string;
  pcb_title: string;
  total_components: number;
  skipped_zero_pad_count: number;
  ignored_marks: Array<{ designator: string; reason: string }>;
  package_mismatch_skips: Array<{ designator: string; reason: string }>;
  basic_passive_groups: number;
  extended_passive_groups: number;
  replaceable_group_count: number;
  replaceable_component_count: number;
  fee_per_group_cny: number;
  estimated_savings_cny: number;
  replaceable_groups: SmtReplacementGroup[];
  conditional_groups: SmtReplacementGroup[];
  unmatched_extended_passives: Array<{
    category: string;
    package: string;
    value_label: string;
    current_lcsc: string;
    designators: string[];
  }>;
}

export interface AssemblyExportResponse {
  ok: boolean;
  project: string;
  pcb_title: string;
  format: "html" | "svg";
  side: "top" | "bottom" | "both";
  output_path: string;
  bytes: number;
  group_count: number;
  top_components: number;
  bottom_components: number;
  report_id: string;
  report_url: string;
  download_url: string;
}

export interface LiveSyncSession {
  session_id: string;
  document_uuid: string;
  project_id: string;
  title: string;
  pcb_title: string;
  client_version: string;
  capabilities: Record<string, boolean>;
  connected: boolean;
  age_seconds: number;
  connected_at: number;
  last_seen_at: number;
  last_push_at: number | null;
  snapshot_count: number;
  last_result: Record<string, unknown> | null;
}

export interface LiveSyncCommand {
  command_id: string;
  session_id: string;
  kind: "navigate" | "apply_canvas_ops" | "capture_snapshot";
  payload: Record<string, unknown>;
  created_at: number;
  status: "pending" | "dispatched" | "succeeded" | "failed" | "expired";
  dispatched_at: number | null;
  completed_at: number | null;
  result: Record<string, unknown> | null;
  error: string;
}

export interface LiveSyncStatusResponse {
  ok: boolean;
  connected: boolean;
  active_session: LiveSyncSession | null;
  sessions: LiveSyncSession[];
  pending_commands: number;
  recent_commands: LiveSyncCommand[];
}

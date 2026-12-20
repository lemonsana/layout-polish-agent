export type ThemeMode = "dark" | "light";
export type ViewportMode = "inspect" | "split" | "side-by-side" | "onion";
export type ModuleId = "ALL" | "M1" | "M2" | "M3" | "M4" | "M5";
export type RailTab = "workspace" | "audit" | "optimize" | "layers" | "ai" | "t7" | "report" | "auditlog";
export type OptCommand = "silkscreen" | "pin-labels" | "chamfer" | "gnd-vias" | "selective-fix";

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
  shape?: string;
  hole_w?: number;
  hole_h?: number;
  layer_ids?: number[];
}

export interface StudioVia {
  id: string;
  net: string;
  x: number;
  y: number;
  d: number;
  hole_d: number;
  layer_ids?: number[];
  via_type?: string;
  is_new?: boolean;
}

export interface StudioCopperLayer {
  id: number;
  name: string;
  physical_index: number;
  label: string;
  position: "top" | "inner" | "bottom" | string;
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
  related_nets?: string[];
  ref_layer_id?: number;
  signal_class?: string;
  from_ground?: string;
  to_ground?: string | null;
  gap_mm?: number;
  alert_class?: "A" | "B" | "C" | "D";
  verdict?: "FAIL" | "REVIEW" | "UNKNOWN";
  confidence?: { level: string; basis: string; source: string };
  evidence?: Record<string, unknown>;
  location?: Record<string, unknown>;
  limitations?: string[];
  requires_human_review?: boolean;
  fixable?: boolean;
  finding_id?: string | null;
  fix_command?: string | null;
  unfixable_reason?: string;
  related_designators?: string[];
  line_ids?: [string, string];
}

export interface FindingItem {
  finding_id: string;
  module: string;
  rule: string;
  target_ids: string[];
  title: string;
  detail: string;
  severity: string;
  fixable: boolean;
  unfixable_reason: string;
  fix_command: string | null;
  alert_class: "A" | "B" | "C" | "D";
  verdict: "FAIL" | "REVIEW" | "UNKNOWN";
  confidence: { level: string; basis: string; source: string };
  evidence: Record<string, unknown>;
  location: Record<string, unknown>;
  limitations: string[];
  requires_human_review: boolean;
  legacy_finding_id?: string;
}

export interface FindingCollectionResponse {
  pcb_title: string;
  pcb_path: string;
  fingerprint: string;
  total: number;
  fixable_total: number;
  alert_counts: Record<string, number>;
  verdict_counts: { FAIL: number; REVIEW: number; UNKNOWN: number; confirmed: number };
  findings: FindingItem[];
}

export interface SelectiveBatchItem {
  command: string;
  finding_ids: string[];
  canvas_ops: Record<string, unknown>;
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
    pads?: number;
    copper_layers?: number;
    pours: number;
    nets: number;
    silkscreen_designators: number;
    silkscreen_strings: number;
  };
  copper_layers?: StudioCopperLayer[];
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
    coupling?: { coupling_status: string };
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
  M6_multilayer?: {
    stitching?: {
      window_mm: number;
      summary: Record<string, number>;
      reason_counts?: Record<string, number>;
      non_intact_count: number;
      events?: StitchingEvent[];
      notes?: string[];
    };
    cross_layer?: { event_count: number; via_count: number };
    layer_roles?: { declared_layer_count: number; unknown_layers: number[] };
  };
}

export interface StitchingEvent {
  x: number;
  y: number;
  net: string;
  via_id: string;
  from_layer: number;
  to_layer: number;
  /** A intact / B potential risk / C cannot judge (M6c grading). */
  verdict: "A" | "B" | "C" | string;
}

export interface EgressManifest {
  manifest_id: string;
  purpose: string;
  purpose_label?: string;
  destination_origin?: string;
  destinations?: string[];
  vendor?: string;
  model?: string;
  categories?: string[];
  fields?: string[];
  counts?: Record<string, number>;
  items?: string[];
  sanitization?: string;
  transport?: string;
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
  findings?: FindingCollectionResponse;
  schematic_stats: Record<string, unknown> | null;
  snapshots: SnapshotItem[];
  compare_geometry: StudioGeometry | null;
  notices: string[];
  egress_confirmation_required?: boolean;
  egress_manifest?: EgressManifest | null;
  egress_rejected?: boolean;
  example?: ActivatedExample;
  read_only?: boolean;
  parse_report?: Record<string, unknown>;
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
  added_vias?: Array<{
    id: string;
    designator: string;
    pad_num: string;
    net: string;
    x: number;
    y: number;
    d: number;
    hole_d: number;
  }>;
  summary: {
    moved_count: number;
    added_strings_count: number;
    modified_tracks_count: number;
    added_tracks_count: number;
    added_vias_count?: number;
  };
}

export interface PreviewResponse {
  ok: boolean;
  execution_token?: string;
  result?: { execution_token?: string; drc_gate?: DrcGate | null; [key: string]: unknown };
  write_scope?: { allowed: string[]; changed: string[]; protected: string[] } | null;
  command: OptCommand;
  project: string;
  pcb_index: number;
  options?: Record<string, unknown>;
  summary: Record<string, unknown>;
  /** Live Canvas ops for this preview (empty / absent when nothing to apply). */
  canvas_ops?: Record<string, unknown>;
  before_geometry: StudioGeometry;
  after_geometry: StudioGeometry;
  diff_meta: DiffMeta;
  /** Provenance diff view: exactly the ops this preview generated.
   * Rendered from the repair log, never inferred from two board states. */
  diff_view?: DiffView;
  board?: Record<string, unknown>;
  findings?: FindingCollectionResponse;
  canvas_ops_batches?: SelectiveBatchItem[];
  has_changes?: boolean;
  elapsed_ms: number;
  notices: string[];
}

/** Provenance diff view (ECO Diff 视图, schema layout-polish-diff-view-v1).
 * One entry per op the repair pipeline itself logged; before/after
 * values come from the op's own fields. Coverage is stated in the
 * payload: ONLY changes made through LayoutPolish repairs in this
 * session are shown. Manual edits in EDA are NOT shown here. */
export interface DiffViewEntry {
  kind: "moved" | "modified" | "added";
  op: string;
  object: string;
  target_id: string;
  command: string;
  finding_id: string | null;
  status: string;
  status_detail: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  detail: string;
}

export interface DiffViewGroup {
  kind: "finding" | "command" | "orphan";
  finding_id?: string | null;
  module?: string;
  rule?: string;
  title?: string;
  detail?: string;
  command?: string;
  label?: string;
  finding_ids?: string[];
  status: string;
  status_detail: string;
  entries: DiffViewEntry[];
}

export interface DiffView {
  schema: string;
  source: "provenance";
  mode: "preview" | "applied" | "selective";
  command: string | null;
  title: string;
  summary: {
    moved: number;
    modified: number;
    added: number;
    removed: number;
    total_ops: number;
    findings_total: number;
    by_status: Record<string, number>;
  };
  groups: DiffViewGroup[];
  unrenderable: unknown[];
  unrendered_keys: string[];
  coverage: {
    source: string;
    covers: string;
    not_covered: string;
    inferred: boolean;
    removed_note: string;
  };
}

/** One canvas pushed from JLCEDA Pro via POST /api/live/link/pushes. */
export interface LivePush {
  push_id: string;
  snapshot_id: string;
  project_ref: string;
  pcb_uuid: string;
  project_name: string;
  pcb_title: string;
  /** ISO string or epoch (seconds / milliseconds) — server format may vary. */
  pushed_at: string | number;
  /** True when this push re-registered an already-pushed snapshot
   * (server dedupe: refreshed in place, no new row). */
  already_exists?: boolean;
}

/** Honest apply states returned by the Live Canvas link mailbox. Never
 * display "applied" unless the state is APPLIED_VERIFIED. */
/** P1-8: what an applied result actually verified. Connectivity/DRC/
 * electrical function are never self-verified by LayoutPolish. */
export interface VerificationScope {
  label: string;
  levels: Record<string, string>;
  verified?: string[];
  not_verified: string[];
  note?: string;
}

export type LiveLinkState =
  | "APPLIED_VERIFIED"
  | "APPLIED_UNVERIFIED"
  | "ROLLBACK_VERIFIED"
  | "STATE_UNKNOWN"
  | "FAILED";

export type LiveLinkKind = "apply" | "locate" | "reconcile";

export interface LiveLinkApplyPayload {
  request_id?: string;
  pcb_uuid: string;
  snapshot_id: string;
  /** Must include batch_id + pcb_uuid (pcb_uuid is stamped at send time
   * when the preview payload carries an empty one). */
  canvas_ops: Record<string, unknown>;
  canvas_ops_batches?: SelectiveBatchItem[];
  execution_token?: string | null;
  command?: string;
  note?: string;
}

export interface LiveLinkLocatePayload {
  request_id?: string;
  pcb_uuid: string;
  snapshot_id: string;
  x: number;
  y: number;
  command?: string;
  note?: string;
}

export interface LiveLinkReconcilePayload {
  request_id?: string;
  pcb_uuid: string;
  snapshot_id: string;
  batch_id?: string;
  canvas_ops?: Record<string, unknown>;
  canvas_ops_batches?: SelectiveBatchItem[];
  confirmed_by?: string;
  note?: string;
}

export interface LiveLinkSubmitResponse {
  ok: boolean;
  request_id: string;
  status: string;
}

export interface LiveLinkResultDetail {
  ok?: boolean;
  state: LiveLinkState;
  verified?: boolean;
  error?: string;
  reason?: string;
  counts?: Record<string, unknown>;
  batch_id?: string;
  batch_results?: Array<Record<string, unknown>>;
  after_snapshot_id?: string;
  reconciled?: boolean;
}

export interface RestoreSnapshotResponse {
  ok: boolean;
  error?: string;
  error_code?: string;
  snapshot_id?: string;
  target_pcb?: string;
  pre_restore_backup?: string;
  changed?: boolean;
  warnings?: string[];
  project?: string;
  pcb_index?: number;
  geometry?: StudioGeometry;
  audit?: BoardAudit;
  findings?: FindingCollectionResponse;
  snapshots?: SnapshotItem[];
}

export interface LiveLinkResult {
  ok: boolean;
  request_id: string;
  status: "queued" | "delivered" | "done";
  result?: LiveLinkResultDetail;
}

export interface ApplyResponse {
  ok: boolean;
  result?: { drc_gate?: DrcGate | null; [key: string]: unknown };
  command: OptCommand;
  project: string;
  pcb_index: number;
  summary: Record<string, unknown>;
  /** Provenance diff view for what this apply actually wrote back. */
  diff_view?: DiffView;
  board?: Record<string, unknown>;
  findings?: FindingCollectionResponse;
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
  /** Per-copper-layer visibility keyed by model layer id (1, 15, 16, ..., 2).
   * Missing key = visible, so a newly loaded 6/8-layer board shows all layers. */
  copper: Record<string, boolean>;
  /** When set, only this copper layer's tracks/pours/pads/vias are shown. */
  soloCopperLayer: number | null;
  /** Global object visibility for tracks + pours. Separate from the
   * per-layer eye (which also filters pads/vias) so the silkscreen
   * preset can hide routing while keeping pads/silk visible. */
  tracksAndPours: boolean;
  pads: boolean;
  vias: boolean;
  footprintOutlines: boolean;
  silkscreen: boolean;
  overlays: boolean;
  pourOpacity: number;
  /** M6c layer-change heat layer (stage 6). */
  stitchingHeat: boolean;
}

export interface ChatPendingAction {
  command: OptCommand;
  label: string;
  options: Record<string, unknown>;
  hasChanges: boolean;
  applied?: boolean;
  applyWarnings?: string[];
  preview?: PreviewResponse;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  meta?: string;
  pendingAction?: ChatPendingAction;
  diagnosis?: FocusDiagnosis;
}

export interface FocusDiagnosis {
  context: { board: string; kind: "component" | "net"; name: string };
  topic: string;
  pcb_index: number;
  connections: string[];
  evidence: OverlayItem[];
}

export interface BundledExample {
  slug: string;
  name: string;
  path: string;
  origin: string;
}

export interface DownloadableExample {
  slug: string;
  name: string;
  layers: number;
  license: string;
  attribution: string;
  source_url: string;
  pinned_commit: string;
  archive_bytes: number;
  status: "not_downloaded" | "downloaded" | "stale" | "partial";
  path: string;
  design_file?: string | null;
  engine_parse: string;
  engine_headline: string;
  notes: string;
}

export interface ExamplesStorageInfo {
  cache_dir: string;
  default_cache_dir: string;
  configured: boolean;
  config_path: string;
}

export interface ExamplesListResponse {
  ok: boolean;
  cache_dir: string;
  storage?: ExamplesStorageInfo;
  bundled: BundledExample[];
  downloadable: DownloadableExample[];
}

export interface ActivatedExample {
  ok: boolean;
  slug: string;
  name: string;
  layers: number;
  license: string;
  attribution: string;
  cache_dir: string;
  path: string;
  design_file: string;
  project_ref: string;
  read_only: boolean;
}

export interface ActivateExampleResponse extends GeometryBundleResponse {
  example: ActivatedExample;
  read_only: boolean;
  parse_report?: Record<string, unknown>;
}

export interface ExamplesStorageResponse {
  ok: boolean;
  cache_dir?: string;
  previous_cache_dir?: string;
  migrated?: string[];
  skipped?: string[];
  persisted?: boolean;
  examples?: ExamplesListResponse;
  error?: string;
  code?: string;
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
  pcb_index?: number;
  schematic_pairing?: string;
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
  // Dated static catalog snapshot: staleness is part of the contract.
  catalog_snapshot_date: string;
  catalog_provenance: string;
  savings_basis: string;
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
  schematic_pairing?: string;
  format: "html" | "svg";
  side: "top" | "bottom" | "both";
  output_path: string;
  bytes: number;
  group_count: number;
  top_components: number;
  bottom_components: number;
  scope: string;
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
  // Read-only queue only; canvas writes go through the mailbox + token.
  kind: "navigate" | "capture_snapshot";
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
  write_policy: string;
  allowed_command_kinds: string[];
  connected: boolean;
  active_session: LiveSyncSession | null;
  sessions: LiveSyncSession[];
  pending_commands: number;
  recent_commands: LiveSyncCommand[];
}

// ---- Audit log viewer (read-only; hash-chained JSONL per project) ----

export interface AuditLogEvent {
  event_type?: string;
  at?: number;
  status?: string;
  command?: string;
  entrypoint?: string;
  summary: string;
  log_file: string;
  event_hash?: string;
  corrupt_line?: boolean;
  [key: string]: unknown;
}

export interface AuditLogChain {
  file: string;
  ok: boolean;
  events: number;
  broken_at: number | null;
  reason: string;
}

export interface AuditLogResponse {
  ok: boolean;
  project: string;
  project_fingerprint: string;
  total: number;
  offset: number;
  limit: number;
  events: AuditLogEvent[];
  chains: AuditLogChain[];
  chain_ok: boolean;
}

// ---- Stage 5: evidence sidebar + repair/permission modes ----

export type EvidenceQuestionKind = "why_reported" | "why_fix" | "if_not_fixed" | "followup";

export interface EvidenceCitation {
  id: string;
  kind: string;
  label: string;
  value: unknown;
}

export interface EvidencePacket {
  schema: string;
  finding_id: string;
  module: string;
  rule: string;
  rule_registered: boolean;
  rule_spec: Record<string, unknown> | null;
  verdict: string;
  alert_class: string;
  confidence: { level?: string; basis?: string; source?: string };
  fixable: boolean;
  fix_command: string | null;
  before_after: unknown;
  unverified: string[];
  citations: EvidenceCitation[];
}

export interface EvidenceQaResponse {
  ok: boolean;
  question_kind: EvidenceQuestionKind;
  question: string;
  mode: "structured" | "model" | "model_unknown" | "citation_rejected" | "structured_fallback";
  answer: string;
  structured_answer: string;
  packet: EvidencePacket;
  model: string | null;
  citation_check: {
    ok: boolean;
    cited: string[];
    invalid: string[];
    has_rule_id: boolean;
    says_unknown: boolean;
  } | null;
  notice: string;
  egress_confirmation_required?: boolean;
  egress_manifest?: EgressManifest | null;
  egress_manifests?: EgressManifest[];
  egress_rejected?: boolean;
  notices?: string[];
}

export type RepairMode = "manual" | "auto";
export type AutoLevel = "conservative" | "balanced" | "aggressive";
export type PermissionMode = "read_only" | "authorized" | "auto_review" | "full_access";
export type ManualSwitch =
  | "agnd_dgnd_connection"
  | "ground_net_merge"
  | "unconfirmed_pour"
  | "reference_layer_change";

export interface RepairSettings {
  repairMode: RepairMode;
  autoLevel: AutoLevel;
  manualSwitches: ManualSwitch[];
  permissionMode: PermissionMode;
  verifyDrc: boolean;
}

export interface PermissionExperienceResponse {
  ok: boolean;
  unlock: {
    human_decisions: number;
    sessions: number;
    boards: number;
    required_decisions: number;
    required_sessions_or_boards: string;
    unlocked: boolean;
  };
  buckets: Array<Record<string, unknown>>;
  snapshot_hash: string;
}


export interface DrcGate {
  available: boolean;
  status: string;
  passed: boolean | null;
  rolled_back?: boolean;
  before_count?: number;
  after_count?: number;
  new_count?: number;
  resolved_count?: number;
  reason?: string;
}
